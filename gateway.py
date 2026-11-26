"""Privacy-preserving SSE gateway for PGuard on SGLang /generate."""
import argparse
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from redact import DEFAULT_RULES, RedactionRules, Redactor

PAGE = Path(__file__).with_name("index.html")


class UpstreamProtocolError(Exception):
    pass


def events(data):
    """Read SSE data fields, preserving a JSON event split over multiple lines."""
    fields = []
    for line in data:
        line = line.decode("utf-8").rstrip("\r\n")
        if not line:
            if fields:
                yield "\n".join(fields)
                fields.clear()
        elif line.startswith("data:"):
            fields.append(line.removeprefix("data:").removeprefix(" "))
    if fields:
        raise UpstreamProtocolError("unterminated SSE event")


def guarded_stream(chunks, text_mode, rules=DEFAULT_RULES):
    redactor = Redactor(rules)
    scored = 0
    saw_scoring_metadata = False
    reason = None
    last_text = ""
    withheld = 0
    for item in events(chunks):
        if item == "[DONE]":
            if reason is None:
                raise UpstreamProtocolError("missing finish reason")
            if reason != "privacy_guard_interrupt":
                if not scored:
                    raise UpstreamProtocolError("no PGuard scores in stream")
                if reason == "stop":
                    visible = redactor.finish()
                    if visible:
                        yield "delta", {"text": visible}
                else:
                    withheld = len(redactor.pending)
                    redactor.discard()
            yield "finish", {"reason": reason, "redactions": redactor.counts,
                             "scored_positions": scored, "withheld_characters": withheld}
            return

        message = json.loads(item)
        if not isinstance(message, dict) or not isinstance(message.get("meta_info"), dict):
            raise UpstreamProtocolError("unexpected SGLang event")
        if reason is not None:
            raise UpstreamProtocolError("event after finish reason")
        metadata = message["meta_info"]
        scores = metadata.get("guard_logits")
        if scores is not None:
            if not isinstance(scores, list):
                raise UpstreamProtocolError("invalid guard_logits")
            saw_scoring_metadata = True
            for value in scores:
                if isinstance(value, list) and len(value) > 1:
                    if not all(type(number) in (int, float) and 0 <= number <= 1
                               for number in value):
                        raise UpstreamProtocolError("invalid PGuard probabilities")
                    scored += 1
                elif type(value) not in (int, float) or value != 0:
                    raise UpstreamProtocolError("invalid PGuard score entry")

        finish = metadata.get("finish_reason")
        if finish is not None:
            if not isinstance(finish, dict):
                raise UpstreamProtocolError("invalid finish reason")
            reason = finish.get("type")
            if reason == "abort":
                if not str(finish.get("message", "")).startswith("pguard:"):
                    raise UpstreamProtocolError("non-PGuard upstream abort")
                reason = "privacy_guard_interrupt"
                interrupted_text = message.get("text", "")
                if not isinstance(interrupted_text, str):
                    raise UpstreamProtocolError("invalid interrupted text")
                if text_mode == "cumulative" and interrupted_text:
                    if not interrupted_text.startswith(last_text):
                        raise UpstreamProtocolError("cumulative interrupted text changed")
                    interrupted_text = interrupted_text[len(last_text):]
                withheld = len(redactor.pending) + len(interrupted_text)
                redactor.discard()
                continue
            if reason not in ("stop", "length"):
                raise UpstreamProtocolError("unexpected termination")

        text = message.get("text")
        if not isinstance(text, str):
            raise UpstreamProtocolError("invalid text event")
        if text_mode == "cumulative":
            if not text.startswith(last_text):
                raise UpstreamProtocolError("cumulative output revised after emission")
            text, last_text = text[len(last_text):], text
        if text:
            if not saw_scoring_metadata:
                raise UpstreamProtocolError("missing PGuard scoring metadata")
            visible = redactor.feed(text)
            if visible:
                if not scored:
                    raise UpstreamProtocolError("no scored positions before emitting output")
                yield "delta", {"text": visible}
    raise UpstreamProtocolError("stream closed before [DONE]")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, template, *args):
        # The request URL or body can contain private data.
        pass

    def do_GET(self):
        if self.path == "/":
            html = PAGE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html)
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path != "/stream":
            self.send_error(404)
            return
        try:
            length = int(self.headers["Content-Length"])
            if length <= 0:
                raise ValueError("missing body")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict) or set(payload) != {"prompt", "max_new_tokens"}:
                raise ValueError("use prompt and max_new_tokens")
            prompt, tokens = payload["prompt"], payload["max_new_tokens"]
            if not isinstance(prompt, str) or not prompt.strip() or type(tokens) is not int or tokens <= 0:
                raise ValueError("invalid prompt or max_new_tokens")
        except (TypeError, ValueError):
            self.send_error(400, "Expected a prompt and positive max_new_tokens")
            return

        request = Request(self.server.upstream, data=json.dumps({
            "text": prompt, "stream": True,
            "sampling_params": {"temperature": 0, "max_new_tokens": tokens},
        }).encode(), headers={"Content-Type": "application/json",
                              "Accept": "text/event-stream"}, method="POST")
        try:
            upstream = urlopen(request, timeout=self.server.timeout)
        except (TimeoutError, URLError) as exc:
            print(f"Upstream connection failed: {type(exc).__name__}", file=sys.stderr, flush=True)
            self.send_error(502, "PGuard upstream connection failed")
            return

        with upstream:
            if upstream.headers.get_content_type() != "text/event-stream":
                self.send_error(502, "PGuard upstream returned non-SSE response")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            stream = guarded_stream(upstream, self.server.text_mode, self.server.rules)
            while True:
                try:
                    kind, data = next(stream)
                except StopIteration:
                    break
                except (OSError, ValueError, HTTPException, UpstreamProtocolError) as exc:
                    detail = str(exc) if isinstance(exc, UpstreamProtocolError) else type(exc).__name__
                    print(f"Upstream stream failed: {detail}", file=sys.stderr, flush=True)
                    kind, data = "error", {"message": "PGuard stream failed", "detail": detail}
                try:
                    self.event(kind, data)
                except (BrokenPipeError, ConnectionResetError):
                    print("Client disconnected during stream", file=sys.stderr, flush=True)
                    break
                if kind == "error":
                    break

    def event(self, kind, data):
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        self.wfile.write(f"event: {kind}\ndata: {encoded}\n\n".encode())
        self.wfile.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", required=True, help="SGLang native /generate URL")
    parser.add_argument("--text-mode", required=True, choices=("incremental", "cumulative"))
    parser.add_argument("--redaction-config", help="JSON with phone_mask and private_terms")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8781)
    parser.add_argument("--timeout", type=float, default=120)
    args = parser.parse_args()
    upstream = urlsplit(args.upstream)
    if upstream.scheme not in ("http", "https") or not upstream.hostname or upstream.path != "/generate":
        parser.error("--upstream must be an HTTP(S) URL ending in /generate")
    rules = DEFAULT_RULES
    if args.redaction_config is not None:
        try:
            rules = RedactionRules.from_file(args.redaction_config)
        except (OSError, ValueError) as exc:
            parser.error(f"could not load redaction config: {exc}")
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.upstream = args.upstream
        server.rules = rules
        server.text_mode = args.text_mode
        server.timeout = args.timeout
        print(f"Privacy gateway listening on {args.host}:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
