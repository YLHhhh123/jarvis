"""端到端驱动插件：``platform_probe`` 工具里调一次平台动作。

# 为什么需要一个专门的示例插件

``examples/echo`` 只覆盖 chat / hooks / tools 三种能力，它**不调平台**
（它是 v2/v3 的示例）。而 v4 要验证的是「插件在工具里调
``platform_api.call`` 之后，宿主真的写出了帧、并把读循环收到的结果还给
调用者」。这需要一段真的会调平台的插件代码。

# 为什么它必须真的 ``await platform_api.call``

用 ``unittest.mock`` 把 ``call`` 换掉就等于没测 —— 被测的恰恰是
「真实调用路径」。所以这里调用的是真的 ``platform_api.call``，
``platform_api`` 的客户端由宿主在握手时注入（``platform_client``）。
"""

from __future__ import annotations

import platform_api
from plugin_api import plugin, tool


@plugin(
    id="platform-driver",
    version="0.1.0",
    description="端到端驱动：在工具里调一次平台动作，把结果原样返回",
)
class PlatformDriver:
    """只暴露一个工具，用来驱动平台动作链路。"""

    @tool(
        "platform_probe",
        "调一次平台动作并把结果返回。仅用于端到端验证。",
        {
            "type": "object",
            "properties": {
                "chat_id": {"type": "string"},
                "text": {"type": "string"},
                "session_id": {"type": "string"},
            },
            "required": ["chat_id", "text"],
        },
    )
    async def platform_probe(self, args):
        """调 ``message.send_text``。

        失败时**不吞异常**：让宿主把 ``PlatformCapabilityMissing`` 变成
        ``ToolResult.ok=false`` —— 那条路径本身也要被验证。
        """
        params = {
            "chat_id": str(args.get("chat_id", "")),
            "text": str(args.get("text", "")),
        }
        session_id = str(args.get("session_id", ""))
        if session_id:
            params["session_id"] = session_id

        # 先问 supports（插件的正常写法）—— 顺便验证注入之后它是 True。
        if not platform_api.supports("message.send_text"):
            return {"ok": False, "error": "宿主没有平台通道"}

        result = await platform_api.call(
            "message.send_text",
            plugin_id="platform-driver",
            **params,
        )
        return {"ok": True, "result": result}
