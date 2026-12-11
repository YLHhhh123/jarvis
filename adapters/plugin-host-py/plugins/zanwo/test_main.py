"""zanwo 的单元测试。

五块：

1. **错误分类** —— OneBot 没有结构化错误码，只能靠文案猜；``LIKE_ERROR_SIGNALS``
   把原实现的 ``if "已达" / elif "权限" / else`` 变成可扩展的表
2. **点赞轮次** —— 10 个一轮、最多 5 轮；中途失败立刻停并如实累计
3. **语池** —— 三套共 27 条逐条核对 + 占位符替换 + 「一次都没成功」时不会有空变量
4. **每日守卫** —— 有订阅且今天没做过才跑（注入日期）
5. **工具层** —— 缺能力抛异常；目标解析（赞我 / @ 列表 / 排掉自己）
"""

from __future__ import annotations

import random
import sys
import unittest
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
for candidate in (str(HOST_DIR), str(HERE)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import platform_api  # noqa: E402
import plugin_api  # noqa: E402
import plugin_test_support as sup  # noqa: E402

zanwo = sup.load_plugin_module(HERE, alias="zanwo")


class PoolsTest(unittest.TestCase):
    """语池逐条核对（原实现一个字没改，测试就一条条数字数）。"""

    def test_pool_sizes(self):
        self.assertEqual(len(zanwo.SUCCESS_RESPONSES), 11)
        self.assertEqual(len(zanwo.LIMIT_RESPONSES), 8)
        self.assertEqual(len(zanwo.STRANGER_RESPONSES), 8)

    def test_signature_lines(self):
        self.assertIn("👍{total_likes}", zanwo.SUCCESS_RESPONSES)
        self.assertIn("点了{total_likes}赞，没收到可能是我被风控了", zanwo.SUCCESS_RESPONSES)
        self.assertIn("今天给{username}的赞已达上限", zanwo.LIMIT_RESPONSES)
        self.assertIn("滚！", zanwo.STRANGER_RESPONSES)

    def test_permission_reply(self):
        self.assertEqual(zanwo.PERMISSION_REPLY, "你设了权限不许陌生人赞你")

    def test_pools_mapping_complete(self):
        self.assertEqual(set(zanwo.POOLS), {"success", "limit", "permission", "stranger"})


class ClassifyTest(unittest.TestCase):
    """错误文案 -> 结局类别。"""

    def test_limit_signals(self):
        for message in ("今日赞已达上限", "点赞数已达上限", "今天赞过了"):
            with self.subTest(message=message):
                self.assertEqual(zanwo.classify_like_error(message), "limit")

    def test_permission_signals(self):
        for message in ("权限不足", "对方隐私设置"):
            with self.subTest(message=message):
                self.assertEqual(zanwo.classify_like_error(message), "permission")

    def test_stranger_signals(self):
        for message in ("不是好友", "陌生人不能点赞"):
            with self.subTest(message=message):
                self.assertEqual(zanwo.classify_like_error(message), "stranger")

    def test_unknown_falls_back_to_stranger(self):
        self.assertEqual(zanwo.classify_like_error("something odd"), "stranger")
        self.assertEqual(zanwo.classify_like_error(""), "stranger")
        self.assertEqual(zanwo.classify_like_error(None), "stranger")

    def test_signal_order_matters(self):
        """``已达`` 比 ``好友`` 先命中：一条文案里两者都有时按上限处理。"""
        self.assertEqual(zanwo.classify_like_error("已达上限，加好友也没用"), "limit")


class RenderTest(unittest.TestCase):
    def test_placeholders(self):
        self.assertEqual(
            zanwo.render_reply("给{username}点了{total_likes}个赞", username="小明", total_likes=50),
            "给小明点了50个赞",
        )

    def test_missing_username(self):
        self.assertEqual(
            zanwo.render_reply("给{username}点", username=""), "给未知用户点"
        )

    def test_no_placeholder_unchanged(self):
        self.assertEqual(zanwo.render_reply("赞了赞了"), "赞了赞了")

    def test_pick_from_pool(self):
        rng = random.Random(0)
        for category in ("success", "limit", "permission", "stranger"):
            with self.subTest(category=category):
                self.assertIn(zanwo.pick_reply(category, rng=rng), zanwo.POOLS[category])

    def test_pick_unknown_category_uses_stranger(self):
        self.assertIn(zanwo.pick_reply("nope"), zanwo.STRANGER_RESPONSES)


class LikeUserTest(unittest.TestCase):
    """点赞轮次：次数、断点、失败归类。"""

    def test_full_five_rounds(self):
        calls: list[tuple[str, int]] = []

        async def sender(uid, times):
            calls.append((uid, times))

        outcome = plugin_api.run_sync(zanwo.like_user("42", sender=sender))
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.total_likes, 50)
        self.assertEqual(outcome.rounds, 5)
        self.assertEqual(outcome.category, "success")
        self.assertEqual(len(calls), 5)
        self.assertTrue(all(times == zanwo.LIKE_BATCH for _u, times in calls))

    def test_stops_on_first_error(self):
        state = {"n": 0}

        async def sender(uid, times):
            state["n"] += 1
            if state["n"] == 3:
                raise RuntimeError("今日赞已达上限")

        outcome = plugin_api.run_sync(zanwo.like_user("42", sender=sender))
        self.assertEqual(outcome.total_likes, 20)
        self.assertEqual(outcome.rounds, 2)
        # 已经赞出去 20 个 → 对外口径仍是「成功」，但中断原因单独记着
        self.assertEqual(outcome.category, "success")
        self.assertEqual(outcome.terminated_by, "limit")
        self.assertIn("已达", outcome.error)

    def test_no_success_reports_error_category(self):
        async def sender(uid, times):
            raise RuntimeError("今日赞已达上限")

        outcome = plugin_api.run_sync(zanwo.like_user("42", sender=sender))
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.category, "limit")
        self.assertEqual(outcome.terminated_by, "limit")

    def test_all_failures_have_defined_category(self):
        """原实现在「第一轮就抛异常」时可能拿到未定义变量 —— 这里必须有确定值。"""

        async def sender(uid, times):
            raise RuntimeError("权限不足")

        outcome = plugin_api.run_sync(zanwo.like_user("42", sender=sender))
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.total_likes, 0)
        self.assertEqual(outcome.category, "permission")
        self.assertTrue(outcome.error)

    def test_custom_rounds(self):
        async def sender(uid, times):
            return None

        outcome = plugin_api.run_sync(zanwo.like_user("42", max_rounds=2, sender=sender))
        self.assertEqual(outcome.total_likes, 20)

    def test_zero_rounds_is_limit(self):
        async def sender(uid, times):  # pragma: no cover - 不该被调
            raise AssertionError("不该调用")

        outcome = plugin_api.run_sync(zanwo.like_user("42", max_rounds=0, sender=sender))
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.category, "limit")

    def test_rejects_empty_and_non_numeric(self):
        empty = plugin_api.run_sync(zanwo.like_user(""))
        self.assertFalse(empty.ok)
        self.assertIn("空", empty.error)
        bad = plugin_api.run_sync(zanwo.like_user("abc"))
        self.assertFalse(bad.ok)
        self.assertIn("数字", bad.error)

    def test_default_sender_raises_capability_missing(self):
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            plugin_api.run_sync(zanwo.like_user("42"))
        self.assertEqual(ctx.exception.action, "qq.send_like")

    def test_as_dict_shape(self):
        outcome = zanwo.LikeOutcome(user_id="1", total_likes=10, rounds=1, username="x")
        data = outcome.as_dict()
        self.assertEqual(
            set(data),
            {
                "user_id",
                "username",
                "total_likes",
                "rounds",
                "category",
                "terminated_by",
                "error",
            },
        )


class TargetsTest(unittest.TestCase):
    """目标解析：赞我 / @ 列表 / 排掉自己。"""

    def test_zan_wo_means_self(self):
        ctx = sup.qq_context(message_text="赞我")
        self.assertEqual(zanwo.targets_from_context(ctx), ["111222333"])

    def test_zan_wo_uses_message_text_argument(self):
        ctx = sup.qq_context()
        self.assertEqual(zanwo.targets_from_context(ctx, message_text="赞我"), ["111222333"])

    def test_at_list(self):
        ctx = sup.qq_context(at_ids=["555", "666"])
        self.assertEqual(zanwo.targets_from_context(ctx), ["555", "666"])

    def test_self_id_excluded_and_dupes_removed(self):
        ctx = sup.qq_context(at_ids=["999888777", "555", "555"])
        self.assertEqual(zanwo.targets_from_context(ctx), ["555"])

    def test_nothing_specified(self):
        self.assertEqual(zanwo.targets_from_context(sup.qq_context()), [])
        self.assertEqual(zanwo.targets_from_context(None), [])

    def test_at_string_accepted(self):
        ctx = sup.qq_context(at_ids="777")
        self.assertEqual(zanwo.targets_from_context(ctx), ["777"])

    def test_is_trigger(self):
        self.assertTrue(zanwo.is_trigger("赞我"))
        self.assertTrue(zanwo.is_trigger("赞一下"))
        self.assertFalse(zanwo.is_trigger("点赞了吗"))
        self.assertFalse(zanwo.is_trigger("我要赞"))

    def test_trigger_pattern_matches_original(self):
        self.assertEqual(zanwo.TRIGGER_RE.pattern, r"^赞")


class DailyGuardTest(unittest.TestCase):
    """每日订阅守卫。"""

    def test_first_run_allowed(self):
        guard = zanwo.DailyGuard(clock=lambda: datetime(2026, 12, 12, 9, 0))
        self.assertTrue(guard.should_run(has_subscribers=True))

    def test_no_subscribers_never_runs(self):
        guard = zanwo.DailyGuard(clock=lambda: datetime(2026, 12, 12, 9, 0))
        self.assertFalse(guard.should_run(has_subscribers=False))

    def test_after_mark_not_allowed_same_day(self):
        guard = zanwo.DailyGuard(clock=lambda: datetime(2026, 12, 12, 9, 0))
        guard.mark()
        self.assertEqual(guard.last_date, "2026-12-12")
        self.assertFalse(guard.should_run())

    def test_next_day_allowed(self):
        guard = zanwo.DailyGuard(clock=lambda: datetime(2026, 12, 12, 23, 59))
        guard.mark()
        guard.clock = lambda: datetime(2026, 12, 13, 0, 1)
        self.assertTrue(guard.should_run())

    def test_mark_explicit_date(self):
        guard = zanwo.DailyGuard()
        self.assertEqual(guard.mark("2020-01-01"), "2020-01-01")

    def test_date_string_helper(self):
        self.assertEqual(zanwo.date_string(datetime(2026, 1, 2, 3, 4)), "2026-01-02")


class ToolTest(unittest.TestCase):
    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(zanwo)

    def tearDown(self) -> None:
        platform_api.reset_client()

    def test_tools_registered(self):
        for expected in (
            "like_qq_profile",
            "like_qq_profile_from_message",
            "like_subscribe",
            "like_unsubscribe",
            "like_list_subscriptions",
            "like_who_liked_me",
            "like_run_daily",
            "like_capabilities",
        ):
            self.assertIn(expected, self.shell.tool_names())

    def test_capabilities(self):
        result = self.shell.call("like_capabilities")
        self.assertEqual(result["status"], "partial")
        self.assertIn("qq.send_like", result["missing_actions"])
        self.assertEqual(len(result["complete_parts"]), 5)

    def test_like_raises_without_platform(self):
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            self.shell.call("like_qq_profile", {"target": "self"})
        self.assertEqual(ctx.exception.action, "session.context")

    def test_like_self_with_client(self):
        client = sup.RecordingClient(
            supported=zanwo.REQUIRED_ACTIONS,
            results={
                "session.context": sup.qq_context(),
                "qq.get_stranger_info": {"nickname": "小明"},
                "qq.send_like": None,
            },
        )
        with sup.fake_platform(client):
            result = self.shell.call("like_qq_profile", {"target": "self"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["results"][0]["total_likes"], 50)
        self.assertEqual(result["results"][0]["username"], "小明")
        self.assertEqual(client.count("qq.send_like"), 5)
        self.assertEqual(client.params_of("qq.send_like")[0], {"user_id": 111222333, "times": 10})

    def test_like_explicit_qq(self):
        client = sup.RecordingClient(
            supported=zanwo.REQUIRED_ACTIONS,
            results={
                "session.context": sup.qq_context(),
                "qq.get_stranger_info": {"nickname": "路人"},
                "qq.send_like": None,
            },
        )
        with sup.fake_platform(client):
            result = self.shell.call("like_qq_profile", {"target": "555", "times": 20})
        self.assertTrue(result["ok"])
        self.assertEqual(client.count("qq.send_like"), 2)
        self.assertEqual(result["results"][0]["total_likes"], 20)

    def test_like_rejects_non_numeric_target(self):
        client = sup.RecordingClient(
            supported=zanwo.REQUIRED_ACTIONS,
            results={"session.context": sup.qq_context()},
        )
        with sup.fake_platform(client):
            result = self.shell.call("like_qq_profile", {"target": "小明"})
        self.assertFalse(result["ok"])
        self.assertEqual(client.count("qq.send_like"), 0)

    def test_group_whitelist_blocks(self):
        self.shell.instance.white_list_groups = ["123"]
        client = sup.RecordingClient(
            supported=zanwo.REQUIRED_ACTIONS,
            results={"session.context": sup.qq_context()},
        )
        with sup.fake_platform(client):
            result = self.shell.call("like_qq_profile", {"target": "self"})
        self.assertFalse(result["ok"])
        self.assertIn("不允许", result["error"])

    def test_group_whitelist_allows(self):
        self.shell.instance.white_list_groups = ["987654321"]
        client = sup.RecordingClient(
            supported=zanwo.REQUIRED_ACTIONS,
            results={
                "session.context": sup.qq_context(),
                "qq.get_stranger_info": {"nickname": "x"},
                "qq.send_like": None,
            },
        )
        with sup.fake_platform(client):
            result = self.shell.call("like_qq_profile", {"target": "self"})
        self.assertTrue(result["ok"])

    def test_like_error_is_classified(self):
        async def throw(**_params):
            raise RuntimeError("今日赞已达上限")

        client = sup.RecordingClient(
            supported=zanwo.REQUIRED_ACTIONS,
            results={
                "session.context": sup.qq_context(),
                "qq.get_stranger_info": {"nickname": "x"},
                "qq.send_like": throw,
            },
        )
        with sup.fake_platform(client):
            result = self.shell.call("like_qq_profile", {"target": "self"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["results"][0]["category"], "limit")

    def test_from_message_dry_run(self):
        client = sup.RecordingClient(
            supported=("session.context",),
            results={"session.context": sup.qq_context(message_text="赞我")},
        )
        with sup.fake_platform(client):
            result = self.shell.call(
                "like_qq_profile_from_message", {"message_text": "赞我", "dry_run": True}
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["targets"], ["111222333"])
        self.assertEqual(client.count("qq.send_like"), 0)

    def test_from_message_not_a_trigger(self):
        result = self.shell.call(
            "like_qq_profile_from_message", {"message_text": "你好"}
        )
        self.assertFalse(result["ok"])
        self.assertIn("不是", result["error"])

    def test_from_message_no_target(self):
        client = sup.RecordingClient(
            supported=("session.context",),
            results={"session.context": sup.qq_context()},
        )
        with sup.fake_platform(client):
            result = self.shell.call(
                "like_qq_profile_from_message", {"message_text": "赞一下吧"}
            )
        self.assertFalse(result["ok"])
        self.assertIn("没指定", result["error"])

    def test_subscribe_and_unsubscribe(self):
        client = sup.RecordingClient(
            supported=("session.context",),
            results={"session.context": sup.qq_context()},
        )
        with sup.fake_platform(client):
            first = self.shell.call("like_subscribe")
            again = self.shell.call("like_subscribe")
            listed = self.shell.call("like_list_subscriptions")
            gone = self.shell.call("like_unsubscribe")
            gone_again = self.shell.call("like_unsubscribe")
        self.assertTrue(first["ok"])
        self.assertFalse(again["ok"])
        self.assertEqual(listed["users"], ["111222333"])
        self.assertTrue(gone["ok"])
        self.assertFalse(gone_again["ok"])

    def test_run_daily_skips_without_subscribers(self):
        result = self.shell.call("like_run_daily")
        self.assertFalse(result["ran"])
        self.assertIn("没有订阅者", result["reason"])

    def test_run_daily_reports_skipped_capability_without_swallowing(self):
        """缺能力**不吞**：返回里如实写跳过原因（动作名），调用方拿得到理由。"""
        self.shell.instance.subscribed_users = ["42"]
        result = self.shell.call("like_run_daily")
        self.assertFalse(result["ran"])
        self.assertTrue(result["skipped"])
        # 昵称能降级，真正挡路的是 send_like
        self.assertEqual(result["reason"], "qq.send_like")

    def test_run_daily_runs_once_per_day(self):
        self.shell.instance.subscribed_users = ["42"]
        client = sup.RecordingClient(
            supported=zanwo.REQUIRED_ACTIONS,
            results={"qq.get_stranger_info": {"nickname": "x"}, "qq.send_like": None},
        )
        with sup.fake_platform(client):
            first = self.shell.call("like_run_daily")
            second = self.shell.call("like_run_daily")
        self.assertTrue(first["ran"])
        self.assertEqual(first["likes"], 50)
        self.assertFalse(second["ran"])

    def test_who_liked_me(self):
        client = sup.RecordingClient(
            supported=("qq.get_profile_like",),
            results={
                "qq.get_profile_like": {
                    "favoriteInfo": {
                        "userInfos": [
                            {"nick": "小明", "count": 3},
                            {"nick": "", "count": 5},
                            {"nick": "零", "count": 0},
                        ]
                    }
                }
            },
        )
        with sup.fake_platform(client):
            result = self.shell.call("like_who_liked_me")
        self.assertEqual(result["users"], [{"nick": "小明", "count": 3}])
        self.assertIn("小明", result["reply"])

    def test_who_liked_me_empty(self):
        client = sup.RecordingClient(
            supported=("qq.get_profile_like",), results={"qq.get_profile_like": {}}
        )
        with sup.fake_platform(client):
            result = self.shell.call("like_who_liked_me")
        self.assertEqual(result["reply"], "暂无有效的点赞信息")


class ManifestTest(unittest.TestCase):
    def test_manifest_matches(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(tuple(data["requires_actions"]), zanwo.REQUIRED_ACTIONS)
        self.assertEqual(data["status"], "partial")
        self.assertEqual(data["version"], zanwo.VERSION)


if __name__ == "__main__":
    unittest.main()
