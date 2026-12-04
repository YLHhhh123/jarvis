"""企业微信适配器插件。

目录结构::

    builtin/wecom/
    ├── plugin.toml   插件清单（name / version / entry / config_schema）
    ├── adapter.py    WeComAdapter：起回调服务、收消息、发消息
    ├── api.py        企业微信服务端 API：token 缓存、发消息、webhook
    ├── crypto.py     回调消息的 AES-256-CBC 加解密与签名校验
    └── convert.py    回调 XML → IncomingMessage（本插件独有的语义逻辑）

**为什么这里不 import 任何子模块**

``crypto.py`` / ``convert.py`` 是纯函数模块，应该能在没有 aiohttp 的环境里
被单独导入（单测、离线验签工具都用得上）。如果这里写上
``from .adapter import WeComAdapter``，那么 ``import
jarvis_adapter.builtin.wecom.crypto`` 就会连带把 aiohttp 拉进来，纯函数的
独立性就没了。

框架按 ``plugin.toml`` 的 ``entry = "adapter:WeComAdapter"`` 直接加载
``adapter.py``，不经过这个 ``__init__``，所以不导出类不影响加载。
"""

from __future__ import annotations

#: 插件名，与 plugin.toml 的 name、WeComAdapter.name 三处必须一致。
PLUGIN_NAME = "wecom"

__all__ = ["PLUGIN_NAME"]
