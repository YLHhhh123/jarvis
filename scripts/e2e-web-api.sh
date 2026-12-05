#!/usr/bin/env bash
# 端到端验证：起一个 mock LLM 上游 + 真 jarvis serve，逐条打前端用到的端点。
# 全部在 WSL 虚拟机里跑，不碰生产服务器。
set -uo pipefail

unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy ALL_PROXY all_proxy
export NO_PROXY="localhost,127.0.0.1,::1" no_proxy="localhost,127.0.0.1,::1"
export PATH="$HOME/.cargo/bin:$PATH"

ROOT=/mnt/a/DSH/nexus
WORK=/tmp/jarvis-e2e
LLM_PORT=18899
SRV_PORT=18799

rm -rf "$WORK"; mkdir -p "$WORK"
cd "$ROOT"

echo "== 构建 jarvis =="
cargo build -p jarvis 2>&1 | tail -3
BIN="$ROOT/target/debug/jarvis"
[ -x "$BIN" ] || { echo "找不到 $BIN"; exit 1; }

cat > "$WORK/mock_llm.py" <<'PY'
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

REPLY = "好的，我在。"
# 命中这个词就让决策部真的下发任务 —— 否则执行部永远不参与，
# `jarvis.stages` 这条链就测不到（那才是本次改动的核心）。
EXEC_TRIGGER = "执行一下"


def decision_for(user_text: str) -> str:
    if EXEC_TRIGGER in user_text:
        return json.dumps({
            "needs_execution": True,
            "direct_reply": "",
            "annotation": "echo jarvis-e2e-marker",
            "constraints": [],
            "context": "",
            "estimated_seconds": 5,
            "reasoning": "mock 要求执行",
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
            user_text = json.dumps(json.loads(raw), ensure_ascii=False)
        except Exception:
            user_text = raw.decode("utf-8", "replace")
        # 汇总那次请求（提示词里含「执行阶段」）也要能答：它不是决策请求，
        # 但 mock 分不清，所以只要带「【结果】」就当汇总，直接给一句人话。
        if "【结果】" in user_text or "执行阶段" in user_text:
            content = REPLY
        else:
            content = decision_for(user_text)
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

HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
PY

python3 "$WORK/mock_llm.py" $LLM_PORT &
LLM_PID=$!
sleep 1

cat > "$WORK/jarvis.toml" <<TOML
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

echo "== 起 jarvis serve =="
"$BIN" serve --config "$WORK/jarvis.toml" --data-dir "$WORK" --cwd "$WORK" > "$WORK/serve.log" 2>&1 &
SRV_PID=$!

for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:$SRV_PORT/v1/health" >/dev/null 2>&1; then break; fi
  sleep 0.5
done

fail=0
chk() { # 名称 期望 实际
  if [ "$2" = "$3" ]; then echo "  PASS  $1"; else echo "  FAIL  $1: 期望 [$2] 实际 [$3]"; fail=1; fi
}
has() { # 名称 串 文件
  if grep -qF -- "$2" "$3"; then echo "  PASS  $1"; else echo "  FAIL  $1: [$2] 不在响应里"; echo "      $(cat "$3")"; fail=1; fi
}
hasnt() {
  if grep -qF -- "$2" "$3"; then echo "  FAIL  $1: [$2] 不该出现"; echo "      $(cat "$3")"; fail=1; else echo "  PASS  $1"; fi
}

echo
echo "== 1. GET /v1/health =="
curl -fsS "http://127.0.0.1:$SRV_PORT/v1/health" -o "$WORK/health.json"
cat "$WORK/health.json"; echo
has "health 带 exec_shells" '"exec_shells"' "$WORK/health.json"
has "health 带 exec_max_concurrent" '"exec_max_concurrent":3' "$WORK/health.json"
has "health model" '"model":"mock-model"' "$WORK/health.json"
hasnt "health 无 team（未启用）" '"team"' "$WORK/health.json"

echo
echo "== 2. GET /v1/session/{不存在} → 200 + exists:false =="
code=$(curl -s -o "$WORK/s0.json" -w '%{http_code}' "http://127.0.0.1:$SRV_PORT/v1/session/never-seen")
chk "状态码 200（不是 404/405）" "200" "$code"
has "exists:false" '"exists":false' "$WORK/s0.json"

echo
echo "== 3. POST /v1/chat 两轮 =="
curl -fsS -X POST "http://127.0.0.1:$SRV_PORT/v1/chat" \
  -H 'content-type: application/json' \
  -d '{"session_id":"e2e","text":"第一句-标记"}' -o "$WORK/c1.json"
curl -fsS -X POST "http://127.0.0.1:$SRV_PORT/v1/chat" \
  -H 'content-type: application/json' \
  -d '{"session_id":"e2e","text":"第二句-标记"}' -o "$WORK/c2.json"
has "chat 回复" '"reply":"好的，我在。"' "$WORK/c1.json"
has "chat 带 elapsed_ms" '"elapsed_ms"' "$WORK/c1.json"

echo
echo "== 4. GET /v1/session/e2e → 真实历史 =="
code=$(curl -s -o "$WORK/s1.json" -w '%{http_code}' "http://127.0.0.1:$SRV_PORT/v1/session/e2e")
chk "状态码 200" "200" "$code"
has "exists:true" '"exists":true' "$WORK/s1.json"
has "turn_count:2" '"turn_count":2' "$WORK/s1.json"
has "第一句在历史里" '第一句-标记' "$WORK/s1.json"
has "第二句在历史里" '第二句-标记' "$WORK/s1.json"
has "带 at_ms" '"at_ms"' "$WORK/s1.json"
has "带 last_active_ms" '"last_active_ms"' "$WORK/s1.json"

echo
echo "== 5. 会话隔离 =="
curl -fsS -X POST "http://127.0.0.1:$SRV_PORT/v1/chat" \
  -H 'content-type: application/json' \
  -d '{"session_id":"other","text":"别人的话-标记"}' -o /dev/null
curl -fsS "http://127.0.0.1:$SRV_PORT/v1/session/e2e" -o "$WORK/s2.json"
hasnt "e2e 历史里没有别人的话" '别人的话-标记' "$WORK/s2.json"

echo
echo "== 6. POST /v1/chat/completions 流式：收尾帧带 jarvis =="
curl -fsS -N -X POST "http://127.0.0.1:$SRV_PORT/v1/chat/completions" \
  -H 'content-type: application/json' \
  -d '{"messages":[{"role":"user","content":"流式一句"}],"stream":true,"metadata":{"session_id":"sse"}}' \
  -o "$WORK/sse.txt"
has "SSE 结尾 [DONE]" 'data: [DONE]' "$WORK/sse.txt"
has "收尾帧带 jarvis" '"jarvis"' "$WORK/sse.txt"
has "收尾帧带 elapsed_ms" '"elapsed_ms"' "$WORK/sse.txt"
has "收尾帧带 session_id" '"session_id"' "$WORK/sse.txt"
# 伪流式会把回复按字符切块，整句不会连续出现 —— 所以拼增量再比，而不是 grep 整句。
got=$(python3 - "$WORK/sse.txt" <<'PY'
import json, sys
out = []
for line in open(sys.argv[1], encoding="utf-8"):
    if not line.startswith("data: "):
        continue
    p = line[6:].strip()
    if p == "[DONE]":
        continue
    d = json.loads(p)
    c = d["choices"][0]["delta"].get("content")
    if c:
        out.append(c)
print("".join(out))
PY
)
chk "增量拼起来等于完整回复" "好的，我在。" "$got"
echo "  收尾帧：$(grep '"finish_reason":"stop"' "$WORK/sse.txt" | tail -1)"

echo
echo "== 7. 命名空间会话可查（anon: 前缀）=="
code=$(curl -s -o "$WORK/s3.json" -w '%{http_code}' "http://127.0.0.1:$SRV_PORT/v1/session/sse")
chk "状态码 200" "200" "$code"
has "命中 anon:sse" '"session_id":"anon:sse"' "$WORK/s3.json"
has "exists:true" '"exists":true' "$WORK/s3.json"

echo
echo "== 8. 非流式 completions 也带 jarvis =="
curl -fsS -X POST "http://127.0.0.1:$SRV_PORT/v1/chat/completions" \
  -H 'content-type: application/json' \
  -d '{"messages":[{"role":"user","content":"非流式"}],"stream":false,"metadata":{"session_id":"ns"}}' \
  -o "$WORK/nc.json"
has "非流式带 jarvis" '"jarvis"' "$WORK/nc.json"
has "非流式带 elapsed_ms" '"elapsed_ms"' "$WORK/nc.json"
hasnt "纯对话无 stages" '"stages"' "$WORK/nc.json"

echo
echo "== 9. DELETE 仍可用 =="
code=$(curl -s -o "$WORK/d.json" -w '%{http_code}' -X DELETE "http://127.0.0.1:$SRV_PORT/v1/session/e2e")
chk "DELETE 200" "200" "$code"
has "cleared:2" '"cleared":2' "$WORK/d.json"
curl -fsS "http://127.0.0.1:$SRV_PORT/v1/session/e2e" -o "$WORK/s4.json"
has "清空后 exists:false" '"exists":false' "$WORK/s4.json"

echo
echo "== 10. 真下发任务：执行部真实阶段上报 =="
# mock 见到「执行一下」就回 needs_execution=true，于是这一轮真的走执行部，
# `jarvis.stages` / `task_id` / `executed` 三个键都必须出现。
curl -fsS -X POST "http://127.0.0.1:$SRV_PORT/v1/chat/completions" \
  -H 'content-type: application/json' \
  -d '{"messages":[{"role":"user","content":"执行一下"}],"stream":false,"metadata":{"session_id":"exec"}}' \
  -o "$WORK/ex.json"
echo "  $(cat "$WORK/ex.json")"
has "真的下发了任务" '"executed":true' "$WORK/ex.json"
has "带 task_id" '"task_id"' "$WORK/ex.json"
has "带执行部阶段数组" '"stages"' "$WORK/ex.json"
has "阶段名是 proto 口径" 'Stage' "$WORK/ex.json"
has "阶段带耗时" '"elapsed_ms"' "$WORK/ex.json"

echo
echo "== 11. 流式收尾帧同样带 stages =="
curl -fsS -N -X POST "http://127.0.0.1:$SRV_PORT/v1/chat/completions" \
  -H 'content-type: application/json' \
  -d '{"messages":[{"role":"user","content":"执行一下"}],"stream":true,"metadata":{"session_id":"exec-sse"}}' \
  -o "$WORK/exsse.txt"
has "流式收尾帧带 stages" '"stages"' "$WORK/exsse.txt"
has "流式收尾帧带 task_id" '"task_id"' "$WORK/exsse.txt"
has "流式收尾帧 executed:true" '"executed":true' "$WORK/exsse.txt"

echo
echo "== 12. 执行过的会话历史里 executed:true =="
curl -fsS "http://127.0.0.1:$SRV_PORT/v1/session/exec" -o "$WORK/exhist.json"
has "会话历史标了已下发" '"executed":true' "$WORK/exhist.json"

kill $SRV_PID 2>/dev/null; wait $SRV_PID 2>/dev/null
kill $LLM_PID 2>/dev/null; wait $LLM_PID 2>/dev/null

echo
if [ "$fail" -eq 0 ]; then echo "全部通过"; else echo "有失败项"; tail -30 "$WORK/serve.log"; fi
exit $fail
