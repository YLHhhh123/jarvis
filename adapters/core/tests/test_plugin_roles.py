"""五个内置插件的身份字段（``role`` / ``is_bot`` / ``handle``）。

只测 ``convert`` 层（纯函数，只喂 dict）——身份映射是「协议 → 框架契约」
的翻译，与网络、连接、适配器生命周期都无关。

各平台的现实（为什么测试是这样写的）：

====================  =========  ========  ======================
平台                  role       is_bot    handle
====================  =========  ========  ======================
QQ（OneBot v11）      sender.role 无可靠字段 无（QQ 号即 id）
Telegram              UNKNOWN    from.is_bot  @username
Discord               UNKNOWN    author.bot   username
企业微信              MEMBER     False     无
iLink                 MEMBER     False     无
====================  =========  ========  ======================

Telegram/Discord 的 role 恒 ``UNKNOWN`` 是**第一版的已知限制**，不是 bug：
判断管理员需要额外的 API 往返（``getChatMember`` / 角色权限位），
每条消息一次太贵。测试把这个限制钉住，免得后人以为是漏了字段。
"""

from __future__ import annotations

from typing import Any

from jarvis_adapter.message import MemberRole

from jarvis_adapter.builtin.discord.convert import message_to_incoming
from jarvis_adapter.builtin.qq.convert import event_to_message
from jarvis_adapter.builtin.qq.onebot import sender_role
from jarvis_adapter.builtin.telegram.convert import update_to_message
from jarvis_adapter.builtin.ilink.convert import message_to_incoming as ilink_message
from jarvis_adapter.builtin.wecom.convert import xml_to_message

# --------------------------------------------------------------------------- #
# QQ（OneBot v11）
# --------------------------------------------------------------------------- #

SELF_ID = "10001"
GROUP_ID = "20002"
USER_ID = "30003"


def qq_event(role: str | None = "member", **sender_extra: Any) -> dict[str, Any]:
    """造一条 OneBot 群消息事件。``role=None`` 表示完全不带 role 键。"""
    sender: dict[str, Any] = {
        "user_id": int(USER_ID),
        "nickname": "昵称",
        "card": "群名片",
    }
    if role is not None:
        sender["role"] = role
    sender.update(sender_extra)
    return {
        "post_type": "message",
        "message_type": "group",
        "sub_type": "normal",
        "self_id": int(SELF_ID),
        "user_id": int(USER_ID),
        "group_id": int(GROUP_ID),
        "message_id": 4242,
        "message": [{"type": "text", "data": {"text": "你好"}}],
        "raw_message": "你好",
        "time": 1_700_000_000,
        "sender": sender,
    }


def qq_private(role: str | None = None) -> dict[str, Any]:
    sender: dict[str, Any] = {
        "user_id": int(USER_ID),
        "nickname": "昵称",
        "card": "",
    }
    if role is not None:
        sender["role"] = role
    return {
        "post_type": "message",
        "message_type": "private",
        "sub_type": "friend",
        "self_id": int(SELF_ID),
        "user_id": int(USER_ID),
        "message_id": 777,
        "message": [{"type": "text", "data": {"text": "在吗"}}],
        "raw_message": "在吗",
        "time": 1_700_000_000,
        "sender": sender,
    }


def qq(event: dict[str, Any]) -> Any:
    return event_to_message(event, self_id=SELF_ID, group_prefix="/")


class TestQqRole:
    def test_owner_maps_to_owner(self) -> None:
        msg = qq(qq_event(role="owner"))
        assert msg is not None
        assert msg.role is MemberRole.OWNER

    def test_admin_maps_to_admin(self) -> None:
        msg = qq(qq_event(role="admin"))
        assert msg is not None
        assert msg.role is MemberRole.ADMIN

    def test_member_maps_to_member(self) -> None:
        msg = qq(qq_event(role="member"))
        assert msg is not None
        assert msg.role is MemberRole.MEMBER

    def test_missing_role_is_unknown(self) -> None:
        """没给 ≠ 普通成员。可能是群主，只是实现没告诉我们。"""
        msg = qq(qq_event(role=None))
        assert msg is not None
        assert msg.role is MemberRole.UNKNOWN

    def test_empty_role_is_unknown(self) -> None:
        msg = qq(qq_event(role=""))
        assert msg is not None
        assert msg.role is MemberRole.UNKNOWN

    def test_unknown_role_value_is_unknown(self) -> None:
        """认不出的值当没给——原样透传会在 MemberRole() 那里炸。"""
        msg = qq(qq_event(role="administrator"))
        assert msg is not None
        assert msg.role is MemberRole.UNKNOWN

    def test_role_case_insensitive(self) -> None:
        """中转实现可能给 "Owner"，不该因此丢掉权限信息。"""
        msg = qq(qq_event(role="Owner"))
        assert msg is not None
        assert msg.role is MemberRole.OWNER

    def test_private_is_member_regardless(self) -> None:
        """私聊没有权限层级——这是确定事实，不是「没拿到」。"""
        msg = qq(qq_private(role="owner"))
        assert msg is not None
        assert msg.role is MemberRole.MEMBER

    def test_private_without_role_is_still_member(self) -> None:
        msg = qq(qq_private())
        assert msg is not None
        assert msg.role is MemberRole.MEMBER


class TestQqOtherIdentity:
    def test_is_bot_is_false(self) -> None:
        """OneBot v11 的 sender 没有可靠的 bot 标记。"""
        msg = qq(qq_event())
        assert msg is not None
        assert msg.is_bot is False

    def test_handle_is_empty(self) -> None:
        """QQ 号本身就是 id，没有第二个稳定句柄。"""
        msg = qq(qq_event())
        assert msg is not None
        assert msg.handle == ""

    def test_privileged_helper(self) -> None:
        owner = qq(qq_event(role="owner"))
        member = qq(qq_event(role="member"))
        assert owner is not None and member is not None
        assert owner.is_privileged is True
        assert member.is_privileged is False


class TestSenderRoleHelper:
    def test_returns_token(self) -> None:
        assert sender_role({"role": "owner"}) == "owner"
        assert sender_role({"role": "admin"}) == "admin"
        assert sender_role({"role": "member"}) == "member"

    def test_normalizes_case_and_space(self) -> None:
        assert sender_role({"role": " ADMIN "}) == "admin"

    def test_rejects_unknown(self) -> None:
        assert sender_role({"role": "administrator"}) == ""
        assert sender_role({"role": ""}) == ""
        assert sender_role({"role": None}) == ""
        assert sender_role({"role": 123}) == ""

    def test_handles_non_mapping(self) -> None:
        assert sender_role(None) == ""
        assert sender_role("sender") == ""
        assert sender_role([]) == ""

    def test_missing_key(self) -> None:
        assert sender_role({"nickname": "x"}) == ""


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #


def tg_update(
    *,
    is_bot: bool = False,
    username: str | None = "alice",
    user_id: int = 500,
    chat_type: str = "supergroup",
) -> dict[str, Any]:
    sender: dict[str, Any] = {
        "id": user_id,
        "is_bot": is_bot,
        "first_name": "Alice",
    }
    if username is not None:
        sender["username"] = username
    return {
        "update_id": 1,
        "message": {
            "message_id": 10,
            "date": 1_700_000_000,
            "chat": {"id": -1001234567890, "type": chat_type},
            "from": sender,
            "text": "你好",
        },
    }


def tg(update: dict[str, Any]) -> Any:
    return update_to_message(update, bot_id="999", bot_username="mybot")


class TestTelegramIdentity:
    def test_role_is_unknown(self) -> None:
        """第一版不调 getChatMember（每条消息一次 API 往返）。"""
        msg = tg(tg_update())
        assert msg is not None
        assert msg.role is MemberRole.UNKNOWN

    def test_role_unknown_for_owner_who_writes_message(self) -> None:
        """即使是真的群主，消息里也没有 role 字段——只能 UNKNOWN。"""
        msg = tg(tg_update())
        assert msg is not None
        assert msg.role is MemberRole.UNKNOWN

    def test_handle_has_at_prefix(self) -> None:
        msg = tg(tg_update(username="alice"))
        assert msg is not None
        assert msg.handle == "@alice"

    def test_handle_empty_when_no_username(self) -> None:
        msg = tg(tg_update(username=None))
        assert msg is not None
        assert msg.handle == ""

    def test_handle_does_not_double_at(self) -> None:
        """某些中转服务已经带了 @，避免拼成 @@alice。"""
        msg = tg(tg_update(username="@alice"))
        assert msg is not None
        assert msg.handle == "@alice"

    def test_handle_blank_username(self) -> None:
        msg = tg(tg_update(username="   "))
        assert msg is not None
        assert msg.handle == ""

    def test_normal_message_is_not_bot(self) -> None:
        msg = tg(tg_update(is_bot=False))
        assert msg is not None
        assert msg.is_bot is False

    def test_bot_message_is_dropped_before_reaching_framework(self) -> None:
        """防循环闸门：``from.is_bot`` 为真的 update 直接返回 None。

        所以框架层的 ``is_bot`` 实际上恒为 False——这是**有意的**：
        真正的 bot 消息不该进来，进来了就说明白名单放行了。
        """
        assert tg(tg_update(is_bot=True)) is None


# --------------------------------------------------------------------------- #
# Discord
# --------------------------------------------------------------------------- #


def dc_message(
    *,
    bot: bool = False,
    username: str = "alice",
    global_name: str | None = "Alice",
    guild_id: str = "900",
) -> dict[str, Any]:
    author: dict[str, Any] = {"id": "700", "username": username, "bot": bot}
    if global_name is not None:
        author["global_name"] = global_name
    data: dict[str, Any] = {
        "id": "1234",
        "type": 0,
        "channel_id": "800",
        "author": author,
        "content": "你好",
        "timestamp": "2026-12-05T10:00:00.000000+00:00",
    }
    if guild_id:
        data["guild_id"] = guild_id
    return data


def dc(data: dict[str, Any]) -> Any:
    return message_to_incoming(data, bot_id="999", command_prefix="!")


class TestDiscordIdentity:
    def test_role_is_unknown(self) -> None:
        """``member.roles`` 只有角色 id，判断权限位要额外查角色表。"""
        msg = dc(dc_message())
        assert msg is not None
        assert msg.role is MemberRole.UNKNOWN

    def test_role_unknown_even_with_role_ids(self) -> None:
        data = dc_message()
        data["member"] = {"roles": ["111", "222"]}
        msg = dc(data)
        assert msg is not None
        assert msg.role is MemberRole.UNKNOWN

    def test_handle_is_username(self) -> None:
        """句柄用 username（全局唯一），不是 global_name（可重名）。"""
        msg = dc(dc_message(username="alice_42", global_name="爱丽丝"))
        assert msg is not None
        assert msg.handle == "alice_42"

    def test_handle_ignores_global_name(self) -> None:
        msg = dc(dc_message(username="alice_42", global_name="完全不同的显示名"))
        assert msg is not None
        assert msg.handle == "alice_42"

    def test_handle_empty_when_no_username(self) -> None:
        data = dc_message()
        data["author"].pop("username", None)
        msg = dc(data)
        assert msg is not None
        assert msg.handle == ""

    def test_handle_no_discriminator_suffix(self) -> None:
        """discriminator 制度已废弃，不该拼出 name#0 这种串。"""
        msg = dc(dc_message(username="alice"))
        assert msg is not None
        assert "#" not in msg.handle

    def test_normal_message_is_not_bot(self) -> None:
        msg = dc(dc_message(bot=False))
        assert msg is not None
        assert msg.is_bot is False

    def test_bot_message_is_dropped_before_reaching_framework(self) -> None:
        """防循环闸门：``author.bot`` 为真的消息直接返回 None。"""
        assert dc(dc_message(bot=True)) is None

    def test_dm_has_no_guild(self) -> None:
        msg = dc(dc_message(guild_id=""))
        assert msg is not None
        assert msg.is_group is False
        assert msg.role is MemberRole.UNKNOWN


# --------------------------------------------------------------------------- #
# 企业微信
# --------------------------------------------------------------------------- #

WECOM_XML = """<xml>
<ToUserName><![CDATA[corp]]></ToUserName>
<FromUserName><![CDATA[zhangsan]]></FromUserName>
<CreateTime>1700000000</CreateTime>
<MsgType><![CDATA[text]]></MsgType>
<Content><![CDATA[你好]]></Content>
<MsgId>1234567890123456</MsgId>
<AgentID>1000002</AgentID>
</xml>"""


class TestWecomIdentity:
    def test_role_is_member(self) -> None:
        """应用消息没有群角色概念——一对一里人人平等，是确定事实。"""
        msg = xml_to_message(WECOM_XML)
        assert msg is not None
        assert msg.role is MemberRole.MEMBER

    def test_is_bot_false(self) -> None:
        msg = xml_to_message(WECOM_XML)
        assert msg is not None
        assert msg.is_bot is False

    def test_handle_empty(self) -> None:
        """userid 就是人话（工号/拼音），没有第二个句柄。"""
        msg = xml_to_message(WECOM_XML)
        assert msg is not None
        assert msg.handle == ""

    def test_not_privileged(self) -> None:
        msg = xml_to_message(WECOM_XML)
        assert msg is not None
        assert msg.is_privileged is False


# --------------------------------------------------------------------------- #
# iLink
# --------------------------------------------------------------------------- #


def ilink_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "message_type": 1,
        "from_user_id": "wxid_alice",
        "to_user_id": "bot_1",
        "message_id": 1_767_000_000_000_000_000,
        "create_time_ms": 1_700_000_000_000,
        "item_list": [{"type": 1, "text_item": {"text": "你好"}}],
    }
    base.update(overrides)
    return base


class TestIlinkIdentity:
    def test_role_is_member(self) -> None:
        """协议不带群角色，且只支持私聊 → 恒 MEMBER。"""
        msg = ilink_message(ilink_payload(), bot_id="bot_1")
        assert msg is not None
        assert msg.role is MemberRole.MEMBER

    def test_is_bot_false(self) -> None:
        msg = ilink_message(ilink_payload(), bot_id="bot_1")
        assert msg is not None
        assert msg.is_bot is False

    def test_handle_empty(self) -> None:
        msg = ilink_message(ilink_payload(), bot_id="bot_1")
        assert msg is not None
        assert msg.handle == ""

    def test_not_privileged(self) -> None:
        msg = ilink_message(ilink_payload(), bot_id="bot_1")
        assert msg is not None
        assert msg.is_privileged is False

    def test_group_id_still_ignored(self) -> None:
        """带了 group_id 也不影响身份：协议不支持群聊（见 convert 模块头）。"""
        msg = ilink_message(ilink_payload(group_id="g1"), bot_id="bot_1")
        assert msg is not None
        assert msg.is_group is False
        assert msg.role is MemberRole.MEMBER


# --------------------------------------------------------------------------- #
# 跨平台一致性
# --------------------------------------------------------------------------- #


class TestCrossPlatformInvariants:
    def test_every_platform_returns_enum(self) -> None:
        """所有插件都必须交出 MemberRole 实例，不能是裸字符串。"""
        values = [
            qq(qq_event(role="admin")),
            tg(tg_update()),
            dc(dc_message()),
            xml_to_message(WECOM_XML),
            ilink_message(ilink_payload(), bot_id="bot_1"),
        ]
        for msg in values:
            assert msg is not None
            assert isinstance(msg.role, MemberRole), msg.platform

    def test_every_platform_sets_is_bot_bool(self) -> None:
        values = [
            qq(qq_event()),
            tg(tg_update()),
            dc(dc_message()),
            xml_to_message(WECOM_XML),
            ilink_message(ilink_payload(), bot_id="bot_1"),
        ]
        for msg in values:
            assert msg is not None
            assert isinstance(msg.is_bot, bool), msg.platform

    def test_message_accepts_string_role_from_plugin(self) -> None:
        """插件很自然会写 ``role="admin"``；框架要能收敛成枚举。"""
        msg = ilink_message(ilink_payload(), bot_id="bot_1")
        assert msg is not None
        # 再造一条用字符串传 role 的，验证 __post_init__ 的容错。
        from jarvis_adapter.message import IncomingMessage

        loose = IncomingMessage(
            platform="x", channel_id="c", user_id="u", text="t", role="admin"  # type: ignore[arg-type]
        )
        assert loose.role is MemberRole.ADMIN
