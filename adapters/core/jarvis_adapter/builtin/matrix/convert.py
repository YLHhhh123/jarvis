"""Matrix 房间时间线事件 → :class:`~jarvis_adapter.message.IncomingMessage`。

**这是本插件唯一真正独有的语义逻辑。** 框架负责「要不要回 / 会话 id / 调 Jarvis /
分段」，那些都是平台无关的；只有「Matrix 的一条事件到底算不算一条消息、算谁的、
算不算点名我」必须由 Matrix 插件回答。所以它单独成文件、只依赖数据结构，
便于离线单测与回放历史事件。

为什么独立可测
--------------
本模块只在**模块导入期**依赖 ``jarvis_adapter.message.IncomingMessage``——
那是框架与插件之间唯一的数据契约。如果某个环境里框架还没装好（比如单独跑
本文件的差分测试），下面有一段显式声明的兜底实现，让纯函数依然可测。
兜底**只**在真实导入失败时生效，生产环境永远不会走到它；它也不是静默的，
会打一条 WARNING，避免把「框架坏了」伪装成「一切正常」。

Matrix 的事件长什么样
---------------------
``/sync`` 的响应是一棵树，**消息埋在 ``rooms.join.<roomId>.timeline.events``
里**（不是顶层数组）::

    {
      "next_batch": "s72595_...",
      "rooms": {
        "join": {
          "!abc:matrix.org": {
            "timeline": {"events": [ {...事件...} ], "limited": false},
            "state":    {"events": [ ...成员/房间名... ]}
          }
        },
        "invite": {...}, "leave": {...}
      },
      "account_data": {"events": [{"type": "m.direct", "content": {...}}]}
    }

一条消息事件::

    {
      "type": "m.room.message",
      "event_id": "$abc123",
      "sender": "@alice:matrix.org",
      "origin_server_ts": 1796464800000,
      "room_id": "!abc:matrix.org",
      "content": {"msgtype": "m.text", "body": "你好"}
    }

转换规则
--------
====================  ==========================================================
输入                  输出
====================  ==========================================================
``type``              ``m.room.message`` → 正常；其余（``m.room.member``、
                      ``m.reaction``、``m.room.encrypted``、``m.typing``…）
                      → ``None``
``sender``            等于自己的 user_id → ``None``（自己发的，防自问自答）
``room_id``           ``channel_id``。**注意**：Matrix 的会话单位就是房间，
                      私聊也是一个房间，所以 room_id 永远是会话 id
``is_direct`` 房间    由 ``m.direct`` account_data 判定 → ``is_group=False``；
                      其余房间 ``is_group=True``
``content.msgtype``   ``m.text`` / ``m.notice`` → 正文；``m.emote`` → ``* 正文``；
                      媒体类转 ``[图片]`` / ``[文件: 名]`` / ``[语音]`` / ``[视频]``
``mentions_me``       ``content["m.mentions"]["user_ids"]`` 含自己，或正文里
                      出现自己的 mxid / ``@localpart``
``is_command``        正文（去左侧空白后）以配置的 ``command_prefix`` 开头
``reply_to_id``       ``content["m.relates_to"]["m.in_reply_to"]["event_id"]``；
                      线程回复（``rel_type == "m.thread"``）退回线程根
``timestamp_ms``      ``origin_server_ts``（Matrix 本来就是毫秒，不用解析字符串）
``user_name``         state/timeline 里该用户的 ``m.room.member.displayname``；
                      拿不到就回落到 mxid
====================  ==========================================================
"""

from __future__ import annotations

import logging
import re
from collections import OrderedDict
from typing import Any, Iterable, Iterator, Mapping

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

#: 本插件的平台名，与 ``plugin.toml`` 的 name、``MatrixAdapter.name`` 三处一致。
PLATFORM = "matrix"

#: 唯一会产生消息的事件类型。其余（成员变动、reaction、已读回执、typing、
#: 房间名变更、加密事件…）都不是「有人在跟我说话」。
MESSAGE_EVENT_TYPE = "m.room.message"

#: 视为「有正文可读」的 msgtype。
#:
#: ``m.text`` / ``m.notice`` / ``m.emote`` 有正文；``m.image`` / ``m.file`` /
#: ``m.audio`` / ``m.video`` / ``m.location`` 只有 ``url`` + 元信息，
#: 转成占位符（与 QQ / Discord 插件一致：模型只需要知道「这里有个东西」）。
TEXT_MSGTYPES = frozenset({"m.text", "m.notice", "m.emote"})

#: 媒体 msgtype → 占位符。``m.location`` 单独处理（它没有 filename）。
_MEDIA_PLACEHOLDERS: dict[str, str] = {
    "m.image": "[图片]",
    "m.audio": "[语音]",
    "m.video": "[视频]",
    "m.file": "[文件]",
}

#: ``@localpart:server`` 形式的 mxid。用于在正文里找人名/找自己。
_MXID_RE = re.compile(r"@[A-Za-z0-9._=/+-]+:[A-Za-z0-9.\-]+(?::\d+)?")


def id_str(value: Any) -> str:
    """把任意值收敛成非空字符串 id；不可用返回 ``""``。

    Matrix 的 id 本来就是字符串，但假服务器 / 手写测试数据会给 int，
    ``bool`` 又是 ``int`` 的子类（不挡住会出现 ``"True"`` 这种脏 id）。
    """
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return value.strip()
    return ""


def parse_allow_rooms(raw: Any) -> frozenset[str]:
    """把配置里的 ``allow_room_ids`` 解析成集合。

    接受 ``"!a:x, !b:y"`` / ``["!a:x", "!b:y"]`` / ``""``（= 不限制）。
    逗号、空格、换行都算分隔符——运维从 Element 复制房间 id 时经常带空白。

    **注意不能按 ``:`` 切**：房间 id 本身就含 ``:``（``!abc:matrix.org``）。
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


def iter_timeline_events(
    sync_payload: Mapping[str, Any],
) -> Iterator[tuple[str, Mapping[str, Any]]]:
    """遍历一次 ``/sync`` 响应里**所有已加入房间**的时间线事件。

    产出 ``(room_id, event)``。为什么带上 room_id：事件体里通常也有
    ``room_id``，但**不是所有服务端都会填**（联邦转发的某些实现会漏），
    而外层键一定在。以容器里的键为准更稳。

    只走 ``rooms.join``：``invite`` 里没有时间线，``leave`` 里的是
    「我退出的那一刻之前的尾巴」，都不是新消息。
    """
    rooms = sync_payload.get("rooms")
    if not isinstance(rooms, Mapping):
        return
    joined = rooms.get("join")
    if not isinstance(joined, Mapping):
        return
    for room_id, room in joined.items():
        rid = id_str(room_id)
        if not rid or not isinstance(room, Mapping):
            continue
        timeline = room.get("timeline")
        if not isinstance(timeline, Mapping):
            continue
        events = timeline.get("events")
        if not isinstance(events, list):
            continue
        for event in events:
            if isinstance(event, Mapping):
                yield rid, event


def collect_direct_rooms(sync_payload: Mapping[str, Any]) -> frozenset[str]:
    """从 ``m.direct`` account_data 里取出「私聊房间」集合。

    Matrix 里私聊**也是一个房间**，服务端不会在消息事件上标「这是私聊」。
    官方判定方式是账户数据里的 ``m.direct``::

        {"type": "m.direct", "content": {"@alice:matrix.org": ["!abc:matrix.org"]}}

    它出现在 ``/sync`` 顶层的 ``account_data.events``（以及每个房间的
    ``account_data.events``，但那里是房间级数据，不含这个类型）。

    拿不到（客户端没写这个字段）时返回空集：所有房间按群聊处理。
    这比「猜两人房就是私聊」安全——猜错会让 Router 以为在私聊里、
    于是对每条消息都回复，群里就变成刷屏。需要精确控制时用 ``allow_room_ids``。
    """
    out: set[str] = set()
    account_data = sync_payload.get("account_data")
    if not isinstance(account_data, Mapping):
        return frozenset()
    events = account_data.get("events")
    if not isinstance(events, list):
        return frozenset()
    for event in events:
        if not isinstance(event, Mapping):
            continue
        if event.get("type") != "m.direct":
            continue
        content = event.get("content")
        if not isinstance(content, Mapping):
            continue
        for value in content.values():
            if not isinstance(value, list):
                continue
            for room_id in value:
                rid = id_str(room_id)
                if rid:
                    out.add(rid)
    return frozenset(out)


def collect_member_names(sync_payload: Mapping[str, Any]) -> dict[str, str]:
    """从 ``m.room.member`` 事件里收集 ``user_id → displayname``。

    ``m.room.message`` 事件**不带**发送者昵称，要拿显示名必须看成员事件。
    成员事件既在 ``state.events``（增量同步时的变更）也在
    ``timeline.events``（新成员加入时），两处都扫。

    代价是名字可能过期（用户改了昵称而这次 sync 没带该成员的变更），
    所以它只用于 ``user_name`` 这种「好看一点」的字段，**不参与任何判断**。
    """
    out: dict[str, str] = {}
    rooms = sync_payload.get("rooms")
    if not isinstance(rooms, Mapping):
        return out
    joined = rooms.get("join")
    if not isinstance(joined, Mapping):
        return out

    for room in joined.values():
        if not isinstance(room, Mapping):
            continue
        for section in ("state", "timeline"):
            block = room.get(section)
            if not isinstance(block, Mapping):
                continue
            events = block.get("events")
            if not isinstance(events, list):
                continue
            for event in events:
                if not isinstance(event, Mapping):
                    continue
                if event.get("type") != "m.room.member":
                    continue
                # 只认「在房间里」的状态；leave/ban 的 displayname 是历史残留。
                content = event.get("content")
                if not isinstance(content, Mapping):
                    continue
                if content.get("membership") not in ("join", "invite"):
                    continue
                user_id = id_str(event.get("state_key")) or id_str(event.get("sender"))
                name = content.get("displayname")
                if user_id and isinstance(name, str) and name.strip():
                    out[user_id] = name.strip()
    return out


def render_content(content: Any) -> str:
    """把 ``m.room.message`` 的 ``content`` 渲染成可读文本。

    - ``m.text`` / ``m.notice``：原样返回 ``body``（保留 markdown：
      Matrix 用 ``**bold**`` / ```code```，Jarvis 侧能理解，删掉反而丢信息）
    - ``m.emote``：加 ``* `` 前缀（``/me 笑了`` 的语义，不加就看不出是动作）
    - ``m.image`` / ``m.audio`` / ``m.video`` / ``m.file``：占位符 +
      文件名（有的话）。**不下载**——本插件第一版不处理媒体字节
    - 其它：退回 ``body``（自定义 msgtype 通常也带 body）

    ``body`` 不是字符串时返回空串：宁可让消息变成「空正文」（Router 会跳过），
    也不要把 ``None`` 塞进 ``text`` 触发框架的字段校验异常。
    """
    if not isinstance(content, Mapping):
        return ""
    body = content.get("body")
    body_text = body if isinstance(body, str) else ""
    msgtype = content.get("msgtype")
    msgtype = msgtype if isinstance(msgtype, str) else ""

    if msgtype == "m.emote":
        text = body_text.strip()
        return f"* {text}" if text else ""

    if msgtype in _MEDIA_PLACEHOLDERS:
        placeholder = _MEDIA_PLACEHOLDERS[msgtype]
        filename = content.get("filename")
        # Matrix 的 m.file / m.image 把文件名放在 filename，
        # 但很多客户端只填 body（body 就是文件名）。两处都看。
        name = filename if isinstance(filename, str) else ""
        if not name.strip():
            name = body_text
        name = name.strip()
        if name and placeholder in ("[文件]",):
            return f"[文件: {name}]"
        # 图片/语音/视频的 body 通常是文件名或空，带上更有信息量。
        return f"{placeholder}" if not name else f"{placeholder} {name}"

    if msgtype == "m.location":
        geo = content.get("geo_uri")
        return "[位置]" if not isinstance(geo, str) else f"[位置: {geo}]"

    return body_text.strip()


def mentions_me(content: Any, body: str, self_user_id: str) -> bool:
    """这条消息有没有点名机器人。

    三个来源，任一命中即算：

    1. ``content["m.mentions"]["user_ids"]``（MSC3952，新客户端会填）。
       **这是权威来源**：它由发送端显式声明，服务端与客户端都认。
    2. 正文里出现自己的完整 mxid（``@bot:server``）。老客户端只能这么 @。
    3. 正文里出现 ``@localpart``（不带 server 的简写）。Element 在
       显示时会把 mxid 渲染成 ``@显示名``，用户手打时也常只打 localpart。

    第 3 条有误报风险（某人叫 ``@bot_xxx`` 时会被 ``@bot`` 命中），所以
    只在 localpart 足够长（≥3）时才启用，避免 ``@a`` 这种一字符 localpart
    把几乎所有消息都判成点名。
    """
    target = id_str(self_user_id)
    if not target:
        return False

    if isinstance(content, Mapping):
        mentions = content.get("m.mentions")
        if isinstance(mentions, Mapping):
            user_ids = mentions.get("user_ids")
            if isinstance(user_ids, list):
                for item in user_ids:
                    if id_str(item) == target:
                        return True

    if not body:
        return False

    # 2. 完整 mxid
    for match in _MXID_RE.finditer(body):
        if match.group(0) == target:
            return True

    # 3. @localpart 简写
    localpart = target.split(":", 1)[0].lstrip("@")
    if len(localpart) >= 3:
        pattern = re.compile(rf"(?<![A-Za-z0-9._=/+-])@{re.escape(localpart)}(?![A-Za-z0-9._=/+-])")
        if pattern.search(body):
            return True
    return False


def extract_reply_to(content: Any) -> str:
    """从 ``m.relates_to`` 里取被回复的 event_id。

    两种形态：

    - **回复**：``{"m.in_reply_to": {"event_id": "$x"}}``（Matrix 1.1 起的标准写法）
    - **线程**：``{"rel_type": "m.thread", "event_id": "$root"}``。线程里的
      消息未必是「回复某条」，但把线程根当作 reply_to 是合理的近似——
      Jarvis 侧只会拿它做引用展示。

    优先级：``m.in_reply_to`` > 线程根。前者更精确。
    """
    if not isinstance(content, Mapping):
        return ""
    relates = content.get("m.relates_to")
    if not isinstance(relates, Mapping):
        return ""

    reply = relates.get("m.in_reply_to")
    if isinstance(reply, Mapping):
        event_id = id_str(reply.get("event_id"))
        if event_id:
            return event_id

    if relates.get("rel_type") == "m.thread":
        return id_str(relates.get("event_id"))
    return ""


def message_to_incoming(
    event: Mapping[str, Any],
    *,
    room_id: str = "",
    self_user_id: str = "",
    command_prefix: str = "!",
    allow_room_ids: Iterable[str] | None = None,
    direct_rooms: Iterable[str] | None = None,
    member_names: Mapping[str, str] | None = None,
) -> IncomingMessage | None:
    """把一条 ``m.room.message`` 事件转成框架消息；不该处理的返回 ``None``。

    参数
    ----
    event:
        ``rooms.join.<roomId>.timeline.events`` 里的一个元素。
    room_id:
        外层容器键。事件体里也有 ``room_id``，但联邦转发的某些实现会漏，
        所以优先用调用方传进来的这个。
    self_user_id:
        自己的 mxid（``@bot:server``）。用于挡掉自己发的消息、判断点名。
        空串表示未知（此时 ``mentions_me`` 恒为 ``False``，但仍会挡掉
        ``sender`` 为空的事件）。
    command_prefix:
        指令前缀。Matrix 没有官方约定，默认 ``!``（与 Discord 插件一致）。
        空串 = 不识别指令。
    allow_room_ids:
        只响应这些房间；``None`` 或空集合 = 不限制。
    direct_rooms:
        私聊房间集合（来自 ``m.direct``）。**不在集合里的房间一律当群聊**。
    member_names:
        ``user_id → displayname``，用于填 ``user_name``。

    返回
    ----
    ``IncomingMessage`` 或 ``None``。**不抛异常**：一条畸形事件不该把
    sync 循环带崩。所有字段问题都通过返回 ``None`` 表达，细节看 DEBUG 日志。
    """
    if not isinstance(event, Mapping):
        logger.debug("时间线事件不是映射，已丢弃")
        return None

    # 1. 事件类型。Matrix 的时间线里混着成员变动、reaction、typing、加密事件…
    #    只认 m.room.message。加密房间的 m.room.encrypted 也在这里被挡掉
    #    （本插件不实现 E2EE 解密，见 README 的已知限制）。
    event_type = event.get("type")
    if event_type != MESSAGE_EVENT_TYPE:
        logger.debug("忽略非消息事件 type=%r", event_type)
        return None

    # 2. 发送者。自己发的必须挡掉——否则机器人会对自己刚才的回复再回一轮，
    #    两个实例互相回就更热闹了。
    sender = id_str(event.get("sender"))
    if not sender:
        logger.warning("m.room.message 缺少 sender，已丢弃")
        return None
    self_key = id_str(self_user_id)
    if self_key and sender == self_key:
        return None

    # 3. 会话位置。房间 id 必须在：没有它连 session_id 都拼不出来。
    rid = id_str(event.get("room_id")) or id_str(room_id)
    if not rid:
        logger.warning("m.room.message 缺少 room_id，已丢弃")
        return None

    allowed = allow_room_ids or ()
    if allowed and rid not in allowed:
        logger.debug("房间 %s 不在 allow_room_ids 里，已忽略", rid)
        return None

    # 4. 正文。
    content = event.get("content")
    text = render_content(content)
    if not text.strip():
        # 空正文：可能是纯自定义事件、或者 msgtype 不认识且 body 为空。
        # 与 Discord 插件一致，直接丢——Router 也会跳过，不如省一次调用。
        logger.debug("空正文，已丢弃 room=%s event=%s", rid, event.get("event_id"))
        return None

    # 5. 群 / 私聊。Matrix 的私聊也是房间，只能靠 m.direct 判定。
    direct = direct_rooms or ()
    is_group = rid not in direct

    # 6. 指令前缀。判定是「整条消息**去左侧空白后**以 prefix 开头」。
    #    不剥前缀：`!help` 的命令名本身对模型有意义（与 Discord 插件一致）。
    body_for_prefix = text.lstrip()
    has_prefix = bool(command_prefix) and body_for_prefix.startswith(command_prefix)

    # 7. 显示名。成员事件里没有就回落到 mxid，保证非空。
    names = member_names or {}
    user_name = names.get(sender, "") or sender

    return IncomingMessage(
        platform=PLATFORM,
        channel_id=rid,
        user_id=sender,
        text=text,
        is_group=is_group,
        mentions_me=mentions_me(content, text, self_key),
        is_command=has_prefix,
        user_name=user_name,
        message_id=id_str(event.get("event_id")),
        reply_to_id=extract_reply_to(content),
        raw=event,
        # Matrix 的 origin_server_ts 本来就是毫秒整数，不需要解析 ISO 字符串。
        timestamp_ms=_as_int(event.get("origin_server_ts")),
        # role 留 UNKNOWN：Matrix 的权限模型是 power_levels（每个房间一份
        # 事件内容，形如 {"users": {"@a:b": 100}, "events": {...}}），
        # 要判断「是不是管理员」得解析 m.room.power_levels 并比对阈值。
        # 第一版不做，需要时在 adapter 里缓存每个房间的 power_levels 再比对。
        role=MemberRole.UNKNOWN,
        # handle 留空：Matrix 的 mxid 本身就是稳定唯一标识（`@localpart:server`），
        # 再存一份 localpart 既不唯一（跨服务器可重名）也不比 mxid 更好读。
        # 与 QQ 插件同理——id 本身就是人话时不必重复。
        handle="",
        # Matrix 没有「这是 bot」的标记位。应用服务（appservice）注册的 bot
        # 只是 user_id 里带 bot 字样，那是约定不是协议。所以这里恒 False，
        # 真正的防循环靠上面「挡掉 sender == 自己」那一条。
        is_bot=False,
    )


def _as_int(value: Any) -> int:
    """宽松取整数；失败返回 0（= 插件没提供时间）。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value if value >= 0 else 0
    if isinstance(value, float):
        return int(value) if value >= 0 else 0
    if isinstance(value, str):
        try:
            parsed = int(value.strip())
        except ValueError:
            return 0
        return parsed if parsed >= 0 else 0
    return 0


class RecentEventIds:
    """固定容量的 event_id 去重窗口（LRU 淘汰）。

    **为什么需要去重**：Matrix 的 ``/sync`` 在正常情况下不会重复投递，
    但下面三种情况会：

    1. 我们用 ``since`` 之前的游标重连（进程重启、``next_batch`` 写盘失败）；
    2. 服务端在 ``limited`` 时间线里重发一段重叠事件；
    3. 联邦延迟导致同一事件从两条路径进来。

    重复投递的后果是用户看到同一条消息被回两次——比漏一条难解释得多。

    为什么用 ``OrderedDict`` 而不是 ``set``：需要「满了淘汰最旧的」。
    ``set`` 没有顺序，只能整个清空，那样正好在最需要去重的时刻（刚清空）
    丢掉全部记忆。

    容量 2048 的依据：一次 ``/sync`` 的 ``timeline.limit`` 默认 10~100 条，
    2048 足够覆盖「几十次 sync 的历史」，而每条只是一个短字符串，内存可忽略。
    """

    def __init__(self, capacity: int = 2048) -> None:
        self._capacity = max(1, int(capacity))
        self._seen: OrderedDict[str, None] = OrderedDict()

    def add(self, event_id: str) -> bool:
        """记录一个 event_id；返回 ``True`` 表示**第一次**见到（应当处理）。

        空 id 一律返回 ``False``（无法去重的东西不该被当成新消息）。
        重复的 id 会被移到队尾（刷新新鲜度），避免「刚好在淘汰边缘被踢掉
        然后又被重投一次」。
        """
        key = id_str(event_id)
        if not key:
            return False
        if key in self._seen:
            self._seen.move_to_end(key)
            return False
        self._seen[key] = None
        while len(self._seen) > self._capacity:
            self._seen.popitem(last=False)
        return True

    def __contains__(self, event_id: object) -> bool:
        return id_str(event_id) in self._seen

    def __len__(self) -> int:
        return len(self._seen)

    def clear(self) -> None:
        self._seen.clear()

    @property
    def capacity(self) -> int:
        return self._capacity


__all__ = [
    "MESSAGE_EVENT_TYPE",
    "PLATFORM",
    "RecentEventIds",
    "TEXT_MSGTYPES",
    "collect_direct_rooms",
    "collect_member_names",
    "extract_reply_to",
    "id_str",
    "iter_timeline_events",
    "mentions_me",
    "message_to_incoming",
    "parse_allow_rooms",
    "render_content",
]
