"""钉钉回调 JSON → IncomingMessage。

钉钉的报文形状与其它平台差别较大，这里集中处理，``adapter.py`` 不碰字段。

# 钉钉的三种报文

1. **明文回调**（配了「自定义关键词」或「加签」）
   ``{"msgtype":"text","text":{"content":"..."},"senderStaffId":"...",...}``

2. **加密回调**（配了「数据加密密钥」）
   ``{"encrypt":"<base64 密文>"}`` —— 解开后才是上面那个形状。

3. **机器人消息**（企业内部机器人）
   ``{"conversationId":"...","msgId":"...","text":{"content":"..."},...}``

这里只做 1 和 3 的字段映射；2 的解密在 ``adapter.py`` 里（需要密钥，
不是纯函数）。
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

from jarvis_adapter.message import IncomingMessage

__all__ = [
    "dedupe_key",
    "event_to_message",
    "extract_text",
    "is_group",
]

logger = logging.getLogger(__name__)

#: 钉钉的群会话类型：1 = 单聊，2 = 群聊。
CONVERSATION_DIRECT = "1"
CONVERSATION_GROUP = "2"


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def extract_text(payload: Mapping[str, Any]) -> str:
    """从各种 msgtype 里抽出纯文本。

    ``richText`` 的结构是 ``{"richText":[{"text":"..."},{"type":"..."}]}``，
    只取 ``text`` 项，其余（图片、@、链接）用占位符代替 —— 与其它适配器
    的处理保持一致：媒体交给 ``attachments``，正文里只留一个标记。
    """
    msgtype = _text(payload.get("msgtype")).lower()

    if msgtype == "text":
        block = payload.get("text")
        if isinstance(block, Mapping):
            return _text(block.get("content"))
        return ""

    if msgtype == "richtext":
        block = payload.get("richText") or payload.get("content")
        if isinstance(block, Mapping):
            block = block.get("richText")
        if not isinstance(block, list):
            return ""
        parts: list[str] = []
        for item in block:
            if not isinstance(item, Mapping):
                continue
            if "text" in item:
                parts.append(_text(item.get("text")))
            elif "type" in item:
                parts.append(f"[{_text(item.get('type'))}]")
        return "".join(parts).strip()

    # 其它类型（picture / audio / video / file）：正文留个标记，
    # 让模型知道「用户发了东西」而不是收到空串。
    if msgtype:
        return f"[{msgtype}]"
    return ""


def is_group(payload: Mapping[str, Any]) -> bool:
    """是不是群聊。"""
    ctype = _text(payload.get("conversationType"))
    if ctype:
        return ctype == CONVERSATION_GROUP
    # 新版机器人报文没有 conversationType，但有 conversationId 且不是单聊
    return bool(_text(payload.get("conversationId"))) and not _text(
        payload.get("senderStaffId")
    )


def dedupe_key(payload: Mapping[str, Any]) -> str:
    """算去重键。

    钉钉重投时 ``msgId`` 不变 —— 这是最可靠的键。
    没有 ``msgId`` 时退化成「发送者 + 时间 + 文本前 32 字」，
    足够挡住重复，又不会把两条正常消息误判成一条。
    """
    msg_id = _text(payload.get("msgId") or payload.get("MsgId"))
    if msg_id:
        return f"mid:{msg_id}"

    sender = _text(payload.get("senderStaffId") or payload.get("senderId"))
    create_at = _text(payload.get("createAt") or payload.get("CreateTime"))
    body = extract_text(payload)[:32]
    if sender or create_at:
        return f"alt:{sender}:{create_at}:{body}"
    return ""


def event_to_message(
    payload: Mapping[str, Any],
    *,
    command_prefix: str = "/",
    direct_only: bool = False,
) -> IncomingMessage | None:
    """一条钉钉回调 → 框架消息；不该处理的返回 ``None``。

    **不抛异常**：一条畸形报文不该把回调服务带崩。
    """
    if not isinstance(payload, Mapping):
        logger.warning("收到非映射回调（%s），已丢弃", type(payload).__name__)
        return None

    text = extract_text(payload)
    if not text:
        logger.debug("无法从 msgtype=%r 抽出文本，已丢弃", payload.get("msgtype"))
        return None

    group = is_group(payload)
    if direct_only and group:
        return None

    # 说话人。单聊用 senderStaffId，群聊可能只有 senderId。
    user_id = _text(payload.get("senderStaffId") or payload.get("senderId"))
    if not user_id:
        logger.warning("回调缺少 senderStaffId/senderId，已丢弃")
        return None

    # 会话 id：群聊用 conversationId，单聊用对方 user id。
    # 这样 session_id 在两种场景下都稳定。
    conversation_id = _text(payload.get("conversationId"))
    channel_id = conversation_id if group and conversation_id else user_id

    user_name = _text(payload.get("senderNick") or payload.get("senderNickName"))

    # 指令判断：钉钉群里 @ 机器人后文本可能带前导空格
    stripped = text.lstrip()
    is_command = stripped.startswith(command_prefix) if command_prefix else False

    # 时间戳：钉钉给的是毫秒
    timestamp_ms = 0
    raw_ts = payload.get("createAt") or payload.get("CreateTime")
    if raw_ts is not None:
        try:
            timestamp_ms = int(raw_ts)
        except (TypeError, ValueError):
            timestamp_ms = 0

    try:
        return IncomingMessage(
            platform="dingtalk",
            channel_id=channel_id,
            user_id=user_id,
            text=text,
            is_group=group,
            mentions_me=True,  # 钉钉只在 @ 机器人时才推回调
            is_command=is_command,
            user_name=user_name,
            message_id=_text(payload.get("msgId") or payload.get("MsgId")),
            timestamp_ms=timestamp_ms,
            raw=payload,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("构造 IncomingMessage 失败: %s", exc)
        return None
