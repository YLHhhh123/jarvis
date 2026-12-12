"""``promise-keeper`` 的测试。

三块：时间解析（`timeparse`）、承诺检测/到期判定（规则，纯函数）、
插件入口（落盘 + 冷却 + 工具契约）。

跑法（在 ``adapters/plugin-host-py`` 下）::

    python -m unittest discover -s plugins -p "test_*.py" -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

_PLUGIN_DIR = Path(__file__).resolve().parent
# 宿主根目录：`plugin_test_support` 就在这里，要先能 import 到它。
_HOST_ROOT = _PLUGIN_DIR.parent.parent
if str(_HOST_ROOT) not in sys.path:
    sys.path.insert(0, str(_HOST_ROOT))
_SHARED = _PLUGIN_DIR.parent / "_shared"
for _p in (str(_PLUGIN_DIR), str(_SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# 用唯一模块名加载，避免不同插件的 `main` 在同一个 discover 进程里互相覆盖。
# 裸 `import main as plugin_main` 会让 `sys.modules['main']` 只有一个赢家，
# 全量跑时其余插件全部拿错模块 —— 单独跑绿、一起跑红的那类问题。
import plugin_test_support  # noqa: E402

plugin_main = plugin_test_support.load_plugin_module(_PLUGIN_DIR)
import timeparse  # noqa: E402

#: 固定「现在」：2026-12-12 10:00（周六）。所有时间断言都相对它。
NOW = datetime(2026, 12, 12, 10, 0, 0)


# ---------------------------------------------------------------------------
# 中文数字
# ---------------------------------------------------------------------------


class ChineseNumberTests(unittest.TestCase):
    def test_digits(self) -> None:
        self.assertEqual(timeparse.cn_to_int("3"), 3)
        self.assertEqual(timeparse.cn_to_int("23"), 23)

    def test_single_cn(self) -> None:
        for text, expected in (("一", 1), ("三", 3), ("九", 9), ("零", 0)):
            self.assertEqual(timeparse.cn_to_int(text), expected)

    def test_teen_and_tens(self) -> None:
        self.assertEqual(timeparse.cn_to_int("十"), 10)
        self.assertEqual(timeparse.cn_to_int("十五"), 15)
        self.assertEqual(timeparse.cn_to_int("二十"), 20)
        self.assertEqual(timeparse.cn_to_int("两"), 2)

    def test_fullwidth_digits_are_normalized(self) -> None:
        self.assertEqual(timeparse.cn_to_int("３"), 3)

    def test_garbage_returns_none(self) -> None:
        self.assertIsNone(timeparse.cn_to_int("abc"))
        self.assertIsNone(timeparse.cn_to_int(""))


# ---------------------------------------------------------------------------
# 时间解析
# ---------------------------------------------------------------------------


class ParseDueTests(unittest.TestCase):
    def parse(self, text: str):
        return timeparse.parse_due(text, now=NOW)

    def test_relative_days(self) -> None:
        result = self.parse("3天后")
        self.assertEqual(result["iso"], "2026-12-15T10:00:00")
        self.assertEqual(result["kind"], "relative")

    def test_relative_half_hour(self) -> None:
        self.assertEqual(self.parse("半小时后")["iso"], "2026-12-12T10:30:00")

    def test_relative_with_measure_word(self) -> None:
        """「2**个**小时」里的量词必须被吃掉，否则会被当成「1小时后」。"""
        self.assertEqual(self.parse("2个小时后")["iso"], "2026-12-12T12:00:00")

    def test_tomorrow_with_clock(self) -> None:
        self.assertEqual(self.parse("明天下午3点")["iso"], "2026-12-13T15:00:00")

    def test_tonight_half_past_eight_is_evening(self) -> None:
        """「今晚8点半」= 20:30。日词里的「晚」要被补进时段，否则会算成早上。"""
        self.assertEqual(self.parse("今晚8点半")["iso"], "2026-12-12T20:30:00")

    def test_weekday_next_week(self) -> None:
        self.assertEqual(self.parse("下周五")["iso"], "2026-12-25T09:00:00")

    def test_bare_weekday_means_next_occurrence(self) -> None:
        self.assertEqual(self.parse("周三")["iso"], "2026-12-16T09:00:00")

    def test_month_day_rolls_to_next_year_when_past(self) -> None:
        self.assertEqual(self.parse("3月15日 14:00")["iso"], "2027-03-15T14:00:00")

    def test_bare_clock_rolls_to_tomorrow_when_passed(self) -> None:
        self.assertEqual(self.parse("18点")["iso"], "2026-12-12T18:00:00")
        # 9 点已经过了（现在 10:00）→ 明天 9 点
        self.assertEqual(self.parse("9点")["iso"], "2026-12-13T09:00:00")

    def test_iso_literal(self) -> None:
        self.assertEqual(self.parse("2027-03-15 14:00")["iso"], "2027-03-15T14:00:00")

    def test_vague_expressions_are_not_parsed(self) -> None:
        """「过两天」「月底」这类模糊表达解析不了 —— 返回 None 而不是瞎猜。"""
        for text in ("过两天", "月底", "年底", "有空的时候"):
            self.assertIsNone(self.parse(text), f"{text} 不该被解析出确定时间")

    def test_explicit_no_time(self) -> None:
        for text in ("没有时间", "没定", "不确定", "none"):
            self.assertIsNone(self.parse(text))

    def test_max_days_caps_absurd_future(self) -> None:
        """防解析事故：500 天后的上限是 365 天。"""
        self.assertIsNone(timeparse.parse_due("500天后", now=NOW, max_days=365))

    def test_returns_unix_seconds(self) -> None:
        result = self.parse("3天后")
        self.assertAlmostEqual(result["timestamp"], NOW.timestamp() + 3 * 86400, places=0)


class FormattingTests(unittest.TestCase):
    def test_format_ts(self) -> None:
        self.assertEqual(timeparse.format_ts(NOW.timestamp()), "12-12 10:00")
        self.assertEqual(timeparse.format_ts(0), "")
        self.assertEqual(timeparse.format_ts(None), "")

    def test_describe_remaining_future(self) -> None:
        # 用真实量级的 unix 秒：`due <= 0` 是「没有截止时间」，会被当成空
        now = 1_700_000_000.0
        self.assertIn("还有", timeparse.describe_remaining(now + 7200, now=now))
        self.assertIn("小时", timeparse.describe_remaining(now + 7200, now=now))

    def test_describe_remaining_past(self) -> None:
        now = 1_700_000_000.0
        self.assertIn("已过", timeparse.describe_remaining(now - 7200, now=now))

    def test_describe_remaining_no_deadline(self) -> None:
        self.assertEqual(timeparse.describe_remaining(0), "")
        self.assertEqual(timeparse.describe_remaining(None), "")


# ---------------------------------------------------------------------------
# 承诺检测
# ---------------------------------------------------------------------------


class DetectTests(unittest.TestCase):
    def detect(self, text: str):
        return plugin_main.detect_promise(text, now=NOW)

    def test_clear_promise_with_deadline(self) -> None:
        result = self.detect("我明天下午三点把文档发你")
        self.assertTrue(result["is_promise"])
        self.assertGreaterEqual(result["confidence"], 0.8)
        self.assertEqual(result["due"]["iso"], "2026-12-13T15:00:00")

    def test_strong_commitment_without_time_still_recorded(self) -> None:
        """「我保证…」这类强承诺即使没时间也值得记。"""
        result = self.detect("我保证会处理")
        self.assertTrue(result["is_promise"])
        self.assertIsNone(result["due"])

    def test_weak_commitment_without_time_is_rejected(self) -> None:
        """「我帮你看看」不记 —— 记了只会天天提醒一堆废话。"""
        result = self.detect("我帮你看看")
        self.assertFalse(result["is_promise"])
        self.assertIn("弱承诺", result["reason"])

    def test_question_is_not_a_promise(self) -> None:
        for text in ("这游戏好玩吗", "我明天给你吗", "我明天给你吧"):
            self.assertFalse(self.detect(text)["is_promise"], text)

    def test_negation_is_not_a_promise(self) -> None:
        self.assertFalse(self.detect("我才不给你")["is_promise"])

    def test_third_person_report_is_not_a_promise(self) -> None:
        """转述别人的承诺不该记在发言人头上。"""
        result = self.detect("他说他明天交")
        self.assertFalse(result["is_promise"])

    def test_joke_marker_rejected(self) -> None:
        self.assertFalse(self.detect("我保证明天交，开玩笑的")["is_promise"])

    def test_empty_text(self) -> None:
        self.assertFalse(self.detect("   ")["is_promise"])

    def test_content_strips_time_expression(self) -> None:
        """承诺内容里不该留时间（时间单独存），也不该留孤立方位词。"""
        result = self.detect("我答应你周五之前搞完")
        self.assertEqual(result["content"], "我答应你 搞完")

    def test_content_strips_clock(self) -> None:
        result = self.detect("我明天下午三点把文档发你")
        self.assertEqual(result["content"], "我把文档发你")

    def test_min_confidence_gate(self) -> None:
        """把门槛抬到 0.9，「弱承诺+有时间」的 0.8 就过不去。"""
        result = plugin_main.detect_promise(
            "我明天给你带饭", now=NOW, min_confidence=0.9
        )
        self.assertFalse(result["is_promise"])
        self.assertEqual(result["confidence"], 0.8)
        self.assertIn("门槛", result["reason"])

    def test_signals_are_explainable(self) -> None:
        result = self.detect("我明天下午三点把文档发你")
        self.assertTrue(any(s.startswith("verb:") for s in result["signals"]))
        self.assertIn("first_person", result["signals"])
        self.assertTrue(any(s.startswith("due:") for s in result["signals"]))


# ---------------------------------------------------------------------------
# 到期判定
# ---------------------------------------------------------------------------


class DueReminderTests(unittest.TestCase):
    def record(self, **overrides) -> dict:
        base = {
            "id": "p1",
            "content": "交文档",
            "user_id": "u1",
            "user_name": "老王",
            "due_timestamp": 2000.0,
            "made_timestamp": 1000.0,
            "reminded": False,
            "halfway_reminded": False,
        }
        base.update(overrides)
        return base

    def test_due_fires_at_deadline(self) -> None:
        out = plugin_main.due_reminders([self.record()], now=2000.0)
        self.assertEqual([r["kind"] for r in out], ["due"])

    def test_not_yet_due_and_not_halfway(self) -> None:
        out = plugin_main.due_reminders([self.record()], now=1100.0)
        self.assertEqual(out, [])

    def test_halfway_fires_past_midpoint(self) -> None:
        out = plugin_main.due_reminders([self.record()], now=1600.0)
        self.assertEqual([r["kind"] for r in out], ["halfway"])

    def test_halfway_skipped_for_short_promises(self) -> None:
        """总时长 60 秒的承诺不该在 30 秒时被提醒 —— 那是噪音。"""
        short = self.record(due_timestamp=1060.0, made_timestamp=1000.0)
        out = plugin_main.due_reminders([short], now=1040.0, halfway_min_seconds=120)
        self.assertEqual(out, [])

    def test_already_reminded_never_fires_again(self) -> None:
        out = plugin_main.due_reminders([self.record(reminded=True)], now=9999.0)
        self.assertEqual(out, [])

    def test_due_suppresses_halfway(self) -> None:
        """到点了就不该再发过半提醒（`continue` 在 due 之后）。"""
        out = plugin_main.due_reminders([self.record()], now=9999.0)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["kind"], "due")

    def test_no_deadline_never_reminds(self) -> None:
        """没定时间的承诺只记不提醒。"""
        out = plugin_main.due_reminders([self.record(due_timestamp=0.0)], now=99999.0)
        self.assertEqual(out, [])

    def test_does_not_mutate_input(self) -> None:
        """判定只读：发送失败时标记不能已经写进去了。"""
        record = self.record()
        plugin_main.due_reminders([record], now=2000.0)
        self.assertFalse(record["reminded"])

    def test_halfway_only_once(self) -> None:
        out = plugin_main.due_reminders([self.record(halfway_reminded=True)], now=1600.0)
        self.assertEqual(out, [])


class ReminderTextTests(unittest.TestCase):
    def test_due_text_mentions_content_and_name(self) -> None:
        reminder = {
            "kind": "due",
            "record": {"content": "交文档", "user_name": "老王", "due_timestamp": 100.0},
        }
        text = plugin_main.build_reminder_text(reminder, now=100.0)
        self.assertIn("@老王", text)
        self.assertIn("交文档", text)
        self.assertIn("时间到", text)

    def test_halfway_text_includes_deadline(self) -> None:
        reminder = {
            "kind": "halfway",
            "record": {"content": "交文档", "user_name": "老王", "due_timestamp": 1700000000.0},
        }
        text = plugin_main.build_reminder_text(reminder)
        self.assertIn("过半", text)
        self.assertIn("截止", text)

    def test_no_name_falls_back_without_at(self) -> None:
        """没有昵称时不能留一个空的 `@ `。"""
        reminder = {"kind": "due", "record": {"content": "x", "due_timestamp": 0}}
        text = plugin_main.build_reminder_text(reminder)
        self.assertFalse(text.startswith("@"))


class TextRenderTests(unittest.TestCase):
    def test_ranking_sorted_by_count_then_name(self) -> None:
        records = [
            {"user_name": "B", "content": "x"},
            {"user_name": "A", "content": "y"},
            {"user_name": "A", "content": "z"},
        ]
        text = plugin_main.format_ranking(records)
        self.assertLess(text.index("A"), text.index("B"))
        self.assertIn("2 次", text)

    def test_ranking_empty(self) -> None:
        self.assertIn("还没有", plugin_main.format_ranking([]))

    def test_user_promises_statuses(self) -> None:
        records = [
            {"content": "a", "reminded": True, "due_timestamp": 0},
            {"content": "b", "reminded": False, "due_timestamp": 1700000000.0},
            {"content": "c", "reminded": False, "due_timestamp": 0},
        ]
        text = plugin_main.format_user_promises(records, user_name="老王")
        self.assertIn("已提醒", text)
        self.assertIn("截止于", text)
        self.assertIn("已记录", text)

    def test_user_promises_empty(self) -> None:
        self.assertIn("没有找到", plugin_main.format_user_promises([], user_name="老王"))


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="promise-")
        self.path = Path(self._tmp.name) / "promises.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_add_and_reload(self) -> None:
        store = plugin_main.PromiseStore(self.path)
        store.add(user_id="u1", user_name="老王", content="交文档", due_ts=2000.0)
        store.save()

        again = plugin_main.PromiseStore(self.path).load()
        self.assertEqual(len(again.of_user("u1")), 1)
        self.assertEqual(again.of_user("u1")[0]["content"], "交文档")

    def test_ids_are_unique(self) -> None:
        """同一秒内连记两条也得有两个不同 id。"""
        store = plugin_main.PromiseStore(self.path)
        a = store.add(user_id="u1", user_name="", content="x")
        b = store.add(user_id="u1", user_name="", content="x")
        self.assertNotEqual(a["id"], b["id"])

    def test_find_and_remove(self) -> None:
        store = plugin_main.PromiseStore(self.path)
        record = store.add(user_id="u1", user_name="", content="x")
        self.assertIsNotNone(store.find(record["id"]))
        self.assertTrue(store.remove(record["id"]))
        self.assertIsNone(store.find(record["id"]))
        self.assertFalse(store.remove("nope"))

    def test_corrupt_file_degrades_to_empty(self) -> None:
        self.path.write_bytes(b"{not json")
        store = plugin_main.PromiseStore(self.path).load()
        self.assertEqual(store.all_records(), [])
        self.assertIn("读不出来", store.load_error)

    def test_remove_last_record_drops_user_bucket(self) -> None:
        store = plugin_main.PromiseStore(self.path)
        record = store.add(user_id="u1", user_name="", content="x")
        store.remove(record["id"])
        self.assertNotIn("u1", store.promises)


# ---------------------------------------------------------------------------
# 插件入口
# ---------------------------------------------------------------------------


class PluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="promise-plugin-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def make_plugin(self, **overrides) -> "plugin_main.PromiseKeeper":
        # 同 ``monitor``：构造时就会 ``mkdir`` 出 ``<插件目录>/var``。
        # 用环境变量在构造前把 ``state_dir`` 指到临时目录，避免污染仓库。
        with mock.patch.dict(
            os.environ, {"JARVIS_PLUGIN_PROMISE_KEEPER_STATE_DIR": str(self.root)}
        ):
            plugin = plugin_main.PromiseKeeper()
        plugin.var_dir = self.root
        plugin.store = plugin_main.PromiseStore(self.root / "promises.json")
        plugin.cfg.update(overrides)
        return plugin

    def test_observe_records_and_persists(self) -> None:
        plugin = self.make_plugin()
        result = plugin.tool_observe(
            {"text": "我明天下午三点把文档发你", "user_id": "u1", "user_name": "老王"}
        )
        self.assertTrue(result["recorded"])
        self.assertTrue((self.root / "promises.json").is_file())

    def test_observe_rejects_missing_args(self) -> None:
        plugin = self.make_plugin()
        self.assertIn("error", plugin.tool_observe({"text": "", "user_id": "u1"}))
        self.assertIn("error", plugin.tool_observe({"text": "我明天交", "user_id": ""}))

    def test_observe_dry_run_does_not_write(self) -> None:
        plugin = self.make_plugin()
        result = plugin.tool_observe(
            {"text": "我明天交", "user_id": "u1", "dry_run": True}
        )
        self.assertFalse(result["recorded"])
        self.assertEqual(plugin.store.all_records(), [])

    def test_pending_delivers_text_but_does_not_mark(self) -> None:
        """核心契约：取提醒**不改状态** —— 发送失败不能丢提醒。"""
        plugin = self.make_plugin(remind_cooldown_seconds=0)
        plugin.store.add(
            user_id="u1",
            user_name="老王",
            content="交文档",
            due_ts=1000.0,
            made_ts=100.0,
        )
        plugin.store.save()

        result = plugin.tool_check_due({})
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 1)
        self.assertIn("@老王", result["reminders"][0]["text"])
        self.assertIn("还没发", result["note"])
        # 状态没变
        self.assertFalse(plugin.store.all_records()[0]["reminded"])

    def test_ack_marks_due(self) -> None:
        plugin = self.make_plugin(remind_cooldown_seconds=0)
        record = plugin.store.add(
            user_id="u1", user_name="老王", content="x", due_ts=1000.0, made_ts=100.0
        )
        result = plugin.tool_ack({"promise_ids": [record["id"]]})
        self.assertEqual(result["marked"], 1)
        self.assertTrue(plugin.store.find(record["id"])["reminded"])

    def test_ack_halfway_marks_other_flag(self) -> None:
        plugin = self.make_plugin()
        record = plugin.store.add(
            user_id="u1", user_name="老王", content="x", due_ts=1000.0, made_ts=100.0
        )
        plugin.tool_ack({"promise_ids": [record["id"]], "kind": "halfway"})
        live = plugin.store.find(record["id"])
        self.assertTrue(live["halfway_reminded"])
        self.assertFalse(live["reminded"])

    def test_ack_rejects_bad_kind(self) -> None:
        plugin = self.make_plugin()
        result = plugin.tool_ack({"promise_ids": ["x"], "kind": "whenever"})
        self.assertFalse(result["ok"])

    def test_cooldown_suppresses_repeat(self) -> None:
        plugin = self.make_plugin(remind_cooldown_seconds=600)
        plugin.store.add(user_id="u1", user_name="a", content="x", due_ts=1.0, made_ts=0.0)
        first = plugin.tool_check_due({})
        second = plugin.tool_check_due({})
        self.assertEqual(first["count"], 1)
        self.assertEqual(second["count"], 0)
        self.assertIn("冷却", second["note"])

    def test_ranking_and_list(self) -> None:
        plugin = self.make_plugin()
        plugin.store.add(user_id="u1", user_name="老王", content="a", due_ts=0)
        plugin.store.add(user_id="u1", user_name="老王", content="b", due_ts=0)
        plugin.store.add(user_id="u2", user_name="小李", content="c", due_ts=0)
        plugin.store.save()

        ranking = plugin.tool_ranking({})
        self.assertEqual(ranking["total"], 3)
        self.assertEqual(ranking["counts"][0]["name"], "老王")

        listing = plugin.tool_list({"user_id": "u1", "user_name": "老王"})
        self.assertEqual(listing["total"], 2)

    def test_status_reports_gaps(self) -> None:
        status = self.make_plugin().tool_status({})
        self.assertEqual(status["status"], "partial")
        self.assertTrue(any("cron" in item for item in status["missing"]))
        self.assertTrue(any("发消息" in item for item in status["missing"]))

    def test_hook_records_and_always_continues(self) -> None:
        """钩子必须永远放行：记录承诺不该改变对话走向。"""
        plugin = self.make_plugin()

        class Ctx:
            payload = {"user_text": "我明天下午三点交文档", "user_id": "u1", "user_name": "老王"}

        outcome = plugin.on_turn_begin(Ctx())
        self.assertIsInstance(outcome, plugin_main.Continue)
        self.assertEqual(len(plugin.store.all_records()), 1)

    def test_hook_skips_without_user_id(self) -> None:
        plugin = self.make_plugin()

        class Ctx:
            payload = {"user_text": "我明天交"}

        plugin.on_turn_begin(Ctx())
        self.assertEqual(plugin.store.all_records(), [], "没有 user_id 就不记")

    def test_hook_survives_store_failure(self) -> None:
        """存储炸了也不能拦下对话。"""
        plugin = self.make_plugin()

        def boom(*_a, **_k):
            raise OSError("磁盘满了")

        plugin.observe = boom  # type: ignore[assignment]

        class Ctx:
            payload = {"user_text": "我明天交", "user_id": "u1"}

        self.assertIsInstance(plugin.on_turn_begin(Ctx()), plugin_main.Continue)


class DeclarationTests(unittest.TestCase):
    def test_tools_and_hook_registered(self) -> None:
        import plugin_api

        registry = plugin_api.default_registry()
        self.assertIn("promise-keeper", registry.plugins)
        for name in (
            "promise_observe",
            "promise_check_due",
            "promise_ack_reminder",
            "promise_ranking",
            "promise_list",
            "promise_status",
        ):
            self.assertIn(name, registry.tools)
        self.assertIn("on_turn_begin", registry.hooks)


if __name__ == "__main__":
    unittest.main()
