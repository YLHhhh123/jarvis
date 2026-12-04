"""企业微信回调 XML → :class:`~jarvis_adapter.message.IncomingMessage`。

**这是本插件唯一独有的语义逻辑**：框架管「要不要回 / 会话 id / 调 Jarvis / 分段」，
只有「企业微信的一条回调到底算不算一条消息、算谁说的」必须由企业微信插件回答。

为什么单独成文件
----------------
它只依赖：明文 XML 字符串 + 几个标量配置，没有任何网络/IO。
于是单测可以直接喂官方文档里的报文，不用起服务、不用打桩。

转换规则
--------
=========================  ==========================================================
输入                       输出
=========================  ==========================================================
``MsgType=text``           ``text = Content``
``MsgType=image``          ``[图片]``
``MsgType=voice``          ``[语音]``
``MsgType=video``          ``[视频]``
``MsgType=location``       ``[位置]``
``MsgType=link``           ``[链接]``
``MsgType=event``          ``None``（菜单点击/进入应用等是事件，不是聊天消息）
其它未知 ``MsgType``       ``[类型名]``，例如 ``[weird]``
``Content`` 为空/缺失       ``None``（纯空白消息不该进 Router）
``FromUserName`` 缺失      ``None``（连是谁发来的都不知道）
``channel_id``             ``FromUserName``（应用消息是私聊形态，没有群概念）
``is_group``               恒 ``False``（见下方「关于群」）
``mentions_me``            恒 ``False``（私聊没有 @ 概念）
``is_command``             ``Content`` 以 ``command_prefix`` 开头
``message_id``             ``MsgId``（事件没有，回落空串）
``timestamp_ms``           ``CreateTime``（秒）× 1000
=========================  ==========================================================

关于群
------
企业微信的「群聊」有两条路，都不属于第一版的成本范围：

1. **群机器人 webhook** —— 只能发、不能收，收不到任何群消息。
2. **应用群会话 / 会话存档** —— 前者要求应用有 ``chat`` 权限且要额外建群、
   维护 chatid 生命周期；后者是付费能力、需要独立拉取队列。

所以本插件第一版**只做应用消息的单聊**。群消息（如果企业微信真的推过来，
比如应用被配置在群会话里）会被 ``MsgType`` 正常转换成消息，但 ``is_group``
仍然是 ``False`` —— 会话 id 会退化成 ``wecom:private:<userid>``。
这是**已知限制**，不是 bug；写在这里以免后来的人以为是漏了字段。
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from typing import Any

from jarvis_adapter.message import IncomingMessage, MemberRole

logger = logging.getLogger(__name__)

#: 本插件的平台名。与 ``plugin.toml`` 的 name、``WeComAdapter.name`` 三处一致。
PLATFORM = "wecom"

#: 非文本消息 → 文本占位符。模型看到 ``[图片]`` 就知道这里有个它看不见的东西。
MEDIA_PLACEHOLDERS: dict[str, str] = {
    "image": "[图片]",
    "voice": "[语音]",
    "video": "[视频]",
    "location": "[位置]",
    "link": "[链接]",
}


class CallbackXmlError(ValueError):
    """回调 XML 结构不对（缺根节点、缺 Encrypt 等）。"""


def _text_of(node: ET.Element | None) -> str:
    """取节点文本，``None`` → 空串，并去掉首尾空白。"""
    if node is None or node.text is None:
        return ""
    return node.text.strip()


def parse_callback_envelope(xml_text: str) -> dict[str, str]:
    """解析**加密信封**：``<xml><ToUserName/><Encrypt/><AgentID/></xml>``。

    为什么单独一个函数：信封的解密发生在适配器里（``adapter.py``），
    但它和消息解析共用同一套 XML 容错规则。分开之后，"信封解析"可以被
    单独测（比如"没有 Encrypt 节点"这种畸形报文）。
    """
    root = _parse_root(xml_text)
    envelope = {
        "to_user_name": _text_of(root.find("ToUserName")),
        "encrypt": _text_of(root.find("Encrypt")),
        "agent_id": _text_of(root.find("AgentID")),
    }
    if not envelope["encrypt"]:
        raise CallbackXmlError(
            "回调 XML 缺少 Encrypt 节点：企业微信的 POST 一定是加密的，"
            "这个报文不是企业微信发来的（或中间有代理改写了 body）"
        )
    return envelope


def _parse_root(xml_text: str) -> ET.Element:
    """把 XML 文本解析成根节点，统一抛 :class:`CallbackXmlError`。"""
    if not isinstance(xml_text, str) or not xml_text.strip():
        raise CallbackXmlError("回调 body 为空")
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise CallbackXmlError(f"回调 XML 解析失败: {exc}") from exc
    if root.tag != "xml":
        raise CallbackXmlError(f"回调 XML 根节点应为 <xml>，实际是 <{root.tag}>")
    return root


def parse_plain_message(
    xml_text: str,
) -> dict[str, str]:
    """解析**解密后的明文消息 XML**，返回字段字典。

    只做"结构 → 字典"，不做任何语义判断：判断在 :func:`xml_to_message` 里，
    这样测试可以分开验证"解析对不对"和"转换规则对不对"。
    """
    root = _parse_root(xml_text)
    return {
        "to_user_name": _text_of(root.find("ToUserName")),
        "from_user_name": _text_of(root.find("FromUserName")),
        "create_time": _text_of(root.find("CreateTime")),
        "msg_type": _text_of(root.find("MsgType")),
        "content": _text_of(root.find("Content")),
        "msg_id": _text_of(root.find("MsgId")),
        "agent_id": _text_of(root.find("AgentID")),
        "event": _text_of(root.find("Event")),
    }


def _timestamp_ms(create_time: str) -> int:
    """``CreateTime``（秒）→ 毫秒。非法值返回 0（插件没提供时间戳）。"""
    try:
        seconds = int(create_time)
    except (TypeError, ValueError):
        return 0
    if seconds <= 0:
        return 0
    # 企业微信给的是秒。已经像毫秒的值（长度远超秒级）原样返回，
    # 免得把 1.7e12 这种再乘 1000 溢出成天文数字。
    if seconds > 10**11:
        return seconds
    return seconds * 1000


def xml_to_message(
    xml_text: str,
    *,
    command_prefix: str = "/",
    expected_agent_id: str = "",
    raw: Any = None,
) -> IncomingMessage | None:
    """解密后的明文 XML → ``IncomingMessage``；不该处理的返回 ``None``。

    参数
    ----
    xml_text:
        解密后的明文 XML 字符串。
    command_prefix:
        指令前缀。空串表示不识别指令（``is_command`` 恒 False）。
    expected_agent_id:
        配置里的 ``agent_id``。非空时会校验报文里的 ``AgentID``：
        企业可能在一个回调 URL 上挂多个应用，AgentID 不匹配说明这条消息
        不是发给"我们"的，交给别的适配器去处理更合适。
    raw:
        放进 ``IncomingMessage.raw`` 的东西（通常是字段字典）。框架不看它。

    返回
    ----
    ``IncomingMessage`` 或 ``None``。**不抛异常**：一条畸形报文不该让回调
    服务崩掉——企业微信会重试三次，每次都崩等于三次都失败。需要细节看
    WARNING 日志。
    """
    try:
        fields = parse_plain_message(xml_text)
    except CallbackXmlError as exc:
        logger.warning("明文消息解析失败，已丢弃: %s", exc)
        return None

    msg_type = fields["msg_type"].lower()
    user_id = fields["from_user_name"]

    # 1. 事件不是"聊天消息"：菜单点击、进入应用、外部联系人变更都走这里。
    #    交给 Router 只会变成一条空消息，不如直接丢。
    if msg_type == "event":
        logger.debug("忽略事件回调 Event=%r", fields["event"])
        return None

    # 2. 没有发送者，连 session_id 都拼不出来。
    if not user_id:
        logger.warning("回调消息缺少 FromUserName，已丢弃")
        return None

    # 3. AgentID 校验：多应用共用一个回调 URL 时，靠它分流。
    if expected_agent_id and fields["agent_id"]:
        if fields["agent_id"] != expected_agent_id:
            logger.debug(
                "AgentID 不匹配（报文 %s / 配置 %s），跳过",
                fields["agent_id"],
                expected_agent_id,
            )
            return None

    # 4. 正文：文本取 Content，媒体取占位符，未知类型打 [类型名]。
    if msg_type == "text":
        text = fields["content"]
        if not text:
            # 纯空白消息进 Router 也只会被判 EMPTY，这里早点挡掉，
            # 免得日志里出现一堆"收到空消息"。
            logger.debug("文本消息 Content 为空，已丢弃")
            return None
    elif msg_type in MEDIA_PLACEHOLDERS:
        text = MEDIA_PLACEHOLDERS[msg_type]
    else:
        # 未知类型也要让模型知道"这里有一条我看不懂的消息"，
        # 而不是静默丢弃造成"用户发了但 bot 没反应"。
        text = f"[{msg_type or 'unknown'}]"

    prefix = command_prefix or ""
    is_command = bool(prefix) and text.startswith(prefix)
    if is_command:
        # 与 QQ 插件一致：指令前缀对模型没意义，去掉。企业微信是私聊，
        # 去掉是安全的（一对一没有"指令 vs 闲聊"的歧义）。
        text = text[len(prefix) :].lstrip()

    return IncomingMessage(
        platform=PLATFORM,
        # 应用消息是私聊形态：会话位置就是那个人。
        channel_id=user_id,
        user_id=user_id,
        text=text,
        is_group=False,
        mentions_me=False,
        is_command=is_command,
        # 企业微信回调**不带**姓名（只有 userid）。要人名得再调一次通讯录
        # API（user/get），那是每条消息一次额外往返，代价太大。留空，
        # 框架的 display_name 会回落到 user_id——语义上是对的。
        user_name="",
        message_id=fields["msg_id"],
        reply_to_id="",
        raw=raw if raw is not None else fields,
        timestamp_ms=_timestamp_ms(fields["create_time"]),
        # 企业微信应用消息没有「群成员角色」这个概念：回调里只有
        # FromUserName（userid），没有 owner/admin 之分，而「谁是管理员」
        # 属于通讯录 API 的范畴（要读 department/tag 权限）。
        # 所以恒 MEMBER —— 这是**确定事实**（一对一里人人平等），
        # 不是「没拿到」。
        role=MemberRole.MEMBER,
        # handle 留空：企业微信的 userid 就是人话（通常工号/拼音），
        # 没有第二个稳定句柄。
        handle="",
        # is_bot 恒 False：企业微信回调里没有 bot 标记，而真的机器人消息
        # 不会推到应用回调上（我们只收回给自己应用的消息）。
        is_bot=False,
    )


__all__ = [
    "MEDIA_PLACEHOLDERS",
    "PLATFORM",
    "CallbackXmlError",
    "parse_callback_envelope",
    "parse_plain_message",
    "xml_to_message",
]
