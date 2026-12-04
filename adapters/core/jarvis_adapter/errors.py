"""框架的异常体系。

设计取舍
--------
1. **所有异常都继承一个根** :class:`AdapterError`。调用方想「一把兜住框架抛的
   所有东西」时只需要 ``except AdapterError``，不必去记七八个类名。

2. **异常分两类，绝不混用**：

   - *编程/配置错误*（``InvalidMessageError`` / ``ConfigError`` /
     ``PluginNameError`` / ``PluginLoadError``）——这类错误说明「写错了」，
     修代码或改配置才能好，**不重试**，也不该被业务层吞掉。
   - *运行期错误*（``Brain*``）——Jarvis 挂了、超时了、返回 5xx，这类是
     「现在不行，等下也许行」，需要区分对待（见 ``brain.py`` 的重试策略）。

   把两者分开的好处：``dispatcher`` 里只 ``except BrainError`` 做降级，
   配置错误会照常冒到启动日志里，不会被静默忽略成一个「不回消息」。

3. **异常消息里必须带定位信息**。``"配置缺 bot_token"`` 是废话，
   ``"插件 telegram 的配置缺必填项 bot_token"`` 才能让人三秒改完配置。
   所有 ``__str__`` 都按这个标准写。
"""

from __future__ import annotations


class AdapterError(Exception):
    """框架异常根类。"""


# --------------------------------------------------------------------------- #
# 数据/契约错误（写错了，不重试）
# --------------------------------------------------------------------------- #


class InvalidMessageError(AdapterError, ValueError):
    """``IncomingMessage`` / ``OutgoingMessage`` 字段非法。

    继承 ``ValueError`` 是为了让「传了个错参数」这件事符合 Python 常识：
    调用方写 ``except ValueError`` 也能接住。
    """


class ConfigError(AdapterError, ValueError):
    """配置非法：插件配置缺必填项、类型不对、schema 本身写错。"""


class PluginNameError(AdapterError, ValueError):
    """插件类名不合法（空 / 非 ``[a-z][a-z0-9_]*``）。"""


class PluginLoadError(AdapterError):
    """插件包坏了：``plugin.toml`` 缺字段、``entry`` 指向不存在的模块/类。"""


class PluginNotFoundError(AdapterError, LookupError):
    """按名字找插件但没找到（通常是配置里写了插件名却没装上）。"""


# --------------------------------------------------------------------------- #
# Jarvis 调用错误（运行期，按策略重试）
# --------------------------------------------------------------------------- #


class BrainError(AdapterError):
    """调用 Jarvis 失败的基类。"""


class BrainUnavailable(BrainError):
    """连不上 / 超时 / 连接被掐。

    包含超时是有意的：从调用方视角看，「Jarvis 三分钟没回」和「Jarvis
    端口没开」是同一件事——这次调用没拿到结果，可以重试，也可以降级成
    「这条不回」。分成两个类只会让上层多写一个 ``except``。
    """


class BrainBadRequest(BrainError):
    """Jarvis 返回 4xx：请求本身不合契约（session_id 非法、字段缺失）。

    **一定不重试**。同样一个 400 再发 100 次还是 400，只会把对方日志刷满。
    """


class BrainServerError(BrainError):
    """Jarvis 返回 5xx：对面自己出问题了，可以重试。"""


class BrainProtocolError(BrainError):
    """Jarvis 回了 2xx，但响应体不是合法 JSON / 缺必需字段。

    不重试：对面返回的结构错了，重发一次大概率还是错的。
    """


__all__ = [
    "AdapterError",
    "BrainBadRequest",
    "BrainError",
    "BrainProtocolError",
    "BrainServerError",
    "BrainUnavailable",
    "ConfigError",
    "InvalidMessageError",
    "PluginLoadError",
    "PluginNameError",
    "PluginNotFoundError",
]
