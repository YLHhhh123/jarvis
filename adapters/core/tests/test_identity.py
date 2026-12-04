"""成员名册（``jarvis_adapter/identity.py``）。

这是「谁是谁」的唯一真相来源。测试分三块：

1. **创建与累加**：``remember`` 造出正确档案，重复发言只累加次数不改首次时间。
2. **查询**：``get`` / ``list_members`` / ``find_by_name`` / ``admins`` 的语义
   与排序稳定性——排序不稳定会让提示词里的「本群成员」随机抖动。
3. **容量与清理**：LRU 淘汰、``forget_channel``、``stats``。

刻意覆盖的边界：
- 同名（群里两个「小明」）——按名字找必须返回多条，不能只给第一条
- 改了名字——``user_name`` 要跟着最新一条变，而 ``first_seen_ms`` 不变
- 一人在两个群——必须是两条独立记录，否则「A 群管理员」的身份会漏到 B 群
- LRU 的「最久未用」定义——按**最后发言**而不是首次出现淘汰，
  否则活跃新人会被僵尸成员挤掉
"""

from __future__ import annotations

from jarvis_adapter.identity import Member, MemberDirectory
from jarvis_adapter.message import IncomingMessage, MemberRole

from .conftest import make_incoming

# --------------------------------------------------------------------------- #
# 构造器
# --------------------------------------------------------------------------- #


def msg(
    user_id: str = "u1",
    *,
    platform: str = "test",
    channel_id: str = "chan-1",
    user_name: str = "",
    role: MemberRole = MemberRole.UNKNOWN,
    handle: str = "",
    is_bot: bool = False,
    text: str = "hi",
) -> IncomingMessage:
    """造一条只改身份字段的消息。"""
    return IncomingMessage(
        platform=platform,
        channel_id=channel_id,
        user_id=user_id,
        text=text,
        user_name=user_name,
        role=role,
        handle=handle,
        is_bot=is_bot,
    )


# --------------------------------------------------------------------------- #
# 1. 创建与累加
# --------------------------------------------------------------------------- #


class TestRemember:
    def test_creates_member_with_all_fields(self) -> None:
        d = MemberDirectory()
        member = d.remember(
            msg(
                "10001",
                platform="qq",
                channel_id="g1",
                user_name="张三",
                role=MemberRole.OWNER,
                handle="",
            )
        )
        assert isinstance(member, Member)
        assert member.platform == "qq"
        assert member.channel_id == "g1"
        assert member.user_id == "10001"
        assert member.user_name == "张三"
        assert member.role is MemberRole.OWNER
        assert member.handle == ""
        assert member.message_count == 1
        # 首次出现与最后出现第一次是同一时刻（同一毫秒内允许相等）。
        assert member.first_seen_ms > 0
        assert member.first_seen_ms == member.last_seen_ms

    def test_second_message_increments_count_and_keeps_first_seen(self) -> None:
        d = MemberDirectory()
        first = d.remember(msg("u1", user_name="张三"))
        second = d.remember(msg("u1", user_name="张三"))
        assert second.message_count == 2
        assert second.first_seen_ms == first.first_seen_ms
        # 最后发言时间不会倒退（同毫秒内可能相等）。
        assert second.last_seen_ms >= first.last_seen_ms

    def test_count_accumulates_over_many_messages(self) -> None:
        d = MemberDirectory()
        for _ in range(7):
            member = d.remember(msg("u1"))
        assert member.message_count == 7

    def test_name_and_role_follow_latest_message(self) -> None:
        """群名片会改、有人会被提拔——档案要覆盖，不是锁定首次值。"""
        d = MemberDirectory()
        d.remember(msg("u1", user_name="小明", role=MemberRole.MEMBER))
        updated = d.remember(msg("u1", user_name="明哥", role=MemberRole.ADMIN))
        assert updated.user_name == "明哥"
        assert updated.role is MemberRole.ADMIN
        assert updated.message_count == 2

    def test_first_seen_survives_rename(self) -> None:
        d = MemberDirectory()
        first = d.remember(msg("u1", user_name="小明"))
        second = d.remember(msg("u1", user_name="明哥"))
        assert second.first_seen_ms == first.first_seen_ms

    def test_handle_follows_latest_message(self) -> None:
        d = MemberDirectory()
        d.remember(msg("u1", handle="@old"))
        updated = d.remember(msg("u1", handle="@new"))
        assert updated.handle == "@new"

    def test_returns_snapshot_not_live_object(self) -> None:
        """``Member`` 是 frozen 快照：拿到的旧对象不会被后续 remember 改动。"""
        d = MemberDirectory()
        first = d.remember(msg("u1"))
        d.remember(msg("u1"))
        assert first.message_count == 1  # 旧快照仍是当时的 1

    def test_empty_user_name_allowed(self) -> None:
        """插件拿不到名字是常态（企业微信/iLink），不该拒绝。"""
        d = MemberDirectory()
        member = d.remember(msg("u1", user_name=""))
        assert member.user_name == ""
        # display_name 回落 user_id。
        assert member.display_name == "u1"

    def test_display_name_prefers_user_name(self) -> None:
        d = MemberDirectory()
        member = d.remember(msg("u1", user_name="张三"))
        assert member.display_name == "张三"

    def test_display_name_treats_blank_as_missing(self) -> None:
        d = MemberDirectory()
        member = d.remember(msg("u1", user_name="   "))
        assert member.display_name == "u1"


class TestChannelIsolation:
    def test_same_person_in_two_groups_is_two_records(self) -> None:
        """「A 群管理员」的身份绝不能漏到 B 群。"""
        d = MemberDirectory()
        d.remember(msg("u1", channel_id="g1", role=MemberRole.OWNER))
        d.remember(msg("u1", channel_id="g2", role=MemberRole.MEMBER))

        a = d.get("test", "g1", "u1")
        b = d.get("test", "g2", "u1")
        assert a is not None and b is not None
        assert a.role is MemberRole.OWNER
        assert b.role is MemberRole.MEMBER
        assert a.message_count == 1 and b.message_count == 1

    def test_same_channel_on_two_platforms_is_two_records(self) -> None:
        d = MemberDirectory()
        d.remember(msg("u1", platform="qq", channel_id="1"))
        d.remember(msg("u1", platform="telegram", channel_id="1"))
        assert d.stats() == {"channels": 2, "members": 2}

    def test_stats_counts_channel_user_pairs(self) -> None:
        d = MemberDirectory()
        d.remember(msg("u1", channel_id="g1"))
        d.remember(msg("u2", channel_id="g1"))
        d.remember(msg("u1", channel_id="g2"))
        assert d.stats() == {"channels": 2, "members": 3}


# --------------------------------------------------------------------------- #
# 2. 查询
# --------------------------------------------------------------------------- #


class TestGet:
    def test_returns_none_for_unknown_member(self) -> None:
        d = MemberDirectory()
        assert d.get("test", "chan-1", "nobody") is None

    def test_returns_none_for_unknown_channel(self) -> None:
        d = MemberDirectory()
        d.remember(msg("u1", channel_id="g1"))
        assert d.get("test", "g2", "u1") is None

    def test_returns_none_for_unknown_platform(self) -> None:
        d = MemberDirectory()
        d.remember(msg("u1", platform="qq"))
        assert d.get("telegram", "chan-1", "u1") is None

    def test_returns_current_snapshot(self) -> None:
        d = MemberDirectory()
        d.remember(msg("u1", user_name="张三"))
        found = d.get("test", "chan-1", "u1")
        assert found is not None
        assert found.user_name == "张三"


class TestListMembers:
    def test_empty_channel_returns_empty_list(self) -> None:
        d = MemberDirectory()
        assert d.list_members("test", "nope") == []

    def test_sorted_by_message_count_desc(self) -> None:
        d = MemberDirectory()
        d.remember(msg("a"))
        for _ in range(3):
            d.remember(msg("b"))
        for _ in range(2):
            d.remember(msg("c"))

        order = [m.user_id for m in d.list_members("test", "chan-1")]
        assert order == ["b", "c", "a"]

    def test_tie_broken_by_last_seen_desc(self) -> None:
        """次数相同 → 更近说话的在前。没有这条，清单顺序会随机抖。"""
        d = MemberDirectory()
        d.remember(msg("old"))
        d.remember(msg("new"))
        order = [m.user_id for m in d.list_members("test", "chan-1")]
        assert order == ["new", "old"]

    def test_order_is_deterministic_across_calls(self) -> None:
        """两次调用必须给出同一顺序，否则提示词内容会抖动。"""
        d = MemberDirectory()
        for uid in ("c", "a", "b"):
            d.remember(msg(uid))
        first = [m.user_id for m in d.list_members("test", "chan-1")]
        second = [m.user_id for m in d.list_members("test", "chan-1")]
        assert first == second

    def test_list_does_not_touch_lru_order(self) -> None:
        """查询是旁观行为：不该让被翻过的僵尸成员挤掉活跃的人。"""
        d = MemberDirectory(max_members_per_channel=2)
        d.remember(msg("a"))
        d.remember(msg("b"))
        # 只查询 a，不「激活」它。
        d.list_members("test", "chan-1")
        d.get("test", "chan-1", "a")
        # 新成员进来，应该淘汰 a（最久未**发言**）。
        d.remember(msg("c"))
        assert d.get("test", "chan-1", "a") is None
        assert d.get("test", "chan-1", "b") is not None


class TestFindByName:
    def test_finds_by_substring(self) -> None:
        d = MemberDirectory()
        d.remember(msg("u1", user_name="张三（产品）"))
        found = d.find_by_name("test", "chan-1", "张三")
        assert [m.user_id for m in found] == ["u1"]

    def test_case_insensitive(self) -> None:
        d = MemberDirectory()
        d.remember(msg("u1", user_name="Alice"))
        assert d.find_by_name("test", "chan-1", "alice")
        assert d.find_by_name("test", "chan-1", "ALICE")
        assert d.find_by_name("test", "chan-1", "aLiCe")

    def test_duplicate_names_return_multiple(self) -> None:
        """群里两个「小明」——返回多条，由调用方决定怎么办。"""
        d = MemberDirectory()
        d.remember(msg("u1", user_name="小明"))
        d.remember(msg("u2", user_name="小明"))
        found = d.find_by_name("test", "chan-1", "小明")
        assert len(found) == 2
        assert {m.user_id for m in found} == {"u1", "u2"}

    def test_matches_handle(self) -> None:
        """Telegram 用户常被按 @username 称呼。"""
        d = MemberDirectory()
        d.remember(msg("u1", user_name="张三", handle="@zhangsan"))
        assert [m.user_id for m in d.find_by_name("test", "chan-1", "zhangsan")] == ["u1"]
        assert [m.user_id for m in d.find_by_name("test", "chan-1", "@zhangsan")] == ["u1"]

    def test_matches_user_id(self) -> None:
        """不记得名字只记得号时也能找。"""
        d = MemberDirectory()
        d.remember(msg("10001", user_name="张三"))
        assert [m.user_id for m in d.find_by_name("test", "chan-1", "1000")] == ["10001"]

    def test_empty_query_returns_empty(self) -> None:
        """空串是所有字符串的子串——放行等于「列出所有人」。"""
        d = MemberDirectory()
        d.remember(msg("u1", user_name="张三"))
        assert d.find_by_name("test", "chan-1", "") == []
        assert d.find_by_name("test", "chan-1", "   ") == []

    def test_no_match_returns_empty(self) -> None:
        d = MemberDirectory()
        d.remember(msg("u1", user_name="张三"))
        assert d.find_by_name("test", "chan-1", "李四") == []

    def test_results_sorted_by_activity(self) -> None:
        d = MemberDirectory()
        d.remember(msg("u1", user_name="小明"))
        for _ in range(3):
            d.remember(msg("u2", user_name="小明"))
        found = d.find_by_name("test", "chan-1", "小明")
        assert [m.user_id for m in found] == ["u2", "u1"]


class TestAdmins:
    def test_returns_only_owner_and_admin(self) -> None:
        d = MemberDirectory()
        d.remember(msg("owner", user_name="群主", role=MemberRole.OWNER))
        d.remember(msg("admin", user_name="管理", role=MemberRole.ADMIN))
        d.remember(msg("member", user_name="群众", role=MemberRole.MEMBER))
        d.remember(msg("bot", user_name="机器人", role=MemberRole.BOT))
        d.remember(msg("unknown", user_name="未知", role=MemberRole.UNKNOWN))
        d.remember(msg("guest", user_name="访客", role=MemberRole.GUEST))

        ids = {m.user_id for m in d.admins("test", "chan-1")}
        assert ids == {"owner", "admin"}

    def test_empty_when_no_privileged_members(self) -> None:
        d = MemberDirectory()
        d.remember(msg("u1", role=MemberRole.MEMBER))
        assert d.admins("test", "chan-1") == []

    def test_unknown_channel_returns_empty(self) -> None:
        d = MemberDirectory()
        assert d.admins("test", "nope") == []

    def test_ordered_by_activity(self) -> None:
        d = MemberDirectory()
        d.remember(msg("admin", role=MemberRole.ADMIN))
        for _ in range(4):
            d.remember(msg("owner", role=MemberRole.OWNER))
        assert [m.user_id for m in d.admins("test", "chan-1")] == ["owner", "admin"]

    def test_promotion_removes_from_list(self) -> None:
        """被降级的人必须从管理员名单里消失。"""
        d = MemberDirectory()
        d.remember(msg("u1", role=MemberRole.ADMIN))
        assert len(d.admins("test", "chan-1")) == 1
        d.remember(msg("u1", role=MemberRole.MEMBER))
        assert d.admins("test", "chan-1") == []


# --------------------------------------------------------------------------- #
# 3. 容量与清理
# --------------------------------------------------------------------------- #


class TestLruEviction:
    def test_evicts_least_recently_active(self) -> None:
        d = MemberDirectory(max_members_per_channel=2)
        d.remember(msg("a"))
        d.remember(msg("b"))
        d.remember(msg("c"))  # 超限 → 淘汰 a

        assert d.get("test", "chan-1", "a") is None
        assert d.get("test", "chan-1", "b") is not None
        assert d.get("test", "chan-1", "c") is not None

    def test_speaking_again_refreshes_recency(self) -> None:
        """a 重新发言后就不再是最旧的，下一个该淘汰 b。"""
        d = MemberDirectory(max_members_per_channel=2)
        d.remember(msg("a"))
        d.remember(msg("b"))
        d.remember(msg("a"))  # a 刷新，b 变成最旧
        d.remember(msg("c"))  # → 淘汰 b

        assert d.get("test", "chan-1", "a") is not None
        assert d.get("test", "chan-1", "b") is None
        assert d.get("test", "chan-1", "c") is not None

    def test_eviction_refreshed_member_keeps_count(self) -> None:
        """刷新 LRU 不该重置发言次数（那是另一个字段的职责）。"""
        d = MemberDirectory(max_members_per_channel=2)
        d.remember(msg("a"))
        d.remember(msg("a"))
        d.remember(msg("b"))
        member = d.remember(msg("a"))
        assert member.message_count == 3

    def test_capacity_never_exceeded(self) -> None:
        d = MemberDirectory(max_members_per_channel=3)
        for i in range(20):
            d.remember(msg(f"u{i}"))
        assert d.stats()["members"] == 3

    def test_eviction_is_per_channel(self) -> None:
        """一个群的容量压力不该挤掉另一个群的人。"""
        d = MemberDirectory(max_members_per_channel=2)
        d.remember(msg("keep", channel_id="g1"))
        for i in range(5):
            d.remember(msg(f"x{i}", channel_id="g2"))
        assert d.get("test", "g1", "keep") is not None

    def test_evicted_member_recreated_from_scratch(self) -> None:
        """被淘汰后再说一句：当成新成员，次数从 1 开始。

        这是**已知失真**（见 identity 模块注释），测试把它钉住，
        免得哪天有人以为是 bug 去改。
        """
        d = MemberDirectory(max_members_per_channel=1)
        d.remember(msg("a"))
        d.remember(msg("a"))
        d.remember(msg("b"))  # 淘汰 a
        revived = d.remember(msg("a"))
        assert revived.message_count == 1

    def test_max_zero_is_clamped_to_one(self) -> None:
        """配置写错不该让 popitem 在空字典上抛 KeyError。"""
        d = MemberDirectory(max_members_per_channel=0)
        d.remember(msg("a"))
        d.remember(msg("b"))
        assert d.stats()["members"] == 1

    def test_negative_max_is_clamped(self) -> None:
        d = MemberDirectory(max_members_per_channel=-5)
        d.remember(msg("a"))
        assert d.stats()["members"] == 1

    def test_default_capacity_is_500(self) -> None:
        d = MemberDirectory()
        for i in range(600):
            d.remember(msg(f"u{i}"))
        assert d.stats()["members"] == 500


class TestForgetChannel:
    def test_clears_and_returns_count(self) -> None:
        d = MemberDirectory()
        d.remember(msg("a"))
        d.remember(msg("b"))
        assert d.forget_channel("test", "chan-1") == 2
        assert d.list_members("test", "chan-1") == []

    def test_unknown_channel_returns_zero(self) -> None:
        d = MemberDirectory()
        assert d.forget_channel("test", "nope") == 0

    def test_does_not_touch_other_channels(self) -> None:
        d = MemberDirectory()
        d.remember(msg("u1", channel_id="g1"))
        d.remember(msg("u1", channel_id="g2"))
        assert d.forget_channel("test", "g1") == 1
        assert d.get("test", "g2", "u1") is not None

    def test_removes_channel_from_stats(self) -> None:
        d = MemberDirectory()
        d.remember(msg("a", channel_id="g1"))
        d.forget_channel("test", "g1")
        assert d.stats() == {"channels": 0, "members": 0}

    def test_forget_then_speak_creates_fresh_record(self) -> None:
        d = MemberDirectory()
        d.remember(msg("a"))
        d.forget_channel("test", "chan-1")
        fresh = d.remember(msg("a"))
        assert fresh.message_count == 1


class TestStats:
    def test_empty_directory(self) -> None:
        assert MemberDirectory().stats() == {"channels": 0, "members": 0}

    def test_counts_channels_and_members(self) -> None:
        d = MemberDirectory()
        d.remember(msg("u1", channel_id="g1"))
        d.remember(msg("u2", channel_id="g1"))
        d.remember(msg("u1", channel_id="g2"))
        assert d.stats() == {"channels": 2, "members": 3}

    def test_repeat_speaker_not_double_counted(self) -> None:
        d = MemberDirectory()
        d.remember(msg("u1"))
        d.remember(msg("u1"))
        d.remember(msg("u1"))
        assert d.stats() == {"channels": 1, "members": 1}

    def test_len_matches_stats(self) -> None:
        d = MemberDirectory()
        d.remember(msg("u1"))
        d.remember(msg("u2", channel_id="g2"))
        assert len(d) == d.stats()["members"] == 2

    def test_channels_iterator_is_snapshot(self) -> None:
        """迭代期间写入不该让迭代器炸（RuntimeError: dict changed size）。"""
        d = MemberDirectory()
        d.remember(msg("u1", channel_id="g1"))
        for key in d.channels():
            d.remember(msg("u2", channel_id="g9"))
            assert key == ("test", "g1")
