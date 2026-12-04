"""Telegram ``Update`` → :class:`~jarvis_adapter.message.IncomingMessage`。

**这是本插件唯一真正独有的语义逻辑。** 框架负责「要不要回 / 会话 id / 调 Jarvis /
分段」，插件只管把 Telegram 的 Update 翻译成框架认识的一条消息。

为什么要单独成文件
------------------
它只依赖 dict，不碰网络、不碰 aiohttp，因此可以离线单测与回放历史 Update。
``adapter.py`` 里只剩下「连接 + 收发」，语义错误全部收敛在这一个文件里。

Telegram 特有的六个坑（每个都在下面有对应实现与注释）
-----------------------------------------------------
1. **``chat.type`` 有四种**：``private`` / ``group`` / ``supergroup`` / ``channel``。
   只有 ``private`` 不是群。
2. **论坛话题（Forum Topic）**：超级群开了话题后，每条消息带
   ``message_thread_id``。如果 ``channel_id`` 只用 ``chat.id``，同一个群里
   **所有话题会共享一份会话历史**——用户在新话题里问「刚才说的那个」，
   bot 会拿另一个话题的上下文回答，而且「清空会话」会把所有话题一起清掉。
   处理方式见 :func:`channel_of`。
3. **``entities`` 的 ``offset``/``length`` 是 UTF-16 码元**，不是 Python 字符。
   一条带 emoji 的消息会把偏移整体推后 1，直接切 Python 字符串会切错。
   处理方式见 :func:`slice_utf16`。
4. **群里 @ bot 的另一种方式**：用户点「回复」而不是 @。Telegram 的移动端
   交互尤其如此。所以 ``reply_to_message.from.id == bot_id`` 也算点名。
5. **群里指令是 ``/cmd@botusername``**：同一个群可能有多个 bot，带 ``@`` 的
   指令只给那一个。别的 bot 的指令必须丢掉，且自己的要把 ``@botusername``
   从正文里剥掉，否则模型会看到 ``/cmd@mybot 参数`` 这种脏输入。
6. **``from`` 可能不存在**：频道（``channel``）里的帖子默认没有 ``from``，
   只有开了署名才有。发言者要从 ``sender_chat`` 兜底，否则整条消息会被丢。

过滤规则（哪条消息不交给框架）
------------------------------
- 没有 ``message`` 字段（``edited_message`` / ``callback_query`` /
  ``channel_post`` / ``my_chat_member`` …）→ ``None``
- ``from.is_bot == True`` → ``None``（**防循环**：两个 bot 互 @ 会无限对话）
- ``from.id == bot_id`` → ``None``（自己发的，最后一道保险）
- 缺 ``chat.id`` 或说话人 id → ``None``（拼不出 session，交给框架只会炸）
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

try:  # 框架的正式契约
    from jarvis_adapter.message import IncomingMessage, MemberRole
except Exception:  # pragma: no cover - 只在框架不可用时触发
    from dataclasses import dataclass, field
    from enum import Enum

    logging.getLogger(__name__).warning(
        "无法导入 jarvis_adapter.message.IncomingMessage，convert 使用内置兜底结构；"
        "仅在脱离框架做纯函数测试时允许出现"
    )

    class MemberRole(str, Enum):  # type: ignore[no-redef]
        """兜底枚举：与框架的 MemberRole 取值一致，仅用于离线测试。"""

        OWNER = "owner"
        ADMIN = "admin"
        MEMBER = "member"
        GUEST = "guest"
        BOT = "bot"
        UNKNOWN = "unknown"

    @dataclass(frozen=True, slots=True)
    class IncomingMessage:  # type: ignore[no-redef]
        """兜底结构：字段与框架的 ``IncomingMessage`` 一致，仅用于离线测试。"""

        platform: str
        channel_id: str
        user_id: str
        text: str
        is_group: bool = False
        mentions_me: bool = False
        is_command: bool = False
        user_name: str = ""
        message_id: str = ""
        reply_to_id: str = ""
        raw: Any = field(default=None, repr=False)
        timestamp_ms: int = 0
        role: MemberRole = MemberRole.UNKNOWN
        handle: str = ""
        is_bot: bool = False


logger = logging.getLogger(__name__)

#: 本插件的平台名，与 ``plugin.toml`` 的 name、``TelegramAdapter.name`` 三处一致。
PLATFORM = "telegram"

#: ``chat.type`` 的取值。
CHAT_PRIVATE = "private"
CHAT_GROUP = "group"
CHAT_SUPERGROUP = "supergroup"
CHAT_CHANNEL = "channel"

#: 算「群 / 频道」的 chat.type。``private`` 之外都算群。
GROUP_CHAT_TYPES = frozenset({CHAT_GROUP, CHAT_SUPERGROUP, CHAT_CHANNEL})

#: 媒体的占位符顺序。
#:
#: 为什么固定顺序而不是按 dict 的键序：Telegram 返回的 JSON 键序不保证稳定，
#: 同一条消息在两次解析里可能给出「[图片] [文件]」和「[文件] [图片]」。
#: 同一份输入必须转出同一份文本，否则回放/对比测试会莫名其妙地不稳定。
MEDIA_ORDER: tuple[str, ...] = (
    "photo",
    "video",
    "video_note",
    "audio",
    "voice",
    "sticker",
    "animation",
    "document",
    "location",
    "venue",
    "contact",
    "poll",
    "dice",
)

#: 既不是正文、也不是媒体、也不该变成占位符的键。
#:
#: 这里的每一项都意味着「Telegram 有这个字段，但把它渲染成 ``[字段名]``
#: 只会给模型塞噪音」。特别注意**服务消息**（``new_chat_members`` 之类）：
#: 它们也带 ``message``，如果不忽略，私聊里出现一条入群系统消息就会让 bot
#: 对着系统消息回一句话。
IGNORED_KEYS = frozenset(
    {
        # -- 元信息 --
        "message_id",
        "message_thread_id",
        "is_topic_message",
        "from",
        "sender_chat",
        "sender_boost_count",
        "sender_business_bot",
        "chat",
        "date",
        "edit_date",
        "media_group_id",
        "author_signature",
        "business_connection_id",
        "is_automatic_forward",
        "is_paid_post",
        "paid_star_count",
        "has_protected_content",
        "has_media_spoiler",
        "show_caption_above_media",
        "link_preview_options",
        "effect_id",
        "via_bot",
        # -- 已经单独处理的正文 --
        "text",
        "caption",
        "entities",
        "caption_entities",
        # -- 引用 / 转发来源 --
        "reply_to_message",
        "external_reply",
        "quote",
        "forward_origin",
        "forward_from",
        "forward_from_chat",
        "forward_from_message_id",
        "forward_signature",
        "forward_sender_name",
        "forward_date",
        # -- 服务消息（不产生回复） --
        "new_chat_members",
        "left_chat_member",
        "new_chat_title",
        "new_chat_photo",
        "delete_chat_photo",
        "group_chat_created",
        "supergroup_chat_created",
        "channel_chat_created",
        "message_auto_delete_timer_changed",
        "migrate_to_chat_id",
        "migrate_from_chat_id",
        "pinned_message",
        "connected_website",
        "write_access_allowed",
        "passport_data",
        "proximity_alert_triggered",
        "boost_added",
        "chat_background_set",
        "checklist_tasks_done",
        "checklist_tasks_added",
        "forum_topic_created",
        "forum_topic_edited",
        "forum_topic_closed",
        "forum_topic_reopened",
        "general_forum_topic_hidden",
        "general_forum_topic_unhidden",
        "video_chat_scheduled",
        "video_chat_started",
        "video_chat_ended",
        "video_chat_participants_invited",
        "web_app_data",
        "successful_payment",
        "refunded_payment",
        "users_shared",
        "chat_shared",
        "gift",
        "unique_gift",
        "story",
        "giveaway",
        "giveaway_created",
        "giveaway_winners",
        "giveaway_completed",
        "invoice",
        "direct_messages_topic",
    }
)

#: 话题消息的 ``channel_id`` 分隔符。
#:
#: 用 ``:`` 与框架 session_id 的分隔符一致，且 Telegram 的 chat_id 是整数，
#: 天然不含 ``:``，所以在 ``send()`` 里反向拆得开（见 :func:`parse_channel_id`）。
TOPIC_SEP = ":"


# --------------------------------------------------------------------------- #
# 基础取值
# --------------------------------------------------------------------------- #


def id_str(value: Any) -> str:
    """把 Telegram 的 id 统一成字符串，**保留负号**。

    Telegram 的 ``chat.id`` 是负数：群与超级群都是负的（超级群 ``-100`` 开头），
    频道的 ``chat.id`` 也是负的。任何「转成 int 再去掉符号」的处理都会把
    不同的群映射到同一个正数 id，症状是「两个群共享会话历史」——
    比崩溃难查得多。所以这里只做「去掉浮点尾巴和空白」，符号原样保留。

    为什么还处理 float：某些中转/自建 Bot API server 会把大整数序列化成
    ``-1001234567890.0``（JSON 浮点），直接 ``str()`` 会得到带 ``.0`` 的串，
    与配置里写的 ``-1001234567890`` 对不上。
    """
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    return str(value).strip()


def utf16_len(text: str) -> int:
    """``text`` 的 UTF-16 码元长度——Telegram 的 ``entity.offset`` 用的单位。"""
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in text)


def slice_utf16(text: str, offset: int, length: int) -> str:
    """按 UTF-16 码元取子串，与 Telegram ``entity`` 的 offset/length 对齐。

    **为什么不能用 ``text[offset:offset + length]``**

    Telegram 的 offset/length 定义在 UTF-16 码元上。BMP 内的字符（中文、日文、
    大多数字母）一个码元对应一个 Python 字符，看起来一样；但只要出现一个
    代理对字符（emoji、部分生僻汉字），后面所有偏移就整体多出 1。
    一条 ``😀 /cmd`` 在 Python 里 ``text[0:4]`` 会切出 ``"😀 /c"``，
    拿去和 ``"/cmd"`` 比永远不相等——而且只在「有人发了 emoji」时复现。

    实现：逐字符累加宽度，超过就停。字符串都很短（一条消息几百字符），
    没有必要预先建索引表。
    """
    if offset < 0 or length <= 0:
        return ""
    target_end = offset + length
    acc = 0
    started = False
    picked: list[str] = []
    for ch in text:
        width = 2 if ord(ch) > 0xFFFF else 1
        next_acc = acc + width
        if not started and next_acc > offset:
            started = True
        if started:
            picked.append(ch)
            # 跨边界的代理对整字纳入：切半个 emoji 比多带一个字符更糟。
            if next_acc >= target_end:
                break
        acc = next_acc
    return "".join(picked)


def split_at_utf16(text: str, units: int) -> tuple[str, str]:
    """按 UTF-16 码元数把 ``text`` 切成 ``(前 units 个码元, 剩余)``。

    剥 ``/cmd@bot`` 的 ``@bot`` 时需要「保留位置、只换内容」，
    所以不能直接用 :func:`slice_utf16` 取子串再拼——那样会把单位搞混。
    """
    if units <= 0:
        return "", text
    acc = 0
    for idx, ch in enumerate(text):
        acc += 2 if ord(ch) > 0xFFFF else 1
        if acc == units:
            return text[: idx + 1], text[idx + 1 :]
        if acc > units:
            return text[:idx], text[idx:]
    return text, ""


def clean_text(value: Any) -> str:
    """取一个可选字符串字段并 strip；非字符串 / 空 → 空串。"""
    if isinstance(value, str):
        return value.strip()
    return ""


def as_mapping(value: Any) -> Mapping[str, Any]:
    """``value`` 是 dict 就返回它，否则返回空映射（后续 ``.get`` 全安全）。"""
    return value if isinstance(value, Mapping) else {}


def entity_list(message: Mapping[str, Any], key: str = "entities") -> list[Any]:
    """取实体数组；缺失或类型不对返回空列表。"""
    raw = message.get(key)
    if isinstance(raw, (list, tuple)):
        return list(raw)
    return []


# --------------------------------------------------------------------------- #
# 会话位置：chat.id 与论坛话题
# --------------------------------------------------------------------------- #


def chat_is_group(chat: Mapping[str, Any]) -> bool:
    """``chat.type`` → 群聊还是私聊。

    ``private`` → False；``group`` / ``supergroup`` / ``channel`` → True。
    **未知类型按群处理**：Telegram 将来加一个新 chat 类型时，把它当群意味着
    session 里带 ``group`` 段，最坏结果是「该回的时候没回」；当私聊则会
    把群内容写进某个人的私聊记忆——那是隐私事故。宁可保守。
    """
    chat_type = clean_text(chat.get("type")).lower()
    if chat_type == CHAT_PRIVATE:
        return False
    if chat_type in GROUP_CHAT_TYPES:
        return True
    if chat_type:
        logger.warning("未知 chat.type=%r，按群聊处理（会话隔离优先）", chat_type)
    return True


def is_forum_topic(message: Mapping[str, Any]) -> bool:
    """这条消息是不是论坛话题里的。

    两个条件都要看：
    - ``is_topic_message == True``：Telegram 明确标记；
    - ``message_thread_id`` 存在且为正：没有 id 就没法拼出稳定的会话键。

    只信 ``is_topic_message`` 不够：某些版本的中转服务会把它丢掉但保留
    ``message_thread_id``；只信 ``message_thread_id`` 也不够——它出现在
    「对某条消息的回复线程」里时也会带（此时 ``is_topic_message`` 为假，
    那些消息本来就该在同一个群会话里）。所以以标记为准、id 作校验。
    """
    if not message.get("is_topic_message"):
        return False
    try:
        thread_id = int(message.get("message_thread_id") or 0)
    except (TypeError, ValueError):
        return False
    return thread_id > 0


def channel_of(chat: Mapping[str, Any], message: Mapping[str, Any]) -> str:
    """算 ``channel_id``——**论坛话题的隔离就靠这一行**。

    - 普通会话：``channel_id = chat.id``
    - 论坛话题：``channel_id = f"{chat.id}:{message_thread_id}"``

    **为什么必须带 ``message_thread_id``**

    框架的 session_id 是 ``{platform}:{scope}:{channel_id}``
    （见 ``jarvis_adapter/session.py``），也就是说 ``channel_id`` 就是记忆的
    隔离键。一个开了话题的超级群，所有话题的 ``chat.id`` **完全相同**，
    只有 ``message_thread_id`` 不同。如果只用 ``chat.id``：

    - 「技术讨论」话题里的提问会读到「闲聊」话题的上下文，模型会答非所问；
    - 用户在某个话题里说「重新开始」，实际清掉的是整个群的记忆；
    - 同一个群里两个话题并发提问会撞进同一个串行闸门，互相排队。

    这不是"能不能用"的问题，是**同一份历史被两个不相干的对话流污染**，
    所以必须在 channel_id 这一层就分开。

    **为什么用 ``:`` 拼接而不是另开一个字段**

    框架只给插件三个字段（platform / channel_id / is_group），没有
    「线程 id」这一层。用 ``chat_id:thread_id`` 把两个整数编码进一个字符串，
    既不改框架契约，也能在 ``send()`` 里原样拆回来（见 :func:`parse_channel_id`）。
    """
    chat_id = id_str(chat.get("id"))
    if not chat_id:
        return ""
    if is_forum_topic(message):
        thread_id = int(message.get("message_thread_id") or 0)
        return f"{chat_id}{TOPIC_SEP}{thread_id}"
    return chat_id


def parse_channel_id(channel_id: str) -> tuple[str, int | None]:
    """``channel_id`` → ``(chat_id, thread_id)``。``send()`` 用。

    ``"-1001234567890:7"`` → ``("-1001234567890", 7)``
    ``"-1001234567890"``    → ``("-1001234567890", None)``

    ``chat_id`` 保持字符串：Telegram 的 id 是 64 位整数，转 int 再转回来
    在理论上没问题（Python 大整数无损），但保留字符串能避免「负数被某个
    中间层当无符号处理」这类事故，Bot API 本身也接受字符串形式的 chat_id。

    解析失败（第二段不是正整数）时**整个当 chat_id**，不猜：
    猜错的结果是发到另一个会话，比发送失败严重得多。
    """
    raw = (channel_id or "").strip()
    if not raw:
        return "", None
    head, sep, tail = raw.partition(TOPIC_SEP)
    if not sep:
        return raw, None
    try:
        thread_id = int(tail)
    except (TypeError, ValueError):
        logger.warning("channel_id=%r 的话题段不是整数，整体当 chat_id 处理", raw)
        return raw, None
    if thread_id <= 0:
        logger.warning("channel_id=%r 的话题段不是正数，整体当 chat_id 处理", raw)
        return raw, None
    return head, thread_id


# --------------------------------------------------------------------------- #
# 显示名
# --------------------------------------------------------------------------- #


def user_display_name(user: Mapping[str, Any], user_id: str = "") -> str:
    """``first_name + " " + last_name`` → ``username`` → ``title`` → ``user_id``。

    为什么名字优先于 username：Telegram 的 username 是可选的、可以随时改，
    而且很多人根本没设。名字才是「他在这个对话里怎么自称」。
    名字全空（机器账号，以及频道匿名发帖）才回落到 username。

    ``title`` 排在 username 之后：它只在 ``sender_chat``（频道/群匿名发言）
    上出现，那里没有 username，而没有 title 的话频道消息的显示名会退化成
    一串负数 id——群聊里 ``format_for_brain`` 会把它拼成 ``[-100200300(...)]``，
    模型完全读不出这是哪个频道。
    """
    first = clean_text(user.get("first_name"))
    last = clean_text(user.get("last_name"))
    name = " ".join(part for part in (first, last) if part).strip()
    if name:
        return name
    username = clean_text(user.get("username"))
    if username:
        return username
    title = clean_text(user.get("title"))
    if title:
        return title
    return id_str(user_id)


def user_handle(user: Mapping[str, Any]) -> str:
    """``username`` → ``@username``；没设 username 返回空串。

    **为什么要加 ``@``**：Telegram 的 username 在正文里就是 ``@name`` 形式，
    用户也是这么记的。存成 ``@alice`` 之后，``find_by_name("alice")`` 与
    ``find_by_name("@alice")`` 都能命中（都走子串匹配），而存成裸 ``alice``
    的话模型看到 ``@alice`` 反而对不上。

    **为什么 username 为空不回落 id**：id 已经在 ``user_id`` 里了，
    再在 ``handle`` 里抄一遍只是重复。``handle`` 的语义是「有没有一个
    人话句柄」，空串就表示「没有，请用 id」。
    """
    username = clean_text(user.get("username"))
    if not username:
        return ""
    # 少数中转服务已经带了 @，避免拼成 @@name。
    return username if username.startswith("@") else f"@{username}"


# --------------------------------------------------------------------------- #
# 指令
# --------------------------------------------------------------------------- #


def _command_token(
    text: str, entities: list[Any], prefix: str
) -> tuple[str, str] | None:
    """找句首的指令 token，返回 ``(token, 剩余正文)``。

    优先用 ``bot_command`` 实体（权威：Telegram 保证它一定在 offset 0，
    且已经排除了 ``/`` 出现在正文中间的情况）。
    实体缺失时才退回「文本以 ``command_prefix`` 开头」的字符串判断——
    某些自建 / 中转 Bot API server 会把 ``entities`` 丢掉，那时纯靠前缀
    也能工作，代价是 ``"// 这是注释"`` 之类的文本会被误判成指令（可接受：
    群聊里误判只会多回一句，不会丢消息）。

    返回 ``None`` 表示「不是指令」。
    """
    for item in entities:
        if not isinstance(item, Mapping):
            continue
        if clean_text(item.get("type")) != "bot_command":
            continue
        try:
            offset = int(item.get("offset") or 0)
            length = int(item.get("length") or 0)
        except (TypeError, ValueError):
            continue
        # Telegram 规定指令实体在 0；不在 0 的（理论上不存在）不当指令。
        if offset != 0 or length <= 0:
            continue
        token, rest = split_at_utf16(text, length)
        if token.startswith(prefix or "/"):
            return token, rest
        return None

    if prefix and text.startswith(prefix):
        # 兜底：取第一个空白之前的部分当 token。
        head, sep, tail = text.partition(" ")
        if len(head) > len(prefix):
            return head, sep + tail
    return None


def classify_command(
    text: str,
    entities: list[Any],
    *,
    bot_username: str,
    command_prefix: str = "/",
    is_group: bool = False,
) -> tuple[bool, str]:
    """判断是不是发给我们的指令，并把 ``@botusername`` 从正文里剥掉。

    规则：

    - 私聊：``/cmd`` → 是
    - 群聊：``/cmd`` → 是（Telegram 也会把它投给群里所有 bot）
    - 群聊：``/cmd@mybot`` → 是，正文变成 ``/cmd 参数``
    - 群聊：``/cmd@otherbot`` → **不是**（别的 bot 的指令，必须丢掉）

    **为什么群里 ``/cmd@other`` 要丢掉**：一个群可以装十几个 bot，
    用户 ``/help@pricemonitor`` 明显不是问我们。如果照单全收，群里每敲一次
    别人的指令，我们就多回一句废话。

    **为什么剥掉 ``@botusername`` 但保留 ``/``**：``@mybot`` 只是路由信息，
    对模型没有意义（它会以为用户在 @ 一个叫 mybot 的人，然后回答「你说谁？」）。
    而 ``/`` 保留——Telegram 的指令语义本身就是「斜杠命令」，模型看到
    ``/start`` 更容易理解这是命令而不是闲聊。与 QQ 插件「整个前缀都去掉」
    的取舍不同，原因就在这里：QQ 的 ``/`` 是 Jarvis 自定义的约定，
    Telegram 的 ``/`` 是平台语法。

    返回 ``(is_command, 新正文)``。不是指令时原样返回正文。
    """
    found = _command_token(text, entities, command_prefix)
    if found is None:
        return False, text

    token, rest = found
    base, sep, target = token.partition("@")
    if not sep:
        # 不带 @：私聊必然是我们的；群里 Telegram 也会投给所有 bot，认了。
        return True, text

    target = target.strip()
    if not target:
        # ``/cmd@`` 这种脏输入：当不带 @ 处理。
        return True, base + rest
    if not bot_username:
        # 不知道自己的 username 就没法判断这个 @ 是不是自己。
        # 按「不是我们的」处理：宁可漏一次，也不要在别人群里抢答。
        logger.debug("收到带 @%s 的指令但未知自身 username，忽略", target)
        return False, text
    if target.casefold() != bot_username.casefold():
        # Telegram 的 username 大小写不敏感，用户可能敲 /Help@MyBot。
        return False, text
    if is_group:
        # 群里剥掉 @mybot，正文回到 ``/cmd + 剩余``。
        return True, base + rest
    # 私聊里带 @ 也能出现（用户手打的），同样剥掉。
    return True, base + rest


# --------------------------------------------------------------------------- #
# 点名
# --------------------------------------------------------------------------- #


def mentions_bot(
    text: str,
    entities: list[Any],
    *,
    bot_id: str,
    bot_username: str,
    reply_to: Mapping[str, Any],
) -> bool:
    """这条消息算不算在叫机器人。

    三种命中，**任一成立即为真**（全部按「宁可漏判也不抢答」处理）：

    1. ``mention`` 实体且文本片段就是 ``@botusername``
       —— 用户在正文里 @ 了 bot。
    2. ``text_mention`` 实体且 ``user.id == bot_id``
       —— @ 一个没设 username 的用户时，Telegram 发的是 text_mention。
       bot 一定有 username，但中转服务可能改写，所以也认这条。
    3. 回复了 bot 的消息（``reply_to_message.from.id == bot_id``）
       —— **Telegram 上最常见的交互方式**。手机端点一下气泡就回复了，
       用户根本不会去打 @bot。不认这条会有大量「它怎么不理我」。

    ``text`` 必须是**原始正文**：``entities`` 的 offset 是按原文算的，
    先剥掉 ``@bot`` 再拿来做切片会整体错位（见 ``update_to_message`` 的注释）。

    1. ``mention`` 实体且文本片段就是 ``@botusername``
       —— 用户在正文里 @ 了 bot。
    2. ``text_mention`` 实体且 ``user.id == bot_id``
       —— @ 一个没设 username 的用户时，Telegram 发的是 text_mention。
       bot 一定有 username，但中转服务可能改写，所以也认这条。
    3. 回复了 bot 的消息（``reply_to_message.from.id == bot_id``）
       —— **Telegram 上最常见的交互方式**。手机端点一下气泡就回复了，
       用户根本不会去打 @bot。不认这条会有大量「它怎么不理我」。

    为什么 ``mention`` 不要求 ``offset == 0``：设计上 @ 在句首才叫「对 bot 说」，
    但 Telegram 客户端会在 @ 前面插一个空格（``" @bot 你好"`` offset=1），
    部分客户端在中文后直接 @ 也不加空格（``"你好@bot"`` offset=2）。
    这两种都是明确点名，卡 offset==0 会漏掉一半。真正要防的是「正文里随便
    提了一句 bot 名字」——那种情况 Telegram 根本不会生成 mention 实体
    （纯文本 ``@mybot`` 不带实体），所以不构成误判风险。
    """
    # 1 + 2：实体
    for item in entities:
        if not isinstance(item, Mapping):
            continue
        kind = clean_text(item.get("type"))
        if kind == "mention":
            if not bot_username:
                continue
            try:
                offset = int(item.get("offset") or 0)
                length = int(item.get("length") or 0)
            except (TypeError, ValueError):
                continue
            fragment = slice_utf16(text, offset, length)
            expected = f"@{bot_username}"
            if fragment.casefold() == expected.casefold():
                return True
        elif kind == "text_mention":
            user = as_mapping(item.get("user"))
            target = id_str(user.get("id"))
            if target and bot_id and target == bot_id:
                return True

    # 3：回复了 bot 的消息
    if bot_id:
        replied_from = as_mapping(reply_to.get("from"))
        if id_str(replied_from.get("id")) == bot_id:
            return True
        # 频道里 bot 发的帖子可能没有 from，只有 sender_chat。
        replied_sender = as_mapping(reply_to.get("sender_chat"))
        if id_str(replied_sender.get("id")) == bot_id:
            return True

    return False


# --------------------------------------------------------------------------- #
# 媒体 → 占位符
# --------------------------------------------------------------------------- #


def render_media(key: str, value: Any) -> str | None:
    """单个媒体字段 → 占位符。``None`` 表示「我不管这个键」。"""
    data = as_mapping(value)
    if key == "photo":
        return "[图片]"
    if key == "document":
        name = clean_text(data.get("file_name"))
        return f"[文件: {name}]" if name else "[文件]"
    if key == "voice":
        return "[语音]"
    if key == "video":
        return "[视频]"
    if key == "video_note":
        return "[圆视频]"
    if key == "audio":
        name = clean_text(data.get("file_name"))
        title = clean_text(data.get("title"))
        label = name or title
        return f"[音频: {label}]" if label else "[音频]"
    if key == "sticker":
        emoji = clean_text(data.get("emoji"))
        return f"[贴纸 {emoji}]" if emoji else "[贴纸]"
    if key == "animation":
        return "[GIF]"
    if key == "location":
        return "[位置]"
    if key == "venue":
        title = clean_text(data.get("title"))
        return f"[地点: {title}]" if title else "[地点]"
    if key == "contact":
        first = clean_text(data.get("first_name"))
        last = clean_text(data.get("last_name"))
        name = " ".join(part for part in (first, last) if part).strip()
        if not name:
            name = clean_text(data.get("phone_number"))
        return f"[联系人: {name}]" if name else "[联系人]"
    if key == "poll":
        question = clean_text(data.get("question"))
        return f"[投票: {question}]" if question else "[投票]"
    if key == "dice":
        return "[骰子]"
    return None


def media_to_text(message: Mapping[str, Any]) -> str:
    """把消息里的媒体字段转成占位符文本（含 ``caption``）。

    规则（与设计文档的表一致）：:

        photo        [图片]
        document     [文件: <file_name>]
        voice        [语音]
        video        [视频]
        video_note   [圆视频]
        audio        [音频]
        sticker      [贴纸 <emoji>]
        animation    [GIF]
        location     [位置]
        venue        [地点: <title>]
        contact      [联系人: <name>]
        poll         [投票: <question>]
        dice         [骰子]
        未知媒体     [字段名]

    ``caption``（图片/文件自带的说明文字）拼在占位符之后：
    ``[图片] 这是说明``。**这句说明往往是全部信息量**——用户发一张报错截图
    配一句「这啥意思」，丢掉 caption 等于丢掉问题本身。
    """
    parts: list[str] = []

    for key in MEDIA_ORDER:
        if key not in message:
            continue
        rendered = render_media(key, message.get(key))
        if rendered:
            parts.append(rendered)

    # 未知媒体：值是 dict 且不在忽略表里 → 给 [字段名]。
    # 只对 dict 生效是刻意的：``new_chat_members`` 这类是 list，
    # 服务消息一律不产文本（见 IGNORED_KEYS 的注释）。
    for key, value in message.items():
        if key in MEDIA_ORDER or key in IGNORED_KEYS:
            continue
        if isinstance(value, Mapping):
            parts.append(f"[{key}]")

    caption = clean_text(message.get("caption"))
    if caption:
        parts.append(caption)

    return " ".join(parts)


# --------------------------------------------------------------------------- #
# 主转换
# --------------------------------------------------------------------------- #


def update_to_message(
    update: Mapping[str, Any],
    *,
    bot_id: str = "",
    bot_username: str = "",
    command_prefix: str = "/",
) -> IncomingMessage | None:
    """一条 Telegram Update → 框架消息；不该处理的返回 ``None``。

    参数
    ----
    update:
        ``getUpdates`` 数组里的一项，或 webhook POST 的 body。
    bot_id / bot_username:
        自己在 Telegram 的 id 与 username，用来判断「是不是我」。
        空串表示未知——此时 ``mentions_me`` 只能靠 ``text_mention`` 与
        「回复了 bot」（两者都需要 bot_id，所以实际上会全判 False），
        ``/cmd@bot`` 也会被丢掉。**启动时必须拿到这两个值**
        （``adapter.start()`` 里的 ``get_me`` 就是干这个的）。
    command_prefix:
        指令前缀。Telegram 永远是 ``/``，留成配置项是为了对付中转服务改写。

    返回
    ----
    ``IncomingMessage`` 或 ``None``。**不抛异常**：一条畸形 Update 不该把
    轮询循环带崩。所有字段问题都用返回 ``None`` 表达。
    """
    if not isinstance(update, Mapping):
        logger.warning("收到非映射 Update（%s），已丢弃", type(update).__name__)
        return None

    # 1. 只处理 message。
    #    edited_message（编辑历史）、callback_query（按钮）、channel_post
    #    （频道发帖，Telegram 里与 message 平级）、my_chat_member（被拉群）
    #    全部丢弃：它们不是「有人说了一句新话」。
    message = update.get("message")
    if not isinstance(message, Mapping):
        logger.debug("Update 不含 message（键: %s），已丢弃", sorted(update.keys()))
        return None

    # 2. 说话人。频道帖子的 from 可能不存在，用 sender_chat 兜底。
    sender = as_mapping(message.get("from"))
    sender_chat = as_mapping(message.get("sender_chat"))
    user_id = id_str(sender.get("id")) or id_str(sender_chat.get("id"))
    if not user_id:
        logger.warning("消息缺少 from.id 与 sender_chat.id，已丢弃")
        return None

    # 3. 别的 bot：**防循环的关键一道闸**。
    #    两个 bot 互相 @ 会无限对话，Telegram 侧只是限流，不会替我们停。
    #    这里连「机器人回复我」也不收：真需要多 bot 协作时应当走显式白名单，
    #    而不是默认放行。
    if sender.get("is_bot"):
        return None

    # 4. 自己发的（webhook 模式下 Telegram 不会回灌自己的消息，但中转服务、
    #    以及「bot 给自己发消息」的测试场景会出现）。
    if bot_id and user_id == bot_id:
        return None

    # 5. 会话位置。话题隔离就在 channel_of 里面。
    chat = as_mapping(message.get("chat"))
    if not chat:
        logger.warning("消息缺少 chat，已丢弃")
        return None
    channel_id = channel_of(chat, message)
    if not channel_id:
        logger.warning("chat.id 缺失或非法（chat=%r），已丢弃", chat.get("type"))
        return None

    is_group = chat_is_group(chat)

    # 6. 正文与三个标记。
    raw_text = message.get("text")
    if isinstance(raw_text, str):
        text = raw_text
    else:
        text = media_to_text(message)

    entities = entity_list(message)
    reply_to = as_mapping(message.get("reply_to_message"))

    # 先算点名，再改正文。
    #
    # **顺序不能反**：``classify_command`` 会把 ``/cmd@bot`` 里的 ``@bot`` 剥掉，
    # 正文长度变了之后，``entities`` 里的 UTF-16 偏移就和正文对不上了——
    # mention 实体切片会切到隔壁字符，点名判定随机失败。
    # 所以对**原始正文**算 mentions_me，再算指令。
    original_text = text
    mentions_me = False
    if is_group:
        # 私聊不需要这个标记：Router 对私聊无条件回。
        # 仍然算一遍只会把「私聊里回复了 bot」误标成「被点名」，
        # 日志里的判定理由就不准了。
        mentions_me = mentions_bot(
            original_text,
            entities,
            bot_id=bot_id,
            bot_username=bot_username,
            reply_to=reply_to,
        )

    is_command, text = classify_command(
        text,
        entities,
        bot_username=bot_username,
        command_prefix=command_prefix,
        is_group=is_group,
    )

    # 7. 元信息
    reply_to_id = id_str(reply_to.get("message_id")) if reply_to else ""
    try:
        date = int(message.get("date") or 0)
    except (TypeError, ValueError):
        date = 0
    timestamp_ms = date * 1000 if date > 0 else 0

    return IncomingMessage(
        platform=PLATFORM,
        channel_id=channel_id,
        user_id=user_id,
        text=text,
        is_group=is_group,
        mentions_me=mentions_me,
        is_command=is_command,
        user_name=user_display_name(sender or sender_chat, user_id),
        message_id=id_str(message.get("message_id")),
        reply_to_id=reply_to_id,
        raw=update,
        timestamp_ms=timestamp_ms,
        # role 留 UNKNOWN：判断管理员要额外调 getChatMember（每条消息一次
        # API 往返），第一版不做。需要时在 adapter.py 里按 user_id 缓存
        # 查询结果再补。
        role=MemberRole.UNKNOWN,
        handle=user_handle(sender),
        # is_bot 直接取 ``from.is_bot``。注意走到这里它**实际上恒为 False**：
        # 值为真的 update 在上面的防循环闸门（第 3 步）就已经返回 None 了。
        # 仍然按原字段填，是为了让这一行自己说清「值从哪来」——将来若
        # 加了 bot 白名单放行，这里不需要再改。
        # 频道匿名发帖（sender_chat）没有 is_bot，因此也是 False。
        is_bot=bool(sender.get("is_bot", False)),
    )


__all__ = [
    "CHAT_CHANNEL",
    "CHAT_GROUP",
    "CHAT_PRIVATE",
    "CHAT_SUPERGROUP",
    "GROUP_CHAT_TYPES",
    "IGNORED_KEYS",
    "MEDIA_ORDER",
    "PLATFORM",
    "TOPIC_SEP",
    "as_mapping",
    "channel_of",
    "chat_is_group",
    "classify_command",
    "clean_text",
    "entity_list",
    "id_str",
    "is_forum_topic",
    "media_to_text",
    "mentions_bot",
    "parse_channel_id",
    "render_media",
    "slice_utf16",
    "split_at_utf16",
    "update_to_message",
    "user_display_name",
    "utf16_len",
]
