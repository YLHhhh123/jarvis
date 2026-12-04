"""微信 iLink 适配器插件（实验性，仅私聊）。

目录结构::

    builtin/ilink/
    ├── plugin.toml      插件清单（name / version / entry / config_schema）
    ├── adapter.py       ILinkAdapter：长轮询收消息、send()、状态持久化
    ├── api.py           ILinkAPI：HTTP 客户端（鉴权头 / getupdates / sendmessage / CDN）
    ├── login.py         扫码登录：取二维码 + 轮询状态 + base_url 覆盖
    ├── crypto.py        AES-128-ECB + PKCS#7（媒体加解密、密钥编码）
    ├── convert.py       iLink 消息 → IncomingMessage（本插件唯一独有的语义）
    └── requirements.txt 额外依赖（本插件零额外依赖，见文件内说明）

**为什么这里不 import 任何子模块**

``convert.py`` / ``crypto.py`` 是纯函数模块，必须能在没有 aiohttp 的环境里被
单独导入（单测、离线回放报文都用得上）。如果这里写
``from .adapter import ILinkAdapter``，那么
``import jarvis_adapter.builtin.ilink.convert`` 就会连带把整个网络栈拉进来。

框架按 ``plugin.toml`` 的 ``entry = "adapter:ILinkAdapter"`` 直接加载
``adapter.py``，不经过这个 ``__init__``，所以不导出类不影响加载。
"""

from __future__ import annotations

#: 插件名，与 plugin.toml 的 name、ILinkAdapter.name 三处必须一致。
PLUGIN_NAME = "ilink"

__all__ = ["PLUGIN_NAME"]
