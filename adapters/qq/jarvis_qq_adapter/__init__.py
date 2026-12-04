"""Jarvis QQ 适配器：OneBot v11 反向 WebSocket <-> Jarvis HTTP。

模块职责一览：

- :mod:`config`         配置加载（TOML + 环境变量）
- :mod:`onebot`         OneBot v11 事件与消息段解析（纯函数）
- :mod:`session`        会话 id 生成（群共享 / 私聊隔离）
- :mod:`jarvis_client`   Jarvis HTTP 客户端（超时、重试、退避）
- :mod:`dispatcher`     处理判定、并发控制、长回复分段
- :mod:`server`         反向 WS 服务端（基于 aiocqhttp）
- :mod:`main`           入口与生命周期
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]
