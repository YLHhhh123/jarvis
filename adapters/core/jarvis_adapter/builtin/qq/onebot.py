"""OneBot v11 线格式：消息段 ↔ 纯文本、事件分类、出站段构造。

**这里只有纯函数。** 不碰网络、不碰 bot 对象、不 import aiocqhttp。
理由：消息段解析是整个适配器最容易写错的地方（字段缺失、``at`` 段没有显示名、
``message`` 被实现方配成 CQ 码字符串），必须能脱离连接单测与回放。
本模块所有函数只接收 ``dict`` / ``list``。

设计取舍
--------
**1. 只认 ``message`` 数组，不解析 CQ 码字符串**

NapCat 要配 ``messageFormat: "array"``。万一被改成 ``string``，``message`` 会是
``"[CQ:at,qq=123] 你好"`` 这样的串——我们**不去解它**，而是记一条警告后整串当
纯文本。一套 CQ 码 unescape 逻辑带来的 bug 面远大于收益，改配置就能回来。

**2. ``at`` 段的显示名：统一用 ``@<qq号>``**

OneBot v11 标准里 ``at`` 段只有 ``qq``。某些实现（NapCat）会额外塞一个 ``name``，
但那是非标准扩展，不同版本行为不一致。为了让「同一条消息在不同 OneBot 实现下
转出同样的文本」，这里**有意忽略** ``name``，一律 ``@123456``。
代价：模型看到的是号不是人名；需要真名只能走 ``raw`` 自己查群成员列表（一次
额外的 API 往返，高峰期会放大延迟）。这是已知限制，写在 README 里。

**3. 图片不下载**

第一版不做多模态，只转 ``[图片]`` 占位。这样 Jarvis 侧永远拿不到外链，也就不会
因为拉图超时把整轮对话拖死。

**3.1 但媒体元信息要搬**（``media_attachments``）

占位符只解决「有个东西」。要让框架把语音转成文字，还得把 ``file_id`` /
``url`` / 时长这些结构化信息交上去。:func:`media_attachments` 就是干这个的：
**只搬字段，不下载**。下载属于框架（它有超时、大小限制、统一降级），
插件在读循环里下载会让一个慢 CDN 拖垮整个账号。

**4. 占位符表是「白名单 + 兜底」**

已知类型给固定占位符，未知类型给 ``[类型名]``——绝不静默丢掉一段。
丢段会让「用户明明发了图，模型说没看到」变成无法排查的问题。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

logger = logging.getLogger(__name__)

#: OneBot v11 消息段的标准形状：``{"type": "text", "data": {...}}``。
MessageSegment = Mapping[str, Any]

#: 消息事件的两类载体（讨论组 ``discuss`` 不在支持范围）。
MESSAGE_TYPE_GROUP = "group"
MESSAGE_TYPE_PRIVATE = "private"

#: ``post_type`` 取值。
POST_TYPE_MESSAGE = "message"

#: ``at`` 段里表示「全体成员」的特殊 qq 值（大小写都认）。
AT_ALL_TOKEN = "all"

#: ``@全体成员`` 的固定显示文本。
AT_ALL_TEXT = "@全体成员"

#: 只需占位、不保留内容的段类型 → 占位符。
#:
#: 表格对照设计文档的转换表；多出来的几个（dice/rps/poke/...）是 QQ 常见段，
#: 给个可读占位比给 ``[未知]`` 对模型更友好。
SEGMENT_PLACEHOLDERS: dict[str, str] = {
    "image": "[图片]",
    "face": "[表情]",
    "mface": "[表情]",
    "record": "[语音]",
    "video": "[视频]",
    "file": "[文件]",
    "forward": "[合并转发]",
    "node": "[合并转发]",
    "json": "[卡片]",
    "xml": "[卡片]",
    "markdown": "[卡片]",
    "music": "[音乐]",
    "dice": "[骰子]",
    "rps": "[猜拳]",
    "poke": "[戳一戳]",
    "shake": "[窗口抖动]",
    "contact": "[名片]",
    "location": "[位置]",
    "share": "[分享]",
    "light_app": "[小程序]",
}

#: 「不产生可见文本、只携带元信息」的段类型。
#: ``reply``（引用回复）是唯一一个：它的正文由被引用的那条消息决定，
#: 我们只把 id 记下来，不往正文里塞任何东西。
SEGMENT_REPLY = "reply"


# --------------------------------------------------------------------------- #
# 基础取值
# --------------------------------------------------------------------------- #


def id_str(value: Any) -> str:
    """把 OneBot 的 id 统一成字符串。

    OneBot 实现之间不一致：有的给 ``int``，有的给 ``str``，有的给
    ``12345.0``（JSON 浮点）。全部收敛成无小数点、无空白的字符串，
    否则 ``"12345" == "12345.0"`` 这种比较会在 ``self_id`` 判定上悄悄失败。
    """
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    return str(value).strip()


def segment_type(segment: Any) -> str:
    """取段的类型名；脏数据返回空串。"""
    if isinstance(segment, Mapping):
        raw = segment.get("type")
        if raw is not None:
            return str(raw)
    return ""


def segment_data(segment: Any) -> Mapping[str, Any]:
    """取段的 ``data``；脏数据返回空映射（后续 ``.get`` 全部安全）。"""
    if isinstance(segment, Mapping):
        data = segment.get("data")
        if isinstance(data, Mapping):
            return data
    return {}


def normalize_segments(message: Any) -> list[Any]:
    """把各种形态的 ``message`` 统一成列表。

    接受：

    - ``list`` / ``tuple``：正常情况（``messageFormat: "array"``）
    - ``None``：空列表
    - ``str``：记警告后当作单个 ``text`` 段（不解析 CQ 码，见模块注释）
    - 其它：转成字符串当文本，同样记警告

    返回的列表**可能含脏元素**（不是 dict）。下游 :func:`segment_type`
    会兜住，不让一条畸形段把整条消息丢掉。
    """
    if message is None:
        return []
    if isinstance(message, (list, tuple)):
        return list(message)
    if isinstance(message, str):
        if not message:
            return []
        if "[CQ:" in message:
            logger.warning(
                "message 是 CQ 码字符串而不是数组，请检查 OneBot 实现的 "
                "messageFormat 是否为 array；本条按纯文本整串处理（不解析 CQ 码）"
            )
        return [{"type": "text", "data": {"text": message}}]
    logger.warning("无法识别的 message 类型 %s，已转成文本处理", type(message).__name__)
    return [{"type": "text", "data": {"text": str(message)}}]


# --------------------------------------------------------------------------- #
# 消息段 → 纯文本
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ParsedText:
    """一条消息的解析结果。只描述「文本 + 三个标记 + 元信息」。"""

    text: str
    """拼好的纯文本（首尾已 strip）。可能为空（纯图片/纯表情）。"""

    mentions_me: bool = False
    """是否点名了机器人：``at`` 指向 self_id，或 ``at all``（全体也算点名）。"""

    at_all: bool = False
    """是否 @全体成员。单独留一个字段，方便插件做「@all 不响应」这类策略。"""

    reply_to_id: str = ""
    """被引用回复的消息 id；空表示不是回复。"""

    at_targets: tuple[str, ...] = ()
    """被 at 的其它用户 id（不含 self_id 与 all），按出现顺序去重前保留原序。"""

    segment_types: tuple[str, ...] = ()
    """出现过的段类型，排障用（「为什么这条被转成了空」一看就知道）。"""

    def is_empty(self) -> bool:
        return not self.text


def segments_to_text(
    segments: Sequence[Any],
    self_id: str = "",
) -> ParsedText:
    """消息段数组 → :class:`ParsedText`。

    ``self_id`` 空串时无法判断「at 的是不是自己」，``mentions_me`` 只会被
    ``at all`` 置真。这是有意的降级：宁可漏判一次 @，也不能因为拿不到
    self_id 就把所有 at 都当成点名（那会让 bot 在群里见 @ 就插嘴）。

    转换规则（与设计文档的表一致）::

        text           原文
        at             @<qq号>；qq == "all" → @全体成员
        reply          不产生文本，只记 reply_to_id
        image          [图片]
        face / mface   [表情]
        record         [语音]
        video          [视频]
        file           [文件]
        forward        [合并转发]
        json / xml     [卡片]
        其它           [类型名]

    段与段之间**不加分隔符**：OneBot 的 text 段自带空格，模型看到的应当和
    用户在客户端看到的尽量一致。
    """
    self_key = id_str(self_id)
    parts: list[str] = []
    mentions_me = False
    at_all = False
    reply_to_id = ""
    at_targets: list[str] = []
    types: list[str] = []

    for segment in segments:
        kind = segment_type(segment)
        data = segment_data(segment)
        if not kind:
            # 没有 type 的段不是任何一种内容：不是 dict（``"脏字符串"``、
            # ``None``）或 dict 里缺 type，都属于脏数据。丢弃并记 DEBUG。
            # 为什么不转成 ``[未知]``：那会给模型塞无意义的占位符，
            # 而且会把「解析出错」伪装成「用户发了个奇怪的东西」。
            logger.debug("跳过无 type 的消息段 %r", segment)
            continue
        types.append(kind)

        if kind == "text":
            raw = data.get("text")
            if raw is not None:
                parts.append(str(raw))
            continue

        if kind == "at":
            qq = id_str(data.get("qq"))
            if qq.lower() == AT_ALL_TOKEN:
                at_all = True
                # @全体成员 也算「点名了我」：群里 @all 的信息是发给所有人的，
                # bot 也是「所有人」之一。设计文档 3.2 的 mentions_me 明确包含它。
                mentions_me = True
                parts.append(AT_ALL_TEXT)
                continue
            if qq and self_key and qq == self_key:
                mentions_me = True
            elif qq:
                at_targets.append(qq)
            # 显示名统一用号：OneBot 标准不提供 at 名，见模块注释第 2 条。
            parts.append(f"@{qq or '未知'}")
            continue

        if kind == SEGMENT_REPLY:
            rid = data.get("id")
            if rid is not None:
                reply_to_id = id_str(rid)
            # 不产生文本：引用是元信息，正文由被引用的消息决定。
            continue

        placeholder = SEGMENT_PLACEHOLDERS.get(kind)
        if placeholder is None:
            placeholder = f"[{kind}]"
        parts.append(placeholder)

    return ParsedText(
        text="".join(parts).strip(),
        mentions_me=mentions_me,
        at_all=at_all,
        reply_to_id=reply_to_id,
        at_targets=tuple(at_targets),
        segment_types=tuple(types),
    )


def iter_text_segments(segments: Iterable[Any]) -> Iterable[str]:
    """只吐出 ``text`` 段的内容。调试与回放脚本用。"""
    for segment in segments:
        if segment_type(segment) == "text":
            text = segment_data(segment).get("text")
            if text is not None:
                yield str(text)


# --------------------------------------------------------------------------- #
# 发送者显示名
# --------------------------------------------------------------------------- #


def sender_display_name(
    sender: Any, user_id: str = "", *, is_group: bool = False
) -> str:
    """取发送者显示名。

    群里：``sender.card``（群名片）> ``sender.nickname``（全局昵称）> ``user_id``。
    群名片才是本人在这个群里的自称，两者不一致时优先群名片。
    私聊：``sender.nickname`` > ``user_id``（私聊没有群名片这回事）。

    最后回落到 ``user_id`` 而不是空串：名字可能重名、可能改，id 是唯一稳定锚点。
    """
    keys: tuple[str, ...]
    if is_group:
        keys = ("card", "nickname")
    else:
        keys = ("nickname",)

    if isinstance(sender, Mapping):
        for key in keys:
            value = sender.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()

    return id_str(user_id)


#: OneBot ``sender.role`` 的已知取值。NapCat 与 go-cqhttp 在这一项上一致。
ROLE_OWNER = "owner"
ROLE_ADMIN = "admin"
ROLE_MEMBER = "member"

#: 认得的角色值。除了这三个之外的值一律当「没给」。
KNOWN_ROLES: frozenset[str] = frozenset({ROLE_OWNER, ROLE_ADMIN, ROLE_MEMBER})


def sender_role(sender: Any) -> str:
    """取发送者的群角色**原始字符串**：``"owner"`` / ``"admin"`` /
    ``"member"``，拿不到返回空串。

    **为什么返回字符串而不是枚举**：本模块刻意不 import 框架的
    ``jarvis_adapter.message``（见模块头「只认 dict」），保持「纯 dict →
    纯标量」的零依赖，才能脱离框架单独跑差分测试。枚举映射放在
    ``convert.py`` 里做，那一层本来就已经依赖框架契约。

    **为什么私聊也要判**：OneBot 私聊事件的 ``sender`` 里通常没有
    ``role``（私聊没有「群角色」），于是返回空串 → 上层落 ``UNKNOWN``。
    这是对的：私聊里没有权限层级可言。

    **为什么大小写不敏感**：标准写小写，但中转实现可能给出 ``"Owner"``。
    值集合是封闭的三个词，``casefold`` 不会带来歧义。

    **未知值为什么返回空串而不是原样透传**：原样透传会让
    ``"administrator"`` / ``"管理"`` 这类同义词流到框架层，最终在
    ``MemberRole(...)`` 那里抛异常——一条脏数据把整条消息搞丢。
    认不出就当没给，是这里唯一安全的降级。
    """
    if not isinstance(sender, Mapping):
        return ""
    value = sender.get("role")
    if not isinstance(value, str):
        return ""
    token = value.strip().casefold()
    return token if token in KNOWN_ROLES else ""


# --------------------------------------------------------------------------- #
# 事件分类
# --------------------------------------------------------------------------- #


def post_type(event: Any) -> str:
    """事件的 ``post_type``；缺失或类型不对返回空串。"""
    if isinstance(event, Mapping):
        value = event.get("post_type")
        if value is not None:
            return str(value)
    return ""


def is_message_event(event: Any) -> bool:
    return post_type(event) == POST_TYPE_MESSAGE


def is_group_message(event: Any) -> bool:
    return is_message_event(event) and event.get("message_type") == MESSAGE_TYPE_GROUP


def is_private_message(event: Any) -> bool:
    return (
        is_message_event(event) and event.get("message_type") == MESSAGE_TYPE_PRIVATE
    )


def event_timestamp_ms(event: Any) -> int:
    """事件的毫秒时间戳。

    OneBot v11 的 ``time`` 是**秒**。少数实现直接给毫秒（13 位），
    用「大于 1e11 就当毫秒」区分——1e11 秒是公元 5138 年，不可能出现。
    拿不到就返回 0（``IncomingMessage.timestamp_ms`` 的约定）。
    """
    if not isinstance(event, Mapping):
        return 0
    raw = event.get("time")
    if raw is None:
        return 0
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 0
    if value <= 0:
        return 0
    return value if value >= 100_000_000_000 else value * 1000


def describe_event(event: Any) -> str:
    """一行事件摘要，**不含正文**。

    为什么不带正文：日志会被收集、转发、长期保留。聊天内容进日志是隐私问题，
    而且一条长消息能把一行 INFO 撑成几十行。排障需要的是「事件类型 + 谁 + 在哪」，
    正文长度可以在处理日志里单独打。
    """
    if not isinstance(event, Mapping):
        return f"<{type(event).__name__}>"

    ptype = post_type(event) or "?"
    detail = (
        event.get("message_type")
        or event.get("notice_type")
        or event.get("meta_event_type")
        or event.get("request_type")
        or "?"
    )
    sub = event.get("sub_type")
    where = (
        f"group={event.get('group_id')}"
        if event.get("message_type") == MESSAGE_TYPE_GROUP
        else f"user={event.get('user_id')}"
    )
    suffix = f".{sub}" if sub else ""
    return f"{ptype}.{detail}{suffix} {where} self_id={event.get('self_id')}"


# --------------------------------------------------------------------------- #
# 出站：文本 + 引用 → OneBot 消息段
# --------------------------------------------------------------------------- #


def build_message_segments(text: str, reply_to_id: str = "") -> list[dict[str, Any]]:
    """把一段回复文本构造成 OneBot 消息段数组。

    ``reply_to_id`` 非空时在最前面插一个 ``reply`` 段——OneBot 的引用回复
    就是「消息数组里第一个段是 reply」，顺序错了客户端不显示引用。

    为什么不直接把 text 当字符串传：``send_msg`` 接受字符串，但那个字符串会被
    对方当成 CQ 码解析。回复里只要出现 ``[CQ:...]`` 或 ``&`` 就会被转义破坏，
    而模型完全可能输出这种内容（比如它在解释 CQ 码）。用数组最稳。
    """
    segments: list[dict[str, Any]] = []
    reply_id = id_str(reply_to_id)
    if reply_id:
        segments.append({"type": "reply", "data": {"id": reply_id}})
    segments.append({"type": "text", "data": {"text": text}})
    return segments


def build_voice_segments(
    audio_base64: str, reply_to_id: str = ""
) -> list[dict[str, Any]]:
    """把一段语音构造成 OneBot 消息段数组（``record`` 段）。

    OneBot v11 的 ``record`` 段接受三种 ``data`` 形态：

    1. ``file=`` 一个可访问的 URL 或本地路径（NapCat 会自己取）
    2. ``file=`` **base64://<编码>** ——自包含，不依赖任何外部可达地址
    3. 直接给原始字节流（需要走上传接口先换 file_id）

    这里用 2：框架拿到的是 Jarvis 合成的字节，没有地方托管它，而 base64
    是唯一「不落地、不上传第三方」的路径。代价是体积膨胀 33%（OneBot
    的 action 消息体会变大），对一条几十 KB 的语音可以接受。

    ``reply_to_id`` 与文本消息同规则：``reply`` 段必须在数组最前面。

    参数
    ----
    audio_base64:
        **已经 base64 编码好**的音频。为什么不让本函数自己编码：编码后的串
        长度是判断「这条会不会超平台消息体上限」的依据，调用方需要先知道它。
    """
    segments: list[dict[str, Any]] = []
    reply_id = id_str(reply_to_id)
    if reply_id:
        segments.append({"type": "reply", "data": {"id": reply_id}})
    segments.append(
        {"type": "record", "data": {"file": f"base64://{audio_base64}"}}
    )
    return segments


# --------------------------------------------------------------------------- #
# 入站：媒体段 → MediaAttachment
# --------------------------------------------------------------------------- #

#: OneBot 段类型 → (kind, 默认 MIME)。只列**能作为附件**的那几种。
#:
#: 为什么 ``record`` 默认 MIME 是 ``audio/silk``：QQ 的原生语音就是 SILK v3，
#: 而 OneBot 各实现（NapCat / LLOneBot / go-cqhttp）给的 ``record`` 段绝大多数
#: 是 SILK 原始流。填对 MIME 有两个好处：上游能据此选解码器；我们自己排障时
#: 一眼能看出「这是 SILK，转不了是因为没有解码器」而不是「格式未知」。
#:
#: ``image`` 的 MIME 给空：图片格式太多（jpg/png/gif/webp），OneBot 的
#: ``image`` 段通常带 ``file`` 名，扩展名比默认值准。
_MEDIA_SEGMENT_KINDS: dict[str, tuple[str, str]] = {
    "record": ("audio", "audio/silk"),
    "image": ("image", ""),
    "video": ("video", ""),
    "file": ("file", ""),
}

#: 附件里 ``size`` / ``duration`` 字段的候选键名。
#:
#: OneBot v11 标准只规定 ``file`` / ``url``，其余全是实现方扩展：
#: NapCat 用 ``file_size`` / ``duration``，go-cqhttp 用 ``size``，
#: 有的版本把大小塞进 ``file`` 的查询串。这里按优先级试，取第一个能解析的。
_SIZE_KEYS = ("file_size", "size", "filesize")
_DURATION_KEYS = ("duration", "length", "time")


def _first_int(data: Mapping[str, Any], keys: Iterable[str]) -> int:
    """从 ``data`` 里按 ``keys`` 顺序取第一个能转成非负整数的值。"""
    for key in keys:
        raw = data.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            value = int(float(raw))
        except (TypeError, ValueError):
            continue
        if value >= 0:
            return value
    return 0


def media_attachments(segments: Sequence[Any]) -> tuple[Any, ...]:
    """从消息段里抽出媒体附件元信息。**不下载任何东西**。

    返回 ``tuple[MediaAttachment, ...]``，顺序与消息里的出现顺序一致。

    为什么用 ``tuple``：消息是只读事实，附件列表也不该能被就地改。

    为什么导出的类型是 ``Any`` 而不是 ``tuple[MediaAttachment, ...]``：
    ``MediaAttachment`` 在框架不可用时不存在（``convert.py`` 有兜底结构），
    这里只负责产出**形状正确**的对象，由 ``convert.py`` 决定用哪个类去接。
    实际返回的是 ``convert.py`` 传进来的构造器产出的实例。
    """
    out: list[Any] = []
    factory = _attachment_factory()
    for segment in segments:
        kind_info = _MEDIA_SEGMENT_KINDS.get(segment_type(segment))
        if kind_info is None:
            continue
        kind, default_mime = kind_info
        data = segment_data(segment)

        # ``file`` 在 OneBot 里既可能是 file_id（NapCat 的 ``ABCDEF.jpg``），
        # 也可能是一个 URL，还可能是本地路径。区分方式：看 ``url`` 字段存在与否，
        # 以及 ``file`` 本身是不是以 http(s) 开头。
        raw_file = data.get("file")
        file_str = "" if raw_file is None else str(raw_file).strip()
        raw_url = data.get("url")
        url = "" if raw_url is None else str(raw_url).strip()

        key = ""
        filename = ""
        if file_str.startswith(("http://", "https://")):
            # ``file`` 本身就是直链（部分实现对图片这么做）
            url = url or file_str
        elif file_str:
            # 其余一律当平台侧 id：可能是 ``xxx.amr`` 这样的「id 带扩展名」，
            # 也可能就是纯 id。key 都存下来，filename 只在有扩展名时填。
            key = file_str
            if "." in file_str.rsplit("/", 1)[-1]:
                filename = file_str.rsplit("/", 1)[-1]

        # 没有 file_id 形状的文件名时，从 URL 里捞一个：转写接口靠扩展名
        # 判断容器格式，能给就比让它猜强。query 与 fragment 必须切掉，
        # 否则会得到 ``a.jpg?sign=xxx`` 这种「扩展名带签名」的怪名字。
        if not filename and url:
            tail = url.split("?", 1)[0].split("#", 1)[0].rsplit("/", 1)[-1]
            if "." in tail:
                filename = tail

        content_type = default_mime
        if not content_type and filename:
            content_type = mime_for_image_filename(filename)

        out.append(
            factory(
                kind=kind,
                url=url,
                key=key,
                filename=filename,
                content_type=content_type,
                size=_first_int(data, _SIZE_KEYS),
                duration_ms=_first_int(data, _DURATION_KEYS),
            )
        )
    return tuple(out)


def mime_for_image_filename(filename: str) -> str:
    """按扩展名给图片一个 MIME。认不出返回空串（让上游自己嗅探）。"""
    ext = ""
    if "." in filename:
        ext = filename.rsplit(".", 1)[1].strip().lower()
    return {
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "png": "image/png",
        "gif": "image/gif",
        "webp": "image/webp",
        "bmp": "image/bmp",
    }.get(ext, "")


def _attachment_factory() -> Any:
    """拿 ``MediaAttachment`` 的构造器。

    延迟导入而不是模块顶部导入：``onebot.py`` 的设计约束是「不 import
    jarvis_adapter 的任何东西」（它要能脱离框架单测）。这里只在**真的**要
    造附件时才去拿，且拿不到就用一个本地的最小替身——这样纯函数测试
    依然能跑。
    """
    try:
        from jarvis_adapter.message import MediaAttachment

        return MediaAttachment
    except Exception:  # pragma: no cover - 只在框架不可用时触发
        from dataclasses import dataclass

        @dataclass(frozen=True, slots=True)
        class _FallbackAttachment:  # type: ignore[no-redef]
            kind: str
            url: str = ""
            data: bytes = b""
            content_type: str = ""
            filename: str = ""
            key: str = ""
            duration_ms: int = 0
            size: int = 0

        return _FallbackAttachment


__all__ = [
    "AT_ALL_TEXT",
    "AT_ALL_TOKEN",
    "KNOWN_ROLES",
    "MESSAGE_TYPE_GROUP",
    "MESSAGE_TYPE_PRIVATE",
    "POST_TYPE_MESSAGE",
    "ROLE_ADMIN",
    "ROLE_MEMBER",
    "ROLE_OWNER",
    "MessageSegment",
    "ParsedText",
    "SEGMENT_PLACEHOLDERS",
    "SEGMENT_REPLY",
    "build_message_segments",
    "build_voice_segments",
    "describe_event",
    "event_timestamp_ms",
    "id_str",
    "is_group_message",
    "is_message_event",
    "is_private_message",
    "iter_text_segments",
    "media_attachments",
    "mime_for_image_filename",
    "normalize_segments",
    "post_type",
    "segment_data",
    "segment_type",
    "segments_to_text",
    "sender_display_name",
    "sender_role",
]
