"""Matrix 适配器插件。

目录结构::

    builtin/matrix/
    ├── plugin.toml   插件清单（name / version / entry / config_schema）
    ├── adapter.py    MatrixAdapter：/sync 长轮询、转事件、发回复
    ├── api.py        Client-Server API 封装（sync / send / login）
    ├── convert.py    房间时间线事件 → IncomingMessage（本插件唯一独有的语义）
    └── README.md     配置说明与已知限制

**为什么这里不 import 任何子模块**

``convert.py`` 是纯函数模块，应该能在没有 aiohttp 的环境里被单独导入
（单测、回放、脚本转换历史事件都用得上）。如果这里写上
``from .adapter import MatrixAdapter``，那么
``import jarvis_adapter.builtin.matrix.convert`` 就会连带把 aiohttp 与会话
逻辑拉进来，纯函数的独立性就没了。

框架按 ``plugin.toml`` 的 ``entry = "adapter:MatrixAdapter"`` 直接加载
``adapter.py``，不经过这个 ``__init__``，所以不导出类不影响加载。
"""

from __future__ import annotations

#: 插件名，与 plugin.toml 的 name、MatrixAdapter.name 三处必须一致。
PLUGIN_NAME = "matrix"

__all__ = ["PLUGIN_NAME"]
