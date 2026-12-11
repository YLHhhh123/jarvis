"""Slack 事件 → :class:`~jarvis_adapter.message.IncomingMessage`。

**这是本插件唯一真正独有的语义逻辑。** 框架负责「要不要回 / 会话 id / 调 Jarvis /
分段」，那些都是平台无关的；只有「Slack 的这条事件算不算一条消息、算谁的、
算不算点名我」必须由 Slack 插件回答。所以它单独成文件、只依赖 dict，
便于离线单测与回放历史事件。

为什么不写「框架不在时的兜底结构」
----------------------------------
telegram / discord 的 ``convert.py`` 里有一段 ``try: import ... except: 自造
dataclass``。那是给「脱离框架单独跑纯函数测试」准备的，代价是**同一份契约在
仓库里有两个定义**。本插件不复制那段：插件只会被框架加载，框架不在时
「导入失败」才是正确的现场，静默兜底反而会把「装坏了」伪装成「一切正常」。

Slack 特有的七个坑（每个都在下面有对应实现与注释）
--------------------------------------------------
1. **``subtype`` 决定这条消息是不是「人在说话」**。``channel_join`` /
   ``message_changed`` / ``bot_message`` 等子类型都是系统事件；把它们当聊天
   内容交给模型，会出现「张三加入了频道」触发一轮空回答。
2. **``bot_id`` 非空 = 别的机器人发的**（含本 bot 自己的回复）。
   必须丢掉，否则 bot 会回复自己，形成无限对话。
3. **``text`` 是 mrkdwn，不是纯文本**：``<@U123>`` 是提及、``<#C1|general>``
   是频道、``<https://x|标签>`` 是链接。直接丢给模型会看到一堆尖括号。
   处理见 :func:`expand_tokens`。
4. **正文里的 ``&lt;`` 是转义过的尖括号**，与「真的提及 token」长得像。
   先展开 token 再反转义，顺序反了会把用户手打的 ``&lt;@U1&gt;`` 变成一次
   假提及。见 :func:`clean_text`。
5. **``thread_ts`` 是线程根消息的 ts**，同一频道的不同线程共享 ``channel``。
   只用 ``channel`` 当 ``channel_id`` 会让所有线程共用一份记忆。处理见
   :func:`channel_of`。
6. **``app_mention`` 与 ``message`` 会同时投递**：同时订阅了两种事件时，
   一条 @ 消息会产生**两条不同 event_id** 的事件。所以去重键必须落在
   ``channel + ts``（消息本体）上，而不是 ``event_id``。见 :func:`dedupe_key`。
7. **``ts`` 是字符串 ``"1700000000.000100"``**（秒.微秒），不是整数也不是
   毫秒。当 ``message_id`` 用要原样保留（回复时要回传），转毫秒要 ``float``。

过滤规则（哪条事件不交给框架）
------------------------------
- 信封不是 ``event_callback``（``url_verification`` / ``app_rate_limited`` …）
  → ``None``
- ``event.type`` 不是 ``message`` / ``app_mention`` → ``None``
- ``subtype`` 不在白名单（``""`` / ``file_share`` / ``thread_broadcast`` /
  ``me_message``）→ ``None``
- ``bot_id`` 非空 → ``None``（**防循环**）
- ``user`` 等于自己 → ``None``（自己发的，最后一道保险）
- 缺 ``channel`` 或 ``user`` → ``None``（拼不出 session，交给框架只会炸）
"""

from __future__ import annotations

import html
import logging
import re
from typing import Any, Mapping

from jarvis_adapter.message import IncomingMessage, MediaAttachment, MemberRole

logger = logging.getLogger(__name__)

#: 本插件的平台名，与 ``plugin.toml`` 的 name、``SlackAdapter.name`` 三处一致。
PLATFORM = "slack"

#: ``channel_id`` 里把「频道」与「线程根 ts」拼起来的隔符。
#:
#: 用 ``:`` 而不是 ``/`` 或 ``#``：Slack 的频道 id（``C0123ABCD``）与 ts
#: （``1700000000.000100``）都不含冒号，拆分永远无歧义；而 ``/`` 会让日志里
#: 的 channel_id 看起来像路径，``#`` 会和 Slack 自己的频道写法混淆。
THREAD_SEP = ":"

#: Slack 事件信封的类型。只有它里面才装着 ``event``。
ENVELOPE_TYPE_CALLBACK = "event_callback"

EVENT_TYPE_MESSAGE = "message"
EVENT_TYPE_APP_MENTION = "app_mention"

#: 本插件处理的事件类型。
#:
#: ``app_mention`` 单独算一类：只订阅了「@ 我」的应用只会收到它，收不到
#: ``message``。两者都接，再由 :func:`dedupe_key` 把重复的那条挡掉。
ALLOWED_EVENT_TYPES = frozenset({EVENT_TYPE_MESSAGE, EVENT_TYPE_APP_MENTION})

#: 视为「人在说话」的 ``subtype``。
#:
#: - ``""``：普通消息（绝大多数）
#: - ``file_share``：带附件的消息（Slack 会把它单列一个子类型）
#: - ``thread_broadcast``：在线程里回复并勾了「同时发到频道」
#: - ``me_message``：``/me`` 动作消息，仍然是人在说话
#:
#: 其余子类型（``channel_join`` / ``channel_leave`` / ``message_changed`` /
#: ``message_deleted`` / ``bot_message`` / ``pinned_item`` …）都是系统事件，
#: 一律丢弃。用白名单而不是黑名单：Slack 会不断加新的系统子类型，黑名单
#: 每加一个都要改一次代码，白名单则默认安全。
ALLOWED_SUBTYPES = frozenset({"", "file_share", "thread_broadcast", "me_message"})

#: ``channel_type`` 里算「私聊」的取值。
#:
#: ``im`` 是一对一私聊；``mpim`` 是多人私聊——多人就是群，所以不在这个集合里。
PRIVATE_CHANNEL_TYPES = frozenset({"im"})

#: 媒体类型 → 占位符。键与 :data:`jarvis_adapter.message.MEDIA_KINDS` 一致。
MEDIA_PLACEHOLDERS: dict[str, str] = {
    "image": "[图片]",
    "audio": "[语音]",
    "video": "[视频]",
    "file": "[文件]",
}

#: Slack 的 mrkdwn token：``<...>``。内部不含尖括号，所以用排除式字符类就够。
_TOKEN_RE = re.compile(r"<([^<>]*)>")


def as_mapping(value: Any) -> Mapping[str, Any]:
    """把可能是 ``None`` / 非映射的字段收敛成映射，省掉一层层 ``isinstance``。"""
    return value if isinstance(value, Mapping) else {}


def id_str(value: Any) -> str:
    """把 Slack 的 id / ts 统一成字符串。

    Slack 的 id 本来就是字符串（``U0123ABCD``、``1700000000.000100``），
    但假服务器、手写的测试数据、以及「某个中间层把 ts 解析成数字」的情况
    都会给 int/float。这里统一收敛，并挡掉 ``bool``（``bool`` 是 ``int``
    的子类，不挡会出现 ``"True"`` 这种脏 id）。
    """
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        # ts 走 float 会丢精度（微秒位），但仍然比丢整条消息好。
        return f"{value:.6f}"
    if isinstance(value, str):
        return value.strip()
    return ""


def _int_or_zero(value: Any) -> int:
    """非负整数，坏值一律 0。``MediaAttachment`` 会拒绝负数，这里先兜住。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def expand_tokens(text: str) -> str:
    """把 Slack 的 mrkdwn token 展开成人话。

    规则（``<...>`` 里的内容按首字符分流）::

        <@U123>            → @U123          提及（没带显示名时只能给 id）
        <@U123|alice>      → @alice
        <#C123|general>    → #general       频道
        <!here>            → @here          特殊提及
        <!subteam^S1|@运维> → @运维         用户组
        <https://x|标题>    → 标题 (https://x)
        <https://x>        → https://x
        其它                → 原样保留内部文本（去掉尖括号）

    **为什么链接要保留 URL**：模型看到「标题」不知道指向哪里；把 URL 一起给它，
    它才可能判断「这个链接是不是官方文档」。Discord 插件把 ``<#id>`` 整个剥掉，
    是因为频道 id 对人（对模型）毫无信息量；Slack 的 label 有信息量，所以留下。

    **为什么不在这里做 HTML 反转义**：见 :func:`clean_text` 的注释——顺序反了
    会造出假提及。
    """
    if not text or "<" not in text:
        return text

    def _replace(match: re.Match[str]) -> str:
        body = match.group(1)
        if not body:
            return ""
        head = body[0]
        if head == "@":
            target, _, label = body[1:].partition("|")
            return f"@{label}" if label else f"@{target}"
        if head == "#":
            target, _, label = body[1:].partition("|")
            return f"#{label}" if label else f"#{target}"
        if head == "!":
            rest = body[1:]
            if rest.startswith("subteam^"):
                # <!subteam^S123|@运维>：S 开头是用户组 id，label 才是人话。
                _, _, label = rest.partition("|")
                return label or "@group"
            name, _, label = rest.partition("|")
            return f"@{label or name}"
        if head in "hm" and (body.startswith("http://") or body.startswith("https://")
                             or body.startswith("mailto:")):
            url, _, label = body.partition("|")
            return f"{label} ({url})" if label else url
        # 未知 token（Slack 将来可能加新语法）：去掉尖括号、保留内容，
        # 至少不会让模型看到一串无法解析的符号。
        return body

    return _TOKEN_RE.sub(_replace, text)


def clean_text(value: Any) -> str:
    """字段 → 干净字符串：展开 token、反转义、去首尾空白。

    **顺序不能反：先展开 token，再 ``html.unescape``。**

    Slack 在正文里把用户手打的 ``<`` ``>`` ``&`` 转义成 ``&lt;`` ``&gt;``
    ``&amp;``，而真正的提及是**未转义**的 ``<@U123>``。如果先 unescape，
    用户手打的 ``&lt;@U1&gt;`` 就会变成 ``<@U1>``，紧接着被当成一次提及
    ——于是「我在文档里写了个提及语法」会把 bot 叫出来。反过来先展开，
    ``&lt;`` 里没有 ``<``，永远不会被 :data:`_TOKEN_RE` 命中。
    """
    if not isinstance(value, str):
        return ""
    return html.unescape(expand_tokens(value)).strip()


def media_kind(mimetype: Any) -> str:
    """MIME → ``MEDIA_KINDS`` 里的四类之一。

    只按 MIME 前缀分：框架对媒体的**处理方式**只有四种（转写、多模态、
    视频占位、文件占位），再细分（``image/gif`` 之类）只会让下游多一层 if。
    ``content_type`` 字段里保留了原始 MIME，需要细节时从那里取。
    """
    mime = clean_text(mimetype).lower()
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith("video/"):
        return "video"
    return "file"


def files_to_attachments(files: Any) -> tuple[MediaAttachment, ...]:
    """``event.files`` → 结构化附件。

    Slack 的文件在事件里只有元信息（``url_private`` 需要带 token 才能下载），
    所以这里**只填 url 不填 data**：插件不替框架决定要不要下载，也不把一个
    几十 MB 的文件读进内存。
    """
    items = files if isinstance(files, (list, tuple)) else ()
    out: list[MediaAttachment] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        out.append(
            MediaAttachment(
                kind=media_kind(item.get("mimetype")),
                url=id_str(item.get("url_private_download"))
                or id_str(item.get("url_private")),
                content_type=clean_text(item.get("mimetype")),
                filename=clean_text(item.get("name")) or clean_text(item.get("title")),
                key=id_str(item.get("id")),
                size=_int_or_zero(item.get("size")),
            )
        )
    return tuple(out)


def files_to_text(files: Any) -> str:
    """``event.files`` → 占位符文本（与 :func:`files_to_attachments` 一一对应）。

    为什么保留占位符：老框架、老日志、以及「附件拿不到字节」的降级路径里，
    模型至少要知道「这里本来有个东西」。这是 ``message.py`` 里明确允许的
    「同一份事实有两个表示」。
    """
    items = files if isinstance(files, (list, tuple)) else ()
    parts: list[str] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        kind = media_kind(item.get("mimetype"))
        name = clean_text(item.get("name")) or clean_text(item.get("title"))
        if kind == "file" and name:
            parts.append(f"[文件: {name}]")
        else:
            parts.append(MEDIA_PLACEHOLDERS[kind])
    return " ".join(parts)


def channel_is_group(event: Mapping[str, Any]) -> bool:
    """这条消息所在的会话算不算「群」。

    优先用事件自带的 ``channel_type``（``channel`` / ``group`` / ``im`` /
    ``mpim``），拿不到再按 id 前缀兜底：Slack 的私聊频道 id 一律 ``D`` 开头，
    公开频道 ``C``、私有频道/多人私聊 ``G``。

    **为什么要兜底**：``channel_type`` 只在部分事件类型里出现（``message``
    有，某些转发/兼容事件没有）。只认它会让一部分消息被判成私聊，
    session_id 变成 ``slack:private:<user>``——同一个群里的不同人被分到
    不同记忆里，现象是「它怎么不记得刚才群里说的话」。
    """
    ctype = clean_text(event.get("channel_type")).lower()
    if ctype:
        return ctype not in PRIVATE_CHANNEL_TYPES
    channel = id_str(event.get("channel"))
    return bool(channel) and not channel.startswith("D")


def channel_of(event: Mapping[str, Any]) -> str:
    """算出 ``channel_id``：``频道`` 或 ``频道:线程根ts``。

    **为什么线程要单独隔离**（与 Telegram 论坛话题同一类问题）：框架的
    session_id 是 ``{platform}:{scope}:{channel_id}``，``channel_id`` 就是
    记忆的隔离键。Slack 的一个频道里可以有几十个并行线程，它们的
    ``channel`` 完全相同、只有 ``thread_ts`` 不同。只用 ``channel`` 的话：

    - 线程 A 里问「刚才那个方案」会读到线程 B 的上下文，答非所问；
    - 在某个线程里说「重新开始」，实际清掉的是整个频道的记忆；
    - 两个线程并发提问会撞进同一个串行闸门，互相排队。

    所以带 ``thread_ts`` 的消息用 ``f"{channel}:{thread_ts}"``，``send()``
    里再拆回来（:func:`parse_channel_id`）。这样既不改框架契约（框架只给
    platform / channel_id / is_group），又让每个线程各自一份历史。

    **线程根消息自己也加后缀**（``thread_ts == ts``）：它是这个线程的第一条，
    与后续回复同属一个会话，读同一份记忆才连贯。代价是频道主时间线上看不到
    它——这与 Telegram 话题的行为一致，属于已知取舍。
    """
    channel = id_str(event.get("channel"))
    if not channel:
        return ""
    thread = id_str(event.get("thread_ts"))
    if thread:
        return f"{channel}{THREAD_SEP}{thread}"
    return channel


def parse_channel_id(value: Any) -> tuple[str, str]:
    """把 ``channel_id`` 拆回 ``(频道, 线程根ts)``；没有线程时第二项是空串。

    只在**第一个**冒号处切：ts 里没有冒号，但频道 id 理论上可能带奇怪字符，
    切第一个冒号能保证「频道 id 原样保留」。
    """
    raw = id_str(value)
    if not raw:
        return "", ""
    channel, sep, thread = raw.partition(THREAD_SEP)
    if not sep:
        return channel, ""
    return channel, thread


def ts_to_ms(ts: Any, *, fallback_seconds: Any = 0) -> int:
    """Slack 的 ``"1700000000.000100"`` → 毫秒时间戳。

    用 ``float`` 而不是 ``int(ts.split(".")[0])``：后者丢掉毫秒位，同一秒内的
    多条消息时间戳会撞在一起（日志里看不出先后，回放顺序也可能乱）。
    解析失败回落到 ``event_time``（信封上的整秒），再失败就是 0。
    """
    text = id_str(ts)
    if text:
        try:
            seconds = float(text)
        except (TypeError, ValueError):
            seconds = 0.0
        if seconds > 0:
            return int(seconds * 1000)
    return _int_or_zero(fallback_seconds) * 1000


def mentions_bot(text: str, bot_user_id: str, *, is_app_mention: bool = False) -> bool:
    """这条消息算不算在叫机器人。

    三种命中，任一成立即为真：

    1. 事件类型本身就是 ``app_mention``——Slack 已经替我们判过了。
    2. 正文里有 ``<@BOT_USER_ID>`` / ``<@BOT_USER_ID|名字>``。

    ``text`` 必须是**原始正文**（token 还没展开）：展开之后 ``<@U1>`` 变成
    ``@alice``，再拿 id 去搜就永远搜不到。这与 telegram 用「原始正文 +
    entities 偏移」是同一个道理。
    """
    if is_app_mention:
        return True
    target = id_str(bot_user_id)
    if not target:
        # 不知道自己的 user id 就没法判断。按「不是叫我」处理：宁可漏一次，
        # 也不要在别人的频道里抢答。
        return False
    pattern = re.compile(r"<@!?" + re.escape(target) + r"(?:\|[^<>]*)?>")
    return bool(pattern.search(text or ""))


def classify_command(text: str, command_prefix: str = "/") -> tuple[bool, str]:
    """判指令。返回 ``(是不是指令, 正文)``。

    Slack 的**斜杠命令**（``/help``）根本不走消息事件——它是独立的
    ``slash_command`` 交互，由 Slack 直接 POST 到应用的 request URL。
    所以这里判的是「用户手打了一行以 ``/`` 开头的普通消息」，用于让 Router
    走指令分支（比如 ``/reset`` 这类由 Jarvis 自己解释的指令）。

    正文**原样返回**：Slack 没有 ``/cmd@bot`` 这种平台语法，没有要剥的后缀。
    前缀后面必须还有内容（只有一个 ``/`` 不算指令），否则一句「/」就会
    被当成指令、绕开正常的闲聊判定。
    """
    prefix = command_prefix or ""
    if not prefix:
        return False, text
    stripped = (text or "").lstrip()
    if not stripped.startswith(prefix):
        return False, text
    if len(stripped) <= len(prefix):
        return False, text
    return True, text


def extract_event(payload: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """从信封里取出 ``event``；也接受**裸事件**（没有信封）。

    两种输入都认，是因为它们真的都会出现：

    - Socket Mode / Events API 正常投递的是 ``event_callback`` 信封；
    - 单测、回放脚本、以及某些中转实现直接给 ``{"type": "message", ...}``。

    只认信封会让「回放一条历史事件」必须先手搓一层壳，纯函数就没法用了。
    """
    etype = clean_text(payload.get("type"))
    if etype == ENVELOPE_TYPE_CALLBACK:
        event = payload.get("event")
        return event if isinstance(event, Mapping) else None
    if etype in ALLOWED_EVENT_TYPES:
        return payload
    return None


def dedupe_key(payload: Mapping[str, Any]) -> str:
    """算去重键。**优先 ``频道:ts``，其次 ``event_id``**。

    为什么不是「优先 event_id」：

    - **重投**：Slack 在 3 秒内没收到 200（HTTP 模式）或没收到 ack
      （Socket 模式）会把同一条事件重发，``event_id`` 相同——两种键都能挡。
    - **双投**：同时订阅 ``message`` 与 ``app_mention`` 时，一条 @ 消息会
      产生**两条 event_id 不同、ts 相同**的事件。只有 ``频道:ts`` 能识别
      出「这是同一句话」，否则 bot 会对同一句 @ 回两遍。

    ``ts`` 在同一频道内唯一（Slack 的 ts 精确到微秒且单调），所以
    ``频道:ts`` 是消息本体的稳定身份。两者都缺时返回空串，表示「这条没法
    去重」——调用方应当放行（宁可重复一次，也不要吞掉一条真消息）。
    """
    event = extract_event(payload) if isinstance(payload, Mapping) else None
    if isinstance(event, Mapping):
        channel = id_str(event.get("channel"))
        ts = id_str(event.get("ts"))
        if channel and ts:
            return f"{channel}:{ts}"
        if ts:
            return f"ts:{ts}"
    event_id = id_str(payload.get("event_id")) if isinstance(payload, Mapping) else ""
    if event_id:
        return f"event:{event_id}"
    return ""


def event_to_message(
    payload: Mapping[str, Any],
    *,
    bot_user_id: str = "",
    command_prefix: str = "/",
) -> IncomingMessage | None:
    """一条 Slack 事件 → 框架消息；不该处理的返回 ``None``。

    参数
    ----
    payload:
        ``event_callback`` 信封，或裸事件。
    bot_user_id:
        自己在 Slack 的 user id（``U...``），用来判断「这条 @ 的是不是我」
        与「这条是不是我自己发的」。**启动时必须拿到**（``adapter.start()``
        里的 ``auth.test`` 就是干这个的）：拿不到时 ``mentions_me`` 恒为
        False，现象是「私聊能回、频道里 @ 它也不理」——很难往 token 上联想。
    command_prefix:
        指令前缀。默认 ``/``。

    返回
    ----
    ``IncomingMessage`` 或 ``None``。**不抛异常**：一条畸形事件不该把读循环
    带崩。所有字段问题都用返回 ``None`` 表达。
    """
    if not isinstance(payload, Mapping):
        logger.warning("收到非映射事件（%s），已丢弃", type(payload).__name__)
        return None

    # 1. 信封 → 事件。
    event = extract_event(payload)
    if not isinstance(event, Mapping):
        logger.debug("不是 event_callback 且不是裸消息事件，已丢弃（type=%r）",
                     payload.get("type"))
        return None

    # 2. 事件类型与子类型。``subtype`` 决定「这是不是人在说话」。
    etype = clean_text(event.get("type"))
    if etype not in ALLOWED_EVENT_TYPES:
        return None
    subtype = clean_text(event.get("subtype"))
    if subtype not in ALLOWED_SUBTYPES:
        logger.debug("系统子类型 subtype=%r，已丢弃", subtype)
        return None

    # 3. 别的 bot：**防循环的关键一道闸**。
    #    两个 bot 互相回复时 Slack 只会限流，不会替我们停。这里连
    #    「机器人回复我」也不收：真要多 bot 协作应当走显式白名单。
    if clean_text(event.get("bot_id")):
        return None

    # 4. 说话人。缺 user 的消息（部分系统事件、以及某些兼容 payload）
    #    拼不出 session_id，直接丢。
    user_id = id_str(event.get("user"))
    if not user_id:
        logger.warning("消息缺少 user（channel=%r subtype=%r），已丢弃",
                       event.get("channel"), subtype)
        return None

    # 5. 自己发的。Socket Mode 不会回灌自己的消息，但 Events API 在某些
    #    配置下会（订阅了 message.channels 且 bot 在频道里发言），
    #    所以这里必须挡一道。
    if bot_user_id and user_id == bot_user_id:
        return None

    # 6. 会话位置。线程隔离就在 channel_of 里面。
    channel_id = channel_of(event)
    if not channel_id:
        logger.warning("消息缺少 channel，已丢弃")
        return None

    is_group = channel_is_group(event)

    # 7. 正文与标记。
    raw_text = event.get("text") if isinstance(event.get("text"), str) else ""
    # 点名必须用**原始正文**算（展开后 <@U1> 就变成 @alice 了）。
    mentions_me = mentions_bot(
        raw_text,
        bot_user_id,
        is_app_mention=(etype == EVENT_TYPE_APP_MENTION),
    )
    files = event.get("files")
    text = clean_text(raw_text)
    media_text = files_to_text(files)
    if media_text:
        # 占位符在前、正文在后：与 telegram 的「媒体 + caption」顺序一致。
        text = f"{media_text} {text}".strip()

    is_command, text = classify_command(text, command_prefix)

    # 8. 元信息。
    ts = id_str(event.get("ts"))
    thread_ts = id_str(event.get("thread_ts"))
    reply_to_id = thread_ts if (thread_ts and thread_ts != ts) else ""

    return IncomingMessage(
        platform=PLATFORM,
        channel_id=channel_id,
        user_id=user_id,
        text=text,
        is_group=is_group,
        # 私聊不需要这个标记：Router 对私聊无条件回。算一遍只会把「私聊里
        # 回复了 bot」误标成「被点名」，日志里的判定理由就不准了。
        mentions_me=mentions_me if is_group else False,
        is_command=is_command,
        # Slack 的事件里没有显示名（只有 user id），要拿名字得再调一次
        # users.info。第一版不做，框架会回落到 user_id 显示。
        user_name="",
        # message_id 用 ts：它是 Slack 里回复/引用/线程的唯一锚点。
        message_id=ts,
        reply_to_id=reply_to_id,
        raw=payload,
        timestamp_ms=ts_to_ms(ts, fallback_seconds=payload.get("event_time")),
        attachments=files_to_attachments(files),
        # role 留 UNKNOWN：判断管理员要额外调 users.info / conversations.members，
        # 第一版不做。需要时在 adapter.py 里按 user_id 缓存结果再补。
        role=MemberRole.UNKNOWN,
        # handle 也留空：Slack 的 @handle 要查 users.info，事件里不带。
        handle="",
        # 走到这里 bot_id 一定为空（第 3 步已挡），所以恒 False。
        # 仍然按字段填，是为了让这一行自己说清「值从哪来」——将来若加了
        # bot 白名单放行，这里不需要再改。
        is_bot=False,
    )


__all__ = [
    "ALLOWED_EVENT_TYPES",
    "ALLOWED_SUBTYPES",
    "ENVELOPE_TYPE_CALLBACK",
    "EVENT_TYPE_APP_MENTION",
    "EVENT_TYPE_MESSAGE",
    "MEDIA_PLACEHOLDERS",
    "PLATFORM",
    "PRIVATE_CHANNEL_TYPES",
    "THREAD_SEP",
    "as_mapping",
    "channel_is_group",
    "channel_of",
    "classify_command",
    "clean_text",
    "dedupe_key",
    "event_to_message",
    "expand_tokens",
    "extract_event",
    "files_to_attachments",
    "files_to_text",
    "id_str",
    "media_kind",
    "mentions_bot",
    "parse_channel_id",
    "ts_to_ms",
]
