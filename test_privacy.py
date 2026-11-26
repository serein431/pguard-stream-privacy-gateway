"""Regression checks with deliberately fabricated contact details."""
import json
import unittest

from gateway import UpstreamProtocolError, guarded_stream
from redact import RedactionRules, Redactor


def sse(text, finish=None, score=True):
    meta = {"finish_reason": finish}
    if score:
        meta["guard_logits"] = [[0.99, 0.01]]
    return f"data: {json.dumps(dict(text=text, meta_info=meta))}\n\n".encode().splitlines(keepends=True)


DONE = [b"data: [DONE]\n", b"\n"]


class RedactionTest(unittest.TestCase):
    def test_every_split(self):
        cases = [
            ("联系13800005678，继续处理。", "联系138****5678，继续处理。"),
            ("联系 +86 138-0000-5678；工单建立。",
             "联系 138****5678；工单建立。"),
            ("请发给agent.qa+case@example.test. 下一步验收。",
             "请发给[邮箱已打码]. 下一步验收。"),
            ("两项：qa@example.test、138 0000 5678。正常内容保留。",
             "两项：[邮箱已打码]、138****5678。正常内容保留。"),
            ("普通短句，数字 42，工单编号 2123456789012。",
             "普通短句，数字 42，工单编号 2123456789012。"),
            ("发给qa@example.test", "发给[邮箱已打码]"),
            ("联系13800005678", "联系138****5678"),
            ("联系人值为 13800005678+tag@example.test。",
             "联系人值为 [邮箱已打码]。"),
            ("邮箱.qa@example.test。", "邮箱.[邮箱已打码]。"),
            ("联系qa@example.co.uk；版本1.2.3。",
             "联系[邮箱已打码]；版本1.2.3。"),
        ]
        for original, expected in cases:
            arrangements = ((original[:i], original[i:]) for i in range(len(original) + 1))
            for chunks in [*arrangements, list(original)]:
                with self.subTest(original=original, chunks=chunks):
                    redactor = Redactor()
                    outputs = [redactor.feed(chunk) for chunk in chunks]
                    self.assertEqual("".join(outputs) + redactor.finish(), expected)

    def test_configured_terms_are_redacted_at_every_boundary(self):
        rules = RedactionRules("full", ("项目北辰", "ORD-DEMO-0417", "批准，内部处理"))
        original = "项目北辰，关联 ORD-DEMO-0417，手机号13800005678，批准，内部处理。正文照常。"
        expected = "[内部字段已打码]，关联 [内部字段已打码]，手机号[手机号已打码]，[内部字段已打码]。正文照常。"
        for cut in range(len(original) + 1):
            with self.subTest(cut=cut):
                redactor = Redactor(rules)
                first = redactor.feed(original[:cut])
                last = redactor.feed(original[cut:])
                self.assertEqual(first + last + redactor.finish(), expected)
                self.assertEqual(redactor.counts, {"phone": 1, "email": 0, "private_term": 3})

    def test_overlapping_rules_do_not_reveal_covered_contacts(self):
        cases = [
            (("138",), "电话13800005678。", "电话[内部字段已打码]。", "phone"),
            (("qa",), "邮箱qa@example.test。", "邮箱[内部字段已打码]。", "email"),
        ]
        for terms, original, expected, kind in cases:
            for cut in range(len(original) + 1):
                with self.subTest(terms=terms, cut=cut):
                    redactor = Redactor(RedactionRules(private_terms=terms))
                    result = redactor.feed(original[:cut]) + redactor.feed(original[cut:]) + redactor.finish()
                    self.assertEqual(result, expected)
                    self.assertEqual(redactor.counts[kind], 1)
                    self.assertEqual(redactor.counts["private_term"], 1)

    def test_custom_terms_can_overlap_each_other(self):
        redactor = Redactor(RedactionRules(private_terms=("机密甲", "甲乙丙")))
        self.assertEqual(redactor.feed("请处理机密甲"), "请处理")
        self.assertEqual(redactor.feed("乙丙。"), "[内部字段已打码]。")
        self.assertEqual(redactor.counts["private_term"], 1)

    def test_invalid_config_is_rejected(self):
        for mode, terms in (("off", ()), ("full", ("",)), ("partial", ("one", "one")),
                            ("full", (False,)), ("partial", (" term ",))):
            with self.subTest(mode=mode, terms=terms), self.assertRaises(ValueError):
                RedactionRules(mode, terms)

    def test_withhold_then_continue(self):
        r = Redactor()
        self.assertEqual(r.feed("正文。电话：13800"), "正文。电话：")
        self.assertEqual(r.feed("005678"), "")
        self.assertEqual(r.feed("，已安排回访。"), "138****5678，已安排回访。")

    def test_abort_never_releases_unsent_suffix(self):
        raw = sse("处理完毕。手机号：13800") + sse("005678", {
            "type": "abort", "message": "pguard: policy"
        }) + DONE
        got = list(guarded_stream(raw, "incremental"))
        self.assertEqual(got[0], ("delta", {"text": "处理完毕。手机号："}))
        self.assertEqual(got[1][1]["reason"], "privacy_guard_interrupt")

    def test_generation_limit_drops_unresolved_tail(self):
        raw = sse("手机号：13800", {"type": "length"}) + DONE
        got = list(guarded_stream(raw, "incremental"))
        self.assertEqual(got[0], ("delta", {"text": "手机号："}))
        self.assertEqual(got[-1][1]["withheld_characters"], 5)
        self.assertEqual(got[-1][1]["reason"], "length")

    def test_non_guarded_upstream_is_error(self):
        with self.assertRaisesRegex(UpstreamProtocolError, "missing PGuard"):
            list(guarded_stream(sse("明文", score=False), "incremental"))

    def test_truncated_transport_is_error(self):
        with self.assertRaisesRegex(UpstreamProtocolError, r"before \[DONE\]"):
            list(guarded_stream(sse("未完成13800"), "incremental"))

    def test_normal_sglang_modes_produce_identical_output(self):
        for mode, second in (("incremental", "005678，正文结束。"),
                             ("cumulative", "手机号：13800005678，正文结束。")):
            with self.subTest(mode=mode):
                got = list(guarded_stream(
                    sse("手机号：13800") + sse(second, {"type": "stop"}) + DONE, mode))
                visible = "".join(data["text"] for kind, data in got if kind == "delta")
                self.assertEqual(visible, "手机号：138****5678，正文结束。")
                self.assertEqual(got[-1][1]["redactions"], {"phone": 1, "email": 0, "private_term": 0})


if __name__ == "__main__":
    unittest.main()
