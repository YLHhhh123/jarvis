"""QQ（OneBot v11）适配器插件。

目录结构::

    builtin/qq/
    ├── plugin.toml   插件清单（name / version / entry / config_schema）
    ├── adapter.py    QQAdapter：连 OneBot、注册事件、发送回复
    ├── onebot.py     OneBot v11 线格式：消息段数组、事件摘要、出站段构造
    └── convert.py    事件 → IncomingMessage（本插件唯一独有的语义逻辑）

**为什么这里不 import 任何子模块**

``convert.py`` 是纯函数模块，应该能在没有 aiocqhttp 的环境里被单独导入
（单测、回放、脚本转换历史事件都用得上）。如果这里写上
``from .adapter import QQAdapter``，那么 ``import jarvis_adapter.builtin.qq.convert``
就会连带把 aiocqhttp 拉进来，纯函数的独立性就没了。

框架按 ``plugin.toml`` 的 ``entry = "adapter:QQAdapter"`` 直接加载 ``adapter.py``，
不经过这个 ``__init__``，所以不导出类不影响加载。
"""

from __future__ import annotations

#: 插件名，与 plugin.toml 的 name、QQAdapter.name 三处必须一致。
PLUGIN_NAME = "qq"

__all__ = ["PLUGIN_NAME"]
