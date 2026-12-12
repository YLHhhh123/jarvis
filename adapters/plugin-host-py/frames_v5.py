"""内核 v5 的宿主能力帧。

从 ``frames_v4.py`` 分成又一个模块，理由与那两次相同：v2 的 8 个帧、v3 的
8 个帧、v4 的 2 个帧、v5 的 2 个帧各自是独立的能力位。放在一起会让
「这个宿主支持到哪一版」变成需要数变体才能回答的问题。

对应 ``crates/jarvis-proto/src/plugin.rs`` 的：

- ``HostCall`` / ``HostResult``

# 方向与 v4 相同、落点与 v3 相同

```text
宿主（插件要列命令表）        内核（**终点**，不再往外转）
   │ HostCall ──────────────────>│
   │                             │  ├─ host.list_commands  → 工具注册表
   │                             │  ├─ host.list_personas  → 人格库
   │                             │  ├─ auth.resolve_tier   → 配置（或明确报错）
   │                             │  └─ media.download      → 转执行部（宿主看不见）
   │<────────── HostResult ──────│
```

与 v4 的 ``PlatformCall`` 的根本差别：**这条链不进执行部**。平台动作问的是
「外面那个平台」，只有适配器知道；宿主能力问的是「我们这个系统自己知道
什么」，适配器对它一无所知。

# 失败不是协议错误

``HostResult.ok=false`` 是正常回答：内核不认识这个动作、需要先在配置里
定义管理员、下载被沙箱拒了。宿主把它原样变成 ``HostCapabilityMissing``
抛回插件。**只有帧本身不合法才抛。**
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar

import frames
from frames import FieldSpec, Frame, _f, register_frame_type

#: 协议版本 5。本模块提供的帧属于这一版。
PROTOCOL_V5 = 5


@dataclass
class HostCall(Frame):
    """请求一次宿主能力：宿主 → 内核（**不经执行部**）。"""

    TYPE: ClassVar[str] = "host_call"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("request_id", "str", required=True),
        _f("action", "str", required=True),
        _f("params", "json_value", factory=dict),
    )

    request_id: str = ""
    #: ``host_api.CATALOG`` 里的键，如 ``host.list_commands``。
    #: 宿主**不校验**它在不在目录里 —— 那是 ``host_api.call()`` 的活。
    action: str = ""
    params: Any = field(default_factory=dict)


@dataclass
class HostResult(Frame):
    """宿主能力的结果：内核 → 宿主。"""

    TYPE: ClassVar[str] = "host_result"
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


V5_FRAMES: tuple[type[Frame], ...] = (HostCall, HostResult)


def install() -> None:
    """把 v5 的 2 个帧挂进解码表。重复调用安全。"""
    for cls in V5_FRAMES:
        existing = frames.FRAME_TYPES.get(cls.TYPE)
        if existing is cls:
            continue
        if existing is not None:
            raise ValueError(f"帧类型 {cls.TYPE!r} 已被 {existing!r} 占用")
        register_frame_type(cls)


# `json_value` 这个自定义字段类型是 frames_v3 注册的，v4 也只是在用它。
# 单独 import 本模块时必须先把那条注册跑掉，否则 `_check_scalar` 会报
# 「未知的字段类型描述 'json_value'（编码器自己的 bug）」。
import frames_v3 as _frames_v3  # noqa: E402,F401  （注册字段类型）
import frames_v4 as _frames_v4  # noqa: E402,F401  （v4 也依赖它，且保证顺序）

_install_guard = _frames_v3.PROTOCOL_V3 + _frames_v4.PROTOCOL_V4  # 让 linters 认为 import 有用

install()


__all__ = [
    "PROTOCOL_V5",
    "HostCall",
    "HostResult",
    "V5_FRAMES",
    "install",
]
