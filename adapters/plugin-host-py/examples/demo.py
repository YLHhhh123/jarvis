"""示例插件的端到端演示：把一串帧灌进宿主，打印回来的帧。

用法::

    python examples/demo.py

它是"人肉内核"—— 模拟决策部会发的那几条帧，让你不用 Rust 侧也能看到
整条链路的样子。测试跑的是同一批路径（见 tests/test_v3.py）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent

#: 模拟内核会发的帧序列。顺序就是真实握手顺序。
SCRIPT = [
    # 1) 握手。wants 声明这轮要什么能力。
    {"type": "hello", "protocol_version": 3, "wants": ["chat", "hooks", "tools"]},
    # 2) 问宿主挂了哪些钩子（v3）
    {"type": "hook_list", "request_id": "q-hooks"},
    # 3) 问宿主有哪些工具（v3）
    {"type": "tool_list", "request_id": "q-tools"},
    # 4) 过一遍钩子：正常话
    {
        "type": "hook_call",
        "request_id": "c-ok",
        "hook": "on_llm_request",
        "payload": {"messages": [{"role": "user", "content": "今天天气不错"}], "stage": "decide"},
    },
    # 5) 过一遍钩子：命中禁词
    {
        "type": "hook_call",
        "request_id": "c-block",
        "hook": "on_llm_request",
        "payload": {"messages": [{"role": "user", "content": "这里有禁词"}], "stage": "decide"},
    },
    # 6) 过一遍钩子：要求改写
    {
        "type": "hook_call",
        "request_id": "c-mod",
        "hook": "on_llm_request",
        "payload": {"messages": [{"role": "user", "content": "请改写这段"}], "stage": "decide"},
    },
    # 7) 非流式对话
    {
        "type": "chat",
        "request_id": "chat-plain",
        "messages": [{"role": "user", "content": "你好，世界"}],
    },
    # 8) 流式对话
    {
        "type": "chat",
        "request_id": "chat-stream",
        "messages": [{"role": "user", "content": "流式输出的样子"}],
        "stream": True,
    },
    # 9) 调一个工具
    {
        "type": "tool_call",
        "request_id": "t-len",
        "tool": "echo_length",
        "arguments": {"text": "数一数字符"},
    },
    # 10) 调一个不存在的工具（演示 ok=false 是正常回答）
    {"type": "tool_call", "request_id": "t-missing", "tool": "no_such_tool", "arguments": {}},
    # 11) 收工
    {"type": "bye", "reason": "shutdown"},
]


def main() -> int:
    payload = "\n".join(json.dumps(f, ensure_ascii=False) for f in SCRIPT) + "\n"
    proc = subprocess.run(
        [sys.executable, str(HOST_DIR / "host.py"), "--plugins-dir", str(HERE)],
        input=payload.encode("utf-8"),
        capture_output=True,
        cwd=str(HOST_DIR),
        timeout=120,
    )

    print("=== 内核发出去的帧 ===")
    for frame in SCRIPT:
        print(json.dumps(frame, ensure_ascii=False))
    print()
    print("=== 宿主回过来的帧（stdout，协议流）===")
    sys.stdout.write(proc.stdout.decode("utf-8", errors="replace"))
    print()
    print("=== 宿主日志（stderr，不混进协议流）===")
    sys.stdout.write(proc.stderr.decode("utf-8", errors="replace"))
    print()
    print(f"=== 退出码 {proc.returncode} ===")
    return 0 if proc.returncode == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
