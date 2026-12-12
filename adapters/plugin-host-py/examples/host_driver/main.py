"""端到端驱动：在工具里调**宿主能力**，把内核的答案原样返回。

# 为什么需要它（而不是复用 ``platform_driver``）

``platform_driver`` 调的是 ``platform_api.call``（v4 的路：宿主 → 内核 →
执行部 → 适配器）。v5 要验的是**另一条路**：宿主 → 内核（终点）。
两条路的帧类型、配对表、失败原因都不同，用一个插件同时调两条会让
「哪一条断了」变得不可分辨。

# 为什么它必须真的 ``await host_api.call``

用 ``unittest.mock`` 把 ``call`` 换掉就等于没测 —— 被测的恰恰是
「真实调用路径」。所以这里调的是真的 ``host_api.call``，
客户端由宿主在握手时注入（``host_client``）。
"""

from __future__ import annotations

import host_api
from plugin_api import plugin, tool


@plugin(
    id="host-driver",
    version="0.1.0",
    description="端到端驱动：在工具里调一次宿主能力，把结果原样返回",
)
class HostDriver:
    """只暴露一个工具，用来驱动宿主能力链路。"""

    @tool(
        "host_probe",
        "调一次宿主能力并把结果返回。仅用于端到端验证。",
        {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "host_api.CATALOG 里的动作名",
                },
                "user_id": {
                    "type": "string",
                    "description": "auth.resolve_tier 用的平台用户 id",
                },
                "url": {"type": "string", "description": "media.download 的地址"},
                "target_path": {
                    "type": "string",
                    "description": "media.download 的落盘路径",
                },
            },
            "required": ["action"],
        },
    )
    async def host_probe(self, args):
        """调一个宿主能力。

        失败时**不吞异常**：让宿主把 ``HostCapabilityMissing`` 变成
        ``ToolResult.ok=false`` —— 那条路径本身也要被验证（它带着内核给的
        原因，是排查「为什么拿不到命令表」的唯一线索）。
        """
        action = str(args.get("action") or "").strip()
        if not action:
            return {"ok": False, "error": "action 不能为空"}

        params: dict[str, object] = {}
        for key in ("user_id", "url", "target_path"):
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                params[key] = value

        # 先问 supports（插件的正常写法）—— 顺便验证注入之后它是 True。
        if not host_api.supports(action):
            return {
                "ok": False,
                "error": f"宿主没有宿主能力通道，或者动作 {action} 不在目录里",
                "supported": host_api.supports(action),
            }

        try:
            result = await host_api.call(action, plugin_id="host-driver", **params)
        except host_api.HostCapabilityMissing as exc:
            # 把异常拆成结构化字段：端到端测试要断言「内核给的原因到了
            # 插件这一层」，而不是只看到一条 ToolResult.ok=false。
            return {
                "ok": False,
                "action": action,
                "error": str(exc),
                "detail": exc.detail,
                "params": list(exc.params),
            }
        return {"ok": True, "action": action, "result": result}
