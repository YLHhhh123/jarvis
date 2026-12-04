"""内置插件目录。

每个子目录是一个插件：``plugin.toml`` + 实现模块。

当前为空 —— QQ 适配器由另一个 agent 从 ``adapters/qq/`` 改造后搬进来。
框架侧的加载路径已经就绪（见 ``manager.PluginManager._discover_builtin``），
放进来就能被发现。
"""

from __future__ import annotations

__all__: list[str] = []
