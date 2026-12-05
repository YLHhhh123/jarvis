#!/usr/bin/env bash
# 起一套「mock LLM + 真 jarvis serve」常驻在 WSL 里，给 Windows 上的前端连。
# 端口 8787（jarvis serve）+ 18999（mock 上游）。不碰生产服务器。
set -uo pipefail

unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy ALL_PROXY all_proxy
export NO_PROXY="localhost,127.0.0.1,::1" no_proxy="localhost,127.0.0.1,::1"

WORK=/tmp/jarvis-live
LLM_PORT=18999
SRV_PORT=8787
BIN=/mnt/a/DSH/nexus/target/debug/jarvis

mkdir -p "$WORK"
cd "$WORK"

cat > mock_llm.py <<'PY'
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

REPLY = "好的，我在。"
EXEC_TRIGGER = "执行一下"


def decision_for(t):
    if EXEC_TRIGGER in t:
        return json.dumps({
            "needs_execution": True,
            "direct_reply": "",
            "annotation": "echo jarvis-live-marker",
            "constraints": [],
            "context": "",
            "estimated_seconds": 5,
            "reasoning": "mock",
            "tool_calls": [],
        }, ensure_ascii=False)
    return json.dumps({
        "needs_execution": False,
        "direct_reply": REPLY,
        "annotation": "",
        "constraints": [],
        "context": "",
        "estimated_seconds": 0,
        "reasoning": "mock",
        "tool_calls": [],
    }, ensure_ascii=False)


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("content-length", "0"))
        raw = self.rfile.read(n)
        try:
            u = json.dumps(json.loads(raw), ensure_ascii=False)
        except Exception:
            u = raw.decode("utf-8", "replace")
        content = REPLY if ("【结果】" in u or "执行阶段" in u) else decision_for(u)
        body = json.dumps({
            "choices": [{"message": {"role": "assistant", "content": content},
                         "finish_reason": "stop"}]
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


HTTPServer(("127.0.0.1", 18999), H).serve_forever()
PY

cat > jarvis.toml <<TOML
[llm]
base_url = "http://127.0.0.1:$LLM_PORT/v1"
api_key = "sk-mock"
model = "mock-model"
timeout_seconds = 30
max_retries = 0

[memory]
db_path = "$WORK/memory.db"
index_path = "$WORK/vectors.bin"

[persona]
db_path = "$WORK/persona.db"
default_persona_id = ""

[exec]
timeout_seconds = 60
max_concurrent = 3
allowed_commands = []

[logging]
level = "warn"

[server]
bind = "127.0.0.1:$SRV_PORT"
TOML

pkill -f 'mock_llm.py' 2>/dev/null
pkill -f 'jarvis serve --config /tmp/jarvis-live' 2>/dev/null
sleep 1

nohup python3 mock_llm.py > mock.log 2>&1 &
sleep 1
nohup "$BIN" serve --config "$WORK/jarvis.toml" --data-dir "$WORK" --cwd "$WORK" > serve.log 2>&1 &

for _ in $(seq 1 60); do
  curl -fsS "http://127.0.0.1:$SRV_PORT/v1/health" >/dev/null 2>&1 && break
  sleep 0.5
done

echo "health: $(curl -fsS http://127.0.0.1:$SRV_PORT/v1/health)"
echo "started"
