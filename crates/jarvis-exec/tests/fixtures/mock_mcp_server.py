#!/usr/bin/env python3
"""最小 MCP 服务端（stdlib only），用于 jarvis-exec 的端到端测试。

它做的事只有三件：
1. 按「换行分隔的 JSON」读请求、写响应；
2. 实现 initialize / tools/list / tools/call 三个方法；
3. **把收到的每一帧原文追加到日志文件**（argv[1]），
   让测试能断言「客户端到底按什么顺序发了什么」。

为什么不用现成的 MCP SDK：
- 测试要能逐帧检查（尤其是 `notifications/initialized` 绝不能带 id），
  真实 SDK 会把这些细节藏起来；
- 崩溃 / 挂起 / 非法 JSON 这些异常场景要能人为构造；
- 零依赖，WSL 里只要有 python3 就能跑。

刻意**不**做的事：不做参数校验、不访问网络、不落任何持久状态。
"""

import json
import sys


def log_line(path, obj):
    """把收到的一帧原文记进日志（一行一条）。"""
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def send(obj):
    """写一条响应：紧凑 JSON + 单个换行（这就是 MCP over stdio 的分帧）。"""
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


TOOLS = [
    {
        "name": "read_file",
        "description": "读取文件内容（测试桩：不真的读盘）",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "list_directory",
        "description": "列目录（测试桩）",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "read_file_v2",
        "description": "读文件（用于测试前缀相近的工具名）",
        "inputSchema": {"type": "object"},
    },
]


def handle_call(name, arguments):
    """按工具名返回固定内容；不认识的名字返回 isError。"""
    if name == "read_file":
        path = arguments.get("path", "<missing>")
        return {
            "content": [{"type": "text", "text": f"contents of {path}"}],
            "isError": False,
        }
    if name == "list_directory":
        return {
            "content": [
                {"type": "text", "text": "a.txt"},
                {"type": "text", "text": "b.txt"},
            ],
            "isError": False,
        }
    if name == "read_file_v2":
        return {"content": [{"type": "text", "text": "v2"}], "isError": False}
    if name == "fail_always":
        return {
            "content": [{"type": "text", "text": "intentional failure"}],
            "isError": True,
        }
    if name == "echo_args":
        return {
            "content": [
                {"type": "text", "text": json.dumps(arguments, ensure_ascii=False)}
            ],
            "isError": False,
        }
    return {
        "content": [{"type": "text", "text": f"unknown tool: {name}"}],
        "isError": True,
    }


def main():
    if len(sys.argv) < 2:
        sys.stderr.write("usage: mock_mcp_server.py <frame-log-path>\n")
        return 2
    log_path = sys.argv[1]

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue

        try:
            msg = json.loads(line)
        except json.JSONDecodeError as e:
            sys.stderr.write(f"mock: bad json: {e}\n")
            continue

        log_line(log_path, msg)

        method = msg.get("method")
        msg_id = msg.get("id")

        # 通知（有 method 无 id）：不回任何东西。
        # 这一条是最容易写错的地方 —— 一旦回了，客户端的 id 配对就乱了。
        if msg_id is None:
            continue

        if method == "initialize":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "protocolVersion": msg.get("params", {}).get(
                            "protocolVersion", "2024-11-05"
                        ),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "mock-mcp", "version": "0.1.0"},
                    },
                }
            )
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            params = msg.get("params") or {}
            result = handle_call(params.get("name", ""), params.get("arguments") or {})
            send({"jsonrpc": "2.0", "id": msg_id, "result": result})
        else:
            # 未实现的方法 → 标准 JSON-RPC 错误，让客户端拿到明确失败。
            send(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {
                        "code": -32601,
                        "message": f"method not found: {method}",
                    },
                }
            )

    return 0


if __name__ == "__main__":
    sys.exit(main())
