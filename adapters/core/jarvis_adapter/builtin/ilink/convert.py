"""iLink 消息 → :class:`~jarvis_adapter.message.IncomingMessage`。

**这是本插件唯一独有的语义逻辑**：框架管「要不要回 / 会话 id / 调 Jarvis /
分段」，只有「iLink 的一条 ``msgs[]`` 元素到底算不算一条消息、算谁说的」
必须由 iLink 插件回答。

为什么单独成文件
----------------
它只依赖「一个 dict + 两个标量配置」，没有任何网络 / IO。于是单测可以直接
喂官方文档里给的消息形状，不用起 HTTP 服务、不用打桩。

转换规则
--------
=========================  ==================================================
输入                        输出
=========================  ==================================================
``message_type == 1``       用户消息，正常转
``message_type == 2``       机器人自己发的 → ``None``（防自问自答）
``from_user_id`` 缺失        ``None``（连是谁发的都不知道，session_id 都拼不出）
``from_user_id`` == bot_id   ``None``（自己发的回显，同样防循环）
``item_list`` 为空           ``text=""``，交给 Router 判 EMPTY（不在这里丢）
``group_id`` 非空            **忽略**：iLink 只支持私聊，字段语义未知
``channel_id``              ``from_user_id``（私聊：会话位置 == 对方）
``is_group``                恒 ``False``
``mentions_me``             恒 ``False``（私聊没有 @ 概念）
``is_command``              ``text`` 以 ``command_prefix`` 开头
``user_name``               恒空（协议不带昵称；框架回落到 user_id）
``reply_to_id``             ``item_list[].ref_msg`` 里能读到的原消息 id
=========================  ==================================================

Item 类型 → 文本
----------------
=========================  ==================================================
``type``                   转出的文本
=========================  ==================================================
1 ``text_item``            ``text_item.text``
2 ``image_item``           ``[图片]``
3 ``voice_item``           ``voice_item.text``（转写）优先，否则 ``[语音]``
4 ``file_item``            ``[文件] <file_name>``（有名字就带上）
5 ``video_item``           ``[视频]``
11 ``tool_call_start_item`` ``[工具调用: <tool_name>]``
12 ``tool_call_result_item`` ``[工具结果]``
其它                        ``[<type>]``
=========================  ==================================================

**为什么语音优先用转写**：``voice_item.text`` 是微信自己做的语音转文字，
有就直接用——模型能读懂内容，比 ``[语音]`` 有用得多。没有转写才退化。
这也是 AstrBot 的做法（``_message_text_from_item_list`` 里 type 3 分支）。

关于群聊
--------
**不做。** iLink 协议层面只有私聊：

- 官方 Node 客户端 ``chatTypes: ["direct"]``、``groupPolicy: "disabled"``；
- ``group_id`` 在 1 万个文件的仓库里**只出现在类型定义中一处，零处读取**；
- 官方文档自己写：「``group_id`` 等字段只表示类型定义包含该字段，
  不保证插件支持对应功能」。

所以即使报文里真带了 ``group_id``，这里也**故意忽略**它——按它拼会话 id
会把「语义未知的字段」变成「记忆隔离的依据」，一旦猜错就是串台。
``is_group`` 恒 ``False`` 是**协议事实**，不是没实现。

关于指令前缀：私聊**保留**前缀
------------------------------
QQ 插件的规则是「群里剥掉指令前缀，私聊保留原文」，理由是私聊里
``/etc/passwd``、``/dev/null`` 这类正文不能被误伤。iLink 也只有私聊，
同样的风险成立，所以这里保持一致：``is_command=True`` 但**正文不动**。

（企业微信插件在私聊里也剥了前缀，那是它自己的取舍；两个插件的行为差异
来源于「企业微信的回复不依赖原文是否带斜杠」，而 iLink 的对话更接近聊天。）
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

from jarvis_adapter.message import IncomingMessage, MemberRole

from .api import ITEM_FILE, ITEM_IMAGE, ITEM_TEXT, ITEM_VIDEO, ITEM_VOICE, MESSAGE_TYPE_BOT

logger = logging.getLogger(__name__)

#: 本插件的平台名。与 ``plugin.toml`` 的 name、``ILinkAdapter.name`` 三处一致。
PLATFORM = "ilink"

#: 媒体 item → 占位符。模型看到就知道这里有个它看不见的东西。
MEDIA_PLACEHOLDERS: dict[int, str] = {
    ITEM_IMAGE: "[图片]",
    ITEM_VOICE: "[语音]",
    ITEM_FILE: "[文件]",
    ITEM_VIDEO: "[视频]",
}

#: 工具调用相关的 item 类型（OpenClaw 的自定义进度展示，不是微信原生能力）。
ITEM_TOOL_CALL_START = 11
ITEM_TOOL_CALL_RESULT = 12


def item_to_text(item: Mapping[str, Any]) -> str:
    """单个 ``MessageItem`` → 一行文本。**永不抛异常。**

    未知类型也要产出 ``[<type>]`` 而不是空串：空串会让整条消息变成
    「用户发了但 bot 没反应」，而 ``[42]`` 至少能让人在日志里看到端倪。
    """
    raw_type = item.get("type", 0)
    try:
        item_type = int(raw_type or 0)
    except (TypeError, ValueError):
        return f"[{raw_type}]"

    if item_type == ITEM_TEXT:
        text_item = item.get("text_item")
        if isinstance(text_item, Mapping):
            value = text_item.get("text", "")
            return str(value).strip() if isinstance(value, str) else ""
        return ""

    if item_type == ITEM_VOICE:
        voice_item = item.get("voice_item")
        if isinstance(voice_item, Mapping):
            # 微信自己的语音转写优先。空串（不是 None）也算「没有转写」。
            transcript = voice_item.get("text", "")
            if isinstance(transcript, str) and transcript.strip():
                return transcript.strip()
        return MEDIA_PLACEHOLDERS[ITEM_VOICE]

    if item_type == ITEM_FILE:
        file_item = item.get("file_item")
        if isinstance(file_item, Mapping):
            name = file_item.get("file_name", "")
            if isinstance(name, str) and name.strip():
                return f"[文件] {name.strip()}"
        return MEDIA_PLACEHOLDERS[ITEM_FILE]

    if item_type in MEDIA_PLACEHOLDERS:
        return MEDIA_PLACEHOLDERS[item_type]

    if item_type == ITEM_TOOL_CALL_START:
        start_item = item.get("tool_call_start_item")
        if isinstance(start_item, Mapping):
            name = start_item.get("tool_name", "")
            if isinstance(name, str) and name.strip():
                return f"[工具调用: {name.strip()}]"
        return "[工具调用]"

    if item_type == ITEM_TOOL_CALL_RESULT:
        return "[工具结果]"

    return f"[{item_type}]"


def item_list_to_text(item_list: Any) -> str:
    """``item_list`` → 一段纯文本。多段用换行连接（与 AstrBot 一致）。"""
    if not isinstance(item_list, list):
        return ""

    parts: list[str] = []
    for item in item_list:
        if not isinstance(item, Mapping):
            continue
        text = item_to_text(item)
        if text:
            parts.append(text)
    return "\n".join(parts).strip()


def _reply_to_id(item_list: Any) -> str:
    """从 ``item_list[].ref_msg`` 里取被引用消息的 id。读不到返回空串。

    协议里的 ``ref_msg`` 形状是「一个包裹着被引用消息的 dict」，AstrBot 读的是
    ``ref_msg.message_item``。这里兼容三种位置（``message_id`` / ``msg_id`` /
    ``message_item.message_id``），因为官方类型里三处都可能出现，
    而「读不到就空着」对 ``reply_to_id`` 是可接受的降级。
    """
    if not isinstance(item_list, list):
        return ""
    for item in item_list:
        if not isinstance(item, Mapping):
            continue
        ref = item.get("ref_msg")
        if not isinstance(ref, Mapping):
            continue
        # 1) 被引用消息直接挂在 ref_msg 下
        for key in ("message_id", "msg_id"):
            value = ref.get(key)
            if value not in (None, "", 0):
                return _id_str(value)
        # 2) 被引用消息在 ref_msg.message_item 里
        inner = ref.get("message_item")
        if isinstance(inner, Mapping):
            for key in ("message_id", "msg_id"):
                value = inner.get(key)
                if value not in (None, "", 0):
                    return _id_str(value)
            for inner_item in inner.get("item_list") or []:
                if not isinstance(inner_item, Mapping):
                    continue
                for key in ("message_id", "msg_id"):
                    value = inner_item.get(key)
                    if value not in (None, "", 0):
                        return _id_str(value)
    return ""


def _id_str(value: Any) -> str:
    """id → 字符串。

    ``message_id`` 在协议里是 **uint64**。JS 侧会丢精度（源码专门做了
    ``parseWeixinApiJson`` 做字符串化预处理），Python 的 int 是任意精度，
    所以这里只需要 ``str()``——但要去掉浮点尾巴：如果上游把它当 float 传进来
    （``1.767e18``），``str()`` 会得到 ``'1.767e+18'`` 这种不可用作 id 的东西。
    """
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        # 整数值的 float 才能安全转；带小数的说明上游已经丢了精度。
        if value.is_integer():
            return str(int(value))
        return ""
    if isinstance(value, str):
        return value.strip()
    return ""


def _timestamp_ms(value: Any) -> int:
    """``create_time_ms`` → 毫秒。非法/缺失返回 0。

    协议字段是 ``create_time_ms``（已经是毫秒），但 AstrBot 同时兼容
    ``create_time``（秒）。判断依据是量级：> 1e12 一定是毫秒
    （1e12 ms ≈ 2001 年；1e12 s ≈ 3 万年）。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    number = int(value)
    if number <= 0:
        return 0
    if number > 10**12:
        return number
    return number * 1000


def message_to_incoming(
    msg: Mapping[str, Any],
    *,
    bot_id: str = "",
    command_prefix: str = "/",
    raw: Any = None,
) -> IncomingMessage | None:
    """一条 ``msgs[]`` 元素 → ``IncomingMessage``；不该处理的返回 ``None``。

    参数
    ----
    msg:
        ``getupdates`` 响应里 ``msgs`` 数组的一个元素。
    bot_id:
        自己的 ``ilink_bot_id``。用于挡掉「服务端把我自己发的消息也推回来」
        造成的自问自答循环。
    command_prefix:
        指令前缀。空串表示不识别指令（``is_command`` 恒 False，正文不动）。
    raw:
        放进 ``IncomingMessage.raw`` 的东西。框架完全不看它。

    返回
    ----
    ``IncomingMessage`` 或 ``None``。**不抛异常**：一条畸形报文不该让长轮询
    循环崩掉——崩了就是「整个号掉线」，而丢一条脏消息只是少回一句。
    """
    if not isinstance(msg, Mapping):
        logger.warning("iLink 消息不是映射（%s），已丢弃", type(msg).__name__)
        return None

    # 1. 机器人自己发的消息：``message_type=2``。getupdates 通常不会把它推回来，
    #    但真推回来时必须挡住——否则 bot 会回复自己的回复，无限循环。
    raw_type = msg.get("message_type", 1)
    try:
        message_type = int(raw_type or 1)
    except (TypeError, ValueError):
        message_type = 1
    if message_type == MESSAGE_TYPE_BOT:
        logger.debug("忽略 bot 自己发的消息（message_type=2）")
        return None

    from_user_id = _id_str(msg.get("from_user_id"))
    if not from_user_id:
        logger.warning("iLink 消息缺少 from_user_id，已丢弃: %s", sorted(msg))
        return None

    # 2. 服务端把「自己发给自己」的回显推回来时，from_user_id 会等于 bot_id。
    #    这条同样要挡（双保险：message_type 有时是 1）。
    if bot_id and from_user_id == bot_id:
        logger.debug("忽略发件人==bot_id 的消息（自回显）")
        return None

    # 3. to_user_id 不是自己时，这条消息不是发给我们的。多 bot 共用一个
    #    token 的场景不存在，但配置错（填了别人的 bot_id）会全部漏掉，
    #    留一条日志比静默丢弃好。
    to_user_id = _id_str(msg.get("to_user_id"))
    if bot_id and to_user_id and to_user_id != bot_id:
        logger.debug(
            "忽略发给 %s 的消息（本 bot 是 %s）", to_user_id, bot_id
        )
        return None

    item_list = msg.get("item_list") or []
    text = item_list_to_text(item_list)

    prefix = command_prefix or ""
    is_command = bool(prefix) and text.startswith(prefix)
    # 私聊不剥前缀（理由见模块注释：避免误伤 /etc/passwd 这类正文）。

    message_id = _id_str(msg.get("message_id")) or _id_str(msg.get("msg_id"))
    create_time = msg.get("create_time_ms")
    if create_time in (None, ""):
        create_time = msg.get("create_time")

    return IncomingMessage(
        platform=PLATFORM,
        # 私聊：会话位置就是对方。
        channel_id=from_user_id,
        user_id=from_user_id,
        text=text,
        is_group=False,
        mentions_me=False,
        is_command=is_command,
        # 协议不带昵称（只有 ``xxx@im.wechat`` 这种 id）。要人名得另找接口，
        # 而 iLink 没有通讯录 API（研究文档 §5.5）。留空，框架回落到 user_id。
        user_name="",
        message_id=message_id,
        reply_to_id=_reply_to_id(item_list),
        raw=raw if raw is not None else dict(msg),
        timestamp_ms=_timestamp_ms(create_time),
        # iLink 协议不带群角色（而且只支持私聊，见模块头「关于群聊」）。
        # 一对一里恒 MEMBER 是**确定事实**，不是「没拿到」。
        role=MemberRole.MEMBER,
        # handle 留空：协议里只有 ``xxx@im.wechat`` 这种 id，没有昵称/句柄。
        handle="",
        # is_bot 恒 False：iLink 不发 bot 标记；bot 自己发的消息靠
        # ``message_type == 2`` 与 ``from_user_id == bot_id`` 两道闸挡住。
        is_bot=False,
    )


__all__ = [
    "ITEM_TOOL_CALL_RESULT",
    "ITEM_TOOL_CALL_START",
    "MEDIA_PLACEHOLDERS",
    "PLATFORM",
    "item_list_to_text",
    "item_to_text",
    "message_to_incoming",
]
