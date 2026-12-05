#!/usr/bin/env python3
"""最小 OpenAI 兼容上游桩：每次响应带固定 usage。

用途：给 curl 实录提供「上游真的返回 token 计数」的环境。
故意把 prompt/completion 设成好记的数，便于肉眼核对透传是否一致。
"""
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

PROMPT_TOKENS = 1234
COMPLETION_TOKENS = 567
REASONING_TOKENS = 89
CACHED_TOKENS = 1000


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            req = json.loads(raw or b"{}")
        except Exception:
            req = {}

        # jarvis 的 decide 要求这五个字段齐全的一份 JSON。
        # 这里永远回「不用执行，直接答」，让一轮只花一次 LLM 调用 ——
        # 这样响应里的 usage 就是这一次的原值，便于逐字核对。
        decision = {
            "needs_execution": False,
            "direct_reply": "这是一条来自 mock 上游的回复。",
            "annotation": "",
            "constraints": [],
            "context": "",
            "estimated_seconds": 0,
            "reasoning": "curl 实录",
            "tool_calls": [],
        }

        body = json.dumps(
            {
                "id": "chatcmpl-mock",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(decision, ensure_ascii=False),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": PROMPT_TOKENS,
                    "completion_tokens": COMPLETION_TOKENS,
                    "total_tokens": PROMPT_TOKENS + COMPLETION_TOKENS,
                    "completion_tokens_details": {"reasoning_tokens": REASONING_TOKENS},
                    "prompt_tokens_details": {"cached_tokens": CACHED_TOKENS},
                },
            },
            ensure_ascii=False,
        ).encode()

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        sys.stderr.write("mock-upstream: " + (fmt % args) + "\n")


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18080
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()
