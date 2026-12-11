"""飞书/Lark 事件 → :class:`~jarvis_adapter.message.IncomingMessage`。

**这是本插件唯一独有的语义逻辑**：框架管「要不要回 / 会话 id / 调 Jarvis /
分段」，只有「飞书的一条事件到底算不算一条消息、算谁说的」必须由飞书插件回答。

为什么单独成文件
----------------
它只依赖：一个已经解好密的 dict + 几个标量配置，没有任何网络/IO。
于是单测可以直接喂飞书文档里的报文，不用起服务、不用打桩。

飞书事件长什么样（``im.message.receive_v1``）
--------------------------------------------
::

    {
      "schema": "2.0",
      "header": {
        "event_id": "f5e1b2...",          # 去重键
        "event_type": "im.message.receive_v1",
        "create_time": "1700000000000",
        "token": "verification-token",     # 与 Encrypt Key 是两样东西
        "app_id": "cli_xxx",
        "tenant_key": "..."
      },
      "event": {
        "sender": {
          "sender_id": {"open_id": "ou_xxx", "union_id": "on_xxx", "user_id": "..."},
          "sender_type": "user",           # "user" | "app"
          "tenant_key": "..."
        },
        "message": {
          "message_id": "om_xxx",
          "chat_id": "oc_xxx",
          "chat_type": "p2p",              # "p2p" | "group"
          "message_type": "text",
          "content": "{\"text\":\"你好\"}",  # ← **JSON 字符串**，不是对象
          "mentions": [{"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "bot"}],
          "create_time": "1700000000000",
          "parent_id": "om_prev",
          "root_id": "om_root"
        }
      }
    }

三个**必须**照做的细节（漏一个就表现为「bot 不理人」）
----------------------------------------------------
1. ``event.message.content`` 是 **JSON 字符串**，必须二次 ``json.loads``。
   直接当 dict 取 ``["text"]`` 会 ``TypeError``，而异常在 handler 里被兜住
   之后只剩一行 WARNING，很容易被当成"飞书没推事件"。
2. ``event.sender.sender_type == "app"`` 的消息**必须丢掉**。机器人（包括
   我们自己）发的消息也会推事件；不丢的话，bot 回复 → 事件 → bot 又回复，
   一个自我放大的死循环。这是本文件里最重要的一条过滤。
3. ``chat_type == "group"`` 才算群。飞书的私聊 ``chat_type`` 是 ``p2p``，
   而 ``chat_id`` 两种都有——不能靠"有没有 chat_id"判断。

转换规则
--------
=========================  =====================================================
输入                        输出
=========================  =====================================================
``text``                    ``text`` 字段
``post``（富文本）           按段落拼成纯文本，``@`` 还原成人名，链接保留文字
``image``                   ``[图片]``
``file``                    ``[文件: 名]``
``audio``                   ``[语音]``
``media``                   ``[视频]``
``sticker``                 ``[表情]``
``share_chat``/``share_user`` ``[名片]``
``interactive``（卡片）       ``[卡片]``
其它未知类型                 ``[类型名]``
``sender_type == "app"``    ``None``
``chat_type == "p2p"``      ``is_group=False``
``chat_type == "group"``    ``is_group=True``
``channel_id``              ``chat_id``（**不是** chat_type，也不是 open_id）
``user_id``                 ``sender.sender_id.open_id``
``mentions_me``             被 @ 的 open_id 里有 ``bot_open_id``
``is_command``              ``text`` 以 ``command_prefix`` 开头（前缀会剥掉）
``message_id``              ``message.message_id``
``reply_to_id``             ``message.parent_id``（没有则 ``root_id``）
``timestamp_ms``            ``message.create_time``（本身就是毫秒字符串）
=========================  =====================================================
"""

from __future__ import annotations

import json
import logging
from typing import Any, Mapping

from jarvis_adapter.message import IncomingMessage, MemberRole

logger = logging.getLogger(__name__)

#: 本插件的平台名。与 ``plugin.toml`` 的 name、``LarkAdapter.name`` 三处一致。
PLATFORM = "lark"

#: 我们要处理的唯一事件类型。其它事件（进群、撤回、已读…）一律忽略。
MESSAGE_EVENT = "im.message.receive_v1"

#: URL 验证挑战的事件类型。飞书把它放在**顶层 type** 而不是 header 里。
URL_VERIFICATION_TYPE = "url_verification"

#: 非文本消息 → 文本占位符。模型看到 ``[图片]`` 就知道这里有个它看不见的东西。
MEDIA_PLACEHOLDERS: dict[str, str] = {
    "image": "[图片]",
    "audio": "[语音]",
    "media": "[视频]",
    "sticker": "[表情]",
    "share_chat": "[名片]",
    "share_user": "[名片]",
    "interactive": "[卡片]",
    "merge_forward": "[合并转发]",
    "todo": "[任务]",
    "vote": "[投票]",
    "location": "[位置]",
}


class LarkEventError(ValueError):
    """事件结构不对（不是 dict、缺 header/event 等）。"""


# --------------------------------------------------------------------------- #
# 信封层：URL 验证 / 事件 id / 事件类型
# --------------------------------------------------------------------------- #


def is_url_verification(payload: Mapping[str, Any]) -> bool:
    """这条请求是不是飞书配置回调地址时的「URL 验证挑战」。

    为什么必须单独判断：飞书后台点「保存」时会先发一次
    ``{"type":"url_verification","challenge":"..."}``，要求我们在**1 秒内**
    把 ``challenge`` 原样回过去。漏了这一步，后台配置**根本存不下去**，
    而飞书只显示「请求地址校验失败」，不给原因。
    """
    return str(payload.get("type", "") or "") == URL_VERIFICATION_TYPE


def challenge_of(payload: Mapping[str, Any]) -> str:
    """取 URL 验证的 ``challenge``。缺失时返回空串（由调用方决定怎么应答）。"""
    value = payload.get("challenge", "")
    return value if isinstance(value, str) else ""


def event_type_of(payload: Mapping[str, Any]) -> str:
    """取 ``header.event_type``。老版本 schema 是 ``schema=1.0``，字段在顶层
    ``event.type``——两种都认，免得升级时静默丢消息。"""
    header = payload.get("header")
    if isinstance(header, Mapping):
        value = header.get("event_type")
        if isinstance(value, str) and value:
            return value
    event = payload.get("event")
    if isinstance(event, Mapping):
        value = event.get("type")
        if isinstance(value, str):
            return value
    return ""


def event_id_of(payload: Mapping[str, Any]) -> str:
    """取 ``header.event_id``（去重键）。

    飞书在「没在 3 秒内收到 200」时会重推同一条事件，``event_id`` 不变。
    没有它就没法去重，同一条消息会被处理多次（用户看到 bot 重复回复）。
    """
    header = payload.get("header")
    if isinstance(header, Mapping):
        value = header.get("event_id")
        if isinstance(value, str):
            return value
    return ""


def header_token_of(payload: Mapping[str, Any]) -> str:
    """取 ``header.token``（Verification Token），用于应用级归属校验。"""
    header = payload.get("header")
    if isinstance(header, Mapping):
        value = header.get("token")
        if isinstance(value, str):
            return value
    return ""


# --------------------------------------------------------------------------- #
# 内容层：content 是 JSON 字符串
# --------------------------------------------------------------------------- #


def parse_content(raw: Any) -> dict[str, Any]:
    """把 ``message.content`` 解成 dict。

    飞书把它序列化成**字符串**（``"{\\"text\\":\\"你好\\"}"``），不是对象。
    这是本插件最容易踩的坑：写成 ``content["text"]`` 会拿到 ``TypeError``，
    而 TypeError 被 handler 兜住后只剩一行 WARNING。
    """
    if isinstance(raw, Mapping):
        # 少数网关/自建模拟器会直接给对象。容忍它，不额外报错。
        return dict(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise LarkEventError(f"message.content 不是合法 JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise LarkEventError(
                f"message.content 解析后不是对象，收到 {type(parsed).__name__}"
            )
        return parsed
    raise LarkEventError(
        f"message.content 类型非法：{type(raw).__name__}（应为 JSON 字符串）"
    )


def _post_plain_text(content: Mapping[str, Any]) -> str:
    """富文本（post）→ 纯文本。

    结构是「段落列表，每段是元素列表」::

        {"title": "标题", "content": [[{"tag":"text","text":"第一行"}], [...]]}

    为什么要还原 ``at`` 和 ``a``：富文本里 @ 是 ``{"tag":"at","user_name":"张三"}``，
    链接是 ``{"tag":"a","text":"官网","href":"..."}``。只取 ``text`` 标签会
    丢掉"谁被 @"和"链接指向哪"，模型就答不了"你刚才 @ 的是谁"。
    链接只保留可见文字（``href`` 对模型没意义，还特别长）。
    """
    # 少数情况下会带语言外壳（``{"zh_cn": {...}}``），先剥一层。
    body: Mapping[str, Any] = content
    for locale in ("zh_cn", "en_us", "ja_jp"):
        nested = body.get(locale)
        if isinstance(nested, Mapping):
            body = nested
            break

    lines: list[str] = []
    title = body.get("title")
    if isinstance(title, str) and title.strip():
        lines.append(title.strip())

    paragraphs = body.get("content")
    if not isinstance(paragraphs, list):
        return "\n".join(lines)

    for paragraph in paragraphs:
        if not isinstance(paragraph, list):
            continue
        pieces: list[str] = []
        for node in paragraph:
            if not isinstance(node, Mapping):
                continue
            tag = str(node.get("tag", "") or "")
            if tag == "at":
                name = node.get("user_name") or node.get("user_id") or ""
                pieces.append(f"@{name}" if name else "@")
            elif tag == "a":
                label = node.get("text") or node.get("href") or ""
                pieces.append(str(label))
            elif tag == "img":
                pieces.append("[图片]")
            elif tag == "media":
                pieces.append("[视频]")
            elif tag == "emotion":
                pieces.append("[表情]")
            elif tag == "code_block":
                code = node.get("text") or ""
                pieces.append(f"```\n{code}\n```")
            else:
                text = node.get("text")
                if isinstance(text, str):
                    pieces.append(text)
        line = "".join(pieces)
        if line.strip():
            lines.append(line)
    return "\n".join(lines)


def _file_placeholder(content: Mapping[str, Any]) -> str:
    """``file`` 消息 → ``[文件: 名]``。拿不到名字就退回 ``[文件]``。"""
    name = content.get("file_name") or content.get("file_key") or ""
    name = str(name).strip()
    return f"[文件: {name}]" if name else "[文件]"


def extract_text(message_type: str, content: Mapping[str, Any]) -> str:
    """按消息类型取正文。**不做"要不要丢"的判断**，那是 :func:`event_to_message` 的事。

    未知类型也返回 ``[类型名]``：让模型知道"这里有一条我看不懂的消息"，
    而不是静默丢弃造成"用户发了但 bot 没反应"。
    """
    kind = (message_type or "").lower()
    if kind == "text":
        value = content.get("text", "")
        return value if isinstance(value, str) else ""
    if kind == "post":
        return _post_plain_text(content)
    if kind == "file":
        return _file_placeholder(content)
    if kind in MEDIA_PLACEHOLDERS:
        return MEDIA_PLACEHOLDERS[kind]
    return f"[{kind or 'unknown'}]"


# --------------------------------------------------------------------------- #
# 消息层
# --------------------------------------------------------------------------- #


def _mentions_of(message: Mapping[str, Any]) -> tuple[list[Mapping[str, Any]], set[str]]:
    """取出 ``mentions`` 列表与被 @ 的 open_id 集合。

    飞书在正文里用 ``@_user_1`` 这样的**占位符**表示 @，真正的对象在
    ``mentions`` 里（``key`` / ``id.open_id`` / ``name``）。所以"谁被 @ 了"
    必须看数组，不能看正文——正文里只有占位符。
    """
    raw = message.get("mentions")
    if not isinstance(raw, list):
        return [], set()
    items: list[Mapping[str, Any]] = []
    ids: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        items.append(item)
        ident = item.get("id")
        if isinstance(ident, Mapping):
            open_id = ident.get("open_id")
            if isinstance(open_id, str) and open_id:
                ids.add(open_id)
    return items, ids


def _replace_mention_placeholders(text: str, mentions: list[Mapping[str, Any]]) -> str:
    """把正文里的 ``@_user_1`` 换成 ``@张三``。

    不换的话，模型看到的是 ``@_user_1 你好``——既不知道是谁，也没法在回复里
    自然称呼。飞书给的 ``name`` 就是当时显示的昵称，直接用。
    """
    for item in mentions:
        key = item.get("key")
        if not isinstance(key, str) or not key:
            continue
        name = item.get("name") or ""
        if not isinstance(name, str):
            name = ""
        text = text.replace(key, f"@{name}" if name else "@")
    return text


def _timestamp_ms(raw: Any) -> int:
    """``create_time`` → 毫秒。飞书给的就是**毫秒字符串**，不再乘 1000。

    非法值返回 0（插件没提供时间戳）。这里刻意不"猜"单位：把 1.7e12 当秒
    再乘 1000 会溢出成天文数字，把 1.7e9 当毫秒会得到 1970 年。
    """
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def event_to_message(
    payload: Mapping[str, Any],
    *,
    command_prefix: str = "/",
    bot_open_id: str = "",
    raw: Any = None,
) -> IncomingMessage | None:
    """一条飞书事件 → ``IncomingMessage``；不该处理的返回 ``None``。

    参数
    ----
    payload:
        已解密的完整事件体（含 ``header`` / ``event``）。
    command_prefix:
        指令前缀。空串表示不识别指令（``is_command`` 恒 False）。
    bot_open_id:
        本应用/机器人的 ``open_id``。用它判断 ``mentions_me``。空串时
        ``mentions_me`` 只能靠"有 @ 但不知道是不是我"——所以留空等于放弃
        群聊里被 @ 的识别（私聊不受影响）。
    raw:
        放进 ``IncomingMessage.raw`` 的东西。框架不看它。

    返回
    ----
    ``IncomingMessage`` 或 ``None``。**不抛异常**：一条畸形事件不该让回调
    服务崩掉——飞书会重推三次，每次都崩等于三次都失败。需要细节看 WARNING。
    """
    try:
        return _event_to_message_inner(
            payload,
            command_prefix=command_prefix,
            bot_open_id=bot_open_id,
            raw=raw,
        )
    except LarkEventError as exc:
        logger.warning("飞书事件解析失败，已丢弃: %s", exc)
        return None


def _event_to_message_inner(
    payload: Mapping[str, Any],
    *,
    command_prefix: str,
    bot_open_id: str,
    raw: Any,
) -> IncomingMessage | None:
    if not isinstance(payload, Mapping):
        raise LarkEventError(f"事件体不是对象，收到 {type(payload).__name__}")

    event = payload.get("event")
    if not isinstance(event, Mapping):
        raise LarkEventError("事件体缺少 event 对象")

    sender = event.get("sender")
    message = event.get("message")
    if not isinstance(sender, Mapping):
        raise LarkEventError("事件体缺少 event.sender")
    if not isinstance(message, Mapping):
        raise LarkEventError("事件体缺少 event.message")

    # 1. 机器人自己发的消息必须丢。见模块注释第 2 条：这是防死循环的关键。
    sender_type = str(sender.get("sender_type", "") or "").lower()
    if sender_type == "app":
        logger.debug("忽略应用（bot）自己发的消息 message_id=%s", message.get("message_id"))
        return None

    # 2. 发送者 open_id 是 user_id 的来源，缺了连 session_id 都拼不出来。
    sender_id = sender.get("sender_id")
    if not isinstance(sender_id, Mapping):
        logger.warning("事件缺少 sender.sender_id，已丢弃")
        return None
    user_id = str(sender_id.get("open_id", "") or "").strip()
    if not user_id:
        logger.warning("事件缺少 sender.sender_id.open_id，已丢弃")
        return None

    # 3. chat_id 是会话位置。私聊与群聊都有，缺了就没法回复。
    chat_id = str(message.get("chat_id", "") or "").strip()
    if not chat_id:
        logger.warning("事件缺少 message.chat_id，已丢弃")
        return None

    message_type = str(message.get("message_type", "") or "").lower()

    # 4. content 是 JSON 字符串（模块注释第 1 条）。
    content = parse_content(message.get("content"))

    mentions, mention_ids = _mentions_of(message)

    text = extract_text(message_type, content)
    text = _replace_mention_placeholders(text, mentions)

    if not text.strip():
        # 纯空白 / 空文本进 Router 也只会被判 EMPTY，早点挡掉，
        # 免得日志里出现一堆"收到空消息"。
        logger.debug("消息正文为空（type=%s），已丢弃", message_type or "?")
        return None

    prefix = command_prefix or ""
    is_command = bool(prefix) and text.startswith(prefix)
    if is_command:
        # 与 QQ/企微插件一致：指令前缀对模型没意义，去掉。
        text = text[len(prefix) :].lstrip()
        if not text:
            logger.debug("消息只有指令前缀，已丢弃")
            return None

    # 5. chat_type 才决定私聊/群（模块注释第 3 条）。
    chat_type = str(message.get("chat_type", "") or "").lower()
    is_group = chat_type == "group"

    # 6. 被 @ 的 open_id 里有我 → 点名。只对群有意义，私聊恒 False。
    mentions_me = bool(is_group and bot_open_id and bot_open_id in mention_ids)

    # 7. 引用：优先 parent_id（直接上一条），退回 root_id（话题根）。
    reply_to_id = str(message.get("parent_id", "") or "").strip()
    if not reply_to_id:
        reply_to_id = str(message.get("root_id", "") or "").strip()

    return IncomingMessage(
        platform=PLATFORM,
        channel_id=chat_id,
        user_id=user_id,
        text=text,
        is_group=is_group,
        mentions_me=mentions_me,
        is_command=is_command,
        # 飞书事件里**没有**发送人姓名（sender_id 只有 open_id/union_id/user_id）。
        # 要名字得再调一次 contact/v3/users/{open_id}，那是每条消息一次额外
        # 往返（还会吃通讯录权限）。留空，框架的 display_name 回落到 open_id。
        user_name="",
        message_id=str(message.get("message_id", "") or ""),
        reply_to_id=reply_to_id,
        raw=raw if raw is not None else payload,
        timestamp_ms=_timestamp_ms(message.get("create_time")),
        # 飞书事件里没有"群主/管理员"信息（要读群成员 API）。
        # 一对一里人人平等，所以恒 MEMBER —— 这是**确定事实**，不是"没拿到"。
        role=MemberRole.MEMBER,
        handle="",
        # sender_type 已经在上面挡掉了 "app"，走到这里的都是人。
        is_bot=False,
    )


__all__ = [
    "MEDIA_PLACEHOLDERS",
    "MESSAGE_EVENT",
    "PLATFORM",
    "URL_VERIFICATION_TYPE",
    "LarkEventError",
    "challenge_of",
    "event_id_of",
    "event_to_message",
    "event_type_of",
    "extract_text",
    "header_token_of",
    "is_url_verification",
    "parse_content",
]
