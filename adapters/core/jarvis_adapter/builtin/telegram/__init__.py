"""Telegram（Bot API）适配器插件。

目录结构::

    builtin/telegram/
    ├── plugin.toml      插件清单（name / version / entry / config_schema）
    ├── adapter.py       TelegramAdapter：连 Bot API、轮询/Webhook、发送回复
    ├── api.py           Bot API 的 HTTP 封装（重试 / 429 限流 / 错误翻译）
    ├── convert.py       Update → IncomingMessage（本插件唯一独有的语义逻辑）
    └── README.md        配置与已知限制

**为什么这里不 import 任何子模块**

``convert.py`` 是纯函数模块，应该能在没有 aiohttp 的环境里被单独导入
（单测、回放历史 Update、把导出的聊天记录转成统一格式都用得上）。
如果这里写上 ``from .adapter import TelegramAdapter``，那么
``import jarvis_adapter.builtin.telegram.convert`` 就会连带把 aiohttp 拉进来，
纯函数的独立性就没了。

框架按 ``plugin.toml`` 的 ``entry = "adapter:TelegramAdapter"`` 直接加载
``adapter.py``，不经过这个 ``__init__``，所以不导出类不影响加载。
"""

from __future__ import annotations

#: 插件名，与 plugin.toml 的 name、TelegramAdapter.name 三处必须一致。
PLUGIN_NAME = "telegram"

__all__ = ["PLUGIN_NAME"]
