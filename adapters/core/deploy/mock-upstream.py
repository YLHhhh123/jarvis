"""最小 OpenAI 兼容桩：给 VOICE-ASSISTANT.md 的示例提供可复现的上游。

跑法：
    python mock_upstream.py --port 18401

支持：
    POST /v1/chat/completions   → 固定 decision JSON（决策部要的形状）
    POST /v1/audio/transcriptions → {"text": "..."}
    POST /v1/audio/speech         → 一段真 WAV（16bit 单声道 8kHz 静音）
    GET  /v1/models               → 空列表
"""

from __future__ import annotations

import argparse
import json
import struct
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DECISION = {
    "needs_execution": False,
    "direct_reply": "你好，我在听。",
    "annotation": "",
    "constraints": [],
    "context": "",
    "estimated_seconds": 0,
    "reasoning": "mock",
}


def wav_silence(seconds: float = 0.5, rate: int = 8000) -> bytes:
    frames = int(rate * seconds)
    data = b"\x00\x00" * frames
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE"
    header += b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    header += b"data" + struct.pack("<I", len(data))
    return header + data


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静音访问日志
        pass

    def _read_body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/v1/models"):
            self._send(200, json.dumps({"object": "list", "data": []}).encode(), "application/json")
        else:
            self._send(404, b"{}", "application/json")

    def do_POST(self):
        raw = self._read_body()
        if self.path.startswith("/v1/chat/completions"):
            payload = {
                "id": "chatcmpl-mock",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(DECISION)}}],
            }
            self._send(200, json.dumps(payload).encode(), "application/json")
        elif self.path.startswith("/v1/audio/transcriptions"):
            # 真的解析一下 multipart 里有没有 file 字段，证明链路上字节到齐了
            ok = b'name="file"' in raw and len(raw) > 200
            body = {"text": "这是转写出来的话。" if ok else ""}
            self._send(200, json.dumps(body).encode(), "application/json")
        elif self.path.startswith("/v1/audio/speech"):
            self._send(200, wav_silence(), "audio/wav")
        elif self.path.startswith("/v1/embeddings"):
            self._send(200, json.dumps({"data": [{"embedding": [0.0] * 8}]}).encode(), "application/json")
        else:
            self._send(404, b"{}", "application/json")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18401)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"mock upstream on http://{args.host}:{args.port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
