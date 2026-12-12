"""最小可跑示例插件：证明 v2 与 v3 的整条链路都通。

- ``Chat`` 请求 → 回固定回复（v2）
- ``HookCall`` → 三种结论都能返回（v3）
- ``ToolCall`` → 回一个结构化结果（v3）

跑法::

    cd examples
    python ../host.py --plugins-dir .
"""

from __future__ import annotations

import plugin_api
from plugin_api import Blocked, ChatReply, Continue, Modified, chat_provider, hook, plugin, tool

#: 固定回复前缀。故意带上最后一条 user 消息，方便肉眼确认参数真的传进来了。
PREFIX = "[echo] "

#: 出现这个词的请求会被钩子拦下 —— 用来演示 Blocked 的样子。
DENY_WORD = "禁词"

#: 出现这个词的请求会被**静默**拦下（一个字都不回）—— 用来演示
#: `Blocked(silent=True)`。与 `DENY_WORD` 分开是有意的：
#: 静默与非静默在用户侧是「什么都看不到」vs「看到一句话」的天壤之别，
#: 一个示例插件应当把两种都演示出来。
SILENT_WORD = "静默"


@plugin(
    id="echo",
    version="0.1.0",
    description="最小示例：回显最后一条 user 消息，并演示钩子与工具",
    capabilities=[plugin_api.CAP_CHAT, plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
)
class EchoPlugin:
    """回显插件。"""

    @chat_provider
    async def complete(self, request):
        """request 是一个 dict，字段与 ``ChatRequest`` 一致。

        ```python
        {
          "request_id": "r-1",
          "messages": [{"role": "user", "content": "你好"}],
          "json_mode": False,
          "stream": False,
        }
        ```
        """
        messages = request.get("messages") or []
        last_user = ""
        for message in reversed(messages):
            if message.get("role") == "user":
                last_user = message.get("content", "")
                break
        if not last_user and messages:
            last_user = messages[-1].get("content", "")

        return ChatReply(
            content=f"{PREFIX}{last_user}",
            # 用量不知道就不编：全 0 表示"没数据"。
            usage=None,
            model="echo-0.1.0",
            saw_finish=True,
        )

    @hook("on_llm_request", priority=10)
    async def gate(self, ctx):
        """钩子：看到禁词就拦下，看到"改写"就改 payload，其余放行。

        ``ctx.hook`` 是钩子名，``ctx.payload`` 是内核给的数据（dict）。
        """
        text = ""
        for message in ctx.get("messages", []):
            text += message.get("content", "")

        if SILENT_WORD in text:
            # 静默拦下：内核不调 LLM，也不产生任何回复。
            return Blocked(reason="这条消息不该出现在对话里", silent=True)
        if DENY_WORD in text:
            return Blocked(reason="这句话里有不该出现的词")
        if "改写" in text:
            return Modified(
                payload={
                    "messages": [{"role": "system", "content": "被示例钩子改写过"}],
                    "stage": ctx.get("stage", "decide"),
                }
            )
        return Continue()

    @tool(
        "echo_length",
        "数一数这段文本有多少个字符。想知道长度时用它。",
        {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "要数的文本"}},
            "required": ["text"],
        },
    )
    async def echo_length(self, args):
        """工具：返回 ``{"chars": N, "text": "..."}``。"""
        text = args.get("text", "")
        return {"chars": len(text), "text": text}
