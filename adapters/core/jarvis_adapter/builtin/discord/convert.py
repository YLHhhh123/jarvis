"""Discord ``MESSAGE_CREATE`` → :class:`~jarvis_adapter.message.IncomingMessage`。

**这是本插件唯一真正独有的语义逻辑。** 框架负责「要不要回 / 会话 id / 调 Jarvis /
分段」，那些都是平台无关的；只有「Discord 的一条事件到底算不算一条消息、算谁的、
算不算点名我」必须由 Discord 插件回答。所以它单独成文件、只依赖数据结构，
便于离线单测与回放历史事件。

为什么独立可测
--------------
本模块只在**模块导入期**依赖 ``jarvis_adapter.message.IncomingMessage``——
那是框架与插件之间唯一的数据契约。如果某个环境里框架还没装好（比如单独跑
本文件的差分测试），下面有一段显式声明的兜底实现，让纯函数依然可测。
兜底**只**在真实导入失败时生效，生产环境永远不会走到它；它也不是静默的，
会打一条 WARNING，避免把「框架坏了」伪装成「一切正常」。

转换规则
--------
====================  ==========================================================
输入                  输出
====================  ==========================================================
``type``              0（DEFAULT）/ 19（REPLY）→ 正常；其余（加入、置顶、
                      系统提示、频道改名…）→ ``None``
``author.bot``        ``True`` → ``None``（**防 bot 循环，最重要的一条**）
``author.id``         等于 bot id → ``None``（自己发的，防自问自答）
``channel_id``        ``d.channel_id``——**不是** ``guild_id``。一个 guild 下
                      有多个频道，每个频道必须是独立会话
``guild_id``          存在 → ``is_group=True``（服务器频道）；缺失 → 私信
``mentions_me``       ``mentions`` 数组含 bot id，或正文里有 ``<@bot_id>`` /
                      ``<@!bot_id>``
``is_command``        正文（去左侧空白后）以配置的 ``command_prefix`` 开头
``text``              去掉 ``<@id>`` / ``<@!id>`` / ``<#id>`` / ``<@&id>``
                      的尖括号；附件转 ``[图片]`` / ``[文件: 名]``
``user_name``         ``global_name`` > ``username`` > ``id``
``reply_to_id``       ``referenced_message.id``；缺失时退回
                      ``message_reference.message_id``
``timestamp_ms``      ISO 8601 解析成毫秒；解析失败为 0
====================  ==========================================================
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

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
        """兜底结构：字段与框架的 IncomingMessage 保持一致，仅用于离线测试。

        不参与任何生产路径——框架在场时上面那个 import 一定成功。
        """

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

#: 本插件的平台名，与 ``plugin.toml`` 的 name、``DiscordAdapter.name`` 三处一致。
PLATFORM = "discord"

#: 视为「正常用户消息」的 Discord 消息类型。
#:
#: - ``0``  DEFAULT：普通消息
#: - ``19`` REPLY：回复（Discord 会把它单列一个类型）
#:
#: 其余类型（1 收件人加入、6 置顶、7 成员加入、8 提升、18 线程创建提示…）
#: 都不是「有人在跟我说话」，一律丢弃。不这样做的话，模型会被
#: 「张三加入了服务器」这种系统事件触发一轮空回答。
ALLOWED_MESSAGE_TYPES = frozenset({0, 19})

#: ``<@123>`` / ``<@!123>`` —— 成员提及。``!`` 是「有昵称」的旧写法，两种都要认。
_USER_MENTION_RE = re.compile(r"<@!?(\d+)>")

#: ``<#456>`` —— 频道提及。
_CHANNEL_MENTION_RE = re.compile(r"<#(\d+)>")

#: ``<@&789>`` —— 角色提及。
_ROLE_MENTION_RE = re.compile(r"<@&(\d+)>")


def id_str(value: Any) -> str:
    """把 Discord 的 id 统一成字符串。

    Discord 的雪花 id 是 64 位整数，超出 JS 的安全整数范围，所以 API 一律
    以**字符串**返回。但假服务器、用户手写的测试数据、以及未来某个版本的
    ``discord.py`` 风格 payload 都可能给 int。这里统一收敛：
    ``True`` / ``None`` / 空串 → ``""``（``bool`` 是 ``int`` 的子类，
    不挡住会出现 ``"True"`` 这种脏 id）。
    """
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return value.strip()
    return ""


def parse_allowed_channels(raw: Any) -> frozenset[str]:
    """把配置里的 ``allow_channel_ids`` 解析成集合。

    接受 ``"123, 456"`` / ``["123", 456]`` / ``""``（= 不限制）。逗号、
    空格、换行都算分隔符——运维从 Discord 客户端复制 id 时经常带多余空白。
    """
    if raw is None:
        return frozenset()
    if isinstance(raw, str):
        parts: Iterable[Any] = re.split(r"[,\s]+", raw)
    elif isinstance(raw, (list, tuple, set, frozenset)):
        parts = raw
    else:
        parts = [raw]
    out: set[str] = set()
    for part in parts:
        token = id_str(part)
        if token:
            out.add(token)
    return frozenset(out)


def parse_timestamp_ms(value: Any) -> int:
    """Discord 的 ISO 8601 时间戳 → 毫秒。

    Discord 给的是 ``2026-12-05T10:00:00.000000+00:00``（微秒 + 显式偏移）。
    ``datetime.fromisoformat`` 从 3.11 起能直接吃 ``Z`` 后缀，但为了兼容
    旧数据和某些代理改写过的格式，这里仍显式替换 ``Z``。

    解析失败返回 ``0``（= 插件没提供时间），**不抛异常**：一条时间戳畸形
    的历史消息不该让整个读循环崩掉。
    """
    if not isinstance(value, str):
        return 0
    text = value.strip()
    if not text:
        return 0
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        logger.debug("无法解析时间戳 %r，按 0 处理", value)
        return 0
    if parsed.tzinfo is None:
        # 没带时区的一律当 UTC：Discord 自己的时间全是 UTC。
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(round(parsed.timestamp() * 1000))


def mention_name_map(mentions: Any) -> dict[str, str]:
    """``mentions`` 数组 → ``{id: 显示名}``，用于把 ``<@id>`` 还原成人名。

    显示名规则与 ``user_name`` 一致：``global_name`` > ``username``。
    拿不到名字时保留 id（调用方回落 ``@123``）。
    """
    out: dict[str, str] = {}
    if not isinstance(mentions, list):
        return out
    for item in mentions:
        if not isinstance(item, Mapping):
            continue
        mid = id_str(item.get("id"))
        if not mid:
            continue
        name = author_display_name(item)
        if name and name != mid:
            out[mid] = name
    return out


def author_handle(author: Any) -> str:
    """``username`` 作为句柄；拿不到返回空串。

    **为什么用 ``username`` 而不是 ``global_name``**：Discord 2023 年之后
    ``username`` 是唯一的账号名（全局唯一、可作 @ 提及的基础），而
    ``global_name`` 是用户随便设的显示名（可重名、可含空格 emoji）。
    句柄的语义是「稳定唯一标识」，只有 ``username`` 满足。

    不加 ``#1234`` 后缀：discriminator 制度已经废弃（2023 起新账号没有
    四位数字），现存的老账号里它也有大量 ``0``。拼上去只会产生
    ``name#0`` 这种既不是句柄也不好看的串。
    """
    if not isinstance(author, Mapping):
        return ""
    value = author.get("username")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ""


def author_display_name(author: Any) -> str:
    """``global_name`` > ``username`` > ``id``。

    ``global_name`` 是 Discord 2023 年加的新字段（用户自己设的显示名，
    可以含空格/emoji），``username`` 是唯一账号名（旧称 discriminator 时代
    的 ``name#1234`` 已废弃）。取不到就退 id，保证非空。
    """
    if not isinstance(author, Mapping):
        return ""
    for key in ("global_name", "username"):
        value = author.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return id_str(author.get("id"))


def clean_content(content: Any, names: Mapping[str, str] | None = None) -> str:
    """把 Discord 的 ``content`` 清洗成可读文本。

    处理三件事：

    1. ``<@123>`` / ``<@!123>`` → ``@张三``（``mentions`` 里有名字时）
       或 ``@123``。Discord 的正文里 @ 就是一个尖括号 token，模型看不懂。
    2. ``<#456>`` → ``#456``。频道名要额外一次 REST 调用才能拿到，
       为了不给每条消息加一次往返，这里只留 id（README 里写明）。
    3. ``<@&789>`` → ``@&789``（角色提及，同样不查名字）。

    **保留**其它 markdown（``**bold**`` / ```code``` / ``> 引用``）：
    Jarvis 侧能理解，删掉反而丢信息。

    ``<:name:id>`` 自定义表情原样保留——它读起来就是 ``:name:``，模型能懂。
    """
    text = content if isinstance(content, str) else ""
    if not text:
        return ""
    mapping = names or {}

    def _user(match: re.Match[str]) -> str:
        uid = match.group(1)
        return "@" + mapping.get(uid, uid)

    text = _USER_MENTION_RE.sub(_user, text)
    text = _CHANNEL_MENTION_RE.sub(lambda m: "#" + m.group(1), text)
    text = _ROLE_MENTION_RE.sub(lambda m: "@&" + m.group(1), text)
    return text.strip()


def mentions_me(content: str, mentions: Any, bot_id: str) -> bool:
    """这条消息有没有点名机器人。

    两个来源都要看，不能只看一个：

    - ``mentions`` 数组：Discord 解析好的结构化提及。**但**如果消息是
      ``@everyone`` 或者客户端版本较老，数组可能为空。
    - 正文里的 ``<@id>`` / ``<@!id>``：直接看 token，能兜住数组缺失的情况。

    回复机器人**不**自动算点名（那是 ``reply_to_id`` 的事）：Discord 用户
    经常顺手回复上一条，不代表在叫 bot。要不要回由 Router 按 ``is_group``
    与配置决定；这里不自作主张。
    """
    target = id_str(bot_id)
    if not target:
        return False
    if isinstance(mentions, list):
        for item in mentions:
            if isinstance(item, Mapping) and id_str(item.get("id")) == target:
                return True
    pattern = re.compile(rf"<@!?{re.escape(target)}>")
    return pattern.search(content or "") is not None


def render_attachments(attachments: Any) -> str:
    """附件列表 → 文本占位符，多个用空格连接。

    - ``content_type`` 以 ``image/`` 开头 → ``[图片]``
    - 其它（含缺失 ``content_type``）→ ``[文件: 文件名]``

    为什么不像 QQ 插件那样区分语音/视频：Discord 的 ``content_type`` 就是
    标准 MIME（``video/mp4``、``audio/ogg``），但用户几乎总是贴图片和普通
    文件；细分只会让正文变长而不增加有用信息。需要详情时看 ``raw``。
    """
    if not isinstance(attachments, list):
        return ""
    parts: list[str] = []
    for item in attachments:
        if not isinstance(item, Mapping):
            continue
        ctype = item.get("content_type")
        ctype = ctype if isinstance(ctype, str) else ""
        if ctype.startswith("image/"):
            parts.append("[图片]")
            continue
        filename = item.get("filename")
        filename = filename.strip() if isinstance(filename, str) else ""
        parts.append(f"[文件: {filename}]" if filename else "[文件]")
    return " ".join(parts)


def message_to_incoming(
    data: Mapping[str, Any],
    *,
    bot_id: str = "",
    command_prefix: str = "!",
    allow_channel_ids: Iterable[str] | None = None,
) -> IncomingMessage | None:
    """把一条 ``MESSAGE_CREATE`` 的 ``d`` 转成框架消息；不该处理的返回 ``None``。

    参数
    ----
    data:
        ``{"op":0,"t":"MESSAGE_CREATE","d": {...}}`` 里的那个 ``d``。
    bot_id:
        机器人自己的用户 id。用于挡掉自己发的消息、判断有没有被 @。
        空串表示未知（此时 ``mentions_me`` 恒为 ``False``）。
    command_prefix:
        指令前缀。Discord 的社区习惯是 ``!``（``/`` 被官方 slash command
        占用，走 ``INTERACTION_CREATE``，本插件第一版不处理）。空串 =
        不识别指令。
    allow_channel_ids:
        只响应这些频道；``None`` 或空集合 = 不限制。

    返回
    ----
    ``IncomingMessage`` 或 ``None``。**不抛异常**：一条畸形事件不该把读循环
    带崩。所有字段问题都通过返回 ``None`` 表达，需要细节时看 DEBUG 日志。
    """
    if not isinstance(data, Mapping):
        logger.debug("MESSAGE_CREATE 的 d 不是映射，已丢弃")
        return None

    # 1. 消息类型。0 / 19 之外全是系统事件。
    raw_type = data.get("type", 0)
    try:
        msg_type = int(raw_type)
    except (TypeError, ValueError):
        msg_type = -1
    if msg_type not in ALLOWED_MESSAGE_TYPES:
        logger.debug("忽略非普通消息 type=%r", raw_type)
        return None

    # 2. 作者。bot 过滤是**防循环**的最后一道闸，放最前面。
    author = data.get("author")
    if not isinstance(author, Mapping):
        logger.warning("MESSAGE_CREATE 缺少 author，已丢弃")
        return None
    if author.get("bot") is True:
        # 别的 bot（包括 webhook、其它 Jarvis 实例）发的一律不接。
        # 漏这一条，两个 bot 会互相对喷到平台风控。
        return None

    user_id = id_str(author.get("id"))
    if not user_id:
        logger.warning("MESSAGE_CREATE 缺少 author.id，已丢弃")
        return None
    self_key = id_str(bot_id)
    if self_key and user_id == self_key:
        # 双保险：万一 Discord 把自己的消息也推回来（RESUME 补发时会发生）。
        return None

    # 3. 会话位置。**用 channel_id，不是 guild_id**——一个 guild 下有多个频道，
    #    每个频道是独立会话；用 guild_id 会让 #general 和 #random 共享记忆。
    channel_id = id_str(data.get("channel_id"))
    if not channel_id:
        logger.warning("MESSAGE_CREATE 缺少 channel_id，已丢弃")
        return None

    allowed = allow_channel_ids or ()
    if allowed and channel_id not in allowed:
        logger.debug("频道 %s 不在 allow_channel_ids 里，已忽略", channel_id)
        return None

    # 4. 群 / 私信。有 guild_id 就是服务器频道；DM 没有 guild_id，
    #    它的 channel_id 本身就是一个私信会话。
    guild_id = id_str(data.get("guild_id"))
    is_group = bool(guild_id)

    # 5. 正文 + 附件。
    content = data.get("content")
    content = content if isinstance(content, str) else ""
    names = mention_name_map(data.get("mentions"))
    text = clean_content(content, names)
    attachments_text = render_attachments(data.get("attachments"))
    if attachments_text:
        text = f"{text} {attachments_text}".strip()

    # 空消息（纯表情由客户端转成文字，纯附件已被上一步转成占位符；
    # 走到这里还空就是「真的什么都没有」，Discord 也不会推这种事件）。
    if not text:
        logger.debug("空正文且无附件，已丢弃 channel=%s", channel_id)
        return None

    # 6. 指令前缀。判定是「整条消息**去左侧空白后**以 prefix 开头」。
    #    不剥前缀：Discord 的 `!help foo` 剥掉 `!` 后模型看不到命令名，
    #    与 QQ 群聊的处理不同（那边是 `/help` 这样的纯指令词）。README 已写明。
    #    `!` 前缀 vs `/` 前缀：Discord 社区习惯 `!`，官方 slash 走 INTERACTION_CREATE。
    stripped = content.lstrip()
    has_prefix = bool(command_prefix) and stripped.startswith(command_prefix)

    # 7. 回复引用。优先 referenced_message（Discord 会内联被回复的那条），
    #    退而用 message_reference（只有 id，被回复消息已删除时是这种形态）。
    reply_to_id = ""
    referenced = data.get("referenced_message")
    if isinstance(referenced, Mapping):
        reply_to_id = id_str(referenced.get("id"))
    if not reply_to_id:
        reference = data.get("message_reference")
        if isinstance(reference, Mapping):
            reply_to_id = id_str(reference.get("message_id"))

    return IncomingMessage(
        platform=PLATFORM,
        channel_id=channel_id,
        user_id=user_id,
        text=text,
        is_group=is_group,
        mentions_me=mentions_me(content, data.get("mentions"), self_key),
        is_command=has_prefix,
        user_name=author_display_name(author),
        message_id=id_str(data.get("id")),
        reply_to_id=reply_to_id,
        raw=data,
        timestamp_ms=parse_timestamp_ms(data.get("timestamp")),
        # role 留 UNKNOWN：``d["member"]["roles"]`` 只有角色 id 列表，
        # 判断「是不是管理员」要看角色上挂的 ``permissions`` 位（ADMINISTRATOR
        # 或具体的管理权限），那需要额外一次 GET /guilds/{guild}/roles（或
        # 缓存整张角色表）。第一版不做。需要时在 adapter.py 里按 guild_id
        # 缓存角色表，再在 convert 里比对。
        role=MemberRole.UNKNOWN,
        # handle 用 ``username``（全局唯一），不是 ``global_name``（可重名）。
        handle=author_handle(author),
        # is_bot 取 ``author.bot``。与 Telegram 同理：值为 True 的消息在
        # 上面的防循环闸门已经返回 None，走到这里实际恒为 False。
        # 显式填原字段是为了让这一行的来源一目了然，也让「将来加 bot 白名单」
        # 不需要改动这里。
        is_bot=bool(author.get("bot", False)),
    )


__all__ = [
    "ALLOWED_MESSAGE_TYPES",
    "PLATFORM",
    "author_display_name",
    "author_handle",
    "clean_content",
    "id_str",
    "mention_name_map",
    "mentions_me",
    "message_to_incoming",
    "parse_allowed_channels",
    "parse_timestamp_ms",
    "render_attachments",
]
