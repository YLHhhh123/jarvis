"""跨进程插件协议的帧编解码（宿主侧 Python 实现）。

权威定义在 ``crates/jarvis-proto/src/plugin.rs``。本模块是它的**镜像**：
字段名、变体名、缺省值都逐条对齐，不做"更 Pythonic"的改写。

# 为什么单独一个模块

``host.py`` 要读帧、``tests`` 要造帧、未来补钩子帧时要改编码器。
三处都碰的东西单独放，改协议时只有这一个文件需要动。

# 严格校验的边界

严格在**类型**上：缺必填字段、类型不对，都抛带帧名和字段名的错。
不严格在**未知字段**上：多出来的键被忽略 —— 与 Rust 侧 serde 的默认行为一致
（``deny_unknown_fields`` 没开）。这样内核先升、宿主没升时不会因为多了个字段就炸。

# 扩展点

``FRAME_TYPES`` 是可变的类型注册表。内核 v3 的钩子帧（``HookList`` /
``HookCall`` / ``HookResult`` / ``ToolList`` / ``ToolCall`` / ``ToolResult``）
落地后，只需要定义对应的 dataclass 并 ``register_frame_type()``，
``decode_frame`` 立刻认识它们，本模块其余部分一行不用改。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import Any, Callable, ClassVar, Iterable, Mapping

# ---------------------------------------------------------------------------
# 协议版本
# ---------------------------------------------------------------------------

#: 本宿主实现的协议版本。与 ``plugin.rs`` 的 ``PROTOCOL_VERSION`` 必须一致。
#: 内核已推进到 4（钩子 + 工具 + 平台动作帧，见 ``frames_v3.py`` / ``frames_v4.py``）。
PROTOCOL_VERSION = 5

#: 本宿主认识的版本集合。握手时用 ``probe_protocol_version()`` 判定。
#:
#: 2 与 3 仍然收 —— 降级路径必须合法：
#: - v2 的内核只会发 8 个老帧，钩子/工具表就是空的；
#: - v3 的内核没有 ``platform_call``，于是宿主**不注入**平台客户端
#:   （见 ``host.on_hello``），插件的平台调用立刻报「没有平台通道」。
#:
#: 反过来（宿主 v4 / 内核 v3）也是安全的：宿主只有在收到 v3 的 Hello 时
#: 就不装平台通道，所以不会发出内核不认识的那两帧。
SUPPORTED_PROTOCOL_VERSIONS = frozenset({2, 3, 4, 5})


# ---------------------------------------------------------------------------
# 错误
# ---------------------------------------------------------------------------


class FrameError(ValueError):
    """帧编解码失败。所有子类都带 ``frame`` / ``field`` / ``reason``。

    带这三个属性的理由：日志里只写 "解析失败" 等于没写。排查的人需要知道
    是**哪个帧**的**哪个字段**出了什么问题。
    """

    def __init__(self, frame: str, field: str, reason: str) -> None:
        self.frame = frame
        self.field = field
        self.reason = reason
        where = f"帧 {frame!r}"
        if field:
            where += f" 的字段 {field!r}"
        super().__init__(f"{where}: {reason}")


class MissingField(FrameError):
    """必填字段缺失。"""


class FieldTypeError(FrameError):
    """字段类型不对（含 bool/int 混淆、u32 越界）。"""


class UnknownFrameType(FrameError):
    """``type`` 不在注册表里。通常是内核比宿主新。"""


class MalformedJSON(FrameError):
    """整行不是合法 JSON，或者不是 JSON 对象。"""


# ---------------------------------------------------------------------------
# 字段描述
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FieldSpec:
    """一个字段的线上契约。

    ``kind`` 取值见 ``_check_scalar`` / ``_decode_value``。
    ``required`` 为真时缺字段直接报错；否则用 ``factory`` 或 ``default`` 补。
    """

    name: str
    kind: str
    required: bool = False
    default: Any = None
    factory: Callable[[], Any] | None = None


def _f(
    name: str,
    kind: str,
    required: bool = False,
    default: Any = None,
    factory: Callable[[], Any] | None = None,
) -> FieldSpec:
    return FieldSpec(name=name, kind=kind, required=required, default=default, factory=factory)


#: 各 kind 的零值。缺省字段缺失时按 kind 补 —— 给 ``None`` 会在下一次
#: ``to_json()`` 的自校验里炸掉，症状是"回帧时莫名其妙报字段类型错"。
#:
#: ``usage`` 用 lambda：``WireUsage`` 定义在本模块后半段，直接写类名会在
#: 导入期拿到 NameError。lambda 体在调用时才解析名字，那时类已存在。
_KIND_ZERO: dict[str, Any] = {
    "str": "",
    "int": 0,
    "u32": 0,
    "bool": False,
    "str_list": [],
    "messages": [],
    "usage": lambda: WireUsage(),
}


def _default_of(spec: FieldSpec) -> Any:
    if spec.factory is not None:
        return spec.factory()
    if spec.default is not None:
        return spec.default
    zero = _KIND_ZERO.get(spec.kind)
    if zero is None:
        return None
    return zero() if callable(zero) else list(zero) if isinstance(zero, list) else zero


# ---------------------------------------------------------------------------
# 基础值类型
# ---------------------------------------------------------------------------


@dataclass
class WireUsage:
    """token 用量。对应 ``WireUsage``。

    宿主不知道用量时全 0 —— 那是"没数据"，不是"估算值"。别在这里编数字。
    """

    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cache_hit_tokens: int = 0

    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("prompt_tokens", "u32"),
        _f("completion_tokens", "u32"),
        _f("reasoning_tokens", "u32"),
        _f("cache_hit_tokens", "u32"),
    )

    def to_json(self) -> dict[str, Any]:
        return {spec.name: int(getattr(self, spec.name)) for spec in self.FIELDS}

    @classmethod
    def from_json(cls, payload: Mapping[str, Any], frame: str = "usage") -> "WireUsage":
        if not isinstance(payload, Mapping):
            raise FieldTypeError(frame, "usage", f"期望 JSON 对象，收到 {type(payload).__name__}")
        values: dict[str, Any] = {}
        for spec in cls.FIELDS:
            raw = payload.get(spec.name, _default_of(spec))
            values[spec.name] = _decode_value(spec, raw, frame)
        return cls(**values)


@dataclass
class ChatMessage:
    """一条消息。对应 ``ChatMessage``。"""

    role: str = ""
    content: str = ""

    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("role", "str", required=True),
        _f("content", "str", required=True),
    )

    def to_json(self) -> dict[str, Any]:
        return {"role": self.role, "content": self.content}

    @classmethod
    def from_json(cls, payload: Mapping[str, Any], frame: str = "chat") -> "ChatMessage":
        if not isinstance(payload, Mapping):
            raise FieldTypeError(frame, "messages[]", f"期望 JSON 对象，收到 {type(payload).__name__}")
        values: dict[str, Any] = {}
        for spec in cls.FIELDS:
            if spec.name not in payload:
                if spec.required:
                    raise MissingField(frame, f"messages[].{spec.name}", "必填字段缺失")
                values[spec.name] = _default_of(spec)
                continue
            values[spec.name] = _decode_value(spec, payload[spec.name], frame)
        return cls(**values)


# ---------------------------------------------------------------------------
# 值校验 / 编解码
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 字段类型注册表（嵌套多态对象的扩展点）
# ---------------------------------------------------------------------------

#: 自定义字段类型的校验器：``(value, frame, field) -> None``，不合法就抛。
_KIND_VALIDATORS: dict[str, Callable[[Any, str, str], None]] = {}
#: 自定义字段类型的解码器：``(raw, frame) -> 本地对象``。
_KIND_DECODERS: dict[str, Callable[[Any, str], Any]] = {}
#: 自定义字段类型的编码器：``(value) -> 可 json.dumps 的值``。
_KIND_ENCODERS: dict[str, Callable[[Any], Any]] = {}


def register_kind(
    kind: str,
    *,
    validator: Callable[[Any, str, str], None],
    decoder: Callable[[Any, str], Any] | None = None,
    encoder: Callable[[Any], Any] | None = None,
) -> None:
    """注册一个自定义字段类型。

    内核 v3 的 ``hook_specs`` / ``outcome`` / ``tool_specs`` 就是这样接进来的：
    ``frames_v3`` 调一次本函数，``FieldSpec`` 里写 ``kind="hook_specs"``，
    编解码与校验自动走它。``frames.py`` 本身不需要认识这些类型。
    """
    if kind in _KIND_VALIDATORS:
        raise ValueError(f"字段类型 {kind!r} 已注册")
    _KIND_VALIDATORS[kind] = validator
    if decoder is not None:
        _KIND_DECODERS[kind] = decoder
    if encoder is not None:
        _KIND_ENCODERS[kind] = encoder


def _is_int(value: Any) -> bool:
    # bool 是 int 的子类，不排掉会把 True 当成 1 收下。
    return isinstance(value, int) and not isinstance(value, bool)


def _check_scalar(value: Any, kind: str, frame: str, field_name: str) -> None:
    if kind == "str":
        if not isinstance(value, str):
            raise FieldTypeError(frame, field_name, f"期望 str，收到 {type(value).__name__} ({value!r})")
        return
    if kind == "int":
        if not _is_int(value):
            raise FieldTypeError(frame, field_name, f"期望 int，收到 {type(value).__name__} ({value!r})")
        return
    if kind == "u32":
        if not _is_int(value):
            raise FieldTypeError(frame, field_name, f"期望 u32，收到 {type(value).__name__} ({value!r})")
        if value < 0 or value > 0xFFFFFFFF:
            raise FieldTypeError(frame, field_name, f"u32 越界: {value}")
        return
    if kind == "bool":
        if not isinstance(value, bool):
            raise FieldTypeError(frame, field_name, f"期望 bool，收到 {type(value).__name__} ({value!r})")
        return
    if kind == "str_list":
        if not isinstance(value, list):
            raise FieldTypeError(frame, field_name, f"期望 str 数组，收到 {type(value).__name__}")
        for index, item in enumerate(value):
            if not isinstance(item, str):
                raise FieldTypeError(
                    frame, f"{field_name}[{index}]", f"期望 str，收到 {type(item).__name__} ({item!r})"
                )
        return
    if kind == "messages":
        if not isinstance(value, list):
            raise FieldTypeError(frame, field_name, f"期望消息数组，收到 {type(value).__name__}")
        for index, item in enumerate(value):
            # 本地对象（ChatMessage）与线上 dict 都合法：前者来自调用方，
            # 后者来自 from_json 之前的浅解析。
            if not isinstance(item, (ChatMessage, Mapping)):
                raise FieldTypeError(
                    frame,
                    f"{field_name}[{index}]",
                    f"期望 ChatMessage 或对象，收到 {type(item).__name__}",
                )
        return
    if kind == "usage":
        if not isinstance(value, (WireUsage, Mapping)):
            raise FieldTypeError(
                frame, field_name, f"期望 WireUsage 或用量对象，收到 {type(value).__name__}"
            )
        return
    custom = _KIND_VALIDATORS.get(kind)
    if custom is not None:
        custom(value, frame, field_name)
        return
    raise FrameError(frame, field_name, f"未知的字段类型描述 {kind!r}（编码器自己的 bug）")


def _decode_value(spec: FieldSpec, raw: Any, frame: str) -> Any:
    _check_scalar(raw, spec.kind, frame, spec.name)
    if spec.kind == "messages":
        return [ChatMessage.from_json(item, frame) for item in raw]
    if spec.kind == "usage":
        return WireUsage.from_json(raw, frame)
    if spec.kind == "str_list":
        return list(raw)
    custom = _KIND_DECODERS.get(spec.kind)
    if custom is not None:
        return custom(raw, frame)
    return raw


def _encode_value(value: Any, kind: str) -> Any:
    if kind == "messages":
        return [item.to_json() if isinstance(item, ChatMessage) else dict(item) for item in value]
    if kind == "usage":
        return value.to_json() if isinstance(value, WireUsage) else dict(value)
    if kind == "str_list":
        return list(value)
    custom = _KIND_ENCODERS.get(kind)
    if custom is not None:
        return custom(value)
    return value


# ---------------------------------------------------------------------------
# 帧基类
# ---------------------------------------------------------------------------


class Frame:
    """所有帧的基类。

    子类约定：``TYPE`` 是线上 ``type`` 值，``FIELDS`` 是字段表，
    并且用 ``@dataclass`` 声明同名字段（运行时真正存值的地方）。
    """

    TYPE: ClassVar[str] = ""
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = ()

    # -- 编码 ------------------------------------------------------------

    def to_json(self) -> dict[str, Any]:
        """编成可 ``json.dumps`` 的 dict。会先自校验，宁可在本地炸也不发坏帧。"""
        self.validate()
        body: dict[str, Any] = {"type": self.TYPE}
        for spec in self.FIELDS:
            body[spec.name] = _encode_value(getattr(self, spec.name), spec.kind)
        return body

    def validate(self) -> None:
        """按 ``FIELDS`` 自查。测试构造出来的帧也走这条路。"""
        for spec in self.FIELDS:
            if not hasattr(self, spec.name):
                raise MissingField(self.TYPE, spec.name, "帧对象上没有这个属性")
            _check_scalar(getattr(self, spec.name), spec.kind, self.TYPE, spec.name)

    # -- 解码 ------------------------------------------------------------

    @classmethod
    def from_json(cls, payload: Mapping[str, Any]) -> "Frame":
        """从 dict 还原。缺必填字段 / 类型不对都抛 ``FrameError`` 子类。"""
        if not isinstance(payload, Mapping):
            raise FieldTypeError(cls.TYPE, "", f"帧必须是 JSON 对象，收到 {type(payload).__name__}")
        values: dict[str, Any] = {}
        for spec in cls.FIELDS:
            if spec.name not in payload:
                if spec.required:
                    raise MissingField(cls.TYPE, spec.name, "必填字段缺失")
                values[spec.name] = _default_of(spec)
                continue
            values[spec.name] = _decode_value(spec, payload[spec.name], cls.TYPE)
        return cls(**values)  # type: ignore[arg-type]

    # -- 辅助 ------------------------------------------------------------

    def get_request_id(self) -> str | None:
        """取出请求 id（没有就是 ``None``）。对齐 Rust 侧 ``request_id()``。

        刻意不叫 ``request_id``：多数帧有个同名字段，方法会被 dataclass
        的类属性遮蔽，调用时看到 ``'str' object is not callable``。
        """
        value = getattr(self, "request_id", None)
        return value if isinstance(value, str) else None

    def is_response(self) -> bool:
        """这个帧是不是"宿主发出"的响应类。"""
        return isinstance(self, (Ready, ChatOk, ChatErr))


# ---------------------------------------------------------------------------
# 具体帧
# ---------------------------------------------------------------------------


@dataclass
class Hello(Frame):
    """握手请求：决策部 → 宿主。"""

    TYPE: ClassVar[str] = "hello"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("protocol_version", "u32", required=True),
        _f("wants", "str_list", factory=list),
    )

    protocol_version: int = 0
    wants: list[str] = dc_field(default_factory=list)


@dataclass
class Ready(Frame):
    """握手应答：宿主 → 决策部。带上实际加载了哪些插件。"""

    TYPE: ClassVar[str] = "ready"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("protocol_version", "u32", required=True),
        _f("host_id", "str", required=True),
        _f("loaded", "str_list", factory=list),
        _f("notes", "str_list", factory=list),
    )

    protocol_version: int = 0
    host_id: str = ""
    loaded: list[str] = dc_field(default_factory=list)
    notes: list[str] = dc_field(default_factory=list)


@dataclass
class Chat(Frame):
    """一次对话请求：决策部 → 宿主。"""

    TYPE: ClassVar[str] = "chat"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("request_id", "str", required=True),
        _f("messages", "messages", required=True),
        _f("json_mode", "bool"),
        # stream 有默认值：版本 1 的决策部不发这个字段，那应当理解为"不流式"。
        _f("stream", "bool"),
    )

    request_id: str = ""
    messages: list[ChatMessage] = dc_field(default_factory=list)
    json_mode: bool = False
    stream: bool = False


@dataclass
class ChatOk(Frame):
    """对话成功（非流式）。"""

    TYPE: ClassVar[str] = "chat_ok"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("request_id", "str", required=True),
        _f("content", "str", required=True),
        _f("usage", "usage", factory=WireUsage),
        _f("model", "str"),
    )

    request_id: str = ""
    content: str = ""
    usage: WireUsage = dc_field(default_factory=WireUsage)
    model: str = ""


@dataclass
class ChatErr(Frame):
    """对话失败。``kind`` 取 network / auth / parse / panic / timeout。"""

    TYPE: ClassVar[str] = "chat_err"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("request_id", "str", required=True),
        _f("kind", "str", required=True),
        _f("message", "str", required=True),
    )

    request_id: str = ""
    kind: str = ""
    message: str = ""


@dataclass
class ChatChunk(Frame):
    """流式增量：一批文本，不是单个 token。"""

    TYPE: ClassVar[str] = "chat_chunk"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("request_id", "str", required=True),
        _f("delta", "str", required=True),
    )

    request_id: str = ""
    delta: str = ""


@dataclass
class ChatDone(Frame):
    """流式收尾：完整正文 + 用量 + 是否见到 finish。"""

    TYPE: ClassVar[str] = "chat_done"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (
        _f("request_id", "str", required=True),
        _f("content", "str", required=True),
        _f("usage", "usage", factory=WireUsage),
        _f("model", "str"),
        _f("saw_finish", "bool"),
        _f("frames", "u32"),
    )

    request_id: str = ""
    content: str = ""
    usage: WireUsage = dc_field(default_factory=WireUsage)
    model: str = ""
    saw_finish: bool = False
    frames: int = 0


@dataclass
class Bye(Frame):
    """宿主即将退出。"""

    TYPE: ClassVar[str] = "bye"
    FIELDS: ClassVar[tuple[FieldSpec, ...]] = (_f("reason", "str", required=True),)

    reason: str = ""


# ---------------------------------------------------------------------------
# 类型注册表（钩子帧的扩展点）
# ---------------------------------------------------------------------------

#: ``type`` 字符串 → 帧类。内核 v3 的钩子/工具帧在这里追加即可。
FRAME_TYPES: dict[str, type[Frame]] = {
    Hello.TYPE: Hello,
    Ready.TYPE: Ready,
    Chat.TYPE: Chat,
    ChatOk.TYPE: ChatOk,
    ChatErr.TYPE: ChatErr,
    ChatChunk.TYPE: ChatChunk,
    ChatDone.TYPE: ChatDone,
    Bye.TYPE: Bye,
}


def register_frame_type(cls: type[Frame], *, overwrite: bool = False) -> None:
    """把新帧类挂进解码表。

    这是给内核 v3 留的扩展点：钩子帧实现好之后调一次，``decode_frame``
    自动认识它，host 的分发表按 ``type`` 查表即可，不用改解码器。
    """
    name = cls.TYPE
    if not name:
        raise ValueError("帧类必须声明 TYPE")
    if name in FRAME_TYPES and not overwrite:
        raise ValueError(f"帧类型 {name!r} 已注册，如需替换请传 overwrite=True")
    FRAME_TYPES[name] = cls


# ---------------------------------------------------------------------------
# 顶层编解码
# ---------------------------------------------------------------------------


def decode_frame(payload: Mapping[str, Any]) -> Frame:
    """从已解析的 dict 还原成帧。"""
    if not isinstance(payload, Mapping):
        raise MalformedJSON("<root>", "", f"帧必须是 JSON 对象，收到 {type(payload).__name__}")
    frame_type = payload.get("type")
    if frame_type is None:
        raise MissingField("<unknown>", "type", "帧缺少 type 字段，无法判断变体")
    if not isinstance(frame_type, str):
        raise FieldTypeError("<unknown>", "type", f"type 必须是 str，收到 {type(frame_type).__name__}")
    cls = FRAME_TYPES.get(frame_type)
    if cls is None:
        known = ", ".join(sorted(FRAME_TYPES))
        raise UnknownFrameType(frame_type, "type", f"未知帧类型 {frame_type!r}（已知: {known}）")
    return cls.from_json(payload)


def parse_line(line: str | bytes) -> Frame | None:
    """解析一行。空行返回 ``None``（JSON Lines 允许行间空行）。"""
    if isinstance(line, (bytes, bytearray)):
        try:
            text = bytes(line).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MalformedJSON("<line>", "", f"不是合法 UTF-8: {exc}") from exc
    else:
        text = line
    stripped = text.strip()
    if not stripped:
        return None
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError as exc:
        preview = stripped if len(stripped) <= 200 else stripped[:200] + "..."
        raise MalformedJSON("<line>", "", f"不是合法 JSON ({exc}): {preview!r}") from exc
    if not isinstance(payload, Mapping):
        raise MalformedJSON("<line>", "", f"顶层必须是 JSON 对象，收到 {type(payload).__name__}")
    return decode_frame(payload)


def encode_frame(frame: Frame) -> str:
    """编成单行 JSON（不含行尾换行）。"""
    try:
        return json.dumps(frame.to_json(), ensure_ascii=False, separators=(",", ":"))
    except TypeError as exc:
        raise FrameError(frame.TYPE, "", f"无法序列化: {exc}") from exc


def encode_line(frame: Frame) -> bytes:
    """编成可以直接写进管道的字节（UTF-8 + LF）。"""
    return (encode_frame(frame) + "\n").encode("utf-8")


def probe_protocol_version(payload: Mapping[str, Any]) -> int | None:
    """不完整解码，只把 ``protocol_version`` 捞出来。

    用途：版本不匹配时也要回一条说明，而完整的 ``from_json`` 会在
    版本字段本身缺失时先炸掉。
    """
    if not isinstance(payload, Mapping):
        return None
    value = payload.get("protocol_version")
    if not _is_int(value) or value < 0:
        return None
    return int(value)


def frames_to_lines(frames: Iterable[Frame]) -> list[str]:
    """调试/测试用：一批帧编成一批行。"""
    return [encode_frame(frame) for frame in frames]
