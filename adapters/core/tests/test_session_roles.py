"""``session.py`` 的角色前缀与成员上下文（``format_for_brain`` / ``format_context``）。

两块：

1. **``format_for_brain``**：群聊前缀里什么时候带角色标记。
   核心取舍是「MEMBER 不带」——``[member 小明(1)]`` 里有一半是零信息量
   的重复，每句都刷一遍只会把真正的信号（admin/owner/bot）淹掉。
2. **``format_context``**：给模型看的「本群成员」清单。
   注入时机（私聊/人太少不注入）、排序、截断提示、当前发言者单独一段。

刻意钉住的向后兼容点：
``roles=False`` 必须与改造前的输出**逐字节相同**（``[小明(1)] 你好``），
否则那些「模型被角色前缀搞糊涂」的部署没有退路。
"""

from __future__ import annotations

from jarvis_adapter.identity import MemberDirectory
from jarvis_adapter.message import IncomingMessage, MemberRole
from jarvis_adapter.session import (
    ROLE_LABELS,
    format_context,
    format_for_brain,
    make_session_id,
)

from .conftest import make_incoming

# --------------------------------------------------------------------------- #
# 构造器
# --------------------------------------------------------------------------- #


def group_msg(
    user_id: str = "10001",
    *,
    user_name: str = "张三",
    role: MemberRole = MemberRole.MEMBER,
    is_bot: bool = False,
    text: str = "我明天请假",
) -> IncomingMessage:
    return IncomingMessage(
        platform="test",
        channel_id="g1",
        user_id=user_id,
        text=text,
        is_group=True,
        user_name=user_name,
        role=role,
        is_bot=is_bot,
    )


def private_msg(
    user_id: str = "10001",
    *,
    user_name: str = "张三",
    role: MemberRole = MemberRole.ADMIN,
    is_bot: bool = False,
    text: str = "在吗",
) -> IncomingMessage:
    return IncomingMessage(
        platform="test",
        channel_id=user_id,
        user_id=user_id,
        text=text,
        is_group=False,
        user_name=user_name,
        role=role,
        is_bot=is_bot,
    )


def directory_with(*members: IncomingMessage) -> MemberDirectory:
    d = MemberDirectory()
    for m in members:
        d.remember(m)
    return d


# --------------------------------------------------------------------------- #
# 1. format_for_brain：前缀与角色标记
# --------------------------------------------------------------------------- #


class TestFormatForBrainBasics:
    def test_private_has_no_prefix(self) -> None:
        """一对一没有歧义，前缀纯属噪音。"""
        assert format_for_brain(private_msg(text="在吗")) == "在吗"

    def test_private_ignores_admin_role(self) -> None:
        """私聊里即使是管理员也不该出现角色标记。"""
        out = format_for_brain(private_msg(role=MemberRole.OWNER))
        assert out == "在吗"

    def test_private_ignores_is_bot(self) -> None:
        assert format_for_brain(private_msg(is_bot=True)) == "在吗"

    def test_group_member_has_no_role_tag(self) -> None:
        """这是本特性最重要的取舍：普通成员不加标记。"""
        out = format_for_brain(group_msg(role=MemberRole.MEMBER))
        assert out == "[张三(10001)] 我明天请假"
        assert "member" not in out

    def test_group_unknown_has_no_role_tag(self) -> None:
        """UNKNOWN 与 MEMBER 一样安静：标「未知」只是废话。"""
        out = format_for_brain(group_msg(role=MemberRole.UNKNOWN))
        assert out == "[张三(10001)] 我明天请假"

    def test_group_guest_has_no_role_tag(self) -> None:
        """访客也不标：陌生人不需要每句提醒。"""
        out = format_for_brain(group_msg(role=MemberRole.GUEST))
        assert out == "[张三(10001)] 我明天请假"

    def test_group_admin_gets_tag(self) -> None:
        out = format_for_brain(group_msg(role=MemberRole.ADMIN))
        assert out == "[admin 张三(10001)] 我明天请假"

    def test_group_owner_gets_tag(self) -> None:
        out = format_for_brain(group_msg(role=MemberRole.OWNER))
        assert out == "[owner 张三(10001)] 我明天请假"

    def test_group_bot_gets_tag(self) -> None:
        out = format_for_brain(group_msg(is_bot=True, role=MemberRole.BOT))
        assert out == "[bot 张三(10001)] 我明天请假"

    def test_is_bot_wins_over_unknown_role(self) -> None:
        """Telegram 的 bot 角色恒 UNKNOWN，但 is_bot 一定准——以它为准。"""
        out = format_for_brain(group_msg(is_bot=True, role=MemberRole.UNKNOWN))
        assert out == "[bot 张三(10001)] 我明天请假"

    def test_admin_role_wins_over_is_bot(self) -> None:
        """真要两者都成立，权限标记更有信息量（bot 当管理员是可能的）。"""
        out = format_for_brain(group_msg(is_bot=True, role=MemberRole.ADMIN))
        assert out == "[admin 张三(10001)] 我明天请假"

    def test_falls_back_to_user_id_when_no_name(self) -> None:
        out = format_for_brain(group_msg(user_name="", role=MemberRole.ADMIN))
        assert out == "[admin 10001(10001)] 我明天请假"


class TestRolesFlagOff:
    def test_roles_false_reverts_to_old_format(self) -> None:
        """向后兼容的证明：与改造前的输出逐字节相同。"""
        msg = group_msg(role=MemberRole.ADMIN)
        assert format_for_brain(msg, roles=False) == "[张三(10001)] 我明天请假"

    def test_roles_false_also_suppresses_bot_tag(self) -> None:
        msg = group_msg(is_bot=True, role=MemberRole.BOT)
        assert format_for_brain(msg, roles=False) == "[张三(10001)] 我明天请假"

    def test_roles_false_on_private_is_identical(self) -> None:
        assert format_for_brain(private_msg(), roles=False) == "在吗"

    def test_roles_is_keyword_only(self) -> None:
        """位置参数传 roles 必须报错——否则将来加参数会撞车。"""
        import pytest

        with pytest.raises(TypeError):
            format_for_brain(group_msg(), False)  # type: ignore[misc]


class TestBackwardCompatibility:
    def test_existing_callers_unaffected(self) -> None:
        """老调用方不传 roles，行为与 923 个老测试期望的一致。"""
        msg = make_incoming(
            is_group=True, user_id="10086", user_name="小明", text="我明天请假"
        )
        assert format_for_brain(msg) == "[小明(10086)] 我明天请假"

    def test_body_kept_verbatim(self) -> None:
        """正文不做 strip：缩进和空行可能是代码块的一部分。"""
        body = "  代码：\n    x = 1\n"
        msg = group_msg(text=body)
        assert format_for_brain(msg).endswith(body)

    def test_session_id_unaffected_by_roles(self) -> None:
        """角色是「内容」，不该动会话隔离键。"""
        admin = group_msg(role=MemberRole.ADMIN)
        member = group_msg(role=MemberRole.MEMBER)
        assert make_session_id(admin) == make_session_id(member)

    def test_reply_target_still_uses_display_name_and_id(self) -> None:
        """回复时要引用的是「谁」，前缀格式变了但这两个字段没变。"""
        out = format_for_brain(group_msg(role=MemberRole.ADMIN))
        assert "张三" in out and "10001" in out

    def test_blank_user_name_blank_collapses(self) -> None:
        msg = make_incoming(is_group=True, user_id="42", user_name="   ", text="t")
        assert format_for_brain(msg) == "[42(42)] t"


# --------------------------------------------------------------------------- #
# 2. format_context：本群成员清单
# --------------------------------------------------------------------------- #


class TestFormatContextGuards:
    def test_private_returns_empty(self) -> None:
        """一对一里「成员清单」只有自己，纯噪音。"""
        d = directory_with(private_msg())
        assert format_context(private_msg(), d) == ""

    def test_private_returns_empty_even_with_other_records(self) -> None:
        d = MemberDirectory()
        d.remember(group_msg("a"))
        d.remember(group_msg("b"))
        assert format_context(private_msg(), d) == ""

    def test_single_member_returns_empty(self) -> None:
        """只有一个人说话 → 清单是当前发言者的复制粘贴。"""
        first = group_msg("10001")
        d = directory_with(first)
        assert format_context(first, d) == ""

    def test_two_members_starts_emitting(self) -> None:
        a = group_msg("10001", user_name="张三")
        b = group_msg("10002", user_name="李四")
        d = directory_with(a, b)
        assert format_context(a, d) != ""

    def test_empty_directory_returns_empty(self) -> None:
        assert format_context(group_msg(), MemberDirectory()) == ""


class TestFormatContextContent:
    def test_contains_header(self) -> None:
        a = group_msg("10001", user_name="张三")
        b = group_msg("10002", user_name="李四")
        d = directory_with(a, b)
        assert "【本群成员】" in format_context(a, d)

    def test_lists_members_with_id_and_count(self) -> None:
        a = group_msg("10001", user_name="张三")
        b = group_msg("10002", user_name="李四")
        d = directory_with(a, b)
        out = format_context(a, d)
        assert "- 张三(10001) 发言 1 次" in out
        assert "- 李四(10002) 发言 1 次" in out

    def test_labels_owner_and_admin(self) -> None:
        owner = group_msg("10001", user_name="张三", role=MemberRole.OWNER)
        admin = group_msg("10002", user_name="李四", role=MemberRole.ADMIN)
        d = directory_with(owner, admin)
        out = format_context(owner, d)
        assert "- 张三(10001) 群主 发言 1 次" in out
        assert "- 李四(10002) 管理员 发言 1 次" in out

    def test_member_has_no_label(self) -> None:
        """普通成员不写「成员」二字——与 format_for_brain 的取舍一致。"""
        a = group_msg("10001", user_name="张三")
        b = group_msg("10002", user_name="李四", role=MemberRole.MEMBER)
        d = directory_with(a, b)
        out = format_context(a, d)
        assert "- 李四(10002) 发言 1 次" in out
        assert "成员 " not in out

    def test_shows_accumulated_message_count(self) -> None:
        a = group_msg("10001", user_name="张三")
        b = group_msg("10002", user_name="李四")
        d = MemberDirectory()
        for _ in range(42):
            d.remember(a)
        d.remember(b)
        assert "- 张三(10001) 发言 42 次" in format_context(a, d)

    def test_sorted_by_activity(self) -> None:
        a = group_msg("10001", user_name="张三")
        b = group_msg("10002", user_name="李四")
        d = MemberDirectory()
        d.remember(a)
        for _ in range(5):
            d.remember(b)
        out = format_context(b, d)
        assert out.index("李四") < out.index("张三")

    def test_contains_current_speaker_section(self) -> None:
        a = group_msg("10001", user_name="张三", role=MemberRole.OWNER)
        b = group_msg("10002", user_name="李四")
        d = directory_with(a, b)
        out = format_context(a, d)
        assert "【当前发言者】" in out
        assert "【当前发言者】张三(10001) 群主" in out

    def test_speaker_section_has_no_label_for_member(self) -> None:
        a = group_msg("10001", user_name="张三", role=MemberRole.MEMBER)
        b = group_msg("10002", user_name="李四")
        d = directory_with(a, b)
        out = format_context(a, d)
        # 行尾不能有多余空格（rstrip 生效）。
        assert "【当前发言者】张三(10001)" in out
        assert "【当前发言者】张三(10001) \n" not in out
        assert out.endswith("【当前发言者】张三(10001)")

    def test_speaker_bot_label(self) -> None:
        a = group_msg("10001", user_name="机器人甲", is_bot=True, role=MemberRole.BOT)
        b = group_msg("10002", user_name="张三")
        d = directory_with(a, b)
        out = format_context(a, d)
        assert "【当前发言者】机器人甲(10001) 机器人" in out

    def test_speaker_outside_truncation_still_labelled(self) -> None:
        """当前发言者被截断在清单外时，角色仍要从消息本身取到。"""
        owner = group_msg("10001", user_name="张三", role=MemberRole.OWNER)
        d = MemberDirectory()
        d.remember(owner)
        # 让三个路人各说 5 句，稳稳排在只说了 1 句的群主前面。
        for i in range(3):
            for _ in range(5):
                d.remember(group_msg(f"u{i}", user_name=f"路人{i}"))
        out = format_context(owner, d, max_members=2)
        assert "【当前发言者】张三(10001) 群主" in out
        # 张三不在被列出的 2 个里（那 2 个是发言更多的路人）。
        assert "- 张三(10001)" not in out
        assert "（另有 2 人未列出）" in out


class TestFormatContextTruncation:
    def test_respects_max_members(self) -> None:
        speaker = group_msg("10001", user_name="张三")
        d = MemberDirectory()
        d.remember(speaker)
        for i in range(30):
            d.remember(group_msg(f"u{i}", user_name=f"路人{i}"))
        out = format_context(speaker, d, max_members=5)
        listed = [ln for ln in out.splitlines() if ln.startswith("- ")]
        assert len(listed) == 5

    def test_reports_hidden_count(self) -> None:
        """必须写出「还有几人未列出」，否则模型会以为清单是完整的。"""
        speaker = group_msg("10001", user_name="张三")
        d = MemberDirectory()
        d.remember(speaker)
        for i in range(20):
            d.remember(group_msg(f"u{i}", user_name=f"路人{i}"))
        out = format_context(speaker, d, max_members=5)
        # 21 人，列 5 个 → 还有 16 个。
        assert "（另有 16 人未列出）" in out

    def test_no_hidden_note_when_list_fits(self) -> None:
        a = group_msg("10001", user_name="张三")
        b = group_msg("10002", user_name="李四")
        d = directory_with(a, b)
        assert "未列出" not in format_context(a, d)

    def test_default_limit_is_20(self) -> None:
        speaker = group_msg("10001", user_name="张三")
        d = MemberDirectory()
        d.remember(speaker)
        for i in range(40):
            d.remember(group_msg(f"u{i}", user_name=f"路人{i}"))
        out = format_context(speaker, d)
        listed = [ln for ln in out.splitlines() if ln.startswith("- ")]
        assert len(listed) == 20

    def test_max_members_zero_clamped_to_one(self) -> None:
        """配置写错不该让输出变成空清单（那等于「群里没人」）。"""
        a = group_msg("10001", user_name="张三")
        b = group_msg("10002", user_name="李四")
        d = directory_with(a, b)
        out = format_context(a, d, max_members=0)
        listed = [ln for ln in out.splitlines() if ln.startswith("- ")]
        assert len(listed) == 1


class TestRoleLabels:
    def test_labels_cover_privileged_roles(self) -> None:
        assert ROLE_LABELS[MemberRole.OWNER] == "群主"
        assert ROLE_LABELS[MemberRole.ADMIN] == "管理员"
        assert ROLE_LABELS[MemberRole.BOT] == "机器人"
        assert ROLE_LABELS[MemberRole.GUEST] == "访客"

    def test_member_and_unknown_are_absent(self) -> None:
        """不在表里 = 不标。这是「普通人不刷标记」的实现方式。"""
        assert MemberRole.MEMBER not in ROLE_LABELS
        assert MemberRole.UNKNOWN not in ROLE_LABELS


class TestContextShape:
    def test_blank_line_between_list_and_speaker(self) -> None:
        """两段之间留空行，读起来是两块而不是一条长清单。"""
        a = group_msg("10001", user_name="张三")
        b = group_msg("10002", user_name="李四")
        d = directory_with(a, b)
        out = format_context(a, d)
        assert "\n\n【当前发言者】" in out

    def test_ends_with_speaker_line(self) -> None:
        a = group_msg("10001", user_name="张三")
        b = group_msg("10002", user_name="李四")
        d = directory_with(a, b)
        assert format_context(a, d).splitlines()[-1].startswith("【当前发言者】")

    def test_header_is_first_line(self) -> None:
        a = group_msg("10001", user_name="张三")
        b = group_msg("10002", user_name="李四")
        d = directory_with(a, b)
        assert format_context(a, d).splitlines()[0] == "【本群成员】"

    def test_uses_latest_name_from_directory(self) -> None:
        """有人改群名片后，清单要显示新名字。"""
        a = group_msg("10001", user_name="小明")
        b = group_msg("10002", user_name="李四")
        d = MemberDirectory()
        d.remember(a)
        d.remember(b)
        # 张三改名后再说话（消息里的名字也是新的）。
        renamed = group_msg("10001", user_name="明哥")
        d.remember(renamed)
        out = format_context(renamed, d)
        assert "- 明哥(10001)" in out
        assert "- 小明(10001)" not in out
