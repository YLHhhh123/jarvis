"""OneBot 事件 → :class:`~jarvis_adapter.message.IncomingMessage`。

**这是本插件唯一真正独有的语义逻辑。** 框架负责「要不要回 / 会话 id / 调 Jarvis /
分段」，那些都是平台无关的；只有「QQ 的一条事件到底算不算一条消息、算谁的、
算不算点名我」必须由 QQ 插件回答。所以它单独成文件、只依赖数据结构，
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
===============  ==================================================
输入             输出
===============  ==================================================
``post_type``    不是 ``message`` → ``None``
缺失/异常
``message_type``  ``group`` → ``is_group=True``，``channel_id=group_id``
                  ``private`` → ``is_group=False``，``channel_id=user_id``
                  其它（``discuss`` 等）→ ``None``
``user_id``       缺失 → ``None``（连是谁发的都不知道）
``user_id``       等于 ``self_id`` → ``None``（自己发的，防自问自答）
``text``          消息段转纯文本；群里去掉指令前缀
``mentions_me``   ``at`` 到自己 或 ``at all``
``is_command``    文本（strip 后）以 ``group_prefix`` 开头
``user_name``     群里：群名片 > 昵称 > QQ 号；私聊：昵称 > QQ 号
``reply_to_id``   ``reply`` 段的 id
``attachments``   媒体段（record/image/video/file）→ ``MediaAttachment``
===============  ==================================================

媒体与占位符
------------
**占位符保留**（``[语音]`` / ``[图片]`` ...），所以行为向后兼容：不认
``attachments`` 的下游（旧版框架、纯文本模型）看到的还是原来那串字。

同时填 ``attachments``，让框架能把语音转成文字（``MediaProcessor``）。
两者**有意重复**：占位符是「给人看的位置标记」，附件是「给机器看的内容」。

为什么只填 ``key`` / ``url`` 而不下载
------------------------------------
下载属于框架的事（它有超时、大小限制、统一的降级路径）。插件在收到事件时
去下载，会让读循环被一个慢 CDN 卡住——那会拖垮整个账号的消息处理。
所以这里只把 OneBot 给的元信息搬过去，一个字节都不取。
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

from .onebot import (
    ROLE_ADMIN,
    ROLE_OWNER,
    MESSAGE_TYPE_GROUP,
    MESSAGE_TYPE_PRIVATE,
    event_timestamp_ms,
    id_str,
    media_attachments,
    normalize_segments,
    post_type,
    segments_to_text,
    sender_display_name,
    sender_role,
)

try:  # 框架的正式契约
    from jarvis_adapter.message import IncomingMessage, MediaAttachment, MemberRole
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
    class MediaAttachment:  # type: ignore[no-redef]
        """兜底结构：字段与框架的 MediaAttachment 一致，仅用于离线测试。"""

        kind: str
        url: str = ""
        data: bytes = b""
        content_type: str = ""
        filename: str = ""
        key: str = ""
        duration_ms: int = 0
        size: int = 0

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
        attachments: tuple[MediaAttachment, ...] = ()
        role: MemberRole = MemberRole.UNKNOWN
        handle: str = ""
        is_bot: bool = False


logger = logging.getLogger(__name__)

#: 本插件的平台名，与 ``plugin.toml`` 的 name、``QQAdapter.name`` 三处一致。
PLATFORM = "qq"


def _strip_command_prefix(text: str, prefix: str) -> str:
    """去掉指令前缀，并吃掉多余空白。

    ``"/  你好"`` → ``"你好"``，``"/"`` → ``""``（后续会被 Router 判成空消息）。

    为什么在这里去、而不是让框架去：框架不知道哪个平台的指令前缀长什么样
    （QQ 习惯 ``/``，Discord 习惯 ``!``），也没有「去不去」的配置项。
    插件是唯一知道这些的地方，所以由插件交出**已经干净**的正文。
    """
    if not prefix or not text.startswith(prefix):
        return text
    return text[len(prefix) :].lstrip()


#: OneBot ``sender.role`` → 框架角色。
#:
#: 只映射三个已知值。``owner``（群主）与 ``admin``（管理员）语义明确，
#: ``member`` 是普通成员。**未知/缺失 → ``UNKNOWN`` 而不是 ``MEMBER``**：
#: 「没告诉我们」与「明确说他是普通成员」是两件事，下游（比如权限门禁）
#: 对它们的处理可能完全不同。
_ONE_ROLE_MAP: dict[str, MemberRole] = {
    ROLE_OWNER: MemberRole.OWNER,
    ROLE_ADMIN: MemberRole.ADMIN,
    "member": MemberRole.MEMBER,
}


def _role_of(sender: Any, *, is_group: bool) -> MemberRole:
    """把 OneBot 的 ``sender.role`` 翻译成 :class:`MemberRole`。

    **私聊恒 ``MEMBER``**：一对一里每个人都是平等对话方，谈「群主」
    没有意义。这里返回 ``MEMBER`` 而不是 ``UNKNOWN`` 是因为它是
    **确定事实**（私聊没有权限层级），不是「没拿到」。

    **群里缺 role 返回 ``UNKNOWN``**：某些 OneBot 实现（或某些事件类型，
    比如匿名/临时会话）不给 ``sender.role``。填 ``MEMBER`` 会是一个
    未经证实的断言——万一那个没给 role 的恰恰是群主，模型就会轻视他。
    """
    if not is_group:
        return MemberRole.MEMBER
    return _ONE_ROLE_MAP.get(sender_role(sender), MemberRole.UNKNOWN)


def event_to_message(
    event: Mapping[str, Any],
    *,
    self_id: str = "",
    group_prefix: str = "/",
) -> IncomingMessage | None:
    """把一条 OneBot v11 事件转成框架消息；不该处理的返回 ``None``。

    参数
    ----
    event:
        原始事件 dict。OneBot v11 的 ``post_type="message"`` 事件。
    self_id:
        机器人自己的 QQ 号。用于挡掉自己发的消息、判断 ``at`` 是不是自己。
        空串表示未知（此时 ``mentions_me`` 只能靠 ``at all`` 置真）。
    group_prefix:
        群聊指令前缀。空串表示不识别指令前缀（也不会去剥正文）。

    返回
    ----
    ``IncomingMessage`` 或 ``None``。**不抛异常**：一条畸形事件不该把读循环
    带崩。所有字段问题都通过返回 ``None`` 表达，需要细节时看 WARNING 日志。
    """
    # 1. 只处理消息事件。notice / request / meta_event / message_sent 全部丢弃。
    #    message_sent 是「自己发出的消息回显」，NapCat 默认不开，开了也应当忽略。
    if post_type(event) != "message":
        return None

    message_type = event.get("message_type")
    if message_type not in (MESSAGE_TYPE_GROUP, MESSAGE_TYPE_PRIVATE):
        # discuss（讨论组）在 OneBot v11 里已被移除；未知类型一律不碰。
        logger.debug("忽略不支持的 message_type=%r", message_type)
        return None

    user_id = id_str(event.get("user_id"))
    if not user_id:
        logger.warning("消息事件缺少 user_id，已丢弃")
        return None

    # 2. 自己发的。NapCat 配了 reportSelfMessage=false，但别的实现可能开着。
    #    这道闸是最后一道保险：漏一次 bot 就会跟自己对喷到平台风控。
    self_key = id_str(self_id)
    if self_key and user_id == self_key:
        return None

    is_group = message_type == MESSAGE_TYPE_GROUP

    # 3. 会话位置。群里是群号，私聊是用户号——框架的 session 规则依赖这一点。
    if is_group:
        channel_id = id_str(event.get("group_id"))
        if not channel_id:
            logger.warning("群消息缺少 group_id，已丢弃")
            return None
    else:
        channel_id = user_id

    # 4. 消息段 → 纯文本 + 三个标记。
    segments = normalize_segments(event.get("message"))
    parsed = segments_to_text(segments, self_id=self_key)

    text = parsed.text
    # 群里的指令前缀交给模型没有意义，去掉（与 v1 行为一致）；私聊保留原文。
    if is_group:
        text = _strip_command_prefix(text, group_prefix)

    # 5. is_command 按**去前缀之前**的文本判断。
    #    注意：@ 段转成 "@昵称" 之后位于句首，所以 "@bot /help" 里的 "/help"
    #    不算指令前缀——这与 v1 一致（前缀判定是「整条消息以它开头」）。
    #    真正的 @bot 消息靠 mentions_me 命中，不依赖这个标记。
    has_prefix = bool(group_prefix) and parsed.text.startswith(group_prefix)

    # 6. 媒体附件。只搬元信息，不下载（见模块注释）。
    attachments = media_attachments(segments)

    return IncomingMessage(
        platform=PLATFORM,
        channel_id=channel_id,
        user_id=user_id,
        text=text,
        is_group=is_group,
        mentions_me=parsed.mentions_me,
        is_command=has_prefix,
        user_name=sender_display_name(
            event.get("sender"), user_id, is_group=is_group
        ),
        message_id=id_str(event.get("message_id")),
        reply_to_id=parsed.reply_to_id,
        raw=event,
        timestamp_ms=event_timestamp_ms(event),
        attachments=attachments,
        # 身份：OneBot 的 ``sender.role`` 直接给出群角色，不用额外 API。
        role=_role_of(event.get("sender"), is_group=is_group),
        # handle 留空：QQ 号本身就是 id，没有「另一个稳定句柄」这回事。
        # （``sender.card`` 是群名片，会改，不是句柄。）
        handle="",
        # is_bot 留 False：OneBot v11 的 sender 里**没有**可靠的 bot 标记。
        # 某些实现会塞 ``is_bot`` 或 ``robot``，但那不是标准字段，靠它判断
        # 等于把「某个实现的私有扩展」变成框架依赖。
        is_bot=False,
    )


__all__ = ["PLATFORM", "event_to_message"]
