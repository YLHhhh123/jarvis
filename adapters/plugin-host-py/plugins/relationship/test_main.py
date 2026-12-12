"""``relationship`` 的单元测试。

**不发任何外部请求**：全部纯逻辑，持久化用 ``tempfile`` 真写本地文件。
没有平台调用 —— 所以也不需要假平台客户端。

跑法（在 ``adapters/plugin-host-py`` 下）::

    python -m unittest discover -s plugins -p "test_*.py"
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

_PLUGIN_DIR = Path(__file__).resolve().parent
_HOST_ROOT = _PLUGIN_DIR.parent.parent
if str(_HOST_ROOT) not in sys.path:
    sys.path.insert(0, str(_HOST_ROOT))

import plugin_api  # noqa: E402
import plugin_test_support  # noqa: E402
import platform_api  # noqa: E402

rel = plugin_test_support.load_plugin_module(_PLUGIN_DIR)


class Clock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.value = float(start)

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += float(seconds)


def friend(uid: str = "100", flag: str = "f1", **kw: Any) -> Any:
    """一条好友申请。纯函数测试与 Base 测试共用。"""
    return rel.Request(kind=rel.REQ_FRIEND, requester_id=uid, flag=flag, **kw)


def group(gid: str = "200", flag: str = "g1", **kw: Any) -> Any:
    """一条群邀请。纯函数测试与 Base 测试共用。"""
    return rel.Request(kind=rel.REQ_GROUP, requester_id="100", flag=flag, group_id=gid, **kw)


class PureBase(unittest.TestCase):
    """纯函数测试的基类：只提供两条构造助手，不建临时目录。"""

    friend = staticmethod(friend)
    group = staticmethod(group)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.clock = Clock()
        self.plugin_instance = self.make()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def make(self, **overrides: Any) -> Any:
        return rel.RelationshipPlugin(
            config=overrides, now=self.clock, store_dir=self.dir
        )

    def reload(self) -> Any:
        return self.make()

    friend = staticmethod(friend)
    group = staticmethod(group)


# ---------------------------------------------------------------------------
# 纯函数：时长格式化
# ---------------------------------------------------------------------------


class FormatDurationTests(unittest.TestCase):
    def test_units(self) -> None:
        self.assertEqual(rel.format_duration(0), "0秒")
        self.assertEqual(rel.format_duration(1), "1秒")
        self.assertEqual(rel.format_duration(60), "1分钟")
        self.assertEqual(rel.format_duration(3661), "1小时1分钟1秒")
        self.assertEqual(rel.format_duration(86400), "1天")
        self.assertEqual(rel.format_duration(90061), "1天1小时1分钟1秒")

    def test_negative_and_garbage(self) -> None:
        for value in (-1, "abc", None, {}):
            with self.subTest(value=value):
                self.assertEqual(rel.format_duration(value), "未知时长")

    def test_numeric_string(self) -> None:
        self.assertEqual(rel.format_duration("120"), "2分钟")


# ---------------------------------------------------------------------------
# 卡片序列化往返
# ---------------------------------------------------------------------------


class DisplayTests(PureBase):
    def test_friend_card(self) -> None:
        request = rel.Request(
            kind=rel.REQ_FRIEND,
            requester_id="123",
            flag="abc",
            comment="你好",
            nickname="小明",
        )
        text = request.display()
        lines = text.splitlines()
        self.assertEqual(lines[0], rel.FRIEND_HEADER)
        self.assertIn("昵称：小明", text)
        self.assertIn("QQ号：123", text)
        self.assertIn("flag：abc", text)
        self.assertIn("验证信息：你好", text)

    def test_group_card(self) -> None:
        request = rel.Request(
            kind=rel.REQ_GROUP,
            requester_id="123",
            flag="abc",
            comment="",
            nickname="小明",
            group_id="456",
            group_name="某个群",
        )
        text = request.display()
        self.assertEqual(text.splitlines()[0], rel.GROUP_HEADER)
        self.assertIn("邀请人昵称：小明", text)
        self.assertIn("群名称：某个群", text)
        self.assertIn("群号：456", text)
        self.assertIn("验证信息：无", text)

    def test_empty_comment_becomes_none_word(self) -> None:
        self.assertIn("验证信息：无", self.friend(comment="").display())


class ParseTextTests(PureBase):
    def test_friend_roundtrip(self) -> None:
        original = rel.Request(
            kind=rel.REQ_FRIEND,
            requester_id="123",
            flag="abc",
            comment="你好",
            nickname="小明",
        )
        parsed = rel.parse_request_text(original.display())
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.kind, rel.REQ_FRIEND)
        self.assertEqual(parsed.requester_id, "123")
        self.assertEqual(parsed.flag, "abc")
        self.assertEqual(parsed.nickname, "小明")
        self.assertEqual(parsed.comment, "你好")

    def test_group_roundtrip(self) -> None:
        original = rel.Request(
            kind=rel.REQ_GROUP,
            requester_id="123",
            flag="abc",
            comment="x",
            nickname="小明",
            group_id="456",
            group_name="某个群",
        )
        parsed = rel.parse_request_text(original.display())
        self.assertEqual(parsed.kind, rel.REQ_GROUP)
        self.assertEqual(parsed.group_id, "456")
        self.assertEqual(parsed.group_name, "某个群")

    def test_ignores_leading_noise(self) -> None:
        text = "（引用）\n\n" + self.friend(nickname="n").display()
        parsed = rel.parse_request_text(text)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.flag, "f1")

    def test_field_order_irrelevant(self) -> None:
        text = "\n".join(
            [
                rel.FRIEND_HEADER,
                "flag：abc",
                "QQ号：123",
                "昵称：n",
            ]
        )
        parsed = rel.parse_request_text(text)
        self.assertEqual(parsed.flag, "abc")
        self.assertEqual(parsed.comment, "无")

    def test_missing_comment_tolerated(self) -> None:
        text = f"{rel.FRIEND_HEADER}\n昵称：n\nQQ号：1\nflag：f"
        self.assertIsNotNone(rel.parse_request_text(text))

    def test_missing_flag_rejected(self) -> None:
        text = f"{rel.FRIEND_HEADER}\n昵称：n\nQQ号：1"
        self.assertIsNone(rel.parse_request_text(text))

    def test_missing_group_id_rejected(self) -> None:
        text = f"{rel.GROUP_HEADER}\n邀请人昵称：n\n邀请人QQ：1\n群名称：g\nflag：f"
        self.assertIsNone(rel.parse_request_text(text))

    def test_no_header(self) -> None:
        for text in ("", "随便一段话", "昵称：a\nQQ号：1"):
            with self.subTest(text=text):
                self.assertIsNone(rel.parse_request_text(text))

    def test_halfwidth_colon(self) -> None:
        text = f"{rel.FRIEND_HEADER}\n昵称: n\nQQ号: 1\nflag: f"
        parsed = rel.parse_request_text(text)
        self.assertEqual(parsed.flag, "f")

    def test_group_header_wins(self) -> None:
        """两个标题同时出现时按群邀请解析（更特殊的那张卡）。"""
        text = "\n".join(
            [
                rel.GROUP_HEADER,
                "邀请人昵称：n",
                "邀请人QQ：1",
                "群名称：g",
                "群号：2",
                "flag：f",
                rel.FRIEND_HEADER,
            ]
        )
        self.assertEqual(rel.parse_request_text(text).kind, rel.REQ_GROUP)


class ParseEventTests(unittest.TestCase):
    def test_friend(self) -> None:
        raw = {"post_type": "request", "request_type": "friend", "user_id": 123, "flag": "f", "comment": "hi"}
        parsed = rel.parse_request_event(raw)
        self.assertEqual(parsed.kind, rel.REQ_FRIEND)
        self.assertEqual(parsed.requester_id, "123")
        self.assertEqual(parsed.comment, "hi")

    def test_group_invite(self) -> None:
        raw = {
            "post_type": "request",
            "request_type": "group",
            "sub_type": "invite",
            "user_id": 1,
            "group_id": 2,
            "flag": "f",
            "group_name": "g",
        }
        parsed = rel.parse_request_event(raw)
        self.assertEqual(parsed.kind, rel.REQ_GROUP)
        self.assertEqual(parsed.group_id, "2")
        self.assertEqual(parsed.group_name, "g")

    def test_group_add_rejected(self) -> None:
        """`sub_type=add`（别人申请加群）不是群邀请，不归这里管。"""
        raw = {"post_type": "request", "request_type": "group", "sub_type": "add", "user_id": 1, "group_id": 2}
        self.assertIsNone(rel.parse_request_event(raw))

    def test_not_a_request(self) -> None:
        for raw in (None, {}, {"post_type": "message"}, {"post_type": "request", "request_type": "x"}):
            with self.subTest(raw=raw):
                self.assertIsNone(rel.parse_request_event(raw))

    def test_missing_user_id(self) -> None:
        self.assertIsNone(rel.parse_request_event({"post_type": "request", "request_type": "friend"}))

    def test_missing_group_id(self) -> None:
        raw = {"post_type": "request", "request_type": "group", "sub_type": "invite", "user_id": 1}
        self.assertIsNone(rel.parse_request_event(raw))


class FillNamesTests(PureBase):
    def test_fills_unknown(self) -> None:
        request = rel.fill_names(self.friend())
        self.assertEqual(request.nickname, "未知昵称")

    def test_prefers_given(self) -> None:
        request = rel.fill_names(self.friend(nickname="旧"), nickname="新")
        self.assertEqual(request.nickname, "新")

    def test_group_name(self) -> None:
        request = rel.fill_names(self.group(), group_name="")
        self.assertEqual(request.group_name, "未知群名")
        request = rel.fill_names(self.group(), group_name="给定")
        self.assertEqual(request.group_name, "给定")

    def test_friend_has_no_group_name(self) -> None:
        self.assertEqual(rel.fill_names(self.friend()).group_name, "")


# ---------------------------------------------------------------------------
# 自动决策
# ---------------------------------------------------------------------------


class AutoDecideTests(PureBase):
    def test_default_goes_manual(self) -> None:
        result = rel.auto_decide(self.friend())
        self.assertFalse(result.applied)

    def test_friend_auto_reject_first(self) -> None:
        """自动拒绝优先于黑名单 —— 全局关门时不必逐条解释。"""
        result = rel.auto_decide(self.friend(uid="bad"), auto_reject_friend=True, user_blacklist=["bad"])
        self.assertTrue(result.applied)
        self.assertEqual(result.state, rel.STATE_REJECTED)

    def test_friend_blacklist_beats_auto_agree(self) -> None:
        """黑名单必须压过「自动同意」，否则拉黑的人会被自动放进来。"""
        result = rel.auto_decide(
            self.friend(uid="bad"), auto_agree_friend=True, user_blacklist=["bad"]
        )
        self.assertEqual(result.state, rel.STATE_BLOCKED)
        self.assertTrue(result.block)

    def test_friend_auto_agree(self) -> None:
        result = rel.auto_decide(self.friend(), auto_agree_friend=True)
        self.assertEqual(result.state, rel.STATE_APPROVED)

    def test_group_branches(self) -> None:
        self.assertEqual(
            rel.auto_decide(self.group(), auto_reject_group=True).state, rel.STATE_REJECTED
        )
        self.assertEqual(
            rel.auto_decide(self.group(gid="bad"), group_blacklist=["bad"]).state,
            rel.STATE_BLOCKED,
        )
        self.assertEqual(
            rel.auto_decide(self.group(), auto_agree_group=True).state, rel.STATE_APPROVED
        )

    def test_blank_blacklist_entries_ignored(self) -> None:
        result = rel.auto_decide(self.friend(uid="x"), user_blacklist=["", "  "])
        self.assertFalse(result.applied)


# ---------------------------------------------------------------------------
# 人工决策
# ---------------------------------------------------------------------------


class DecideManualTests(PureBase):
    def test_approve_friend(self) -> None:
        result = rel.decide_manual(self.friend(nickname="小明"), "approve")
        self.assertTrue(result.ok)
        self.assertEqual(result.state, rel.STATE_APPROVED)
        self.assertTrue(result.need_action)
        self.assertIn("小明", result.message)

    def test_approve_with_extra(self) -> None:
        result = rel.decide_manual(self.friend(), "approve", extra="备注")
        self.assertIn("备注", result.message)

    def test_reject_friend(self) -> None:
        result = rel.decide_manual(self.friend(nickname="小明"), "reject", extra="不需要")
        self.assertEqual(result.state, rel.STATE_REJECTED)
        self.assertIn("已拒绝好友", result.message)
        self.assertIn("理由", result.message)

    def test_block_friend(self) -> None:
        result = rel.decide_manual(self.friend(nickname="小明"), "block")
        self.assertEqual(result.state, rel.STATE_BLOCKED)
        self.assertTrue(result.block)
        self.assertIn("已拉黑", result.message)

    def test_approve_group(self) -> None:
        result = rel.decide_manual(self.group(group_name="群"), "approve")
        self.assertEqual(result.state, rel.STATE_APPROVED)
        self.assertIn("群邀请", result.message)

    def test_reject_and_block_group(self) -> None:
        self.assertEqual(
            rel.decide_manual(self.group(group_name="群"), "reject").state, rel.STATE_REJECTED
        )
        self.assertTrue(rel.decide_manual(self.group(group_name="群"), "block").block)

    def test_already_friend(self) -> None:
        result = rel.decide_manual(self.friend(nickname="小明"), "approve", already_friend=True)
        self.assertTrue(result.ok)
        self.assertTrue(result.already)
        self.assertEqual(result.state, "")
        self.assertFalse(result.need_action)
        self.assertIn("已经是我的好友", result.message)

    def test_already_in_group(self) -> None:
        result = rel.decide_manual(
            self.group(group_name="群"), "approve", already_in_group=True
        )
        self.assertTrue(result.already)
        self.assertIn("已经在", result.message)

    def test_unknown_decision(self) -> None:
        result = rel.decide_manual(self.friend(), "nope")
        self.assertFalse(result.ok)
        self.assertIn("未知审批动作", result.message)

    def test_fallback_to_id_when_no_nickname(self) -> None:
        result = rel.decide_manual(self.friend(uid="123"), "approve")
        self.assertIn("123", result.message)


# ---------------------------------------------------------------------------
# 通知：解析
# ---------------------------------------------------------------------------


class NoticeFromRawTests(unittest.TestCase):
    def base(self, **overrides: Any) -> dict[str, Any]:
        payload = {
            "post_type": "notice",
            "notice_type": "group_ban",
            "sub_type": "ban",
            "self_id": 9,
            "user_id": 9,
            "operator_id": 1,
            "group_id": 2,
            "duration": 60,
        }
        payload.update(overrides)
        return payload

    def test_self_notice(self) -> None:
        notice = rel.Notice.from_raw(self.base())
        self.assertEqual(notice.notice_type, rel.NOTICE_BAN)
        self.assertEqual(notice.duration, 60)

    def test_not_issued_by_self(self) -> None:
        """我自己操作自己（`operator_id == self_id`）不该当成「被操作」。"""
        self.assertIsNone(rel.Notice.from_raw(self.base(operator_id=9)))

    def test_not_about_self(self) -> None:
        self.assertIsNone(rel.Notice.from_raw(self.base(user_id=8)))

    def test_not_a_notice(self) -> None:
        self.assertIsNone(rel.Notice.from_raw(self.base(post_type="message")))

    def test_missing_self_id(self) -> None:
        self.assertIsNone(rel.Notice.from_raw(self.base(self_id=0)))

    def test_garbage(self) -> None:
        for raw in (None, [], "x"):
            with self.subTest(raw=raw):
                self.assertIsNone(rel.Notice.from_raw(raw))

    def test_duration_default(self) -> None:
        payload = self.base()
        payload.pop("duration")
        self.assertEqual(rel.Notice.from_raw(payload).duration, 0)


# ---------------------------------------------------------------------------
# 通知：判定
# ---------------------------------------------------------------------------


class DecideNoticeTests(unittest.TestCase):
    def notice(self, notice_type: str, sub_type: str = "", **kw: Any) -> Any:
        return rel.Notice(
            notice_type=notice_type,
            sub_type=sub_type,
            user_id="9",
            group_id="2",
            operator_id="1",
            **kw,
        )

    def decide(self, notice: Any, **overrides: Any) -> Any:
        base = {
            "group_name": "某个群",
            "operator_name": "管理员",
            "max_ban_seconds": 86400,
            "group_member_count": 100,
            "my_group_count": 10,
            "max_group_capacity": 200,
        }
        base.update(overrides)
        return rel.decide_notice(notice, **base)

    def test_admin_set(self) -> None:
        result = self.decide(self.notice(rel.NOTICE_ADMIN, "set"))
        self.assertIn("成为了", result.title)
        self.assertIn("拿到管理", result.operator_reply)

    def test_admin_unset(self) -> None:
        result = self.decide(self.notice(rel.NOTICE_ADMIN, "unset"))
        self.assertIn("撤了", result.title)

    def test_ban(self) -> None:
        result = self.decide(self.notice(rel.NOTICE_BAN, duration=60))
        self.assertIn("禁言了1分钟", result.title)
        self.assertFalse(result.leave_group)

    def test_ban_over_limit_leaves(self) -> None:
        result = self.decide(self.notice(rel.NOTICE_BAN, duration=90000))
        self.assertTrue(result.leave_group)
        self.assertIn("退群了", result.title)

    def test_ban_exactly_at_limit_stays(self) -> None:
        """`duration > max` 才退，等于不退（原实现严格大于）。"""
        result = self.decide(self.notice(rel.NOTICE_BAN, duration=86400))
        self.assertFalse(result.leave_group)

    def test_ban_disabled(self) -> None:
        result = self.decide(self.notice(rel.NOTICE_BAN, duration=999999), max_ban_seconds=0)
        self.assertFalse(result.leave_group)

    def test_ban_lifted(self) -> None:
        result = self.decide(self.notice(rel.NOTICE_BAN, duration=0))
        self.assertIn("解除了我的禁言", result.title)

    def test_kicked(self) -> None:
        result = self.decide(self.notice(rel.NOTICE_DECREASE, "kick_me"))
        self.assertIn("踢出了", result.title)
        self.assertFalse(result.black_group)

    def test_kicked_with_blacklists(self) -> None:
        result = self.decide(
            self.notice(rel.NOTICE_DECREASE, "kick_me"),
            kick_block_group=True,
            kick_block_user=True,
        )
        self.assertTrue(result.black_group)
        self.assertTrue(result.black_user)
        self.assertIn("拉进黑名单", result.title)

    def test_invited_clean(self) -> None:
        result = self.decide(self.notice(rel.NOTICE_INCREASE, "invite"))
        self.assertIn("拉进了", result.title)
        self.assertTrue(result.check_group)
        self.assertFalse(result.leave_group)

    def test_invited_by_approver_skips_checks(self) -> None:
        result = self.decide(
            self.notice(rel.NOTICE_INCREASE, "invite"),
            operator_is_approver=True,
            is_black_group=True,
        )
        self.assertTrue(result.check_group)
        self.assertFalse(result.leave_group)

    def test_invited_black_group(self) -> None:
        result = self.decide(self.notice(rel.NOTICE_INCREASE, "invite"), is_black_group=True)
        self.assertTrue(result.leave_group)
        self.assertIn("黑名单里", result.title)

    def test_invited_small_group(self) -> None:
        result = self.decide(
            self.notice(rel.NOTICE_INCREASE, "invite"),
            block_small_group=True,
            min_group_size=50,
            group_member_count=10,
        )
        self.assertTrue(result.leave_group)
        self.assertIn("小群", result.title)

    def test_invited_small_group_boundary_stays(self) -> None:
        """`<= min` 才退 —— 正好等于阈值也算小群。"""
        result = self.decide(
            self.notice(rel.NOTICE_INCREASE, "invite"),
            block_small_group=True,
            min_group_size=10,
            group_member_count=11,
        )
        self.assertFalse(result.leave_group)

    def test_invited_big_group(self) -> None:
        result = self.decide(
            self.notice(rel.NOTICE_INCREASE, "invite"),
            max_group_size=50,
            group_member_count=100,
        )
        self.assertTrue(result.leave_group)
        self.assertIn("大群", result.title)

    def test_invited_over_capacity(self) -> None:
        result = self.decide(
            self.notice(rel.NOTICE_INCREASE, "invite"),
            max_group_capacity=5,
            my_group_count=10,
        )
        self.assertTrue(result.leave_group)
        self.assertIn("超过了5个", result.title)

    def test_capacity_boundary(self) -> None:
        """`> max` 才退；等于容量不退。"""
        result = self.decide(
            self.notice(rel.NOTICE_INCREASE, "invite"),
            max_group_capacity=10,
            my_group_count=10,
        )
        self.assertFalse(result.leave_group)

    def test_mutual_member(self) -> None:
        result = self.decide(
            self.notice(rel.NOTICE_INCREASE, "invite"), mutual_members=["777"]
        )
        self.assertTrue(result.leave_group)
        self.assertIn("777", result.title)

    def test_mutual_checked_after_capacity(self) -> None:
        """顺序：黑名单 → 人数 → 容量 → 互斥。容量先命中就报容量。"""
        result = self.decide(
            self.notice(rel.NOTICE_INCREASE, "invite"),
            max_group_capacity=5,
            my_group_count=10,
            mutual_members=["777"],
        )
        self.assertIn("超过了5个", result.title)

    def test_unknown_notice(self) -> None:
        result = self.decide(self.notice("notice.other", "x"))
        self.assertEqual(result.title, "")
        self.assertFalse(result.leave_group)

    def test_decrease_without_kick_me(self) -> None:
        self.assertEqual(self.decide(self.notice(rel.NOTICE_DECREASE, "leave")).title, "")

    def test_increase_without_invite(self) -> None:
        self.assertEqual(self.decide(self.notice(rel.NOTICE_INCREASE, "approve")).title, "")


# ---------------------------------------------------------------------------
# 批量输入解析
# ---------------------------------------------------------------------------


class ParseMultiInputTests(unittest.TestCase):
    def test_single_index(self) -> None:
        self.assertEqual(rel.parse_multi_input("2", 5), ({1}, set()))

    def test_out_of_range_becomes_id(self) -> None:
        self.assertEqual(rel.parse_multi_input("12345678", 5), (set(), {"12345678"}))

    def test_range(self) -> None:
        self.assertEqual(rel.parse_multi_input("1-3", 5), ({0, 1, 2}, set()))
        self.assertEqual(rel.parse_multi_input("1~3", 5), ({0, 1, 2}, set()))

    def test_reversed_range(self) -> None:
        self.assertEqual(rel.parse_multi_input("3-1", 5), ({0, 1, 2}, set()))

    def test_range_clipped(self) -> None:
        self.assertEqual(rel.parse_multi_input("4-9", 5), ({3, 4}, set()))

    def test_mixed(self) -> None:
        indexes, ids = rel.parse_multi_input("1 3-5 999999", 5)
        self.assertEqual(indexes, {0, 2, 3, 4})
        self.assertEqual(ids, {"999999"})

    def test_empty(self) -> None:
        self.assertEqual(rel.parse_multi_input("", 5), (set(), set()))
        self.assertEqual(rel.parse_multi_input(None, 5), (set(), set()))

    def test_garbage_ignored(self) -> None:
        self.assertEqual(rel.parse_multi_input("abc 1", 5), ({0}, set()))

    def test_zero_total(self) -> None:
        self.assertEqual(rel.parse_multi_input("1", 0), (set(), {"1"}))


# ---------------------------------------------------------------------------
# 关系图谱
# ---------------------------------------------------------------------------


class GraphTests(unittest.TestCase):
    def setUp(self) -> None:
        self.graph = rel.RelationshipGraph()

    def test_add_friend(self) -> None:
        self.assertTrue(self.graph.add_friend("1", "2"))
        self.assertFalse(self.graph.add_friend("1", "2"))
        self.assertFalse(self.graph.add_friend("2", "1"))

    def test_self_friend_rejected(self) -> None:
        self.assertFalse(self.graph.add_friend("1", "1"))

    def test_friends_bidirectional(self) -> None:
        self.graph.add_friend("1", "2")
        self.assertEqual(self.graph.friends_of("1"), ["2"])
        self.assertEqual(self.graph.friends_of("2"), ["1"])

    def test_add_member(self) -> None:
        self.assertTrue(self.graph.add_member("1", "g1", group_name="群一"))
        self.assertFalse(self.graph.add_member("1", "g1"))
        self.assertEqual(self.graph.nodes[rel.node_id("group", "g1")]["name"], "群一")

    def test_groups_of_and_members_of(self) -> None:
        self.graph.add_member("1", "g1")
        self.graph.add_member("2", "g1")
        self.assertEqual(self.graph.groups_of("1"), ["g1"])
        self.assertEqual(self.graph.members_of("g1"), ["1", "2"])

    def test_degree_with_kind(self) -> None:
        self.graph.add_friend("1", "2")
        self.graph.add_member("1", "g1")
        self.assertEqual(self.graph.degree(rel.node_id("user", "1")), 2)
        self.assertEqual(self.graph.degree(rel.node_id("user", "1"), kind="group"), 1)
        self.assertEqual(self.graph.degree(rel.node_id("user", "1"), kind="user"), 1)

    def test_mutual_friends(self) -> None:
        self.graph.add_friend("1", "9")
        self.graph.add_friend("2", "9")
        self.graph.add_friend("1", "2")
        self.assertEqual(self.graph.mutual_friends("1", "2"), ["9"])

    def test_shared_groups(self) -> None:
        for gid in ("g1", "g2"):
            self.graph.add_member("1", gid)
            self.graph.add_member("2", gid)
        self.graph.add_member("1", "g3")
        self.assertEqual(self.graph.shared_groups("1", "2"), ["g1", "g2"])

    def test_components_only_friend_edges(self) -> None:
        """成员边不参与连通性 —— 「同一个群」不是好友关系。"""
        self.graph.add_friend("1", "2")
        self.graph.add_friend("3", "4")
        self.graph.add_member("1", "g1")
        self.graph.add_member("3", "g1")
        self.assertEqual(
            self.graph.components(),
            [["user:1", "user:2"], ["user:3", "user:4"]],
        )

    def test_components_sorted(self) -> None:
        self.graph.add_friend("1", "2")
        self.graph.add_friend("2", "3")
        self.graph.add_friend("5", "6")
        self.assertEqual(self.graph.components()[0], ["user:1", "user:2", "user:3"])

    def test_remove_node_cleans_edges(self) -> None:
        self.graph.add_friend("1", "2")
        self.graph.add_member("1", "g1")
        removed = self.graph.remove_node("user", "1")
        self.assertEqual(removed, 2)
        self.assertEqual(self.graph.edges, {})

    def test_remove_node_absent(self) -> None:
        self.assertEqual(self.graph.remove_node("user", "nope"), 0)

    def test_remove_edge(self) -> None:
        self.graph.add_friend("1", "2")
        self.assertTrue(self.graph.remove_edge("user:2", "user:1"))
        self.assertFalse(self.graph.remove_edge("user:2", "user:1"))

    def test_stats(self) -> None:
        self.graph.add_friend("1", "2")
        self.graph.add_member("1", "g1")
        stats = self.graph.stats()
        # 节点：user:1、user:2、group:g1 —— 两个用户一个群
        self.assertEqual(stats["users"], 2)
        self.assertEqual(stats["groups"], 1)
        self.assertEqual(stats["friend_edges"], 1)
        self.assertEqual(stats["member_edges"], 1)
        self.assertEqual(stats["components"], 1)

    def test_roundtrip(self) -> None:
        self.graph.add_friend("1", "2", since=100)
        self.graph.add_member("1", "g1", group_name="群一", since=200)
        restored = rel.RelationshipGraph.from_dict(self.graph.to_dict())
        self.assertEqual(restored.stats(), self.graph.stats())
        self.assertEqual(restored.friends_of("1"), ["2"])
        self.assertEqual(restored.nodes[rel.node_id("group", "g1")]["name"], "群一")

    def test_from_dict_garbage(self) -> None:
        for raw in (None, [], "x", {"nodes": "bad", "edges": "bad"}):
            with self.subTest(raw=raw):
                self.assertEqual(rel.RelationshipGraph.from_dict(raw).stats()["users"], 0)

    def test_from_dict_drops_orphan_edges(self) -> None:
        raw = {"nodes": {"user:1": {"kind": "user", "id": "1"}}, "edges": [{"a": "user:1", "b": "user:9"}]}
        self.assertEqual(rel.RelationshipGraph.from_dict(raw).edges, {})

    def test_from_dict_drops_bad_nodes(self) -> None:
        raw = {"nodes": {"bad": {"kind": "user", "id": "1"}, "x:1": {"kind": "alien", "id": "1"}}}
        self.assertEqual(rel.RelationshipGraph.from_dict(raw).nodes, {})

    def test_from_dict_drops_bad_edge_kind(self) -> None:
        raw = {
            "nodes": {"user:1": {"kind": "user", "id": "1"}, "user:2": {"kind": "user", "id": "2"}},
            "edges": [{"a": "user:1", "b": "user:2", "kind": "enemy"}],
        }
        self.assertEqual(rel.RelationshipGraph.from_dict(raw).edges, {})

    def test_from_dict_self_edge_dropped(self) -> None:
        raw = {
            "nodes": {"user:1": {"kind": "user", "id": "1"}},
            "edges": [{"a": "user:1", "b": "user:1"}],
        }
        self.assertEqual(rel.RelationshipGraph.from_dict(raw).edges, {})


# ---------------------------------------------------------------------------
# 插件：权限
# ---------------------------------------------------------------------------


class PermissionTests(Base):
    def test_admin_passes(self) -> None:
        self.assertTrue(self.plugin_instance.is_approver("anyone", is_admin=True))

    def test_listed_approver(self) -> None:
        plugin = self.make(manage_users=["a"])
        self.assertTrue(plugin.is_approver("a"))
        self.assertFalse(plugin.is_approver("b"))

    def test_empty_uid(self) -> None:
        self.assertFalse(self.plugin_instance.is_approver(""))

    def test_add_remove(self) -> None:
        self.assertTrue(self.plugin_instance.add_approver("x")["ok"])
        self.assertFalse(self.plugin_instance.add_approver("x")["ok"])
        self.assertTrue(self.plugin_instance.remove_approver("x")["ok"])
        self.assertFalse(self.plugin_instance.remove_approver("x")["ok"])

    def test_add_empty(self) -> None:
        self.assertFalse(self.plugin_instance.add_approver("")["ok"])

    def test_blacklists(self) -> None:
        self.assertTrue(self.plugin_instance.add_black_user("u")["ok"])
        self.assertTrue(self.plugin_instance.is_black_user("u"))
        self.assertTrue(self.plugin_instance.remove_black_user("u")["ok"])
        self.assertFalse(self.plugin_instance.is_black_user("u"))

        self.assertTrue(self.plugin_instance.add_black_group("g")["ok"])
        self.assertTrue(self.plugin_instance.is_black_group("g"))
        self.assertTrue(self.plugin_instance.remove_black_group("g")["ok"])

    def test_blacklist_rejections(self) -> None:
        self.assertFalse(self.plugin_instance.add_black_user("")["ok"])
        self.assertFalse(self.plugin_instance.remove_black_user("nope")["ok"])
        self.assertFalse(self.plugin_instance.add_black_group("")["ok"])
        self.assertFalse(self.plugin_instance.remove_black_group("nope")["ok"])


# ---------------------------------------------------------------------------
# 插件：申请登记与审批
# ---------------------------------------------------------------------------


class RequestFlowTests(Base):
    def test_register_pending(self) -> None:
        result = self.plugin_instance.register(self.friend())
        self.assertTrue(result["ok"])
        self.assertFalse(result["auto"])
        self.assertEqual(result["state"], rel.STATE_PENDING)
        self.assertTrue(result["needs_action"])
        self.assertIn(rel.FRIEND_HEADER, result["card"])

    def test_register_requires_flag(self) -> None:
        result = self.plugin_instance.register(self.friend(flag=""))
        self.assertFalse(result["ok"])
        self.assertIn("flag", result["error"])

    def test_register_duplicate(self) -> None:
        self.plugin_instance.register(self.friend())
        second = self.plugin_instance.register(self.friend())
        self.assertTrue(second["duplicate"])
        self.assertEqual(len(self.plugin_instance.requests), 1)

    def test_register_auto_agree(self) -> None:
        plugin = self.make(auto_agree_friend=True)
        result = plugin.register(self.friend())
        self.assertTrue(result["auto"])
        self.assertEqual(result["state"], rel.STATE_APPROVED)
        self.assertFalse(result["needs_action"])
        self.plugin_instance = plugin

    def test_register_auto_block_adds_blacklist(self) -> None:
        plugin = self.make(user_blacklist=["100"])
        result = plugin.register(self.friend(uid="100"))
        self.assertEqual(result["state"], rel.STATE_BLOCKED)
        self.assertTrue(plugin.is_black_user("100"))
        self.plugin_instance = plugin

    def test_register_fills_names(self) -> None:
        self.plugin_instance.register(self.friend())
        self.assertEqual(self.plugin_instance.requests["f1"].nickname, "未知昵称")

    def test_pending_order(self) -> None:
        self.plugin_instance.register(self.friend(flag="b"))
        self.clock.advance(1)
        self.plugin_instance.register(self.friend(flag="a"))
        self.assertEqual([r.flag for r in self.plugin_instance.pending()], ["b", "a"])

    def test_pending_hides_ttl_expired(self) -> None:
        plugin = self.make(request_ttl_hours=1)
        plugin.register(self.friend())
        self.clock.advance(3601)
        self.assertEqual(plugin.pending(), [])
        self.assertEqual(plugin.requests["f1"].state, rel.STATE_REJECTED)
        self.plugin_instance = plugin

    def test_ttl_zero_never_expires(self) -> None:
        plugin = self.make(request_ttl_hours=0)
        plugin.register(self.friend())
        self.clock.advance(10**7)
        self.assertEqual(len(plugin.pending()), 1)

    def test_decide_requires_permission(self) -> None:
        self.plugin_instance.register(self.friend())
        result = self.plugin_instance.decide("f1", "approve", approver_id="nobody")
        self.assertFalse(result["ok"])
        self.assertTrue(result["denied"])

    def test_decide_approve(self) -> None:
        self.plugin_instance.register(self.friend())
        result = self.plugin_instance.decide(
            "f1", "approve", approver_id="admin", is_admin=True
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], rel.STATE_APPROVED)
        self.assertTrue(result["need_action"])
        self.assertEqual(result["action"], rel.ACTION_SET_FRIEND)
        self.assertTrue(result["params"]["approve"])

    def test_decide_group_uses_group_action(self) -> None:
        self.plugin_instance.register(self.group())
        result = self.plugin_instance.decide("g1", "reject", is_admin=True)
        self.assertEqual(result["action"], rel.ACTION_SET_GROUP)
        self.assertFalse(result["params"]["approve"])

    def test_decide_reject(self) -> None:
        self.plugin_instance.register(self.friend())
        result = self.plugin_instance.decide("f1", "reject", is_admin=True, extra="不需要")
        self.assertEqual(result["state"], rel.STATE_REJECTED)
        self.assertFalse(result["block"])

    def test_decide_block_adds_blacklist(self) -> None:
        self.plugin_instance.register(self.friend(uid="100"))
        result = self.plugin_instance.decide("f1", "block", is_admin=True)
        self.assertTrue(result["block"])
        self.assertTrue(self.plugin_instance.is_black_user("100"))

    def test_decide_approve_clears_blacklist(self) -> None:
        plugin = self.make(user_blacklist=["100"])
        plugin.manage_users = []
        plugin.requests["f1"] = self.friend(uid="100")
        plugin.save_requests()
        plugin.decide("f1", "approve", is_admin=True)
        self.assertFalse(plugin.is_black_user("100"))

    def test_decide_unknown_flag(self) -> None:
        result = self.plugin_instance.decide("nope", "approve", is_admin=True)
        self.assertFalse(result["ok"])
        self.assertIn("没有 flag", result["error"])

    def test_decide_twice(self) -> None:
        self.plugin_instance.register(self.friend())
        self.plugin_instance.decide("f1", "approve", is_admin=True)
        second = self.plugin_instance.decide("f1", "reject", is_admin=True)
        self.assertFalse(second["ok"])
        self.assertIn("已同意", second["error"])

    def test_decide_already_friend(self) -> None:
        self.plugin_instance.register(self.friend())
        result = self.plugin_instance.decide(
            "f1", "approve", is_admin=True, already_friend=True
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["already"])
        self.assertFalse(result["need_action"])
        self.assertEqual(self.plugin_instance.requests["f1"].state, rel.STATE_PENDING)

    def test_decide_bad_decision(self) -> None:
        self.plugin_instance.register(self.friend())
        result = self.plugin_instance.decide("f1", "nope", is_admin=True)
        self.assertFalse(result["ok"])

    def test_persisted(self) -> None:
        self.plugin_instance.register(self.friend())
        self.plugin_instance.decide("f1", "approve", is_admin=True, approver_id="admin")
        reloaded = self.reload()
        self.assertEqual(reloaded.requests["f1"].state, rel.STATE_APPROVED)
        self.assertEqual(reloaded.requests["f1"].decided_by, "admin")

    def test_reload_drops_bad_entries(self) -> None:
        (self.dir / "requests.json").write_bytes(
            json.dumps(
                {
                    "requests": {
                        "a": "nope",
                        "b": {"kind": "alien", "requester_id": "1"},
                        "c": {"kind": "friend", "requester_id": "", "flag": "c"},
                        "d": {"kind": "friend", "requester_id": "1", "flag": "d"},
                    }
                }
            ).encode()
        )
        self.assertEqual(sorted(self.reload().requests), ["d"])


# ---------------------------------------------------------------------------
# 插件：通知
# ---------------------------------------------------------------------------


class NoticeFlowTests(Base):
    def notice(self, **overrides: Any) -> Any:
        base = {
            "post_type": "notice",
            "notice_type": "group_decrease",
            "sub_type": "kick_me",
            "self_id": 9,
            "user_id": 9,
            "operator_id": 1,
            "group_id": 2,
        }
        base.update(overrides)
        return rel.Notice.from_raw(base)

    def test_kick_block_group_updates_list(self) -> None:
        plugin = self.make(kick_block_group=True)
        result = plugin.handle_notice(self.notice())
        self.assertTrue(result.black_group)
        self.assertTrue(plugin.is_black_group("2"))

    def test_kick_block_user_updates_list(self) -> None:
        plugin = self.make(kick_block_user=True)
        plugin.handle_notice(self.notice())
        self.assertTrue(plugin.is_black_user("1"))

    def test_mutual_excludes_operator(self) -> None:
        """把我拉进群的人不能算「互斥成员」，否则我立刻退群。"""
        notice = self.notice(
            notice_type="group_increase", sub_type="invite", operator_id="1"
        )
        result = self.plugin_instance.handle_notice(notice, mutual_members=["1"])
        self.assertFalse(result.leave_group)

    def test_mutual_other_member_leaves(self) -> None:
        notice = self.notice(notice_type="group_increase", sub_type="invite")
        result = self.plugin_instance.handle_notice(notice, mutual_members=["777"])
        self.assertTrue(result.leave_group)

    def test_approver_skips_checks(self) -> None:
        plugin = self.make(manage_users=["1"], max_group_capacity=1)
        notice = self.notice(notice_type="group_increase", sub_type="invite", operator_id="1")
        result = plugin.handle_notice(notice, my_group_count=99)
        self.assertFalse(result.leave_group)
        self.assertTrue(result.check_group)

    def test_unknown_notice_is_noop(self) -> None:
        notice = self.notice(notice_type="client_status")
        result = self.plugin_instance.handle_notice(notice)
        self.assertEqual(result.title, "")


# ---------------------------------------------------------------------------
# 工具层
# ---------------------------------------------------------------------------


class ToolTests(Base):
    def sh(self) -> Any:
        sh = plugin_test_support.activate(rel)
        sh.instance = self.plugin_instance
        sh.registry.bind(rel.PLUGIN_ID, sh.instance)
        return sh

    def call(self, name: str, args: dict[str, Any] | None = None) -> Any:
        return self.sh().call(name, args)

    def test_request_with_kind(self) -> None:
        result = self.call(
            "rel_request",
            {"kind": "friend", "requester_id": "100", "flag": "f1", "nickname": "小明"},
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], rel.STATE_PENDING)

    def test_request_with_raw(self) -> None:
        raw = {"post_type": "request", "request_type": "friend", "user_id": 1, "flag": "f9"}
        result = self.call("rel_request", {"raw": raw})
        self.assertTrue(result["ok"])

    def test_request_bad_raw(self) -> None:
        self.assertFalse(self.call("rel_request", {"raw": {"post_type": "message"}})["ok"])

    def test_request_bad_kind(self) -> None:
        self.assertFalse(self.call("rel_request", {"kind": "alien"})["ok"])

    def test_parse_tool(self) -> None:
        card = self.friend(nickname="小明").display()
        result = self.call("rel_parse", {"text": card})
        self.assertTrue(result["ok"])
        self.assertEqual(result["request"]["flag"], "f1")

    def test_parse_tool_failure(self) -> None:
        result = self.call("rel_parse", {"text": "随便一段"})
        self.assertFalse(result["ok"])
        self.assertIn("无法解析", result["error"])

    def test_pending_tool(self) -> None:
        self.plugin_instance.register(self.friend())
        result = self.call("rel_pending", {})
        self.assertEqual(result["count"], 1)
        self.assertIn(rel.FRIEND_HEADER, result["requests"][0]["card"])

    def test_decide_tool_by_flag(self) -> None:
        self.plugin_instance.register(self.friend())
        result = self.call(
            "rel_decide", {"flag": "f1", "decision": "approve", "is_admin": True}
        )
        self.assertTrue(result["ok"])

    def test_decide_tool_by_card_text(self) -> None:
        self.plugin_instance.register(self.friend())
        card = self.plugin_instance.requests["f1"].display()
        result = self.call(
            "rel_decide", {"flag": card, "decision": "reject", "is_admin": True}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], rel.STATE_REJECTED)

    def test_decide_tool_card_without_flag(self) -> None:
        text = f"{rel.FRIEND_HEADER}\n昵称：n\nQQ号：1"
        result = self.call("rel_decide", {"flag": text, "decision": "approve", "is_admin": True})
        self.assertFalse(result["ok"])
        self.assertIn("没有可用的 flag", result["error"])

    def test_decide_tool_missing_flag(self) -> None:
        self.assertFalse(self.call("rel_decide", {"decision": "approve"})["ok"])

    def test_blacklist_tool(self) -> None:
        self.assertTrue(
            self.call("rel_blacklist", {"action": "add", "target": "user", "id": "u"})["ok"]
        )
        listed = self.call("rel_blacklist", {"action": "list"})
        self.assertEqual(listed["users"], ["u"])
        self.assertTrue(
            self.call("rel_blacklist", {"action": "remove", "target": "user", "id": "u"})["ok"]
        )

    def test_blacklist_tool_group(self) -> None:
        self.assertTrue(
            self.call("rel_blacklist", {"action": "add", "target": "group", "id": "g"})["ok"]
        )
        self.assertEqual(self.call("rel_blacklist", {"action": "list"})["groups"], ["g"])

    def test_blacklist_tool_bad_target(self) -> None:
        self.assertFalse(
            self.call("rel_blacklist", {"action": "add", "target": "alien", "id": "x"})["ok"]
        )

    def test_blacklist_tool_bad_action(self) -> None:
        self.assertFalse(self.call("rel_blacklist", {"action": "clear"})["ok"])

    def test_approver_tool(self) -> None:
        self.assertTrue(self.call("rel_approver", {"action": "add", "user_id": "a"})["ok"])
        listed = self.call("rel_approver", {"action": "list"})
        self.assertEqual(listed["approvers"], ["a"])
        self.assertTrue(self.call("rel_approver", {"action": "remove", "user_id": "a"})["ok"])

    def test_approver_tool_bad_action(self) -> None:
        self.assertFalse(self.call("rel_approver", {"action": "nope"})["ok"])

    def test_notice_tool(self) -> None:
        raw = {
            "post_type": "notice",
            "notice_type": "group_ban",
            "self_id": 9,
            "user_id": 9,
            "operator_id": 1,
            "group_id": 2,
            "duration": 60,
        }
        result = self.call("rel_notice", {"raw": raw, "group_name": "群", "operator_name": "管理员"})
        self.assertTrue(result["ok"])
        self.assertIn("禁言", result["title"])

    def test_notice_tool_bad_raw(self) -> None:
        result = self.call("rel_notice", {"raw": {"post_type": "message"}})
        self.assertFalse(result["ok"])
        self.assertIn("不是", result["error"])

    def test_notice_tool_leave_gives_action(self) -> None:
        raw = {
            "post_type": "notice",
            "notice_type": "group_increase",
            "sub_type": "invite",
            "self_id": 9,
            "user_id": 9,
            "operator_id": 1,
            "group_id": 2,
        }
        plugin = self.make(max_group_capacity=1)
        sh = plugin_test_support.activate(rel)
        sh.instance = plugin
        sh.registry.bind(rel.PLUGIN_ID, sh.instance)
        result = sh.call("rel_notice", {"raw": raw, "my_group_count": 99})
        self.assertTrue(result["leave_group"])
        self.assertEqual(result["leave_action"], rel.ACTION_LEAVE_GROUP)

    def test_graph_tool(self) -> None:
        self.assertTrue(
            self.call("rel_graph", {"action": "friend", "user_id": "1", "other_id": "2"})["ok"]
        )
        self.assertEqual(self.call("rel_graph", {"action": "friends", "user_id": "1"})["friends"], ["2"])
        self.assertTrue(
            self.call(
                "rel_graph",
                {"action": "member", "user_id": "1", "group_id": "g1", "group_name": "群一"},
            )["ok"]
        )
        self.assertEqual(self.call("rel_graph", {"action": "groups", "user_id": "1"})["groups"], ["g1"])
        self.assertEqual(self.call("rel_graph", {"action": "members", "group_id": "g1"})["members"], ["1"])
        stats = self.call("rel_graph", {"action": "stats"})
        self.assertEqual(stats["users"], 2)

    def test_graph_tool_mutual(self) -> None:
        for other in ("2", "3"):
            self.call("rel_graph", {"action": "friend", "user_id": "1", "other_id": other})
        self.call("rel_graph", {"action": "friend", "user_id": "9", "other_id": "2"})
        self.call("rel_graph", {"action": "friend", "user_id": "9", "other_id": "3"})
        result = self.call("rel_graph", {"action": "mutual", "user_id": "1", "other_id": "9"})
        self.assertEqual(result["mutual_friends"], ["2", "3"])

    def test_graph_tool_components(self) -> None:
        self.call("rel_graph", {"action": "friend", "user_id": "1", "other_id": "2"})
        result = self.call("rel_graph", {"action": "components"})
        self.assertEqual(result["components"], [["user:1", "user:2"]])

    def test_graph_tool_shared_groups(self) -> None:
        for uid in ("1", "2"):
            self.call("rel_graph", {"action": "member", "user_id": uid, "group_id": "g1"})
        result = self.call("rel_graph", {"action": "shared_groups", "user_id": "1", "other_id": "2"})
        self.assertEqual(result["shared_groups"], ["g1"])

    def test_graph_tool_clear(self) -> None:
        self.call("rel_graph", {"action": "friend", "user_id": "1", "other_id": "2"})
        self.assertTrue(self.call("rel_graph", {"action": "clear"})["cleared"])
        self.assertEqual(self.call("rel_graph", {"action": "stats"})["users"], 0)

    def test_graph_tool_missing_args(self) -> None:
        self.assertFalse(self.call("rel_graph", {"action": "friend", "user_id": "1"})["ok"])
        self.assertFalse(self.call("rel_graph", {"action": "member", "user_id": "1"})["ok"])

    def test_graph_tool_bad_action(self) -> None:
        self.assertFalse(self.call("rel_graph", {"action": "nope"})["ok"])

    def test_graph_tool_persisted(self) -> None:
        self.call("rel_graph", {"action": "friend", "user_id": "1", "other_id": "2"})
        self.assertEqual(self.reload().graph.friends_of("1"), ["2"])

    def test_batch_tool(self) -> None:
        result = self.call("rel_batch", {"raw": "1 3-5 999999", "total": 5})
        self.assertEqual(result["indexes"], [0, 2, 3, 4])
        self.assertEqual(result["ids"], ["999999"])
        self.assertEqual(result["count"], 5)

    def test_capabilities(self) -> None:
        result = self.call("rel_capabilities", {})
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(result["missing_actions"]), len(rel.MISSING_ACTIONS))
        whats = [item["what"] for item in result["missing_parts"]]
        self.assertTrue(any("好友申请" in w for w in whats))
        self.assertTrue(any("退群" in w for w in whats))


# ---------------------------------------------------------------------------
# 注册与约束
# ---------------------------------------------------------------------------


class RegistrationTests(unittest.TestCase):
    def test_tools_registered(self) -> None:
        sh = plugin_test_support.activate(rel)
        self.assertEqual(
            sh.tool_names(),
            [
                "rel_approver",
                "rel_batch",
                "rel_blacklist",
                "rel_capabilities",
                "rel_decide",
                "rel_graph",
                "rel_notice",
                "rel_parse",
                "rel_pending",
                "rel_request",
            ],
        )

    def test_no_third_party_imports(self) -> None:
        source = (_PLUGIN_DIR / "main.py").read_bytes().decode("utf-8")
        for banned in (
            "import aiohttp",
            "from aiohttp",
            "import httpx",
            "from httpx",
            "import requests",
            "import astrbot",
            "from astrbot",
            "import aiocqhttp",
            "from aiocqhttp",
        ):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)

    def test_no_silent_except(self) -> None:
        source = (_PLUGIN_DIR / "main.py").read_bytes().decode("utf-8")
        for line in source.splitlines():
            if line.strip().startswith("except") and "pass" in line:
                self.fail(f"发现吞失败的 except：{line!r}")

    def test_actions_absent_from_catalog(self) -> None:
        for action in rel.MISSING_ACTIONS:
            with self.subTest(action=action):
                self.assertNotIn(action, platform_api.CATALOG)

    def test_no_platform_call(self) -> None:
        """本插件不做平台调用 —— 缺口用 `missing_actions` 如实报告。"""
        source = (_PLUGIN_DIR / "main.py").read_bytes().decode("utf-8")
        self.assertNotIn("platform_api.call", source)


class StoreTests(Base):
    def test_atomic_write(self) -> None:
        self.plugin_instance.save_requests()
        self.assertFalse((self.dir / "requests.json.tmp").exists())

    def test_bad_json_quarantined(self) -> None:
        (self.dir / "requests.json").write_bytes(b"{nope")
        reloaded = self.reload()
        self.assertTrue((self.dir / "requests.json.bad").is_file())
        self.assertEqual(reloaded.requests, {})
        self.assertTrue(reloaded.request_store.warnings)

    def test_bad_graph_json(self) -> None:
        (self.dir / "graph.json").write_bytes(b"[]")
        self.assertEqual(self.reload().graph.stats()["users"], 0)

    def test_save_failure(self) -> None:
        store = rel.Store(Path("\x00bad") / "x.json")
        self.assertFalse(store.save({}))
        self.assertTrue(store.warnings)


class ConfigTests(unittest.TestCase):
    def test_defaults(self) -> None:
        plugin = rel.RelationshipPlugin(
            config={}, now=Clock(), store_dir=Path(tempfile.gettempdir()) / "rel1"
        )
        self.assertEqual(plugin.manage_group, "")
        self.assertFalse(plugin.auto_agree_friend)
        self.assertEqual(plugin.max_ban_seconds, 24 * 3600)
        self.assertEqual(plugin.max_group_capacity, 200)

    def test_ban_hours_to_seconds(self) -> None:
        plugin = rel.RelationshipPlugin(
            config={"max_ban_hours": 1.5}, now=Clock(), store_dir=Path(tempfile.gettempdir()) / "rel2"
        )
        self.assertEqual(plugin.max_ban_seconds, 5400)

    def test_bad_numbers(self) -> None:
        plugin = rel.RelationshipPlugin(
            config={"max_ban_hours": "abc", "min_group_size": {}, "request_ttl_hours": []},
            now=Clock(),
            store_dir=Path(tempfile.gettempdir()) / "rel3",
        )
        self.assertEqual(plugin.max_ban_seconds, 24 * 3600)
        self.assertEqual(plugin.min_group_size, 5)
        self.assertEqual(plugin.request_ttl_hours, 72.0)

    def test_negative_clamped(self) -> None:
        plugin = rel.RelationshipPlugin(
            config={"max_ban_hours": -1, "request_ttl_hours": -5, "max_group_capacity": -1},
            now=Clock(),
            store_dir=Path(tempfile.gettempdir()) / "rel4",
        )
        self.assertEqual(plugin.max_ban_seconds, 0)
        self.assertEqual(plugin.request_ttl_hours, 0.0)
        self.assertEqual(plugin.max_group_capacity, 0)

    def test_data_dir_states(self) -> None:
        self.assertEqual(rel.data_dir({}), _PLUGIN_DIR / "data")
        self.assertEqual(rel.data_dir({"data_dir": "var"}), _PLUGIN_DIR / "var")


if __name__ == "__main__":
    unittest.main()
