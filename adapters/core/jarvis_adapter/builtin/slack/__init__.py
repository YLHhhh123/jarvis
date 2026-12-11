"""Slack 适配器插件。

目录结构::

    builtin/slack/
    ├── plugin.toml   插件清单（name / version / entry / config_schema）
    ├── adapter.py    SlackAdapter：Socket Mode / Events API 收消息、发回复
    ├── api.py        Slack Web API 封装（chat.postMessage + 429 限流 + 重试）
    └── convert.py    Slack 事件 → IncomingMessage（本插件唯一独有的语义）

**为什么这里不 import 任何子模块**

与其它适配器一致：``__init__.py`` 只放文档，不放代码。

``manager.discover()`` 会按 ``plugin.toml`` 的 ``entry`` 单独 import
``adapter`` 模块；若这里再 import 一次，会形成两条加载路径，
在「插件被 reload 后模块级缓存是否清掉」这件事上产生两种行为。
保持 ``__init__.py`` 为空壳，只有一条路径。

**Slack 与其它平台的两点不同**

1. **两套凭据**。``bot_token``（``xoxb-``）用于调 Web API；
   ``app_token``（``xapp-``）只用于 Socket Mode 换取 wss URL。
   少一个就是「连上了但发不出消息」或「发得出但收不到」。

2. **两条收消息路径**。Socket Mode 是 WebSocket 长连接（不需要公网）；
   Events API 是 HTTP 回调（需要公网 + 签名校验）。
   两条都实现，用 ``mode`` 选 —— 与 Telegram 的 poll/webhook 同构。
"""
