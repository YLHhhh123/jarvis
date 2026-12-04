#!/usr/bin/env bash
# 手动端到端：真起 jarvis brain --serve-stdin，喂帧，收帧。
# 不依赖仓库测试框架；只用已编译的二进制 + python3 假 LLM。
#
# 用法：
#   bash scripts/e2e-brain-stdin-manual.sh [jarvis 二进制路径]
#
# 缺省按 target/debug → target/release 找。找不到就报错退出 ——
# 手动脚本静默跳过等于「跑过了但什么都没验」，比不跑更糟。
set -u

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [ $# -ge 1 ]; then
  BIN="$1"
elif [ -x "$REPO_ROOT/target/debug/jarvis" ]; then
  BIN="$REPO_ROOT/target/debug/jarvis"
elif [ -x "$REPO_ROOT/target/debug/jarvis.exe" ]; then
  BIN="$REPO_ROOT/target/debug/jarvis.exe"
elif [ -x "$REPO_ROOT/target/release/jarvis" ]; then
  BIN="$REPO_ROOT/target/release/jarvis"
else
  echo "找不到 jarvis 二进制。先 cargo build -p jarvis，或把路径作为第一个参数传进来。" >&2
  exit 1
fi

ROOT="${TMPDIR:-/tmp}/e2e-manual"
rm -rf "$ROOT"
mkdir -p "$ROOT/data" "$ROOT/work"

# 假 LLM 的端口。用固定端口而不是随机：脚本要能重复跑，
# 而「每次换端口」会让多份日志难以对照。
LLM_PORT="${JARVIS_E2E_LLM_PORT:-18099}"

cat > "$ROOT/mockllm.py" <<'PY'
import json, http.server, os, socketserver

LOG = os.environ["MOCK_LLM_LOG"]
PORT = int(os.environ["MOCK_LLM_PORT"])

class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n)
        with open(LOG, "ab") as f:
            f.write(body + b"\n---\n")
        content = json.dumps({
            "needs_execution": False,
            "direct_reply": "老子听懂了",
            "annotation": "", "constraints": [], "context": "",
            "estimated_seconds": 0, "reasoning": "e2e", "tool_calls": [],
        }, ensure_ascii=False)
        out = json.dumps({
            "choices": [{"message": {"role": "assistant", "content": content},
                         "finish_reason": "stop"}]
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass

socketserver.TCPServer.allow_reuse_address = True
with socketserver.TCPServer(("127.0.0.1", PORT), H) as s:
    s.serve_forever()
PY

MOCK_LLM_LOG="$ROOT/llm_bodies.txt" MOCK_LLM_PORT="$LLM_PORT" python3 "$ROOT/mockllm.py" &
LLMPID=$!
sleep 1

cat > "$ROOT/jarvis.toml" <<TOML
[llm]
base_url = "http://127.0.0.1:${LLM_PORT}/v1"
api_key = "sk-fake"
model = "mock"
timeout_seconds = 20
max_retries = 0

[embedding]
base_url = "http://127.0.0.1:${LLM_PORT}/v1"
api_key = "sk-fake"
model = "mock-embed"

[memory]
db_path = "data/memory.db"
index_path = "data/vectors.bin"

[persona]
db_path = "data/persona.db"
default_persona_id = ""
evolve = false
TOML

{
  printf '%s\n' '{"type":"hello","protocol_version":1,"brain_version":"manual","report_level":"stages"}'
  sleep 0.5
  printf '%s\n' '{"type":"chat","request_id":"r-1","session_id":"qq:10086","text":"第一句：记住我叫小张","user_id":"u1","platform":"qq"}'
  sleep 2
  printf '%s\n' '{"type":"chat","request_id":"r-2","session_id":"qq:10086","text":"第二句：我叫什么"}'
  sleep 2
  printf '%s\n' '{"type":"cancel","task_id":"qq:10086","reason":"manual"}'
  sleep 0.5
  printf '%s\n' '{ 这不是 JSON }'
  sleep 0.5
} | env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy \
      NO_PROXY="localhost,127.0.0.1,::1" no_proxy="localhost,127.0.0.1,::1" \
      "$BIN" --config "$ROOT/jarvis.toml" --data-dir "$ROOT/data" \
      brain --serve-stdin --cwd "$ROOT/work" \
      > "$ROOT/frames.jsonl" 2> "$ROOT/stderr.log"

echo "EXIT=$?"
kill "$LLMPID" 2>/dev/null
wait "$LLMPID" 2>/dev/null

echo "########## stdout 帧（协议流） ##########"
cat "$ROOT/frames.jsonl"
echo "########## stderr 尾部（日志） ##########"
tail -20 "$ROOT/stderr.log"
echo "########## 第二轮请求体里是否带第一句 ##########"
if grep -q "小张" "$ROOT/llm_bodies.txt" 2>/dev/null; then
  echo "命中：历史被渲染进了第二轮的提示词"
  grep -o "小张" "$ROOT/llm_bodies.txt" | wc -l
else
  echo "未命中"
fi
echo "########## LLM 调用次数 ##########"
grep -c '^---$' "$ROOT/llm_bodies.txt" 2>/dev/null || echo 0
