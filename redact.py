"""Redact structured contacts and deployment-specific literals in output streams."""
from dataclasses import dataclass, field
import json
from pathlib import Path
import re

EMAIL_CHARS = r"A-Za-z0-9._%+@\-"
LOCAL = r"[A-Za-z0-9_%+\-]+(?:\.[A-Za-z0-9_%+\-]+)*"
DOMAIN = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
EMAIL = rf"(?<![A-Za-z0-9_%+@\-]){LOCAL}@(?:{DOMAIN}\.)+[A-Za-z]{{2,}}(?![A-Za-z0-9-])"
PHONE = r"(?<![0-9A-Za-z+])(?:\+86[ -]?)?1[3-9](?:[ -]?[0-9]){9}(?![0-9A-Za-z@])"
CONTACTS = re.compile(rf"(?P<email>{EMAIL})|(?P<phone>{PHONE})")
CONTACT_TAILS = (
    re.compile(rf"[{EMAIL_CHARS}]+\Z"),
    re.compile(r"[0-9+ -]*[0-9+][0-9 -]*\Z"),
)


@dataclass(frozen=True)
class RedactionRules:
    phone_mask: str = "partial"
    private_terms: tuple[str, ...] = ()
    term_pattern: re.Pattern | None = field(init=False, repr=False)

    def __post_init__(self):
        if self.phone_mask not in ("partial", "full"):
            raise ValueError("phone_mask must be partial or full")
        seen = set()
        for term in self.private_terms:
            if not isinstance(term, str) or not term or term.strip() != term:
                raise ValueError("private_terms must contain nonempty strings without surrounding whitespace")
            if term in seen:
                raise ValueError("private_terms must be unique")
            seen.add(term)
        alternatives = "|".join(
            re.escape(term) for term in sorted(seen, key=lambda term: (-len(term), term))
        )
        pattern = re.compile(f"(?=({alternatives}))") if alternatives else None
        object.__setattr__(self, "term_pattern", pattern)

    @classmethod
    def from_file(cls, path):
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or set(data) != {"phone_mask", "private_terms"}:
            raise ValueError("redaction config must contain phone_mask and private_terms")
        if not isinstance(data["private_terms"], list):
            raise ValueError("private_terms must be a JSON list")
        return cls(data["phone_mask"], tuple(data["private_terms"]))


DEFAULT_RULES = RedactionRules()


class Redactor:
    def __init__(self, rules=DEFAULT_RULES):
        self.rules = rules
        self.pending = ""
        self.left = ""
        self.counts = {"phone": 0, "email": 0, "private_term": 0}

    def feed(self, text):
        self.pending += text
        cut = len(self.pending)
        for pattern in CONTACT_TAILS:
            match = pattern.search(self.pending)
            if match:
                cut = min(cut, match.start())
        for term in self.rules.private_terms:
            width = min(len(term) - 1, len(self.pending))
            for size in range(width, 0, -1):
                if self.pending.endswith(term[:size]):
                    cut = min(cut, len(self.pending) - size)
                    break
        return self._release(cut)

    def finish(self):
        return self._release(len(self.pending))

    def discard(self):
        self.pending = ""

    def _matches(self, source, start):
        spans = [(m.start(), m.end(), m.lastgroup) for m in CONTACTS.finditer(source, start)]
        if self.rules.term_pattern is not None:
            spans.extend((m.start(1), m.end(1), "private_term")
                         for m in self.rules.term_pattern.finditer(source, start))
        return sorted(spans)

    def _replacement(self, kinds, text):
        if "private_term" in kinds:
            return "[内部字段已打码]"
        if "email" in kinds:
            return "[邮箱已打码]"
        if self.rules.phone_mask == "full":
            return "[手机号已打码]"
        digits = re.sub(r"[^0-9]", "", text)[-11:]
        return digits[:3] + "****" + digits[-4:]

    def _release(self, cut):
        if not cut:
            return ""
        source = self.left + self.pending
        start = len(self.left)
        cut += start
        merged = []
        for left, right, kind in self._matches(source, start):
            if merged and left < merged[-1][1]:
                prev_left, prev_right, kinds = merged[-1]
                merged[-1] = (prev_left, max(prev_right, right), kinds | {kind})
            else:
                merged.append((left, right, {kind}))
        for left, right, _ in merged:
            if left < cut < right:
                cut = left
                break

        out = []
        cursor = start
        for left, right, kinds in merged:
            if right > cut:
                break
            out.append(source[cursor:left])
            out.append(self._replacement(kinds, source[left:right]))
            for kind in kinds:
                self.counts[kind] += 1
            cursor = right
        out.append(source[cursor:cut])
        if cut > start:
            self.left = source[cut - 1]
        self.pending = source[cut:]
        return "".join(out)
