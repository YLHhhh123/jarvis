"""``PluginContext``：框架递给插件的那一小把东西。

只有三样：本插件的配置节、带前缀的 logger、上交消息的 ``emit``。

**为什么不给 ``send``**（设计文档 3.4 明确写了）
插件自己就是发送方，它持有连接，它知道「群发」和「私聊」分别该调哪个 API。
框架再包一层 ``send`` 只会做出一个谁都不好用的抽象，还会把「重连后连接换了」
这种状态问题推给框架——可框架根本摸不到那条连接。

**为什么 ``logger`` 已经带前缀**
日志是运维唯一的信息来源。让插件自己拼 ``[telegram]`` 前缀的话，迟早有插件
忘了拼，于是日志里一半带前缀一半不带，grep 起来就很难受。这里统一由
``PluginContext`` 生成 ``logging.Logger`` 适配器，插件只管 ``ctx.logger.info("...")``。

**为什么 ``emit`` 用可调用对象而不是给插件一个 ``framework`` 引用**
插件能碰到的东西越少，越不容易写出「插件直接去调 Router / 直接改
BrainClient」这种反向依赖。可调用对象是最小接口。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from .message import IncomingMessage

#: 插件上交消息的函数签名。
EmitFn = Callable[[IncomingMessage], Awaitable[None]]


@dataclass(slots=True)
class PluginContext:
    """交给插件的运行期上下文。

    由框架构造，插件只读。字段可变是刻意的——``config`` 是插件自己的字典，
    插件想在启动时做一次「解析并缓存」的预处理（比如把 ``"8080"`` 转成
    ``int``）不必再开一个自己的字段。
    """

    config: dict[str, Any]
    """本插件的配置节（已按 ``config_schema`` 校验并填过默认值）。

    ``enabled`` 这个键**不在**这里——它是框架的开关，不是插件的参数。
    """

    logger: logging.Logger
    """带 ``[插件名]`` 前缀的 logger。"""

    emit: EmitFn
    """把一条 :class:`IncomingMessage` 交给框架。"""

    plugin_name: str = ""
    """插件名，方便插件在自建日志里引用。"""

    extra: dict[str, Any] = field(default_factory=dict)
    """框架留给未来的扩展位（指标、取消令牌等）。当前为空。"""


class PrefixedLogger(logging.LoggerAdapter):
    """给每条日志加 ``[name]`` 前缀的 LoggerAdapter。

    为什么不用 ``logging.LoggerAdapter`` 默认的 ``extra`` 机制：
    那需要 formatter 配合写 ``%(plugin)s``，用户一改格式串前缀就丢了。
    直接改 ``msg`` 前缀是「输出层无关」的，换 formatter 也不影响。
    """

    def process(
        self, msg: Any, kwargs: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        prefix = self.extra.get("prefix", "") if self.extra else ""
        if prefix:
            return f"{prefix} {msg}", kwargs
        return str(msg), kwargs


def make_plugin_logger(name: str, base: logging.Logger | None = None) -> logging.Logger:
    """给插件造一个带 ``[name]`` 前缀的 logger。

    返回类型标成 ``logging.Logger`` 是为了让插件的类型标注简单
    （``LoggerAdapter`` 与 ``Logger`` 的方法签名基本兼容，静态检查器认这个）。
    """
    base_logger = base if base is not None else logging.getLogger("jarvis_adapter")
    adapter = PrefixedLogger(base_logger, {"prefix": f"[{name}]"})
    return adapter  # type: ignore[return-value]


__all__ = ["EmitFn", "PluginContext", "PrefixedLogger", "make_plugin_logger"]
