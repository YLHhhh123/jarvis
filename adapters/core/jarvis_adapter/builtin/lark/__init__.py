"""飞书/Lark 适配器插件。

目录结构::

    builtin/lark/
    ├── plugin.toml   插件清单（name / version / entry / config_schema）
    ├── adapter.py    LarkAdapter：起回调服务、收事件、发消息
    ├── api.py        飞书 Open API：tenant_access_token 缓存、im/v1/messages
    ├── crypto.py     回调签名校验与 AES-256-CBC 解密（IV 在密文前面）
    └── convert.py    飞书事件 → IncomingMessage（本插件独有的语义逻辑）

**为什么这里不 import 任何子模块**

``crypto.py`` / ``convert.py`` 是纯函数模块，应该能在没有 aiohttp 的环境里
被单独导入（单测、离线验签工具都用得上）。如果这里写上
``from .adapter import LarkAdapter``，那么 ``import
jarvis_adapter.builtin.lark.crypto`` 就会连带把 aiohttp 拉进来，纯函数的
独立性就没了。

框架按 ``plugin.toml`` 的 ``entry = "adapter:LarkAdapter"`` 直接加载
``adapter.py``，不经过这个 ``__init__``，所以不导出类不影响加载。
"""

from __future__ import annotations

#: 插件名，与 plugin.toml 的 name、LarkAdapter.name 三处必须一致。
PLUGIN_NAME = "lark"

__all__ = ["PLUGIN_NAME"]
