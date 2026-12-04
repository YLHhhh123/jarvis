"""Discord 适配器插件。

目录结构::

    builtin/discord/
    ├── plugin.toml   插件清单（name / version / entry / config_schema）
    ├── adapter.py    DiscordAdapter：连 Gateway、转事件、发回复
    ├── gateway.py    WebSocket Gateway 客户端（HELLO / IDENTIFY / 心跳 / RESUME）
    ├── api.py        REST 封装（get_gateway_url / send_message + 限流）
    └── convert.py    MESSAGE_CREATE → IncomingMessage（本插件唯一独有的语义）

**为什么这里不 import 任何子模块**

``convert.py`` 是纯函数模块，应该能在没有 aiohttp 的环境里被单独导入
（单测、回放、脚本转换历史事件都用得上）。如果这里写上
``from .adapter import DiscordAdapter``，那么
``import jarvis_adapter.builtin.discord.convert`` 就会连带把 aiohttp 与会话
逻辑拉进来，纯函数的独立性就没了。

框架按 ``plugin.toml`` 的 ``entry = "adapter:DiscordAdapter"`` 直接加载
``adapter.py``，不经过这个 ``__init__``，所以不导出类不影响加载。
"""

from __future__ import annotations

#: 插件名，与 plugin.toml 的 name、DiscordAdapter.name 三处必须一致。
PLUGIN_NAME = "discord"

__all__ = ["PLUGIN_NAME"]
