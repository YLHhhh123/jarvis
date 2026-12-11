"""G3a 组联调：真实子进程跑一整轮协议（Hello → HookList → ToolList → 钩子/工具 → Bye）。

与 `demo.py` 的区别：

- `demo.py` 打的是 `examples/echo`（最小示例）；
- 这个脚本打的是**本组移植的 7 个插件**，并且会**核对每一帧的结论**，
  不只是打印。所以它既是演示也是端到端验收。

为什么把插件**复制**到临时目录再跑：`plugins/` 下还有别的批次在写的插件，
混进来会让输出不稳定、也不好断言语义。临时目录只放本组 7 个，输出可复现。

用法::

    cd A:\\DSH\\nexus\\adapters\\plugin-host-py
    python examples/integration_g3a.py
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent
PLUGINS_ROOT = HOST_DIR / "plugins"

#: 本组负责的 7 个插件目录（与 plugins/ 下的名字一致）。
GROUP = (
    "reply-dedup",
    "cmd-guard",
    "cascade-router",
    "model-switch",
    "feature-toggle",
    "group-llm-guard",
    "ignore-user",
)

#: 模拟内核会发的帧。顺序就是真实握手顺序。
SCRIPT: list[dict[str, Any]] = [
    # 1) 握手，声明要 chat / hooks / tools
    {"type": "hello", "protocol_version": 3, "wants": ["chat", "hooks", "tools"]},
    # 2) 问钩子清单
    {"type": "hook_list", "request_id": "q-hooks"},
    # 3) 问工具清单
    {"type": "tool_list", "request_id": "q-tools"},
    # 4) 普通对话走 on_turn_begin —— 应该全部放行
    {
        "type": "hook_call",
        "request_id": "c-plain",
        "hook": "on_turn_begin",
        "payload": {"user_text": "今天天气不错"},
    },
    # 5) 指令走 on_turn_begin —— cmd-guard 应该 Blocked
    {
        "type": "hook_call",
        "request_id": "c-cmd",
        "hook": "on_turn_begin",
        "payload": {"user_text": "/抽卡 十连"},
    },
    # 6) 寒暄走 on_llm_request 的 decide —— cascade-router 应该 Modified（注入风格）
    {
        "type": "hook_call",
        "request_id": "c-small",
        "hook": "on_llm_request",
        "payload": {
            "messages": [{"role": "user", "content": "你好"}],
            "stage": "decide",
        },
    },
    # 7) 复杂请求 —— cascade-router 应该放行
    {
        "type": "hook_call",
        "request_id": "c-big",
        "hook": "on_llm_request",
        "payload": {
            "messages": [{"role": "user", "content": "帮我写一个 Python 脚本，读取日志并统计错误率"}],
            "stage": "decide",
        },
    },
    # 8) 提前告知 reply-dedup「本轮调过工具」（summarize 阶段）
    {
        "type": "hook_call",
        "request_id": "c-toolmark",
        "hook": "on_llm_request",
        "payload": {"messages": [{"role": "user", "content": "帮我查天气"}], "stage": "summarize"},
    },
    # 9) 定稿回复有两段 —— reply-dedup 应该只留最终答复
    {
        "type": "hook_call",
        "request_id": "c-dedup",
        "hook": "on_llm_response",
        "payload": {
            "text": "好的，我来帮你查一下。\n\n今天家里晴，25℃，湿度 60%。",
            "user_text": "帮我查天气",
        },
    },
    # 10) 调一个工具：判定某段文本会不会被 cmd-guard 拦
    {
        "type": "tool_call",
        "request_id": "t-cmdcheck",
        "tool": "cmd_guard_check",
        "arguments": {"text": "!签到"},
    },
    # 11) 调一个工具：级联路由判定
    {
        "type": "tool_call",
        "request_id": "t-cascade",
        "tool": "cascade_classify",
        "arguments": {"text": "早"},
    },
    # 12) 调一个工具：模型切换状态（带固定时间，结果可复现）
    {
        "type": "tool_call",
        "request_id": "t-model",
        "tool": "model_switch_status",
        "arguments": {"at": "2026-01-02T10:30:00+08:00"},
    },
    # 13) 调一个工具：屏蔽名单（空名单）
    {
        "type": "tool_call",
        "request_id": "t-ignore",
        "tool": "ignore_user_check",
        "arguments": {"sender_id": "123456789"},
    },
    # 14) 收工
    {"type": "bye", "reason": "shutdown"},
]

#: 断言表：request_id -> (期望的结论标签, 期望理由里含有的片段或空)
EXPECT: dict[str, tuple[str, str]] = {
    "c-plain": ("continue", ""),
    "c-cmd": ("blocked", ""),
    "c-small": ("modified", ""),
    "c-big": ("continue", ""),
    "c-toolmark": ("continue", ""),
    "c-dedup": ("modified", "今天家里晴"),
}


def build_plugin_dir() -> tuple[tempfile.TemporaryDirectory, Path]:
    """把本组 7 个插件复制到临时目录，避免别的批次混进输出。"""

    holder = tempfile.TemporaryDirectory(prefix="g3a-int-")
    target = Path(holder.name) / "plugins"
    target.mkdir()
    for name in GROUP:
        source = PLUGINS_ROOT / name
        if not source.is_dir():
            raise FileNotFoundError(f"插件目录不存在: {source}")
        shutil.copytree(
            source,
            target / name,
            ignore=shutil.ignore_patterns("__pycache__", "state.json", "ignore_list.json"),
        )
    return holder, target


def run(payload: str, plugins_dir: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(HOST_DIR / "host.py"), "--plugins-dir", str(plugins_dir)],
        input=payload.encode("utf-8"),
        capture_output=True,
        cwd=str(HOST_DIR),
        timeout=180,
    )


def parse_frames(raw: bytes) -> tuple[list[dict], list[str]]:
    """把 stdout 拆成帧，顺便收集坏行（stdout 必须逐行都是合法 JSON）。"""

    frames: list[dict] = []
    bad: list[str] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            bad.append(text)
            continue
        if isinstance(obj, dict) and obj.get("type"):
            frames.append(obj)
        else:
            bad.append(text)
    return frames, bad


def main() -> int:
    holder, plugins_dir = build_plugin_dir()
    try:
        payload = "\n".join(json.dumps(f, ensure_ascii=False) for f in SCRIPT) + "\n"
        proc = run(payload, plugins_dir)
        frames, bad = parse_frames(proc.stdout)

        print("=" * 78)
        print("内核发出去的帧（{} 条）".format(len(SCRIPT)))
        print("=" * 78)
        for frame in SCRIPT:
            print(json.dumps(frame, ensure_ascii=False))

        print()
        print("=" * 78)
        print("宿主回过来的帧（stdout，协议流，{} 条）".format(len(frames)))
        print("=" * 78)
        for frame in frames:
            print(json.dumps(frame, ensure_ascii=False, sort_keys=False))

        print()
        print("=" * 78)
        print("宿主日志（stderr，不混进协议流）")
        print("=" * 78)
        sys.stdout.write(proc.stderr.decode("utf-8", errors="replace"))

        print()
        print("=" * 78)
        print("验收")
        print("=" * 78)

        failures: list[str] = []

        # -- 基本结构 --
        ready = next((f for f in frames if f["type"] == "ready"), None)
        if ready is None:
            failures.append("没有收到 ready 帧")
        else:
            print(f"[ok] ready：加载 {len(ready.get('loaded', []))} 个插件 {ready.get('loaded')}")
            missing = sorted(set(GROUP) - set(ready.get("loaded", [])))
            if missing:
                failures.append(f"这些插件没加载成功: {missing}")
            else:
                print("[ok] 7 个插件全部加载")

        if bad:
            failures.append(f"stdout 有 {len(bad)} 行不是合法帧")
        else:
            print("[ok] stdout 每行都是合法帧（日志没漏进来）")

        # -- 钩子清单 --
        hook_list = next((f for f in frames if f["type"] == "hook_list_ok"), None)
        if hook_list is None:
            failures.append("没有收到 hook_list_ok")
        else:
            names = sorted({h["hook"] for h in hook_list.get("hooks", [])})
            print(f"[ok] hook_list_ok：{names}")
            want = {"on_turn_begin", "on_llm_request", "on_llm_response"}
            if not want.issubset(set(names)):
                failures.append(f"钩子清单缺 {sorted(want - set(names))}")

        # -- 工具清单 --
        tool_list = next((f for f in frames if f["type"] == "tool_list_ok"), None)
        if tool_list is None:
            failures.append("没有收到 tool_list_ok")
        else:
            tools = sorted(t["name"] for t in tool_list.get("tools", []))
            print(f"[ok] tool_list_ok：{len(tools)} 个工具")
            for name in tools:
                print(f"     - {name}")
            want_tools = {
                "reply_dedup_preview",
                "cmd_guard_check",
                "cascade_classify",
                "model_switch_status",
                "feature_toggle_set",
                "group_llm_check",
                "ignore_user_check",
            }
            if not want_tools.issubset(set(tools)):
                failures.append(f"工具清单缺 {sorted(want_tools - set(tools))}")

        # -- 钩子结论 --
        results = {f["request_id"]: f for f in frames if f["type"] == "hook_result"}
        for request_id, (want_decision, want_text) in EXPECT.items():
            frame = results.get(request_id)
            if frame is None:
                failures.append(f"{request_id} 没有 hook_result")
                continue
            outcome = frame.get("outcome", {})
            got = outcome.get("decision")
            mark = "ok" if got == want_decision else "FAIL"
            print(f"[{mark}] {request_id}: {got}")
            if got != want_decision:
                failures.append(f"{request_id} 期望 {want_decision}，实际 {got}")
                continue
            if got == "blocked":
                reason = outcome.get("reason", "")
                print(f"       拦下理由：{reason}")
                if not reason:
                    failures.append(f"{request_id} Blocked 但 reason 为空（内核会换成一句话）")
            if want_text and got == "modified":
                payload_out = outcome.get("payload", {})
                text = payload_out.get("text", "")
                if want_text not in text:
                    failures.append(f"{request_id} 改写后文本缺 {want_text!r}：{text!r}")
                else:
                    print(f"       改写后：{text}")

        # -- 工具结论 --
        tool_results = {f["request_id"]: f for f in frames if f["type"] == "tool_result"}
        for request_id in ("t-cmdcheck", "t-cascade", "t-model", "t-ignore"):
            frame = tool_results.get(request_id)
            if frame is None:
                failures.append(f"{request_id} 没有 tool_result")
                continue
            mark = "ok" if frame.get("ok") else "FAIL"
            print(f"[{mark}] {request_id}: ok={frame.get('ok')}")
            if not frame.get("ok"):
                failures.append(f"{request_id} 工具失败: {frame.get('error')}")
            else:
                content = frame.get("content", "")
                try:
                    parsed = json.loads(content)
                    print(f"       {json.dumps(parsed, ensure_ascii=False)[:160]}")
                except json.JSONDecodeError:
                    print(f"       {content[:160]}")

        # -- 收尾 --
        #
        # 宿主**不会**把 bye 回声给内核：`on_bye` 只置 `stopping`，
        # 随后 `shutdown(notify=False)`（见 host.py 的 `serve`）。
        # 这是刻意的 —— 内核先说了 bye，宿主再回一条只会让对端多等一次往返。
        # 所以这里断言的是「干净退出」，不是「收到 bye」。
        bye = next((f for f in frames if f["type"] == "bye"), None)
        if bye is not None:
            print(f"[ok] 收到 bye：reason={bye.get('reason')!r}")
        else:
            print("[ok] 未回发 bye（宿主收到 bye 后不再回声，只干净退出）")
        if proc.returncode != 0:
            failures.append(f"退出码 {proc.returncode}，期望 0")
        else:
            print("[ok] 退出码 0")

        print()
        if failures:
            print(f"=== 失败 {len(failures)} 项 ===")
            for item in failures:
                print(f"  - {item}")
        else:
            print("=== 全部验收项通过 ===")
        print(f"=== 退出码 {proc.returncode} ===")
        return 0 if (not failures and proc.returncode == 0) else 1
    finally:
        holder.cleanup()


if __name__ == "__main__":
    sys.exit(main())
