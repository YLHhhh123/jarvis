"""内核 v3 的钩子与工具帧。

从 ``frames.py`` 里**分开**，理由：v2 的 8 个帧是稳定契约，v3 的 8 个是
新增能力。放一起会让"宿主到底支持到哪一版"变得模糊。这里 import
``frames.py`` 并调它的 ``register_kind`` / ``register_frame_type`` ——
两个扩展点都是在 v2 阶段就留好的，加 v3 时 ``frames.py`` 一行没改。

对应 ``crates/jarvis-proto/src/plugin.rs`` 的：

- ``HookList`` / ``HookListOk`` / ``HookCall`` / ``HookResult``
- ``ToolList`` / ``ToolListOk`` / ``ToolCall`` / ``ToolResult``

# 三个刻意设计

1. **钩子结果是标签联合**。Rust 侧 ``HookOutcome`` 用
   ``#[serde(tag = "decision")]``，所以线上是
   ``{"decision":"continue"}`` / ``{"decision":"modified","payload":...}`` /
   ``{"decision":"blocked","reason":"..."}``。这里用 ``HookOutcome`` 的
   三个子类来镜像，不做"带 ok 字段的统一结构"。

2. **工具失败不是协议错误**。``ToolResult.ok=false`` 是正常回答：
   参数不合法、外部服务查不到 —— 模型要看到并据此再组织语言。
   只有帧本身不合法才抛。

3. **payload / arguments 是自由形状**。Rust 侧是 ``serde_json::Value``，
   宿主不该猜形状。所以这两个字段只校验"是 JSON 值"，不校验内容。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar, Mapping, Sequence

import frames
from frames import (
    FieldSpec,
    FieldTypeError,
    Frame,
    FrameError,
    _f,
    register_frame_type,
)

#: 协议版本 3。本模块提供的帧属于这一版。
PROTOCOL_V3 = 3

#: 内核 ``KNOWN_HOOKS`` 的镜像。宿主用来校验钩子名 / 填 ``wants``。
HOOK_ON_TURN_BEGIN = "on_turn_begin"
HOOK_ON_LLM_REQUEST = "on_llm_request"
HOOK_ON_LLM_RESPONSE = "on_llm_response"
HOOK_ON_TURN_END = "on_turn_end"

KNOWN_HOOKS: tuple[str, ...] = (
    HOOK_ON_TURN_BEGIN,
    HOOK_ON_LLM_REQUEST,
    HOOK_ON_LLM_RESPONSE,
    HOOK_ON_TURN_END,
)


def is_known_hook(name: str) -> bool:
    return name in KNOWN_HOOKS


# ---------------------------------------------------------------------------
# HookSpec / WireToolSpec
# ---------------------------------------------------------------------------


@dataclass
class HookSpec:
    """一个钩子的声明。对应 ``HookSpec``。"""

    hook: str = ""
    #: 顺序：**小的先跑**。负数插队，很大的数垫底。
    priority: int = 0

    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("hook", "str", required=True),
        _f("priority", "int"),
    )

    def to_json(self) -> dict[str, Any]:
        return {"hook": self.hook, "priority": int(self.priority)}

    @classmethod
    def from_json(cls, payload: Mapping[str, Any], frame: str = "hook_list_ok") -> "HookSpec":
        if not isinstance(payload, Mapping):
            raise FieldTypeError(frame, "hooks[]", f"期望对象，收到 {type(payload).__name__}")
        values: dict[str, Any] = {}
        for spec in cls.FIELDS:
            if spec.name not in payload:
                if spec.required:
                    raise frames.MissingField(frame, f"hooks[].{spec.name}", "必填字段缺失")
                values[spec.name] = 0
                continue
            raw = payload[spec.name]
            frames._check_scalar(raw, spec.kind, frame, f"hooks[].{spec.name}")
            values[spec.name] = raw
        return cls(**values)


@dataclass
class WireToolSpec:
    """一个工具的声明。对应 ``WireToolSpec``。"""

    name: str = ""
    description: str = ""
    #: 参数 JSON Schema。缺省是空对象 schema，**不是** null ——
    #: 模型看到 null 会以为"形状未知"，而不是"不要参数"。
    parameters: Any = field(default_factory=lambda: {"type": "object", "properties": {}})

    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("name", "str", required=True),
        _f("description", "str", required=True),
        _f("parameters", "json_value", factory=lambda: {"type": "object", "properties": {}}),
    )

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }

    @classmethod
    def from_json(cls, payload: Mapping[str, Any], frame: str = "tool_list_ok") -> "WireToolSpec":
        if not isinstance(payload, Mapping):
            raise FieldTypeError(frame, "tools[]", f"期望对象，收到 {type(payload).__name__}")
        values: dict[str, Any] = {}
        for spec in cls.FIELDS:
            if spec.name not in payload:
                if spec.required:
                    raise frames.MissingField(frame, f"tools[].{spec.name}", "必填字段缺失")
                values[spec.name] = spec.factory() if spec.factory else None
                continue
            raw = payload[spec.name]
            frames._check_scalar(raw, spec.kind, frame, f"tools[].{spec.name}")
            values[spec.name] = raw
        return cls(**values)


# ---------------------------------------------------------------------------
# HookOutcome：标签联合
# ---------------------------------------------------------------------------


@dataclass
class HookOutcome:
    """钩子结果的基类。线上形态带 ``decision`` 标签。"""

    DECISION: ClassVar[str] = ""

    def to_json(self) -> dict[str, Any]:
        return {"decision": self.DECISION}

    @staticmethod
    def from_json(payload: Mapping[str, Any], frame: str = "hook_result") -> "HookOutcome":
        if not isinstance(payload, Mapping):
            raise FieldTypeError(frame, "outcome", f"期望对象，收到 {type(payload).__name__}")
        decision = payload.get("decision")
        if decision is None:
            raise frames.MissingField(frame, "outcome.decision", "必填字段缺失")
        if not isinstance(decision, str):
            raise FieldTypeError(
                frame, "outcome.decision", f"期望 str，收到 {type(decision).__name__}"
            )
        if decision == "continue":
            return Continue()
        if decision == "modified":
            return Modified(payload=payload.get("payload"))
        if decision == "blocked":
            reason = payload.get("reason", "")
            if not isinstance(reason, str):
                raise FieldTypeError(
                    frame, "outcome.reason", f"期望 str，收到 {type(reason).__name__}"
                )
            silent_raw = payload.get("silent", False)
            if not isinstance(silent_raw, bool):
                raise FieldTypeError(
                    frame, "outcome.silent", f"期望 bool，收到 {type(silent_raw).__name__}"
                )
            return Blocked(reason=reason, silent=silent_raw)
        raise FrameError(
            frame,
            "outcome.decision",
            f"未知的钩子结论 {decision!r}（已知: continue/modified/blocked）",
        )


@dataclass
class Continue(HookOutcome):
    """不改，放行。"""

    DECISION: ClassVar[str] = "continue"


@dataclass
class Modified(HookOutcome):
    """改了内容。``payload`` 形状与请求 payload 同形。"""

    DECISION: ClassVar[str] = "modified"
    payload: Any = None

    def to_json(self) -> dict[str, Any]:
        return {"decision": self.DECISION, "payload": self.payload}


@dataclass
class Blocked(HookOutcome):
    """拦下。

    ``reason`` 会**直接给用户**，所以要是人话，不是堆栈。

    # ``silent`` 是什么

    ``silent=True`` 表示「拦下但一个字都不发」——这一轮静默结束。

    它与「``reason`` 为空」是两件事，不能混：
    空 ``reason`` 的语义是「我不打算编理由，请内核给一句中性文案」；
    而 ``silent`` 的语义是「连中性文案都别发」。前者用户会看到
    「（本轮已被拦下）」，后者用户什么都不会看到。

    内核侧对应 `HookOutcome::Blocked { silent: bool }`（协议 v3 起）。
    """
    DECISION: ClassVar[str] = "blocked"
    reason: str = ""
    #: 静默拦下 —— 不发任何回复。缺省 ``False`` 与改造前行为一致。
    silent: bool = False

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"decision": self.DECISION, "reason": self.reason}
        # 只有为真时才写这个键：老内核不认识它，写 false 也是白占字节，
        # 而 `#[serde(default)]` 那边本来就按 false 处理。
        if self.silent:
            out["silent"] = True
        return out


# ---------------------------------------------------------------------------
# 字段类型注册
# ---------------------------------------------------------------------------


def _validate_json_value(value: Any, frame: str, field_name: str) -> None:
    """只要求是 JSON 可序列化的值。形状由钩子/工具自己约定。"""
    import json

    try:
        json.dumps(value)
    except (TypeError, ValueError) as exc:
        raise FieldTypeError(frame, field_name, f"不是 JSON 可序列化的值: {exc}") from exc


def _validate_hook_specs(value: Any, frame: str, field_name: str) -> None:
    if not isinstance(value, list):
        raise FieldTypeError(frame, field_name, f"期望 HookSpec 数组，收到 {type(value).__name__}")
    for index, item in enumerate(value):
        if not isinstance(item, (HookSpec, Mapping)):
            raise FieldTypeError(
                frame, f"{field_name}[{index}]", f"期望 HookSpec 或对象，收到 {type(item).__name__}"
            )


def _validate_tool_specs(value: Any, frame: str, field_name: str) -> None:
    if not isinstance(value, list):
        raise FieldTypeError(frame, field_name, f"期望 WireToolSpec 数组，收到 {type(value).__name__}")
    for index, item in enumerate(value):
        if not isinstance(item, (WireToolSpec, Mapping)):
            raise FieldTypeError(
                frame,
                f"{field_name}[{index}]",
                f"期望 WireToolSpec 或对象，收到 {type(item).__name__}",
            )


def _decode_hook_specs(raw: Any, frame: str) -> list[HookSpec]:
    return [
        item if isinstance(item, HookSpec) else HookSpec.from_json(item, frame) for item in raw
    ]


def _decode_tool_specs(raw: Any, frame: str) -> list[WireToolSpec]:
    return [
        item if isinstance(item, WireToolSpec) else WireToolSpec.from_json(item, frame)
        for item in raw
    ]


def _encode_hook_specs(value: Any) -> list[Any]:
    return [item.to_json() if isinstance(item, HookSpec) else item for item in value]


def _encode_tool_specs(value: Any) -> list[Any]:
    return [item.to_json() if isinstance(item, WireToolSpec) else item for item in value]


def _validate_hook_outcome(value: Any, frame: str, field_name: str) -> None:
    if not isinstance(value, (HookOutcome, Mapping)):
        raise FieldTypeError(
            frame, field_name, f"期望 HookOutcome 或对象，收到 {type(value).__name__}"
        )


def _decode_hook_outcome(raw: Any, frame: str) -> HookOutcome:
    return raw if isinstance(raw, HookOutcome) else HookOutcome.from_json(raw, frame)


def _encode_hook_outcome(value: Any) -> Any:
    return value.to_json() if isinstance(value, HookOutcome) else value


def _install_field_kinds() -> None:
    """注册本模块用到的字段类型。重复 import 时静默跳过。"""
    if "json_value" in frames._KIND_VALIDATORS:
        return
    frames.register_kind("json_value", validator=_validate_json_value)
    frames.register_kind(
        "hook_specs",
        validator=_validate_hook_specs,
        decoder=_decode_hook_specs,
        encoder=_encode_hook_specs,
    )
    frames.register_kind(
        "tool_specs",
        validator=_validate_tool_specs,
        decoder=_decode_tool_specs,
        encoder=_encode_tool_specs,
    )
    frames.register_kind(
        "hook_outcome",
        validator=_validate_hook_outcome,
        decoder=_decode_hook_outcome,
        encoder=_encode_hook_outcome,
    )


_install_field_kinds()


# ---------------------------------------------------------------------------
# 八个帧
# ---------------------------------------------------------------------------


@dataclass
class HookList(Frame):
    """查询钩子清单：内核 → 宿主。"""

    TYPE: ClassVar[str] = "hook_list"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (_f("request_id", "str", required=True),)

    request_id: str = ""


@dataclass
class HookListOk(Frame):
    """钩子清单应答：宿主 → 内核。空列表是**显式降级信号**，不是错误。"""

    TYPE: ClassVar[str] = "hook_list_ok"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("request_id", "str", required=True),
        _f("hooks", "hook_specs", factory=list),
    )

    request_id: str = ""
    hooks: list[HookSpec] = field(default_factory=list)


@dataclass
class HookCall(Frame):
    """调用一个钩子：内核 → 宿主。``payload`` 形状按钩子而定。"""

    TYPE: ClassVar[str] = "hook_call"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("request_id", "str", required=True),
        _f("hook", "str", required=True),
        _f("payload", "json_value", factory=dict),
    )

    request_id: str = ""
    hook: str = ""
    payload: Any = field(default_factory=dict)


@dataclass
class HookResult(Frame):
    """钩子调用结果：宿主 → 内核。"""

    TYPE: ClassVar[str] = "hook_result"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("request_id", "str", required=True),
        _f("outcome", "hook_outcome", required=True),
    )

    request_id: str = ""
    outcome: HookOutcome = field(default_factory=Continue)


@dataclass
class ToolList(Frame):
    """查询工具清单：内核 → 宿主。"""

    TYPE: ClassVar[str] = "tool_list"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (_f("request_id", "str", required=True),)

    request_id: str = ""


@dataclass
class ToolListOk(Frame):
    """工具清单应答：宿主 → 内核。"""

    TYPE: ClassVar[str] = "tool_list_ok"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("request_id", "str", required=True),
        _f("tools", "tool_specs", factory=list),
    )

    request_id: str = ""
    tools: list[WireToolSpec] = field(default_factory=list)


@dataclass
class ToolCall(Frame):
    """调用一个工具：内核 → 宿主。"""

    TYPE: ClassVar[str] = "tool_call"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("request_id", "str", required=True),
        _f("tool", "str", required=True),
        _f("arguments", "json_value", factory=dict),
    )

    request_id: str = ""
    tool: str = ""
    arguments: Any = field(default_factory=dict)


@dataclass
class ToolResult(Frame):
    """工具调用结果：宿主 → 内核。``ok=false`` 是正常回答，不是协议错误。"""

    TYPE: ClassVar[str] = "tool_result"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("request_id", "str", required=True),
        _f("ok", "bool", required=True),
        _f("content", "str"),
        _f("error", "str"),
    )

    request_id: str = ""
    ok: bool = False
    content: str = ""
    error: str = ""


V3_FRAMES: tuple[type[Frame], ...] = (
    HookList,
    HookListOk,
    HookCall,
    HookResult,
    ToolList,
    ToolListOk,
    ToolCall,
    ToolResult,
)


def install() -> None:
    """把 v3 的 8 个帧挂进解码表。重复调用安全。"""
    for cls in V3_FRAMES:
        existing = frames.FRAME_TYPES.get(cls.TYPE)
        if existing is cls:
            continue
        if existing is not None:
            raise ValueError(f"帧类型 {cls.TYPE!r} 已被 {existing!r} 占用")
        register_frame_type(cls)


install()


__all__ = [
    "PROTOCOL_V3",
    "KNOWN_HOOKS",
    "HOOK_ON_TURN_BEGIN",
    "HOOK_ON_LLM_REQUEST",
    "HOOK_ON_LLM_RESPONSE",
    "HOOK_ON_TURN_END",
    "is_known_hook",
    "HookSpec",
    "WireToolSpec",
    "HookOutcome",
    "Continue",
    "Modified",
    "Blocked",
    "HookList",
    "HookListOk",
    "HookCall",
    "HookResult",
    "ToolList",
    "ToolListOk",
    "ToolCall",
    "ToolResult",
    "V3_FRAMES",
    "install",
]
