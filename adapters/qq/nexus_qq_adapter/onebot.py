"""OneBot v11 事件解析：把 ``aiocqhttp`` 的 Event / 消息段数组转成纯文本。

设计取舍
--------
1. **这里只做纯函数，不碰网络也不碰 bot 对象。** 解析逻辑是整个适配器最容易写错
   的地方（字段缺失、at 段没有 name、图片段没有 url），必须能脱离连接单测。
   所有函数只接收 ``dict`` / ``list``，因此 ``tests/test_onebot.py`` 可以全离线跑。

2. **只认 ``message`` 数组，不解析 CQ 码字符串。** NapCat 配的是
   ``messageFormat: "array"``。如果有人把它改成 ``string``，``raw_message`` 里会是
   ``[CQ:at,qq=123]`` 这种串——我们不会去解它，而是记一条警告。理由：一套
   CQ 码 unescape 逻辑带来的 bug 面远大于收益，而且改配置就能回到 array。

3. **图片不下载。** 第一版不做多模态，只转成 ``[图片]`` 占位。这样 Jarvis 侧
   永远拿不到外链，也就不会因为拉图超时而把整轮对话拖死。

4. **at 段的显示名**：OneBot v11 的 at 段标准字段只有 ``qq``，但 NapCat 会额外
   带 ``name``。有 name 就用 ``@name``，没有就退化成 ``@qq号``——不猜、不查群成员
   列表（那是一次额外的 API 往返，会在高峰期放大延迟）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

logger = logging.getLogger(__name__)

# OneBot 事件里 message 段的标准形状
MessageSegment = Mapping[str, Any]


# --------------------------------------------------------------------------- #
# 消息段 → 纯文本
# --------------------------------------------------------------------------- #

#: 只做占位、不保留内容的段类型 -> 占位符
_PLACEHOLDERS: dict[str, str] = {
    "image": "[图片]",
    "mface": "[表情]",
    "face": "[表情]",
    "record": "[语音]",
    "video": "[视频]",
    "file": "[文件]",
    "json": "[卡片]",
    "xml": "[卡片]",
    "markdown": "[卡片]",
    "forward": "[合并转发]",
    "node": "[合并转发]",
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


@dataclass(slots=True)
class ParsedMessage:
    """一条消息解析后的全部可用信息。"""

    text: str
    """转好的纯文本（已 strip）。"""

    at_self: bool = False
    """消息里是否有 at 段指向机器人自己。"""

    at_all: bool = False
    """消息里是否 @全体成员。"""

    replied_message_id: str | None = None
    """被回复（quote）的消息 id，用于将来的上下文拼接。"""

    at_user_ids: tuple[str, ...] = ()
    """消息里被 at 的其他用户 id（排除 self 和 all）。"""

    segment_types: tuple[str, ...] = ()
    """出现过的段类型，便于排查「为什么这条被转成了空」."""

    def is_empty(self) -> bool:
        return not self.text.strip()


def normalize_segments(message: Any) -> list[MessageSegment]:
    """把各种形态的 ``message`` 统一成 ``list[dict]``。

    接受：
      - ``list``（正常情况，messageFormat=array）
      - ``None`` / ``""`` → 空列表
      - ``str`` → 记一条警告后当作纯文本单段（不做 CQ 码解析）
      - 带 ``.data`` 的对象（aiocqhttp 的 ``Message`` 是 list 子类，走 list 分支）

    返回的段可能不是 dict（脏数据），调用方 ``_segment_type`` 会兜住。
    """
    if message is None:
        return []
    if isinstance(message, str):
        if not message:
            return []
        if "[CQ:" in message:
            # 明确不解析 CQ 码：说明 NapCat 配错了 messageFormat
            logger.warning(
                "收到的 message 是 CQ 码字符串而非数组，请检查 NapCat "
                "onebot.json 的 messageFormat 是否为 array；本条按纯文本处理"
            )
        return [{"type": "text", "data": {"text": message}}]
    if isinstance(message, (list, tuple)):
        return list(message)
    # 兜底：无法识别的类型，转成字符串当文本
    logger.warning("无法识别的 message 类型: %r", type(message))
    return [{"type": "text", "data": {"text": str(message)}}]


def _segment_type(seg: Any) -> str:
    if isinstance(seg, Mapping):
        t = seg.get("type")
        return str(t) if t is not None else ""
    return ""


def _segment_data(seg: Any) -> Mapping[str, Any]:
    if isinstance(seg, Mapping):
        data = seg.get("data")
        if isinstance(data, Mapping):
            return data
    return {}


def segments_to_text(
    segments: Sequence[Any],
    self_id: int | str | None = None,
) -> ParsedMessage:
    """把消息段数组转成纯文本，同时抽取 at / reply 元信息。

    ``self_id`` 用来判断「是否被艾特」。传 ``None`` 时 ``at_self`` 恒为 False。
    """
    self_str = str(self_id) if self_id is not None else None
    parts: list[str] = []
    at_self = False
    at_all = False
    replied: str | None = None
    at_ids: list[str] = []
    types: list[str] = []

    for seg in segments:
        seg_type = _segment_type(seg)
        data = _segment_data(seg)
        if seg_type:
            types.append(seg_type)

        if seg_type == "text":
            raw = data.get("text")
            if raw is not None:
                parts.append(str(raw))
            continue

        if seg_type == "at":
            qq = data.get("qq")
            qq_str = str(qq) if qq is not None else ""
            if qq_str.lower() == "all":
                at_all = True
                parts.append("@全体成员")
                continue
            if self_str is not None and qq_str == self_str:
                at_self = True
            elif qq_str:
                at_ids.append(qq_str)
            # 用 at 段自带的 name（NapCat 会带），没有就退化成 @qq
            name = data.get("name")
            display = str(name) if name else (qq_str or "未知")
            parts.append(f"@{display}")
            continue

        if seg_type == "reply":
            rid = data.get("id")
            if rid is not None:
                replied = str(rid)
            # reply 段不产生可见文本：它是元数据，正文由引用内容决定
            continue

        # 其余已知类型给占位符，未知类型给 [类型名]
        placeholder = _PLACEHOLDERS.get(seg_type)
        if placeholder is None:
            placeholder = f"[{seg_type or '未知'}]"
        parts.append(placeholder)

    return ParsedMessage(
        text="".join(parts).strip(),
        at_self=at_self,
        at_all=at_all,
        replied_message_id=replied,
        at_user_ids=tuple(at_ids),
        segment_types=tuple(types),
    )


# --------------------------------------------------------------------------- #
# 发送者显示名
# --------------------------------------------------------------------------- #


def sender_display_name(sender: Any, user_id: int | str | None = None) -> str:
    """取发送者显示名：群名片 > 昵称 > QQ 号。

    群里 ``card`` 才是本人希望的称呼，``nickname`` 是他自己起的全局昵称，
    两者不一致时用 ``card``。都用不上才退化成 QQ 号——这样至少有唯一性。
    """
    if isinstance(sender, Mapping):
        for key in ("card", "nickname"):
            value = sender.get(key)
            if value:
                return str(value)
    if user_id is not None:
        return str(user_id)
    return "未知用户"


def format_group_line(display_name: str, user_id: int | str, text: str) -> str:
    """群聊正文加发言者前缀：``[张三(10001)] 你好``。

    为什么必须在正文里带发言者：Jarvis 只拿到一个 ``session_id``（整群共享），
    它没有办法反查「这句话是谁说的」。前缀是唯一让模型知道「张三在跟李四
    争论」的信息来源。私聊不需要这个前缀（本来就是一对一的记忆）。
    """
    return f"[{display_name}({user_id})] {text}"


# --------------------------------------------------------------------------- #
# 事件分类
# --------------------------------------------------------------------------- #

#: 我们完全忽略、但要留痕的事件类型（便于排障，不产生回复）
LOG_ONLY_POST_TYPES = frozenset({"notice", "request", "meta_event"})


def post_type(event: Mapping[str, Any]) -> str:
    """事件的 ``post_type``；缺失时返回空串。"""
    value = event.get("post_type")
    return str(value) if value is not None else ""


def is_message_event(event: Mapping[str, Any]) -> bool:
    return post_type(event) == "message"


def is_group_message(event: Mapping[str, Any]) -> bool:
    return post_type(event) == "message" and event.get("message_type") == "group"


def is_private_message(event: Mapping[str, Any]) -> bool:
    return post_type(event) == "message" and event.get("message_type") == "private"


def describe_event(event: Mapping[str, Any]) -> str:
    """给日志用的一行事件摘要。不放正文，避免把聊天内容写进日志文件。"""
    ptype = post_type(event)
    detail = event.get("message_type") or event.get("notice_type") or event.get(
        "meta_event_type"
    ) or event.get("request_type") or "?"
    sub = event.get("sub_type") or ""
    self_id = event.get("self_id")
    if ptype == "message":
        where = (
            f"group={event.get('group_id')}"
            if event.get("message_type") == "group"
            else f"user={event.get('user_id')}"
        )
        base = f"message.{detail}{'.' + str(sub) if sub else ''} {where}"
    elif ptype == "notice":
        base = (
            f"notice.{detail} group={event.get('group_id')} "
            f"user={event.get('user_id')}"
        )
    elif ptype == "meta_event":
        base = f"meta_event.{detail}"
        if detail == "heartbeat":
            base += f" status={event.get('status')!r}"
    else:
        base = f"{ptype}.{detail}"
    return f"{base} self_id={self_id}"


def iter_text_segments(segments: Iterable[Any]) -> Iterable[str]:
    """只吐出 text 段的内容，调试用。"""
    for seg in segments:
        if _segment_type(seg) == "text":
            text = _segment_data(seg).get("text")
            if text is not None:
                yield str(text)
