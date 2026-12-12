"""内核 v4 的平台能力帧。

从 ``frames_v3.py`` 分成**又一个**模块，理由与那次相同：v2 的 8 个帧、v3 的
8 个帧、v4 的 2 个帧各自是独立的能力位。放在一起会让「这个宿主支持到哪
一版」变成需要数变体才能回答的问题。

对应 ``crates/jarvis-proto/src/plugin.rs`` 的：

- ``PlatformCall`` / ``PlatformResult``

# 方向与前几版相反

前三版全是「内核问、宿主答」。平台动作是**宿主主动发起**：

```text
宿主（插件要发消息）       内核 / 执行部          适配器
   │ PlatformCall ───────────>│                    │
   │                          │ POST .../action ──>│
   │                          │<───── {ok,result}  │
   │<───── PlatformResult ────│                    │
```

# 为什么宿主不自己连适配器

宿主是每个插件进程一份的沙箱，它不知道外面有几个适配器、哪个在线、
哪个支持这个动作。那些知识在执行部的适配器注册表里。让宿主自己去查，
等于把注册表复制进每个宿主进程 —— 而它会立刻开始漂移。

# 失败不是协议错误

``PlatformResult.ok=false`` 是正常回答（动作不支持、适配器不在线、平台侧
拒绝）。宿主把它原样变成 ``PlatformCapabilityMissing`` 抛回插件，
插件据此降级或报错。**只有帧本身不合法才抛。**
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar, Mapping

import frames
from frames import FieldSpec, FieldTypeError, Frame, _f, register_frame_type

#: 协议版本 4。本模块提供的帧属于这一版。
PROTOCOL_V4 = 4


@dataclass
class PlatformCall(Frame):
    """请求执行一个平台动作：宿主 → 内核（→ 执行部 → 适配器）。"""

    TYPE: ClassVar[str] = "platform_call"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("request_id", "str", required=True),
        _f("action", "str", required=True),
        _f("session_id", "str", factory=str),
        _f("params", "json_value", factory=dict),
    )

    request_id: str = ""
    #: ``platform_api.CATALOG`` 里的键，如 ``message.send_text``。
    #: 宿主**不校验**它在不在目录里 —— 那是 ``platform_api.call()`` 的活。
    action: str = ""
    #: 要发到哪个会话（``{platform}:{scope}:{id}``）。选路靠它。
    session_id: str = ""
    params: Any = field(default_factory=dict)


@dataclass
class PlatformResult(Frame):
    """平台动作的结果：内核 → 宿主。"""

    TYPE: ClassVar[str] = "platform_result"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("request_id", "str", required=True),
        _f("ok", "bool", required=True),
        _f("result", "json_value", factory=lambda: None),
        _f("error", "str", factory=str),
    )

    request_id: str = ""
    ok: bool = False
    result: Any = None
    error: str = ""


V4_FRAMES: tuple[type[Frame], ...] = (PlatformCall, PlatformResult)


def install() -> None:
    """把 v4 的 2 个帧挂进解码表。重复调用安全。"""
    for cls in V4_FRAMES:
        existing = frames.FRAME_TYPES.get(cls.TYPE)
        if existing is cls:
            continue
        if existing is not None:
            raise ValueError(f"帧类型 {cls.TYPE!r} 已被 {existing!r} 占用")
        register_frame_type(cls)


# `json_value` / `hook_outcome` 这些自定义字段类型是 frames_v3 注册的。
# v4 复用 `json_value`（params 与 result 都是自由形状），所以**必须**先
# import frames_v3 —— 否则单独 import 本模块时 `_check_scalar` 会报
# 「未知的字段类型描述 'json_value'（编码器自己的 bug）」。
#
# 用一个显式 import 表达这个依赖，比在文档里写「请先 import frames_v3」可靠。
import frames_v3 as _frames_v3  # noqa: E402,F401  （注册字段类型）

_install_guard = _frames_v3.PROTOCOL_V3  # 让 linters 认为这个 import 有用

install()


__all__ = [
    "PROTOCOL_V4",
    "PlatformCall",
    "PlatformResult",
    "V4_FRAMES",
    "install",
]
