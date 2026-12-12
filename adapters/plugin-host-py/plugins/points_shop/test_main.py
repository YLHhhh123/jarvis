"""``points_shop`` 的单元测试。

**不发任何外部请求**：全部是纯逻辑，持久化用 ``tempfile`` 真写本地文件
（这样原子写与坏 JSON 留档这两条路径都过一遍真的文件系统）。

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

shop = plugin_test_support.load_plugin_module(_PLUGIN_DIR)


# ---------------------------------------------------------------------------
# 现场搭建
# ---------------------------------------------------------------------------


class Clock:
    """可推进的假时钟。"""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.value = float(start)

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += float(seconds)


class Base(unittest.TestCase):
    """每个用例一个临时目录 + 一个可控时钟。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.clock = Clock()
        self.affection = shop.MemoryAffection()
        self.plugin_instance = self.make()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def make(self, *, rng: Any = None, **overrides: Any) -> Any:
        return shop.PointsShopPlugin(
            config=overrides,
            now=self.clock,
            affection=self.affection,
            store_dir=self.dir,
            rng=rng,
        )

    def reload(self) -> Any:
        """从磁盘重新加载（验证持久化）。"""
        return self.make()


def shell(**overrides: Any) -> Any:
    sh = plugin_test_support.activate(shop)
    if overrides:
        tmp = Path(overrides.pop("_dir"))
        sh.instance = shop.PointsShopPlugin(
            config=overrides,
            now=overrides.pop("_now", None) or None,
            store_dir=tmp,
        )
        sh.registry.bind(shop.PLUGIN_ID, sh.instance)
    return sh


# ---------------------------------------------------------------------------
# 纯函数：好感度
# ---------------------------------------------------------------------------


class AffectionLevelTests(unittest.TestCase):
    def test_levels(self) -> None:
        self.assertEqual(shop.affection_level(0), 1)
        self.assertEqual(shop.affection_level(99), 1)
        self.assertEqual(shop.affection_level(100), 2)
        self.assertEqual(shop.affection_level(199), 2)
        self.assertEqual(shop.affection_level(200), 3)

    def test_garbage(self) -> None:
        for value in (None, "abc", -50, {}, []):
            with self.subTest(value=value):
                self.assertEqual(shop.affection_level(value), 1)


class BindingMapTests(unittest.TestCase):
    def test_owner_maps_to_self(self) -> None:
        got = shop.build_binding_map({"100": ["200", "300"]})
        self.assertEqual(got, {"100": "100", "200": "100", "300": "100"})

    def test_bad_shapes(self) -> None:
        for value in (None, [], "x", 3):
            with self.subTest(value=value):
                self.assertEqual(shop.build_binding_map(value), {})

    def test_non_list_aliases_ignored(self) -> None:
        self.assertEqual(shop.build_binding_map({"100": "200"}), {"100": "100"})

    def test_empty_alias_skipped(self) -> None:
        self.assertEqual(shop.build_binding_map({"100": ["", "  ", "200"]}), {"100": "100", "200": "100"})


class MemoryAffectionTests(unittest.TestCase):
    def test_add_and_get(self) -> None:
        store = shop.MemoryAffection()
        self.assertEqual(store.add("u1", 5), 5)
        self.assertEqual(store.add("u1", -2), 3)
        self.assertEqual(store.get("u1"), 3)

    def test_unknown_is_zero(self) -> None:
        self.assertEqual(shop.MemoryAffection().get("nope"), 0)

    def test_seed(self) -> None:
        self.assertEqual(shop.MemoryAffection({"a": 7}).get("a"), 7)


# ---------------------------------------------------------------------------
# 纯函数：行为判定
# ---------------------------------------------------------------------------


class ShouldAwardTests(unittest.TestCase):
    def test_allows(self) -> None:
        allowed, reason = shop.should_award_behavior(
            last_at=0, now=1000, cooldown=60, daily_earned=0, daily_cap=200
        )
        self.assertTrue(allowed)
        self.assertEqual(reason, "")

    def test_brick_has_priority(self) -> None:
        """顺序有意义：同时命中三个条件时先说「板砖中」。"""
        allowed, reason = shop.should_award_behavior(
            last_at=999, now=1000, cooldown=60, daily_earned=200, daily_cap=200, brick_until=2000
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "板砖中")

    def test_cooldown_blocks(self) -> None:
        allowed, reason = shop.should_award_behavior(
            last_at=960, now=1000, cooldown=60, daily_earned=0, daily_cap=200
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "冷却中")

    def test_cooldown_boundary(self) -> None:
        """刚好等于冷却时间就放行（原实现是 `< cooldown`）。"""
        allowed, _ = shop.should_award_behavior(
            last_at=940, now=1000, cooldown=60, daily_earned=0, daily_cap=200
        )
        self.assertTrue(allowed)

    def test_daily_cap_blocks(self) -> None:
        allowed, reason = shop.should_award_behavior(
            last_at=0, now=1000, cooldown=60, daily_earned=200, daily_cap=200
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "今日已达上限")


class BehaviorComputeTests(unittest.TestCase):
    def test_base_range(self) -> None:
        rules = shop.BehaviorRules(rng=lambda low, high: high)
        self.assertEqual(rules.compute(), 3)
        rules = shop.BehaviorRules(rng=lambda low, high: low)
        self.assertEqual(rules.compute(), 1)

    def test_mention_multiplier(self) -> None:
        rules = shop.BehaviorRules(rng=lambda low, high: 3)
        # int(3 * 1.5) = 4（向下取整，与原实现一致）
        self.assertEqual(rules.compute(mentioned=True), 4)
        rules = shop.BehaviorRules(rng=lambda low, high: 2)
        self.assertEqual(rules.compute(mentioned=True), 3)

    def test_image_bonus(self) -> None:
        rules = shop.BehaviorRules(rng=lambda low, high: 2)
        self.assertEqual(rules.compute(has_image=True), 3)

    def test_both(self) -> None:
        rules = shop.BehaviorRules(rng=lambda low, high: 2)
        self.assertEqual(rules.compute(mentioned=True, has_image=True), 4)


# ---------------------------------------------------------------------------
# 纯函数：商店
# ---------------------------------------------------------------------------


class NormalizeItemTests(unittest.TestCase):
    def test_basic(self) -> None:
        item = shop.normalize_item({"name": " 仙跳墙 ", "price": "300", "primo": 8, "affection": 40})
        self.assertEqual(item["name"], "仙跳墙")
        self.assertEqual(item["price"], 300)
        self.assertEqual(item["primo"], 8)
        self.assertEqual(item["affection"], 40)

    def test_missing_name_dropped(self) -> None:
        for value in ({}, {"name": ""}, {"name": "   "}, None, [], "x"):
            with self.subTest(value=value):
                self.assertIsNone(shop.normalize_item(value))

    def test_negative_clamped(self) -> None:
        item = shop.normalize_item({"name": "x", "price": -10, "primo": -1, "affection": -5})
        self.assertEqual((item["price"], item["primo"], item["affection"]), (0, 0, 0))

    def test_garbage_numbers(self) -> None:
        item = shop.normalize_item({"name": "x", "price": "abc", "primo": {}, "affection": []})
        self.assertEqual((item["price"], item["primo"], item["affection"]), (0, 0, 0))


class FindItemTests(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = shop.default_shop()

    def test_exact(self) -> None:
        item, error = shop.find_item(self.catalog, "仙跳墙")
        self.assertEqual(item["name"], "仙跳墙")
        self.assertEqual(error, "")

    def test_partial_unique(self) -> None:
        item, error = shop.find_item(self.catalog, "跳墙")
        self.assertEqual(item["name"], "仙跳墙")

    def test_partial_ambiguous(self) -> None:
        item, error = shop.find_item(self.catalog, "花")
        self.assertIsNone(item)
        self.assertIn("多个匹配商品", error)

    def test_missing(self) -> None:
        item, error = shop.find_item(self.catalog, "不存在")
        self.assertIsNone(item)
        self.assertIn("没有", error)

    def test_empty_name(self) -> None:
        item, error = shop.find_item(self.catalog, "  ")
        self.assertIsNone(item)
        self.assertIn("不能为空", error)


class CheckPurchaseTests(unittest.TestCase):
    def test_mora_first(self) -> None:
        """先查摩拉再查原石 —— 原实现的顺序，因为摩拉不足最常见。"""
        ok, reason = shop.check_purchase(
            {"price": 300, "primo": 8}, mora=0, primo=0
        )
        self.assertFalse(ok)
        self.assertIn("摩拉不足", reason)

    def test_primo_second(self) -> None:
        ok, reason = shop.check_purchase({"price": 300, "primo": 8}, mora=1000, primo=0)
        self.assertFalse(ok)
        self.assertIn("原石不足", reason)

    def test_ok(self) -> None:
        ok, _ = shop.check_purchase({"price": 300, "primo": 8}, mora=300, primo=8)
        self.assertTrue(ok)

    def test_pure_mora_item_ignores_primo(self) -> None:
        ok, _ = shop.check_purchase({"price": 50, "primo": 0}, mora=50, primo=0)
        self.assertTrue(ok)

    def test_cost_text(self) -> None:
        self.assertEqual(shop.purchase_cost({"price": 50}), "50摩拉")
        self.assertEqual(shop.purchase_cost({"price": 300, "primo": 8}), "300摩拉 + 8原石")


class RenderShopTests(unittest.TestCase):
    def test_empty(self) -> None:
        self.assertEqual(shop.render_shop([]), "商店暂时没有商品")

    def test_format(self) -> None:
        text = shop.render_shop(shop.default_shop())
        self.assertIn("胡桃的珍宝阁", text)
        self.assertIn("+5好感", text)
        self.assertIn("💠8原石", text)
        self.assertIn("/购买", text)

    def test_limit(self) -> None:
        text = shop.render_shop(shop.default_shop(), limit=2)
        self.assertIn("水煮黑背鲈", text)
        self.assertNotIn("仙跳墙", text)


# ---------------------------------------------------------------------------
# 纯函数：任务解析
# ---------------------------------------------------------------------------


class ParseTaskSpecTests(unittest.TestCase):
    def test_minimal_needs_reward(self) -> None:
        """原实现要求至少有 ``|<奖励原石>`` 一段 —— 只有标题不给奖励。"""
        task, error = shop.parse_task_spec("1 给胡桃道晚安")
        self.assertIsNone(task)
        self.assertIn("缺少奖励原石", error)

    def test_minimal(self) -> None:
        task, error = shop.parse_task_spec("1 给胡桃道晚安|2")
        self.assertEqual(error, "")
        self.assertEqual(task["mode"], 1)
        self.assertEqual(task["title"], "给胡桃道晚安")
        self.assertEqual(task["reward"], 2)

    def test_needs_reward(self) -> None:
        task, error = shop.parse_task_spec("1 标题")
        self.assertIsNone(task)
        self.assertIn("缺少奖励原石", error)

    def test_full_spec(self) -> None:
        task, error = shop.parse_task_spec(
            "2 画一张胡桃 |10|3-1|2026-09-05 09:00~2026-09-06 23:59|12345678|3|画好后发群里"
        )
        self.assertEqual(error, "")
        self.assertEqual(task["reward"], 10)
        self.assertEqual(task["shared_total"], 3)
        self.assertEqual(task["per_user_limit"], 1)
        self.assertEqual(task["group_ids"], ["12345678"])
        self.assertEqual(task["min_aff_lv"], 3)
        self.assertEqual(task["desc"], "画好后发群里")
        self.assertGreater(task["start_ts"], 0)
        self.assertGreater(task["end_ts"], task["start_ts"])

    def test_empty_spec_gives_help(self) -> None:
        task, error = shop.parse_task_spec("")
        self.assertIsNone(task)
        self.assertIn("/任务发布 用法", error)

    def test_bad_mode(self) -> None:
        for spec in ("9 标题|5", "x 标题|5"):
            with self.subTest(spec=spec):
                task, error = shop.parse_task_spec(spec)
                self.assertIsNone(task)
                self.assertIn("模式必须是", error)

    def test_missing_title(self) -> None:
        task, error = shop.parse_task_spec("1")
        self.assertIsNone(task)
        self.assertIn("请提供", error)

    def test_title_too_long(self) -> None:
        task, error = shop.parse_task_spec(f"1 {'字' * 41}|5")
        self.assertIsNone(task)
        self.assertIn("40", error)

    def test_bad_reward(self) -> None:
        for spec in ("1 t|abc", "1 t|0", "1 t|-3", "1 t|999999"):
            with self.subTest(spec=spec):
                task, error = shop.parse_task_spec(spec)
                self.assertIsNone(task)
                self.assertIn("奖励原石", error)

    def test_limit_seg(self) -> None:
        task, _ = shop.parse_task_spec("1 t|5|5")
        self.assertEqual((task["shared_total"], task["per_user_limit"]), (5, 0))
        task, _ = shop.parse_task_spec("1 t|5|5-2")
        self.assertEqual((task["shared_total"], task["per_user_limit"]), (5, 2))
        task, _ = shop.parse_task_spec("1 t|5|||")
        self.assertEqual(task["shared_total"], 0)

    def test_limit_seg_bad(self) -> None:
        task, error = shop.parse_task_spec("1 t|5|abc")
        self.assertIsNone(task)
        self.assertIn("次数限制格式", error)

    def test_limit_seg_fullwidth_comma_is_error(self) -> None:
        """次数段只认 `N` 或 `N-M`；`3,1` 两边都不是，如实报格式错。"""
        task, error = shop.parse_task_spec("1 t|5|3，1")
        self.assertIsNone(task)
        self.assertIn("次数限制格式", error)

    def test_group_seg_fullwidth_comma(self) -> None:
        task, _ = shop.parse_task_spec("1 t|5|||123，456")
        self.assertEqual(task["group_ids"], ["123", "456"])

    def test_group_seg_keeps_non_numeric(self) -> None:
        """Telegram 的群 id 是 `-1001234567890`，`isdigit()` 会把它丢掉。"""
        task, _ = shop.parse_task_spec("1 t|5|||-1001234567890")
        self.assertEqual(task["group_ids"], ["-1001234567890"])

    def test_window_end_only(self) -> None:
        task, _ = shop.parse_task_spec("1 t|5||2026-09-06 23:59")
        self.assertEqual(task["start_ts"], 0)
        self.assertGreater(task["end_ts"], 0)

    def test_window_bad(self) -> None:
        task, error = shop.parse_task_spec("1 t|5||不是时间")
        self.assertIsNone(task)
        self.assertIn("无法解析时间", error)

    def test_window_start_bad(self) -> None:
        task, error = shop.parse_task_spec("1 t|5||不是时间~2026-09-06")
        self.assertIsNone(task)
        self.assertIn("无法解析开始时间", error)

    def test_window_end_before_start(self) -> None:
        task, error = shop.parse_task_spec("1 t|5||2026-09-06~2026-09-05")
        self.assertIsNone(task)
        self.assertIn("结束时间早于开始时间", error)

    def test_fullwidth_tilde(self) -> None:
        task, error = shop.parse_task_spec("1 t|5||2026-09-05～2026-09-06")
        self.assertEqual(error, "")
        self.assertGreater(task["end_ts"], 0)

    def test_group_ids_filtered(self) -> None:
        task, _ = shop.parse_task_spec("1 t|5|||123,456")
        self.assertEqual(task["group_ids"], ["123", "456"])

    def test_group_ids_drops_empty(self) -> None:
        task, _ = shop.parse_task_spec("1 t|5|||123,, ,456")
        self.assertEqual(task["group_ids"], ["123", "456"])

    def test_level_seg(self) -> None:
        task, _ = shop.parse_task_spec("1 t|5||||3")
        self.assertEqual(task["min_aff_lv"], 3)
        task, error = shop.parse_task_spec("1 t|5||||x")
        self.assertIsNone(task)
        self.assertIn("好感 Lv", error)

    def test_desc_too_long(self) -> None:
        task, error = shop.parse_task_spec(f"1 t|5|||||{'字' * 201}")
        self.assertIsNone(task)
        self.assertIn("200", error)

    def test_desc_keeps_pipes(self) -> None:
        task, _ = shop.parse_task_spec("1 t|5|||||前半|后半")
        self.assertEqual(task["desc"], "前半|后半")


class ParseDatetimeTests(unittest.TestCase):
    def test_formats(self) -> None:
        for text in ("2026-09-05 09:00", "2026-09-05 09:00:00", "2026-09-05", "2026/09/05 09:00"):
            with self.subTest(text=text):
                self.assertIsNotNone(shop.parse_datetime(text))

    def test_empty(self) -> None:
        for text in ("", None, "  "):
            with self.subTest(text=text):
                self.assertIsNone(shop.parse_datetime(text))

    def test_garbage(self) -> None:
        self.assertIsNone(shop.parse_datetime("昨天"))
        self.assertIsNone(shop.parse_datetime("2026-13-99"))

    def test_format_timestamp(self) -> None:
        self.assertEqual(shop.format_timestamp(0), "")
        self.assertEqual(shop.format_timestamp(None), "")
        self.assertEqual(shop.format_timestamp("abc"), "")
        self.assertNotEqual(shop.format_timestamp(1_700_000_000), "")


class TaskBlockReasonTests(unittest.TestCase):
    def task(self, **overrides: Any) -> dict[str, Any]:
        task = shop.new_task("t", 5, 1)
        task.update(overrides)
        return task

    def reason(self, task: dict[str, Any], *, uid: str = "u", gid: str = "g", level: int = 1) -> str:
        return shop.task_block_reason(
            task,
            uid,
            gid,
            now=int(1_700_000_000),
            affection_level_getter=lambda _u, _g: level,
        )

    def test_ok(self) -> None:
        self.assertEqual(self.reason(self.task()), "")

    def test_closed(self) -> None:
        self.assertIn("已关闭", self.reason(self.task(status="closed")))

    def test_not_started(self) -> None:
        task = self.task(start_ts=int(1_700_000_000) + 3600)
        self.assertIn("尚未开始", self.reason(task))

    def test_expired(self) -> None:
        task = self.task(end_ts=int(1_700_000_000) - 1)
        self.assertIn("已过有效期", self.reason(task))

    def test_group_mismatch(self) -> None:
        task = self.task(group_ids=["other"])
        self.assertIn("限定了群", self.reason(task))

    def test_group_match(self) -> None:
        task = self.task(group_ids=["g"])
        self.assertEqual(self.reason(task), "")

    def test_affection_gate(self) -> None:
        task = self.task(min_aff_lv=3)
        self.assertIn("Lv.3", self.reason(task, level=2))
        self.assertEqual(self.reason(task, level=3), "")

    def test_shared_exhausted(self) -> None:
        task = self.task(shared_total=2, shared_claimed=2)
        self.assertIn("名额已被领完", self.reason(task))

    def test_shared_left(self) -> None:
        task = self.task(shared_total=2, shared_claimed=1)
        self.assertEqual(self.reason(task), "")

    def test_per_user_limit(self) -> None:
        task = self.task(per_user_limit=1, users={"u": {"claimed": 1, "done": 0}})
        self.assertIn("限领次数", self.reason(task))

    def test_per_user_limit_other_user(self) -> None:
        task = self.task(per_user_limit=1, users={"other": {"claimed": 1, "done": 0}})
        self.assertEqual(self.reason(task), "")

    def test_per_user_unlimited(self) -> None:
        task = self.task(per_user_limit=0, users={"u": {"claimed": 99, "done": 0}})
        self.assertEqual(self.reason(task), "")


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------


class LedgerTests(unittest.TestCase):
    def test_new_account_zeroed(self) -> None:
        ledger = shop.Ledger()
        self.assertEqual(ledger.mora("u"), 0)
        self.assertEqual(ledger.primo("u"), 0)

    def test_add_clamped_at_zero(self) -> None:
        ledger = shop.Ledger()
        ledger.add_mora("u", 10)
        self.assertEqual(ledger.add_mora("u", -99), 0)
        ledger.add_primo("u", 5)
        self.assertEqual(ledger.add_primo("u", -99), 0)

    def test_set_mora(self) -> None:
        ledger = shop.Ledger()
        self.assertEqual(ledger.set_mora("u", 42), 42)
        self.assertEqual(ledger.set_mora("u", -1), 0)

    def test_daily_resets_on_new_day(self) -> None:
        ledger = shop.Ledger()
        ledger.add_daily_earned("u", 50, today="2026-01-01")
        self.assertEqual(ledger.daily_earned("u", today="2026-01-01"), 50)
        self.assertEqual(ledger.daily_earned("u", today="2026-01-02"), 0)

    def test_daily_accumulates(self) -> None:
        ledger = shop.Ledger()
        ledger.add_daily_earned("u", 10, today="d")
        self.assertEqual(ledger.add_daily_earned("u", 5, today="d"), 15)

    def test_daily_bad_shape_reset(self) -> None:
        ledger = shop.Ledger({"u": {"points": 0, "currency": 0, "daily": "nope"}})
        self.assertEqual(ledger.daily_earned("u", today="d"), 0)


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------


class StoreTests(Base):
    def test_roundtrip(self) -> None:
        self.plugin_instance.ledger.add_mora("u1", 100)
        self.plugin_instance.save_points()
        reloaded = self.reload()
        self.assertEqual(reloaded.ledger.mora("u1"), 100)

    def test_atomic_write_leaves_no_tmp(self) -> None:
        self.plugin_instance.save_points()
        self.assertFalse((self.dir / "points.json.tmp").exists())
        self.assertTrue((self.dir / "points.json").is_file())

    def test_bad_json_quarantined(self) -> None:
        (self.dir / "points.json").write_bytes(b"{not json")
        plugin = self.reload()
        self.assertTrue((self.dir / "points.json.bad").is_file())
        self.assertEqual(plugin.ledger.mora("u1"), 0)
        self.assertTrue(any("points.json" in key for key in plugin.points_store.warnings))

    def test_missing_files_use_defaults(self) -> None:
        plugin = self.reload()
        self.assertEqual(len(plugin.shop), len(shop.DEFAULT_SHOP))
        self.assertEqual(plugin.tasks, {})
        self.assertEqual(plugin.inventory, {})

    def test_negative_values_clamped_on_load(self) -> None:
        (self.dir / "points.json").write_bytes(
            json.dumps({"u": {"points": -50, "currency": -1}}).encode("utf-8")
        )
        self.assertEqual(self.reload().ledger.mora("u"), 0)

    def test_bad_entries_skipped_on_load(self) -> None:
        (self.dir / "points.json").write_bytes(
            json.dumps({"u": "not-a-dict", "v": {"points": 3}}).encode("utf-8")
        )
        plugin = self.reload()
        self.assertEqual(sorted(plugin.ledger.accounts), ["v"])

    def test_empty_shop_falls_back(self) -> None:
        (self.dir / "shop.json").write_bytes(b"[]")
        self.assertEqual(len(self.reload().shop), len(shop.DEFAULT_SHOP))

    def test_custom_shop_kept(self) -> None:
        (self.dir / "shop.json").write_bytes(
            json.dumps([{"name": "自定义", "price": 1, "affection": 1}]).encode("utf-8")
        )
        plugin = self.reload()
        self.assertEqual([i["name"] for i in plugin.shop], ["自定义"])

    def test_inventory_bad_entries_dropped(self) -> None:
        (self.dir / "inventory.json").write_bytes(
            json.dumps({"u": {"a": 2, "b": 0, "c": "x"}, "v": "nope"}).encode("utf-8")
        )
        self.assertEqual(self.reload().inventory, {"u": {"a": 2}})

    def test_brick_expired_dropped_on_load(self) -> None:
        (self.dir / "game_state.json").write_bytes(
            json.dumps(
                {
                    "authorized_groups": ["g1"],
                    "brick_active": {
                        "old": {"expire": int(self.clock.value) - 10, "start": 0},
                        "live": {"expire": int(self.clock.value) + 600, "start": 0},
                    },
                    "guess_win_primo": 7,
                }
            ).encode("utf-8")
        )
        plugin = self.reload()
        self.assertEqual(sorted(plugin.bricks), ["live"])
        self.assertEqual(plugin.game_groups, {"g1"})
        self.assertEqual(plugin.guess_win_primo, 7)

    def test_tasks_roundtrip(self) -> None:
        result = self.plugin_instance.publish_task("1 t|5|2-1")
        tid = result["task_id"]
        reloaded = self.reload()
        self.assertIn(tid, reloaded.tasks)
        self.assertEqual(reloaded.task_seq, 1)
        self.assertEqual(reloaded.tasks[tid]["reward"], 5)

    def test_task_without_title_dropped(self) -> None:
        (self.dir / "tasks.json").write_bytes(
            json.dumps({"seq": 3, "tasks": {"T1": {"reward": 5}, "T2": {"title": "ok"}}}).encode("utf-8")
        )
        plugin = self.reload()
        self.assertEqual(sorted(plugin.tasks), ["T2"])
        self.assertEqual(plugin.task_seq, 3)

    def test_save_failure_returns_false(self) -> None:
        store = shop.Store(Path("\x00bad") / "x.json")
        self.assertFalse(store.save({"a": 1}))
        self.assertTrue(store.warnings)


# ---------------------------------------------------------------------------
# 行为积分
# ---------------------------------------------------------------------------


class BehaviorTests(Base):
    def test_award(self) -> None:
        result = self.plugin_instance.award_behavior("u1")
        self.assertTrue(result["awarded"])
        self.assertGreaterEqual(result["points"], shop.BEHAVIOR_RANGE[0])
        self.assertLessEqual(result["points"], shop.BEHAVIOR_RANGE[1])
        self.assertEqual(self.plugin_instance.ledger.mora("u1"), result["points"])

    def test_cooldown(self) -> None:
        self.plugin_instance.award_behavior("u1")
        second = self.plugin_instance.award_behavior("u1")
        self.assertFalse(second["awarded"])
        self.assertEqual(second["reason"], "冷却中")
        self.clock.advance(61)
        third = self.plugin_instance.award_behavior("u1")
        self.assertTrue(third["awarded"])

    def test_daily_cap(self) -> None:
        plugin = self.make(daily_behavior_cap=10, behavior_cooldown=10)
        # 每次最多 3 点，推进时钟绕开冷却，跑到上限
        for _ in range(10):
            plugin.award_behavior("u1")
            self.clock.advance(11)
        self.assertGreaterEqual(plugin.ledger.daily_earned("u1", today=plugin.today()), 10)
        blocked = plugin.award_behavior("u1")
        self.assertFalse(blocked["awarded"])
        self.assertEqual(blocked["reason"], "今日已达上限")

    def test_brick_blocks(self) -> None:
        self.plugin_instance.start_brick("u1")
        result = self.plugin_instance.award_behavior("u1")
        self.assertFalse(result["awarded"])
        self.assertEqual(result["reason"], "板砖中")

    def test_brick_expires(self) -> None:
        self.plugin_instance.start_brick("u1")
        self.clock.advance(shop.BRICK_SECONDS + 1)
        result = self.plugin_instance.award_behavior("u1")
        self.assertTrue(result["awarded"])

    def test_mention_and_image(self) -> None:
        """@机器人 + 发图 的加成。

        # 为什么必须注入 rng

        这条原本靠真随机：基础分 1~3，`mentioned` 后 `int(x*1.5)`，
        `has_image` 再 +1。基础分取 1 时 `int(1*1.5)+1 = 2`，
        断言 `>= 3` **数学上不可能成立** —— 实测 20 次跑挂 7 次。

        那不是计分逻辑错，是测试在赌随机数。加固成确定性之后，
        两种边界（最低 1、最高 3）都能精确断言。
        """
        # 基础分取最高 3：int(3*1.5)=4，+1 = 5
        plugin = self.make(behavior_cooldown=10, rng=lambda low, high: high)
        result = plugin.award_behavior("u1", mentioned=True, has_image=True)
        self.assertEqual(result["points"], 5)

        # 基础分取最低 1：int(1*1.5)=1，+1 = 2 —— 这里就是原断言会挂的情形
        plugin2 = self.make(behavior_cooldown=10, rng=lambda low, high: low)
        result2 = plugin2.award_behavior("u2", mentioned=True, has_image=True)
        self.assertEqual(result2["points"], 2, "最低基础分下的加成后总数")

    def test_empty_uid(self) -> None:
        result = self.plugin_instance.award_behavior("")
        self.assertFalse(result["awarded"])
        self.assertIn("用户 id", result["reason"])

    def test_persisted(self) -> None:
        self.plugin_instance.award_behavior("u1")
        self.assertGreater(self.reload().ledger.mora("u1"), 0)

    def test_behavior_state(self) -> None:
        state = self.plugin_instance.behavior_state("u1")
        self.assertTrue(state["allowed"])
        self.assertEqual(state["daily_cap"], self.plugin_instance.daily_cap)


# ---------------------------------------------------------------------------
# 兑换 / 回收
# ---------------------------------------------------------------------------


class ExchangeTests(Base):
    def test_exchange_basic(self) -> None:
        self.plugin_instance.ledger.add_mora("u1", 1000)
        result = self.plugin_instance.exchange("u1", 1000)
        self.assertTrue(result["ok"])
        self.assertEqual(result["gained"], 2)
        self.assertEqual(result["remainder"], 0)
        self.assertEqual(self.plugin_instance.ledger.mora("u1"), 0)

    def test_exchange_remainder(self) -> None:
        self.plugin_instance.ledger.add_mora("u1", 1200)
        result = self.plugin_instance.exchange("u1", 1200)
        self.assertEqual(result["gained"], 2)
        self.assertEqual(result["remainder"], 200)
        self.assertEqual(self.plugin_instance.ledger.mora("u1"), 0)

    def test_exchange_insufficient(self) -> None:
        result = self.plugin_instance.exchange("u1", 500)
        self.assertFalse(result["ok"])
        self.assertIn("不足", result["error"])

    def test_exchange_non_positive(self) -> None:
        for amount in (0, -5):
            with self.subTest(amount=amount):
                self.assertFalse(self.plugin_instance.exchange("u1", amount)["ok"])

    def test_exchange_garbage(self) -> None:
        self.assertFalse(self.plugin_instance.exchange("u1", "abc")["ok"])

    def test_exchange_below_rate_gives_zero(self) -> None:
        """不足一个原石时兑换成功但拿到 0 —— 与原实现一致（零头不退）。"""
        self.plugin_instance.ledger.add_mora("u1", 400)
        result = self.plugin_instance.exchange("u1", 400)
        self.assertTrue(result["ok"])
        self.assertEqual(result["gained"], 0)
        self.assertEqual(result["remainder"], 400)

    def test_recycle(self) -> None:
        self.plugin_instance.ledger.add_primo("u1", 3)
        result = self.plugin_instance.recycle("u1", 2)
        self.assertTrue(result["ok"])
        self.assertEqual(result["gained"], 1000)
        self.assertEqual(self.plugin_instance.ledger.primo("u1"), 1)

    def test_recycle_insufficient(self) -> None:
        self.assertFalse(self.plugin_instance.recycle("u1", 1)["ok"])

    def test_rate_change_affects_both(self) -> None:
        self.plugin_instance.set_rate(100)
        self.plugin_instance.ledger.add_mora("u1", 500)
        self.assertEqual(self.plugin_instance.exchange("u1", 500)["gained"], 5)
        self.assertEqual(self.plugin_instance.recycle("u1", 1)["gained"], 100)

    def test_set_rate_rejects_zero(self) -> None:
        self.assertFalse(self.plugin_instance.set_rate(0)["ok"])
        self.assertFalse(self.plugin_instance.set_rate(-1)["ok"])

    def test_persisted(self) -> None:
        self.plugin_instance.ledger.add_mora("u1", 500)
        self.plugin_instance.exchange("u1", 500)
        self.assertEqual(self.reload().ledger.primo("u1"), 1)


# ---------------------------------------------------------------------------
# 购买
# ---------------------------------------------------------------------------


class BuyTests(Base):
    def test_buy_pure_mora(self) -> None:
        self.plugin_instance.ledger.add_mora("u1", 100)
        result = self.plugin_instance.buy("u1", "水煮黑背鲈")
        self.assertTrue(result["ok"])
        self.assertEqual(result["affection_gain"], 5)
        self.assertEqual(result["affection"], 5)
        self.assertEqual(result["affection_level"], 1)
        self.assertEqual(self.plugin_instance.ledger.mora("u1"), 50)
        self.assertEqual(self.plugin_instance.bag("u1"), {"水煮黑背鲈": 1})

    def test_buy_combo(self) -> None:
        self.plugin_instance.ledger.add_mora("u1", 300)
        self.plugin_instance.ledger.add_primo("u1", 8)
        result = self.plugin_instance.buy("u1", "仙跳墙")
        self.assertTrue(result["ok"])
        self.assertEqual(result["cost"], "300摩拉 + 8原石")
        self.assertEqual(self.plugin_instance.ledger.primo("u1"), 0)
        self.assertEqual(self.plugin_instance.ledger.mora("u1"), 0)
        self.assertEqual(result["affection"], 40)

    def test_buy_insufficient_mora(self) -> None:
        result = self.plugin_instance.buy("u1", "仙跳墙")
        self.assertFalse(result["ok"])
        self.assertIn("摩拉不足", result["error"])
        self.assertEqual(self.plugin_instance.bag("u1"), {})

    def test_buy_insufficient_primo(self) -> None:
        self.plugin_instance.ledger.add_mora("u1", 1000)
        result = self.plugin_instance.buy("u1", "仙跳墙")
        self.assertFalse(result["ok"])
        self.assertIn("原石不足", result["error"])
        self.assertEqual(self.plugin_instance.ledger.mora("u1"), 1000)

    def test_buy_unknown_item(self) -> None:
        self.assertFalse(self.plugin_instance.buy("u1", "不存在")["ok"])

    def test_buy_ambiguous(self) -> None:
        result = self.plugin_instance.buy("u1", "花")
        self.assertFalse(result["ok"])
        self.assertIn("多个匹配商品", result["error"])

    def test_buy_stack(self) -> None:
        self.plugin_instance.ledger.add_mora("u1", 200)
        self.plugin_instance.buy("u1", "水煮黑背鲈")
        self.plugin_instance.buy("u1", "水煮黑背鲈")
        self.assertEqual(self.plugin_instance.bag("u1"), {"水煮黑背鲈": 2})
        self.assertEqual(self.plugin_instance.affection_of("u1"), 10)

    def test_affection_writes_to_owner(self) -> None:
        self.plugin_instance.set_bindings({"main": ["alt"]})
        self.plugin_instance.ledger.add_mora("alt", 100)
        self.plugin_instance.buy("alt", "水煮黑背鲈")
        self.assertEqual(self.plugin_instance.affection_of("main"), 5)
        self.assertEqual(self.plugin_instance.affection_of("alt"), 5)

    def test_affection_scope_group(self) -> None:
        self.plugin_instance.ledger.add_mora("u1", 100)
        self.plugin_instance.buy("u1", "水煮黑背鲈", group_id="g1", scope="group")
        self.assertEqual(self.plugin_instance.affection_of("u1", "g1", scope="group"), 5)
        self.assertEqual(self.plugin_instance.affection_of("u1", "g2", scope="group"), 0)

    def test_rollback_on_affection_failure(self) -> None:
        class Boom:
            def add(self, key: str, points: int) -> int:
                raise RuntimeError("磁盘满了")

            def get(self, key: str) -> int:
                return 0

        plugin = shop.PointsShopPlugin(
            config={}, now=self.clock, affection=Boom(), store_dir=self.dir
        )
        plugin.ledger.add_mora("u1", 300)
        plugin.ledger.add_primo("u1", 8)
        result = plugin.buy("u1", "仙跳墙")
        self.assertFalse(result["ok"])
        self.assertTrue(result["rolled_back"])
        self.assertIn("已退回货币", result["error"])
        self.assertEqual(plugin.ledger.mora("u1"), 300)
        self.assertEqual(plugin.ledger.primo("u1"), 8)
        self.assertEqual(plugin.bag("u1"), {})

    def test_persisted(self) -> None:
        self.plugin_instance.ledger.add_mora("u1", 100)
        self.plugin_instance.buy("u1", "水煮黑背鲈")
        reloaded = self.reload()
        self.assertEqual(reloaded.ledger.mora("u1"), 50)
        self.assertEqual(reloaded.bag("u1"), {"水煮黑背鲈": 1})


# ---------------------------------------------------------------------------
# 商品管理
# ---------------------------------------------------------------------------


class ItemAdminTests(Base):
    def test_add_item(self) -> None:
        result = self.plugin_instance.add_item("测试菜", 10, 2, "描述")
        self.assertTrue(result["ok"])
        self.assertIn("测试菜", [i["name"] for i in self.plugin_instance.shop])

    def test_add_item_overwrites(self) -> None:
        self.plugin_instance.add_item("测试菜", 10, 2)
        self.plugin_instance.add_item("测试菜", 20, 4)
        matches = [i for i in self.plugin_instance.shop if i["name"] == "测试菜"]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["price"], 20)

    def test_add_item_empty_name(self) -> None:
        self.assertFalse(self.plugin_instance.add_item("  ", 1, 1)["ok"])

    def test_set_item_primo(self) -> None:
        result = self.plugin_instance.set_item_primo("水煮黑背鲈", 3)
        self.assertTrue(result["ok"])
        self.assertEqual(result["item"]["primo"], 3)

    def test_set_item_primo_out_of_range(self) -> None:
        for value in (-1, 10_001):
            with self.subTest(value=value):
                self.assertFalse(self.plugin_instance.set_item_primo("水煮黑背鲈", value)["ok"])

    def test_set_item_primo_unknown(self) -> None:
        self.assertFalse(self.plugin_instance.set_item_primo("不存在", 1)["ok"])

    def test_remove_item(self) -> None:
        result = self.plugin_instance.remove_item("水煮黑背鲈")
        self.assertTrue(result["ok"])
        self.assertNotIn("水煮黑背鲈", [i["name"] for i in self.plugin_instance.shop])

    def test_remove_item_unknown(self) -> None:
        self.assertFalse(self.plugin_instance.remove_item("不存在")["ok"])

    def test_persisted(self) -> None:
        self.plugin_instance.add_item("测试菜", 10, 2)
        self.assertIn("测试菜", [i["name"] for i in self.reload().shop])


# ---------------------------------------------------------------------------
# 管理员：货币
# ---------------------------------------------------------------------------


class CurrencyAdminTests(Base):
    def test_award_mora(self) -> None:
        result = self.plugin_instance.award_mora("u1", 100)
        self.assertTrue(result["ok"])
        self.assertEqual(result["mora"], 100)

    def test_award_mora_limits(self) -> None:
        for value in (0, -5, shop.AWARD_LIMIT + 1):
            with self.subTest(value=value):
                self.assertFalse(self.plugin_instance.award_mora("u1", value)["ok"])

    def test_deduct_mora(self) -> None:
        self.plugin_instance.ledger.add_mora("u1", 100)
        result = self.plugin_instance.deduct_mora("u1", 30)
        self.assertEqual(result["mora"], 70)

    def test_deduct_below_zero_clamped(self) -> None:
        self.plugin_instance.ledger.add_mora("u1", 10)
        result = self.plugin_instance.deduct_mora("u1", 999)
        self.assertEqual(result["mora"], 0)

    def test_deduct_non_positive(self) -> None:
        self.assertFalse(self.plugin_instance.deduct_mora("u1", 0)["ok"])

    def test_set_mora(self) -> None:
        result = self.plugin_instance.set_mora("u1", 500)
        self.assertEqual(result["mora"], 500)

    def test_set_mora_limits(self) -> None:
        for value in (-1, shop.SET_LIMIT + 1):
            with self.subTest(value=value):
                self.assertFalse(self.plugin_instance.set_mora("u1", value)["ok"])

    def test_award_primo_requires_admin(self) -> None:
        denied = self.plugin_instance.award_primo("u1", 5, is_admin=False)
        self.assertFalse(denied["ok"])
        self.assertTrue(denied["denied"])
        self.assertEqual(self.plugin_instance.ledger.primo("u1"), 0)

    def test_award_primo_as_admin(self) -> None:
        result = self.plugin_instance.award_primo("u1", 5, is_admin=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["primo"], 5)

    def test_award_primo_limits(self) -> None:
        for value in (0, -1, shop.AWARD_LIMIT + 1):
            with self.subTest(value=value):
                self.assertFalse(self.plugin_instance.award_primo("u1", value, is_admin=True)["ok"])

    def test_award_primo_empty_target(self) -> None:
        self.assertFalse(self.plugin_instance.award_primo("  ", 5, is_admin=True)["ok"])

    def test_set_guess_primo(self) -> None:
        self.assertTrue(self.plugin_instance.set_guess_primo(5)["ok"])
        self.assertEqual(self.plugin_instance.guess_win_primo, 5)
        self.assertFalse(self.plugin_instance.set_guess_primo(-1)["ok"])
        self.assertFalse(self.plugin_instance.set_guess_primo(10_001)["ok"])


# ---------------------------------------------------------------------------
# 猜大小
# ---------------------------------------------------------------------------


class GuessTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.plugin_instance.authorize_game("g1")
        self.plugin_instance.ledger.add_mora("a", 1000)
        self.plugin_instance.ledger.add_mora("b", 1000)

    def test_unauthorized_group(self) -> None:
        result = self.plugin_instance.open_guess("a", "b", 50, "大", group_id="g9")
        self.assertFalse(result["ok"])
        self.assertIn("未授权", result["error"])

    def test_authorize_and_revoke(self) -> None:
        self.assertTrue(self.plugin_instance.authorize_game("g2")["ok"])
        self.assertTrue(self.plugin_instance.is_game_authorized("g2"))
        self.assertTrue(self.plugin_instance.revoke_game("g2")["ok"])
        self.assertFalse(self.plugin_instance.is_game_authorized("g2"))

    def test_authorize_empty(self) -> None:
        self.assertFalse(self.plugin_instance.authorize_game("")["ok"])
        self.assertFalse(self.plugin_instance.revoke_game("")["ok"])

    def test_open_basic(self) -> None:
        result = self.plugin_instance.open_guess("a", "b", 50, "大", group_id="g1")
        self.assertTrue(result["ok"])
        self.assertEqual(result["expected_side"], "小")
        self.assertEqual(result["bet"], 50)
        self.assertEqual(len(self.plugin_instance.pending_games), 1)

    def test_open_self(self) -> None:
        self.assertFalse(self.plugin_instance.open_guess("a", "a", 50, "大", group_id="g1")["ok"])

    def test_open_bad_bet(self) -> None:
        for bet in (0, -1):
            with self.subTest(bet=bet):
                self.assertFalse(self.plugin_instance.open_guess("a", "b", bet, "大", group_id="g1")["ok"])

    def test_open_insufficient(self) -> None:
        result = self.plugin_instance.open_guess("a", "b", 5000, "大", group_id="g1")
        self.assertFalse(result["ok"])
        self.assertIn("不足", result["error"])

    def test_open_bad_side(self) -> None:
        self.assertFalse(self.plugin_instance.open_guess("a", "b", 50, "中", group_id="g1")["ok"])

    def test_open_no_opponent(self) -> None:
        self.assertFalse(self.plugin_instance.open_guess("a", "", 50, "大", group_id="g1")["ok"])

    def test_accept_initiator_wins(self) -> None:
        self.plugin_instance.open_guess("a", "b", 100, "大", group_id="g1")
        result = self.plugin_instance.accept_guess("b", "a", "小", group_id="g1", roll=80)
        self.assertTrue(result["ok"])
        self.assertEqual(result["winning_side"], "大")
        self.assertEqual(result["winner"], "a")
        self.assertEqual(result["winner_role"], "发起人")
        self.assertEqual(self.plugin_instance.ledger.mora("a"), 1100)
        self.assertEqual(self.plugin_instance.ledger.mora("b"), 900)
        self.assertEqual(self.plugin_instance.pending_games, {})

    def test_accept_challenger_wins(self) -> None:
        self.plugin_instance.open_guess("a", "b", 100, "大", group_id="g1")
        result = self.plugin_instance.accept_guess("b", "a", "小", group_id="g1", roll=20)
        self.assertEqual(result["winning_side"], "小")
        self.assertEqual(result["winner"], "b")
        self.assertEqual(result["winner_role"], "应战方")

    def test_primo_bonus(self) -> None:
        self.plugin_instance.guess_win_primo = 3
        self.plugin_instance.open_guess("a", "b", 50, "大", group_id="g1")
        result = self.plugin_instance.accept_guess("b", "a", "小", group_id="g1", roll=80)
        self.assertEqual(result["primo_bonus"], 3)
        self.assertEqual(self.plugin_instance.ledger.primo("a"), 3)

    def test_primo_bonus_disabled(self) -> None:
        self.plugin_instance.guess_win_primo = 0
        self.plugin_instance.open_guess("a", "b", 50, "大", group_id="g1")
        result = self.plugin_instance.accept_guess("b", "a", "小", group_id="g1", roll=80)
        self.assertEqual(result["primo_bonus"], 0)

    def test_side_must_be_opposite(self) -> None:
        self.plugin_instance.open_guess("a", "b", 50, "大", group_id="g1")
        result = self.plugin_instance.accept_guess("b", "a", "大", group_id="g1")
        self.assertFalse(result["ok"])
        self.assertIn("必须选「小」", result["error"])

    def test_accept_without_game(self) -> None:
        result = self.plugin_instance.accept_guess("b", "a", "小", group_id="g1")
        self.assertFalse(result["ok"])
        self.assertIn("没有找到", result["error"])

    def test_accept_expired(self) -> None:
        self.plugin_instance.open_guess("a", "b", 50, "大", group_id="g1")
        self.clock.advance(shop.GUESS_TTL + 1)
        result = self.plugin_instance.accept_guess("b", "a", "小", group_id="g1")
        self.assertFalse(result["ok"])

    def test_accept_initiator_broke(self) -> None:
        self.plugin_instance.open_guess("a", "b", 100, "大", group_id="g1")
        self.plugin_instance.set_mora("a", 0)
        result = self.plugin_instance.accept_guess("b", "a", "小", group_id="g1")
        self.assertFalse(result["ok"])
        self.assertIn("对赌取消", result["error"])
        self.assertEqual(self.plugin_instance.pending_games, {})

    def test_accept_challenger_broke(self) -> None:
        self.plugin_instance.open_guess("a", "b", 100, "大", group_id="g1")
        self.plugin_instance.set_mora("b", 0)
        result = self.plugin_instance.accept_guess("b", "a", "小", group_id="g1")
        self.assertFalse(result["ok"])
        self.assertIn("你的摩拉不足", result["error"])

    def test_roll_boundaries(self) -> None:
        self.plugin_instance.open_guess("a", "b", 10, "大", group_id="g1")
        result = self.plugin_instance.accept_guess("b", "a", "小", group_id="g1", roll=51)
        self.assertEqual(result["winning_side"], "大")
        self.plugin_instance.open_guess("a", "b", 10, "大", group_id="g1")
        result = self.plugin_instance.accept_guess("b", "a", "小", group_id="g1", roll=50)
        self.assertEqual(result["winning_side"], "小")

    def test_roll_clamped(self) -> None:
        self.plugin_instance.open_guess("a", "b", 10, "大", group_id="g1")
        result = self.plugin_instance.accept_guess("b", "a", "小", group_id="g1", roll=999)
        self.assertEqual(result["roll"], 100)

    def test_accept_bad_side(self) -> None:
        self.plugin_instance.open_guess("a", "b", 50, "大", group_id="g1")
        self.assertFalse(
            self.plugin_instance.accept_guess("b", "a", "中", group_id="g1")["ok"]
        )


# ---------------------------------------------------------------------------
# 板砖
# ---------------------------------------------------------------------------


class BrickTests(Base):
    def test_start(self) -> None:
        result = self.plugin_instance.start_brick("u1")
        self.assertTrue(result["ok"])
        self.assertEqual(result["seconds"], shop.BRICK_SECONDS)

    def test_double_start(self) -> None:
        self.plugin_instance.start_brick("u1")
        result = self.plugin_instance.start_brick("u1")
        self.assertFalse(result["ok"])
        self.assertIn("已在板砖中", result["error"])
        self.assertGreater(result["remaining"], 0)

    def test_status(self) -> None:
        self.assertFalse(self.plugin_instance.brick_status("u1")["active"])
        self.plugin_instance.start_brick("u1")
        status = self.plugin_instance.brick_status("u1")
        self.assertTrue(status["active"])
        self.assertGreater(status["remaining"], shop.BRICK_SECONDS - 10)

    def test_status_expires(self) -> None:
        self.plugin_instance.start_brick("u1")
        self.clock.advance(shop.BRICK_SECONDS + 1)
        status = self.plugin_instance.brick_status("u1")
        self.assertFalse(status["active"])
        self.assertTrue(status.get("expired"))

    def test_cancel(self) -> None:
        self.plugin_instance.start_brick("u1")
        self.assertTrue(self.plugin_instance.cancel_brick("u1")["ok"])
        self.assertFalse(self.plugin_instance.brick_status("u1")["active"])

    def test_cancel_absent(self) -> None:
        self.assertFalse(self.plugin_instance.cancel_brick("u1")["ok"])

    def test_restart_after_expiry(self) -> None:
        self.plugin_instance.start_brick("u1")
        self.clock.advance(shop.BRICK_SECONDS + 1)
        self.assertTrue(self.plugin_instance.start_brick("u1")["ok"])

    def test_persisted(self) -> None:
        self.plugin_instance.start_brick("u1")
        self.assertIn("u1", self.reload().bricks)


# ---------------------------------------------------------------------------
# 特殊任务
# ---------------------------------------------------------------------------


class TaskTests(Base):
    def publish(self, spec: str = "1 t|5", **kwargs: Any) -> str:
        result = self.plugin_instance.publish_task(spec, **kwargs)
        self.assertTrue(result["ok"], result)
        return result["task_id"]

    def test_publish_defaults_group(self) -> None:
        tid = self.publish(group_id="g1")
        self.assertEqual(self.plugin_instance.tasks[tid]["group_ids"], ["g1"])

    def test_publish_keeps_explicit_group(self) -> None:
        tid = self.publish("1 t|5|||9999", group_id="g1")
        self.assertEqual(self.plugin_instance.tasks[tid]["group_ids"], ["9999"])

    def test_publish_bad_spec(self) -> None:
        result = self.plugin_instance.publish_task("")
        self.assertFalse(result["ok"])
        self.assertIn("/任务发布 用法", result["error"])

    def test_ids_increment(self) -> None:
        self.assertEqual(self.publish(), "T1")
        self.assertEqual(self.publish(), "T2")

    def test_ids_survive_reload(self) -> None:
        self.publish()
        reloaded = self.reload()
        self.assertEqual(reloaded.publish_task("1 t|5")["task_id"], "T2")

    def test_claim_instant_awards(self) -> None:
        tid = self.publish()
        result = self.plugin_instance.claim_task(tid, "u1")
        self.assertTrue(result["ok"])
        self.assertTrue(result["awarded"])
        self.assertEqual(self.plugin_instance.ledger.primo("u1"), 5)
        self.assertEqual(self.plugin_instance.tasks[tid]["shared_claimed"], 1)

    def test_claim_manual_waits(self) -> None:
        tid = self.publish("2 t|5")
        result = self.plugin_instance.claim_task(tid, "u1")
        self.assertTrue(result["ok"])
        self.assertFalse(result["awarded"])
        self.assertEqual(self.plugin_instance.ledger.primo("u1"), 0)
        self.assertEqual(self.plugin_instance.tasks[tid]["users"]["u1"]["claimed"], 1)

    def test_claim_unknown(self) -> None:
        self.assertFalse(self.plugin_instance.claim_task("T99", "u1")["ok"])

    def test_claim_case_insensitive(self) -> None:
        tid = self.publish()
        self.assertTrue(self.plugin_instance.claim_task(tid.lower(), "u1")["ok"])

    def test_claim_duplicate_in_progress(self) -> None:
        tid = self.publish("2 t|5|0-2")
        self.plugin_instance.claim_task(tid, "u1")
        second = self.plugin_instance.claim_task(tid, "u1")
        self.assertFalse(second["ok"])
        self.assertIn("尚未完成", second["error"])

    def test_claim_shared_exhausted(self) -> None:
        tid = self.publish("1 t|5|1-0")
        self.plugin_instance.claim_task(tid, "u1")
        second = self.plugin_instance.claim_task(tid, "u2")
        self.assertFalse(second["ok"])
        self.assertIn("名额已被领完", second["error"])

    def test_claim_group_gate(self) -> None:
        tid = self.publish("1 t|5|||9999")
        result = self.plugin_instance.claim_task(tid, "u1", group_id="g1")
        self.assertFalse(result["ok"])
        self.assertIn("限定了群", result["error"])

    def test_claim_affection_gate(self) -> None:
        tid = self.publish("1 t|5||||2")
        result = self.plugin_instance.claim_task(tid, "u1")
        self.assertFalse(result["ok"])
        self.assertIn("Lv.2", result["error"])

    def test_claim_affection_gate_passes(self) -> None:
        self.affection.add("u1", 100)  # Lv.2
        tid = self.publish("1 t|5||||2")
        self.assertTrue(self.plugin_instance.claim_task(tid, "u1")["ok"])

    def test_submit_instant_rejected(self) -> None:
        tid = self.publish()
        self.plugin_instance.claim_task(tid, "u1")
        result = self.plugin_instance.submit_task(tid, "u1")
        self.assertFalse(result["ok"])
        self.assertIn("即发模式", result["error"])

    def test_submit_without_claim(self) -> None:
        tid = self.publish("2 t|5")
        result = self.plugin_instance.submit_task(tid, "u1")
        self.assertFalse(result["ok"])
        self.assertIn("还没有接取", result["error"])

    def test_submit_manual(self) -> None:
        tid = self.publish("2 t|5")
        self.plugin_instance.claim_task(tid, "u1")
        result = self.plugin_instance.submit_task(tid, "u1")
        self.assertTrue(result["ok"])
        self.assertTrue(result["awaiting_review"])
        self.assertEqual(self.plugin_instance.ledger.primo("u1"), 0)
        again = self.plugin_instance.submit_task(tid, "u1")
        self.assertFalse(again["ok"])
        self.assertIn("已提交过", again["error"])

    def test_submit_public_awards(self) -> None:
        tid = self.publish("3 t|5")
        self.plugin_instance.claim_task(tid, "u1")
        result = self.plugin_instance.submit_task(tid, "u1")
        self.assertTrue(result["ok"])
        self.assertTrue(result["public"])
        self.assertEqual(self.plugin_instance.ledger.primo("u1"), 5)

    def test_cancel(self) -> None:
        tid = self.publish("2 t|5")
        self.plugin_instance.claim_task(tid, "u1")
        result = self.plugin_instance.cancel_task(tid, "u1")
        self.assertTrue(result["ok"])
        self.assertEqual(self.plugin_instance.tasks[tid]["shared_claimed"], 0)
        self.assertNotIn("u1", self.plugin_instance.tasks[tid]["users"])

    def test_cancel_without_claim(self) -> None:
        tid = self.publish("2 t|5")
        self.assertFalse(self.plugin_instance.cancel_task(tid, "u1")["ok"])

    def test_cancel_keeps_done(self) -> None:
        """取消只减 claimed，已完成的 done 不能一起抹掉（否则限领次数被绕过）。"""
        tid = self.publish("3 t|5|0-2")
        self.plugin_instance.claim_task(tid, "u1")
        self.plugin_instance.submit_task(tid, "u1")
        self.plugin_instance.claim_task(tid, "u1")
        result = self.plugin_instance.cancel_task(tid, "u1")
        self.assertTrue(result["ok"])
        record = self.plugin_instance.tasks[tid]["users"]["u1"]
        self.assertEqual(record["done"], 1)
        self.assertEqual(record["claimed"], 1)

    def test_award(self) -> None:
        tid = self.publish("2 t|5")
        self.plugin_instance.claim_task(tid, "u1")
        result = self.plugin_instance.award_task(tid, "u1")
        self.assertTrue(result["ok"])
        self.assertEqual(result["reward"], 5)
        self.assertEqual(self.plugin_instance.ledger.primo("u1"), 5)

    def test_award_without_claim(self) -> None:
        tid = self.publish("2 t|5")
        result = self.plugin_instance.award_task(tid, "u1")
        self.assertFalse(result["ok"])
        self.assertIn("无需发奖", result["error"])

    def test_delete(self) -> None:
        tid = self.publish()
        result = self.plugin_instance.delete_task(tid)
        self.assertTrue(result["ok"])
        self.assertNotIn(tid, self.plugin_instance.tasks)

    def test_delete_unknown(self) -> None:
        self.assertFalse(self.plugin_instance.delete_task("T99")["ok"])

    def test_list_filters_group(self) -> None:
        self.publish("1 a|5|||g1")
        self.publish("1 b|5|||g2")
        tasks = self.plugin_instance.list_tasks(uid="u1", group_id="g1")
        self.assertEqual([t["title"] for t in tasks], ["a"])

    def test_list_unlimited_group_visible_everywhere(self) -> None:
        """没限定群的任务在任何群都可见。"""
        self.publish("1 a|5")
        self.assertEqual(len(self.plugin_instance.list_tasks(group_id="any")), 1)

    def test_list_skips_closed(self) -> None:
        tid = self.publish()
        self.plugin_instance.tasks[tid]["status"] = "closed"
        self.assertEqual(self.plugin_instance.list_tasks(), [])

    def test_list_has_progress(self) -> None:
        tid = self.publish("2 t|5|0-3")
        self.plugin_instance.claim_task(tid, "u1")
        tasks = self.plugin_instance.list_tasks(uid="u1")
        self.assertEqual(tasks[0]["claimed"], 1)
        self.assertTrue(tasks[0]["in_progress"])

    def test_list_limit(self) -> None:
        for i in range(5):
            self.publish(f"1 t{i}|5")
        self.assertEqual(len(self.plugin_instance.list_tasks(limit=2)), 2)

    def test_list_sorted_by_id(self) -> None:
        for i in range(3):
            self.publish(f"1 t{i}|5")
        titles = [t["title"] for t in self.plugin_instance.list_tasks()]
        self.assertEqual(titles, ["t0", "t1", "t2"])

    def test_persisted(self) -> None:
        tid = self.publish("2 t|5")
        self.plugin_instance.claim_task(tid, "u1")
        reloaded = self.reload()
        self.assertEqual(reloaded.tasks[tid]["users"]["u1"]["claimed"], 1)
        self.assertEqual(reloaded.tasks[tid]["shared_claimed"], 1)

    def test_render_task(self) -> None:
        tid = self.publish("2 画一张胡桃|10|3-1|||3|画好发群里", group_id="g1")
        text = shop.render_task(self.plugin_instance.tasks[tid], tid)
        self.assertIn(tid, text)
        self.assertIn("人工验收", text)
        self.assertIn("3 次 / 每人 1 次", text)
        self.assertIn("Lv.3", text)
        self.assertIn("画好发群里", text)


# ---------------------------------------------------------------------------
# 工具层
# ---------------------------------------------------------------------------


class ToolTests(Base):
    def sh(self) -> Any:
        sh = plugin_test_support.activate(shop)
        sh.instance = self.plugin_instance
        sh.registry.bind(shop.PLUGIN_ID, sh.instance)
        return sh

    def call(self, name: str, args: dict[str, Any] | None = None) -> Any:
        return self.sh().call(name, args)

    def test_balance(self) -> None:
        self.plugin_instance.ledger.add_mora("u1", 1200)
        result = self.call("points_balance", {"user_id": "u1"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["mora"], 1200)
        self.assertEqual(result["exchangeable"], 2)

    def test_balance_missing_uid(self) -> None:
        self.assertFalse(self.call("points_balance", {})["ok"])

    def test_behavior_tool(self) -> None:
        result = self.call("points_behavior", {"user_id": "u1"})
        self.assertTrue(result["ok"])
        self.assertTrue(result["awarded"])

    def test_behavior_tool_blocked(self) -> None:
        self.call("points_behavior", {"user_id": "u1"})
        result = self.call("points_behavior", {"user_id": "u1"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "冷却中")

    def test_exchange_tool(self) -> None:
        self.plugin_instance.ledger.add_mora("u1", 500)
        result = self.call("points_exchange", {"user_id": "u1", "amount": 500})
        self.assertTrue(result["ok"])
        self.assertEqual(result["gained"], 1)

    def test_recycle_tool(self) -> None:
        self.plugin_instance.ledger.add_primo("u1", 1)
        result = self.call("points_recycle", {"user_id": "u1", "amount": 1})
        self.assertTrue(result["ok"])
        self.assertEqual(result["gained"], 500)

    def test_shop_tool(self) -> None:
        result = self.call("points_shop", {})
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], len(shop.DEFAULT_SHOP))
        self.assertIn("胡桃的珍宝阁", result["text"])

    def test_buy_tool(self) -> None:
        self.plugin_instance.ledger.add_mora("u1", 100)
        result = self.call("points_buy", {"user_id": "u1", "name": "水煮黑背鲈"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["affection"], 5)

    def test_bag_tool(self) -> None:
        self.plugin_instance.ledger.add_mora("u1", 100)
        self.plugin_instance.buy("u1", "水煮黑背鲈")
        result = self.call("points_bag", {"user_id": "u1"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["total"], 1)
        self.assertIn("水煮黑背鲈", result["text"])

    def test_bag_empty(self) -> None:
        result = self.call("points_bag", {"user_id": "u1"})
        self.assertEqual(result["total"], 0)
        self.assertEqual(result["text"], "背包是空的")

    def test_affection_tool(self) -> None:
        self.affection.add("u1", 250)
        result = self.call("points_affection", {"user_id": "u1"})
        self.assertEqual(result["affection"], 250)
        self.assertEqual(result["level"], 3)

    def test_affection_tool_binding(self) -> None:
        self.plugin_instance.set_bindings({"main": ["alt"]})
        self.affection.add("main", 100)
        result = self.call("points_affection", {"user_id": "alt"})
        self.assertEqual(result["owner"], "main")
        self.assertEqual(result["level"], 2)

    def test_guess_tool_open(self) -> None:
        self.plugin_instance.authorize_game("g1")
        self.plugin_instance.ledger.add_mora("a", 100)
        result = self.call(
            "points_guess",
            {"action": "open", "user_id": "a", "group_id": "g1", "opponent": "b", "bet": 10, "side": "大"},
        )
        self.assertTrue(result["ok"])

    def test_guess_tool_accept_with_roll(self) -> None:
        self.plugin_instance.authorize_game("g1")
        self.plugin_instance.ledger.add_mora("a", 100)
        self.plugin_instance.ledger.add_mora("b", 100)
        self.plugin_instance.open_guess("a", "b", 10, "大", group_id="g1")
        result = self.call(
            "points_guess",
            {
                "action": "accept",
                "user_id": "b",
                "group_id": "g1",
                "initiator": "a",
                "side": "小",
                "roll": 90,
            },
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["roll"], 90)

    def test_guess_tool_status(self) -> None:
        self.plugin_instance.authorize_game("g1")
        self.plugin_instance.ledger.add_mora("a", 100)
        self.plugin_instance.open_guess("a", "b", 10, "大", group_id="g1")
        result = self.call("points_guess", {"action": "status", "user_id": "a", "group_id": "g1"})
        self.assertTrue(result["authorized"])
        self.assertEqual(len(result["pending"]), 1)

    def test_guess_tool_unknown_action(self) -> None:
        result = self.call("points_guess", {"action": "nope", "user_id": "a", "group_id": "g"})
        self.assertFalse(result["ok"])

    def test_brick_tool(self) -> None:
        self.assertTrue(self.call("points_brick", {"action": "start", "user_id": "u1"})["ok"])
        self.assertTrue(self.call("points_brick", {"action": "status", "user_id": "u1"})["active"])
        self.assertTrue(self.call("points_brick", {"action": "cancel", "user_id": "u1"})["ok"])

    def test_brick_tool_missing_uid(self) -> None:
        self.assertFalse(self.call("points_brick", {"action": "start"})["ok"])

    def test_task_publish_tool(self) -> None:
        result = self.call(
            "points_task_publish", {"spec": "1 测试|5", "created_by": "admin", "group_id": "g1"}
        )
        self.assertTrue(result["ok"])
        self.assertIn("T1", result["text"])

    def test_task_publish_tool_empty(self) -> None:
        result = self.call("points_task_publish", {"spec": ""})
        self.assertFalse(result["ok"])
        self.assertIn("/任务发布 用法", result["error"])

    def test_task_list_tool(self) -> None:
        self.plugin_instance.publish_task("1 t|5")
        result = self.call("points_task_list", {"user_id": "u1"})
        self.assertEqual(result["count"], 1)

    def test_task_claim_submit(self) -> None:
        tid = self.plugin_instance.publish_task("2 t|5")["task_id"]
        self.assertTrue(
            self.call("points_task", {"action": "claim", "task_id": tid, "user_id": "u1"})["ok"]
        )
        self.assertTrue(
            self.call("points_task", {"action": "submit", "task_id": tid, "user_id": "u1"})["ok"]
        )

    def test_task_award_requires_admin(self) -> None:
        tid = self.plugin_instance.publish_task("2 t|5")["task_id"]
        self.plugin_instance.claim_task(tid, "u1")
        denied = self.call(
            "points_task", {"action": "award", "task_id": tid, "user_id": "u1", "is_admin": False}
        )
        self.assertFalse(denied["ok"])
        self.assertTrue(denied["denied"])
        allowed = self.call(
            "points_task", {"action": "award", "task_id": tid, "user_id": "u1", "is_admin": True}
        )
        self.assertTrue(allowed["ok"])

    def test_task_delete_requires_admin(self) -> None:
        tid = self.plugin_instance.publish_task("1 t|5")["task_id"]
        self.assertFalse(
            self.call("points_task", {"action": "delete", "task_id": tid, "is_admin": False})["ok"]
        )
        self.assertTrue(
            self.call("points_task", {"action": "delete", "task_id": tid, "is_admin": True})["ok"]
        )

    def test_task_unknown_action(self) -> None:
        self.assertFalse(
            self.call("points_task", {"action": "nope", "task_id": "T1"})["ok"]
        )

    def test_admin_requires_flag(self) -> None:
        denied = self.call("points_admin", {"action": "award_mora", "user_id": "u1", "amount": 10})
        self.assertFalse(denied["ok"])
        self.assertTrue(denied["denied"])

    def test_admin_actions(self) -> None:
        cases = [
            ({"action": "award_mora", "user_id": "u1", "amount": 10}, "mora"),
            ({"action": "set_rate", "amount": 100}, "rate"),
            ({"action": "add_item", "name": "x", "price": 1, "affection": 1}, "item"),
        ]
        for payload, key in cases:
            with self.subTest(action=payload["action"]):
                result = self.call("points_admin", dict(payload, is_admin=True))
                self.assertTrue(result["ok"], result)
                self.assertIn(key, result)

    def test_admin_unknown_action(self) -> None:
        self.assertFalse(self.call("points_admin", {"action": "nope", "is_admin": True})["ok"])

    def test_stats(self) -> None:
        self.plugin_instance.ledger.add_mora("u1", 10)
        self.plugin_instance.start_brick("u1")
        result = self.call("points_stats", {})
        self.assertTrue(result["ok"])
        self.assertEqual(result["users"], 1)
        self.assertEqual(result["active_bricks"], 1)
        self.assertEqual(result["exchange_rate"], 500)


class RegistrationTests(unittest.TestCase):
    def test_tools_registered(self) -> None:
        sh = plugin_test_support.activate(shop)
        self.assertEqual(
            sh.tool_names(),
            [
                "points_admin",
                "points_affection",
                "points_bag",
                "points_balance",
                "points_behavior",
                "points_brick",
                "points_buy",
                "points_exchange",
                "points_guess",
                "points_recycle",
                "points_shop",
                "points_stats",
                "points_task",
                "points_task_list",
                "points_task_publish",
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
        ):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)

    def test_no_silent_except(self) -> None:
        """原插件有 12 处 `except Exception: pass` —— 移植版一处都不许留。"""
        source = (_PLUGIN_DIR / "main.py").read_bytes().decode("utf-8")
        for line in source.splitlines():
            if line.strip().startswith("except") and "pass" in line:
                self.fail(f"发现吞失败的 except：{line!r}")

    def test_no_platform_calls(self) -> None:
        """这是纯逻辑插件，不该调任何平台动作。"""
        source = (_PLUGIN_DIR / "main.py").read_bytes().decode("utf-8")
        self.assertNotIn("platform_api.call", source)
        self.assertNotIn("import platform_api", source)


class ConfigTests(unittest.TestCase):
    def test_defaults(self) -> None:
        plugin = shop.PointsShopPlugin(config={}, store_dir=Path(tempfile.gettempdir()) / "psh-test")
        self.assertEqual(plugin.exchange_rate, 500)
        self.assertEqual(plugin.guess_win_primo, 2)
        self.assertEqual(plugin.daily_cap, 200)
        self.assertEqual(plugin.behavior_cooldown, 60)

    def test_floors(self) -> None:
        plugin = shop.PointsShopPlugin(
            config={
                "exchange_rate": 0,
                "daily_behavior_cap": 1,
                "behavior_cooldown": 1,
                "guess_win_primo": -5,
            },
            store_dir=Path(tempfile.gettempdir()) / "psh-test2",
        )
        self.assertEqual(plugin.exchange_rate, 1)
        self.assertEqual(plugin.daily_cap, 10)
        self.assertEqual(plugin.behavior_cooldown, 10)
        self.assertEqual(plugin.guess_win_primo, 0)

    def test_bad_numbers(self) -> None:
        plugin = shop.PointsShopPlugin(
            config={"exchange_rate": "abc", "daily_behavior_cap": {}, "behavior_cooldown": []},
            store_dir=Path(tempfile.gettempdir()) / "psh-test3",
        )
        self.assertEqual(plugin.exchange_rate, shop.DEFAULT_RATE)
        self.assertEqual(plugin.daily_cap, shop.DEFAULT_DAILY_CAP)

    def test_data_dir_default(self) -> None:
        self.assertEqual(shop.data_dir({}), _PLUGIN_DIR / "data")

    def test_data_dir_relative(self) -> None:
        self.assertEqual(shop.data_dir({"data_dir": "var"}), _PLUGIN_DIR / "var")

    def test_data_dir_absolute(self) -> None:
        target = Path(tempfile.gettempdir()) / "abs"
        self.assertEqual(shop.data_dir({"data_dir": str(target)}), target)


if __name__ == "__main__":
    unittest.main()
