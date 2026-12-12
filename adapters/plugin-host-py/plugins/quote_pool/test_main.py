"""``quote_pool`` 的单元测试。

**不发任何外部请求**：全部纯逻辑，持久化用 ``tempfile`` 真写本地文件。
随机性用注入的 rng 固定（`rng_choice` / `rng_uniform`），不靠概率撞。

跑法（在 ``adapters/plugin-host-py`` 下）::

    python -m unittest discover -s plugins -p "test_*.py"
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Sequence

_PLUGIN_DIR = Path(__file__).resolve().parent
_HOST_ROOT = _PLUGIN_DIR.parent.parent
if str(_HOST_ROOT) not in sys.path:
    sys.path.insert(0, str(_HOST_ROOT))

import plugin_api  # noqa: E402
import plugin_test_support  # noqa: E402
import platform_api  # noqa: E402

pool = plugin_test_support.load_plugin_module(_PLUGIN_DIR)


class Clock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.value = float(start)

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += float(seconds)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.clock = Clock()
        self.mora = pool.MemoryMora()
        self.plugin_instance = self.make()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def make(self, **overrides: Any) -> Any:
        return pool.QuotePoolPlugin(
            config=overrides, now=self.clock, mora=self.mora, store_dir=self.dir
        )

    def reload(self) -> Any:
        return self.make()

    def seed(self, count: int, *, text: str = "内容", likes: int = 0, uid: str = "u") -> list[str]:
        """投 count 条，并给前几条点赞。"""
        ids: list[str] = []
        for index in range(count):
            result = self.plugin_instance.submit(
                f"{uid}{index}", text=f"{text}{index}", persist=False
            )
            assert result["ok"], result
            ids.append(result["entry_id"])
        for entry_id in ids[:likes]:
            self.plugin_instance.add_like(entry_id, "liker", persist=False)
        return ids


# ---------------------------------------------------------------------------
# 纯函数：配置合并
# ---------------------------------------------------------------------------


class MergeMapTests(unittest.TestCase):
    def test_int_map_partial_override(self) -> None:
        got = pool.merge_int_map({"SSR": 10}, pool.DEFAULT_LIKE_MIN)
        self.assertEqual(got["SSR"], 10)
        self.assertEqual(got["SR"], pool.DEFAULT_LIKE_MIN["SR"])

    def test_int_map_lowercase_key(self) -> None:
        self.assertEqual(pool.merge_int_map({"ssr": 9}, pool.DEFAULT_LIKE_MIN)["SSR"], 9)

    def test_int_map_unknown_key_ignored(self) -> None:
        got = pool.merge_int_map({"XYZ": 9}, pool.DEFAULT_LIKE_MIN)
        self.assertEqual(set(got), set(pool.DEFAULT_LIKE_MIN))

    def test_int_map_negative_clamped(self) -> None:
        self.assertEqual(pool.merge_int_map({"SSR": -3}, pool.DEFAULT_LIKE_MIN)["SSR"], 0)

    def test_int_map_bad_input(self) -> None:
        for value in (None, [], "x", 3):
            with self.subTest(value=value):
                self.assertEqual(pool.merge_int_map(value, pool.DEFAULT_LIKE_MIN), dict(pool.DEFAULT_LIKE_MIN))

    def test_float_map(self) -> None:
        got = pool.merge_float_map({"SSR": 0.5}, pool.DEFAULT_RANK_RATIO)
        self.assertEqual(got["SSR"], 0.5)

    def test_float_map_rejects_out_of_range(self) -> None:
        for value in (0, 1.5, -0.1):
            with self.subTest(value=value):
                got = pool.merge_float_map({"SSR": value}, pool.DEFAULT_RANK_RATIO)
                self.assertEqual(got["SSR"], pool.DEFAULT_RANK_RATIO["SSR"])


# ---------------------------------------------------------------------------
# 纯函数：内容
# ---------------------------------------------------------------------------


class ContentTests(unittest.TestCase):
    def test_has_content(self) -> None:
        self.assertFalse(pool.has_content(None))
        self.assertFalse(pool.has_content({}))
        self.assertFalse(pool.has_content({"text": ""}))
        self.assertTrue(pool.has_content({"text": "a"}))
        self.assertTrue(pool.has_content({"images": ["u"]}))

    def test_kinds(self) -> None:
        self.assertEqual(pool.content_kinds({}), ["（空）"])
        self.assertEqual(pool.content_kinds({"text": "a", "images": ["u"]}), ["text", "images"])

    def test_normalize_string_becomes_list(self) -> None:
        got = pool.normalize_content({"text": " a ", "images": "u1"})
        self.assertEqual(got["text"], "a")
        self.assertEqual(got["images"], ["u1"])

    def test_normalize_drops_blanks(self) -> None:
        got = pool.normalize_content({"images": ["", "  ", "u"], "records": None})
        self.assertEqual(got["images"], ["u"])
        self.assertEqual(got["records"], [])

    def test_normalize_garbage(self) -> None:
        got = pool.normalize_content("nope")
        self.assertEqual(got["text"], "")
        self.assertEqual(got["images"], [])

    def test_merge_content(self) -> None:
        merged = pool.merge_content({"text": "a", "images": ["u1"]}, {"text": "b", "images": ["u1", "u2"]})
        self.assertEqual(merged["text"], "a\nb")
        self.assertEqual(merged["images"], ["u1", "u2"])

    def test_merge_content_empty_text(self) -> None:
        self.assertEqual(pool.merge_content({"text": ""}, {})["text"], "")

    def test_render_content(self) -> None:
        text = pool.render_content({"text": "正文", "images": ["a", "b"]}, header="头")
        self.assertIn("头", text)
        self.assertIn("正文", text)
        self.assertIn("图片×2", text)

    def test_render_content_truncates(self) -> None:
        body = pool.render_content({"text": "x" * 100}, limit=10)
        self.assertLessEqual(len(body), 10)


# ---------------------------------------------------------------------------
# 纯函数：稀有度
# ---------------------------------------------------------------------------


def entry(entry_id: str, *, likes_id: str = "", created: float = 0.0, rarity: str = "N", **kw: Any) -> dict[str, Any]:
    entry = pool.new_entry(entry_id, created_at=created, rarity=rarity, **kw)
    entry["id"] = entry_id
    return entry


class RarityForTests(unittest.TestCase):
    def test_ssr_needs_both(self) -> None:
        # 位次够但赞不够 → 掉到 SR
        self.assertEqual(
            pool.rarity_for(3, 0.01, like_min=pool.DEFAULT_LIKE_MIN, rank_ratio=pool.DEFAULT_RANK_RATIO),
            "SR",
        )
        self.assertEqual(
            pool.rarity_for(5, 0.01, like_min=pool.DEFAULT_LIKE_MIN, rank_ratio=pool.DEFAULT_RANK_RATIO),
            "SSR",
        )

    def test_zero_likes_is_always_n(self) -> None:
        self.assertEqual(
            pool.rarity_for(0, 0.0, like_min=pool.DEFAULT_LIKE_MIN, rank_ratio=pool.DEFAULT_RANK_RATIO),
            "N",
        )

    def test_boundaries(self) -> None:
        mins = pool.DEFAULT_LIKE_MIN
        ratio = {"SSR": 0.05, "SR": 0.20, "R": 0.50}
        self.assertEqual(pool.rarity_for(5, 0.0499, like_min=mins, rank_ratio=ratio), "SSR")
        self.assertEqual(pool.rarity_for(5, 0.05, like_min=mins, rank_ratio=ratio), "SR")
        self.assertEqual(pool.rarity_for(3, 0.199, like_min=mins, rank_ratio=ratio), "SR")
        self.assertEqual(pool.rarity_for(3, 0.20, like_min=mins, rank_ratio=ratio), "R")
        self.assertEqual(pool.rarity_for(1, 0.499, like_min=mins, rank_ratio=ratio), "R")
        self.assertEqual(pool.rarity_for(1, 0.50, like_min=mins, rank_ratio=ratio), "N")


class RankedEntriesTests(unittest.TestCase):
    def test_order_by_likes_desc(self) -> None:
        entries = [entry("1"), entry("2"), entry("3")]
        likes = {"1": 1, "2": 5, "3": 3}
        self.assertEqual([e["id"] for e in pool.ranked_entries(entries, likes)], ["2", "3", "1"])

    def test_tie_broken_by_created_at(self) -> None:
        entries = [entry("a", created=20), entry("b", created=10)]
        likes = {"a": 2, "b": 2}
        self.assertEqual([e["id"] for e in pool.ranked_entries(entries, likes)], ["b", "a"])

    def test_eligible_filters(self) -> None:
        entries = [
            entry("1"),
            {**entry("2"), "published": False},
            {**entry("3"), "locked": True},
        ]
        self.assertEqual([e["id"] for e in pool.eligible_entries(entries)], ["1"])


class RecomputeTests(unittest.TestCase):
    def test_same_likes_share_rarity(self) -> None:
        """同赞数必须同级 —— 原实现用组内最好位次算占比。"""
        entries = [entry(str(i)) for i in range(10)]
        likes = {str(i): 5 for i in range(2)}  # 前两条都 5 赞
        pool.recompute_rarities(entries, likes)
        self.assertEqual(entries[0]["rarity"], entries[1]["rarity"])

    def test_empty_pool(self) -> None:
        self.assertEqual(pool.recompute_rarities([], {}), 0)

    def test_all_zero_likes_are_n(self) -> None:
        entries = [entry(str(i)) for i in range(5)]
        pool.recompute_rarities(entries, {})
        self.assertEqual({e["rarity"] for e in entries}, {"N"})

    def test_top_gets_ssr_with_enough_likes(self) -> None:
        entries = [entry(str(i)) for i in range(40)]
        likes = {str(i): max(0, 10 - i) for i in range(40)}
        pool.recompute_rarities(entries, likes)
        self.assertEqual(entries[0]["rarity"], "SSR")
        self.assertEqual(entries[-1]["rarity"], "N")

    def test_locked_skipped(self) -> None:
        entries = [entry("1"), {**entry("2"), "locked": True, "rarity": "SSR"}]
        likes = {"1": 10, "2": 0}
        pool.recompute_rarities(entries, likes)
        self.assertEqual(entries[1]["rarity"], "SSR")

    def test_upgrade_and_downgrade(self) -> None:
        entries = [entry(str(i)) for i in range(30)]
        likes = {str(i): 9 - i for i in range(9)}
        pool.recompute_rarities(entries, likes)
        first = entries[0]["rarity"]
        likes["29"] = 99
        changed = pool.recompute_rarities(entries, likes)
        self.assertGreater(changed, 0)
        self.assertEqual(entries[29]["rarity"], "SSR")
        self.assertNotEqual(first, "")

    def test_custom_thresholds(self) -> None:
        entries = [entry("1")]
        pool.recompute_rarities(
            entries, {"1": 1}, like_min={"SSR": 1, "SR": 1, "R": 1}, rank_ratio={"SSR": 1.0}
        )
        self.assertEqual(entries[0]["rarity"], "SSR")


class RankOfTests(unittest.TestCase):
    def test_rank_and_total(self) -> None:
        entries = [entry("a"), entry("b")]
        likes = {"a": 5, "b": 1}
        self.assertEqual(pool.rank_of(entries, likes, "a"), (1, 2))
        self.assertEqual(pool.rank_of(entries, likes, "b"), (2, 2))

    def test_unknown_entry(self) -> None:
        self.assertEqual(pool.rank_of([entry("a")], {}, "zzz"), (0, 1))

    def test_empty(self) -> None:
        self.assertEqual(pool.rank_of([], {}, "a"), (0, 0))

    def test_locked_not_ranked(self) -> None:
        """锁定的条目不算进排名分母；池里只有它时总数就是 0。"""
        entries = [{**entry("a"), "locked": True}]
        self.assertEqual(pool.rank_of(entries, {"a": 9}, "a"), (0, 0))

    def test_locked_excluded_from_total(self) -> None:
        entries = [entry("a"), {**entry("b"), "locked": True}]
        self.assertEqual(pool.rank_of(entries, {"a": 1, "b": 9}, "a"), (1, 1))


class RarityReasonTests(unittest.TestCase):
    def test_locked(self) -> None:
        self.assertIn("锁定", pool.rarity_reason({**entry("1"), "locked": True}, {}, []))

    def test_unranked(self) -> None:
        self.assertEqual(pool.rarity_reason(entry("1"), {}, []), "未参与排名")

    def test_normal(self) -> None:
        entries = [entry("1"), entry("2")]
        reason = pool.rarity_reason(entries[0], {"1": 3}, entries)
        self.assertIn("3 赞", reason)
        self.assertIn("1/2", reason)


# ---------------------------------------------------------------------------
# 纯函数：抽取
# ---------------------------------------------------------------------------


class AvailableGroupsTests(unittest.TestCase):
    def make_entry(self, entry_id: str, *, rarity: str = "N", drawn_at: float = 0.0, content: Any = None) -> dict:
        body = {"text": "x"} if content is None else content
        item = pool.new_entry(entry_id, content=body, rarity=rarity)
        item["last_drawn_at"] = drawn_at
        return item

    def test_groups_by_rarity(self) -> None:
        entries = [self.make_entry("1", rarity="SSR"), self.make_entry("2", rarity="N")]
        groups = pool.available_groups(entries, now=1000, cooldown_seconds=0)
        self.assertEqual(sorted(groups), ["N", "SSR"])

    def test_unknown_rarity_falls_to_n(self) -> None:
        entries = [self.make_entry("1", rarity="XXX")]
        groups = pool.available_groups(entries, now=1000, cooldown_seconds=0)
        self.assertEqual(sorted(groups), ["N"])

    def test_unpublished_skipped(self) -> None:
        item = {**self.make_entry("1"), "published": False}
        self.assertEqual(pool.available_groups([item], now=1000, cooldown_seconds=0), {})

    def test_empty_content_skipped(self) -> None:
        item = self.make_entry("1", content={})
        self.assertEqual(pool.available_groups([item], now=1000, cooldown_seconds=0), {})

    def test_cooldown_skips(self) -> None:
        entries = [self.make_entry("1", drawn_at=990)]
        self.assertEqual(pool.available_groups(entries, now=1000, cooldown_seconds=60), {})

    def test_cooldown_ignored_flag(self) -> None:
        entries = [self.make_entry("1", drawn_at=990)]
        groups = pool.available_groups(entries, now=1000, cooldown_seconds=60, ignore_cooldown=True)
        self.assertEqual(len(groups["N"]), 1)

    def test_cooldown_zero_disables(self) -> None:
        entries = [self.make_entry("1", drawn_at=999)]
        self.assertEqual(len(pool.available_groups(entries, now=1000, cooldown_seconds=0)["N"]), 1)


class WeightedRarityTests(unittest.TestCase):
    def test_weight_extremes(self) -> None:
        self.assertEqual(pool.weighted_rarity(["N", "SSR"], pool.DEFAULT_WEIGHTS, rng=lambda a, b: 0.0), "N")
        self.assertEqual(
            pool.weighted_rarity(["N", "SSR"], pool.DEFAULT_WEIGHTS, rng=lambda a, b: b), "SSR"
        )

    def test_zero_weight_excluded(self) -> None:
        weights = {"N": 0, "SSR": 10}
        self.assertEqual(pool.weighted_rarity(["N", "SSR"], weights, rng=lambda a, b: 0.0), "SSR")

    def test_all_zero_falls_back(self) -> None:
        weights = {"N": 0, "SSR": 0}
        got = pool.weighted_rarity(["N", "SSR"], weights, rng=lambda a, b: 0.0)
        self.assertIn(got, ("N", "SSR"))

    def test_empty_raises(self) -> None:
        with self.assertRaises(ValueError):
            pool.weighted_rarity([], pool.DEFAULT_WEIGHTS)

    def test_midpoint(self) -> None:
        """N 权重 60 / 总 100 → 抽到 59.9 还在 N，60.1 进 R。"""
        self.assertEqual(
            pool.weighted_rarity(["N", "R", "SR", "SSR"], pool.DEFAULT_WEIGHTS, rng=lambda a, b: 59.9),
            "N",
        )
        self.assertEqual(
            pool.weighted_rarity(["N", "R", "SR", "SSR"], pool.DEFAULT_WEIGHTS, rng=lambda a, b: 60.1),
            "R",
        )


class PickEntryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.entries = [
            pool.new_entry("1", content={"text": "a"}, created_at=1),
            pool.new_entry("2", content={"text": "b"}, created_at=2),
        ]

    def test_picks_from_fresh(self) -> None:
        got, ignored = pool.pick_entry(
            self.entries,
            now=1000,
            cooldown_seconds=60,
            weights=pool.DEFAULT_WEIGHTS,
            rng_choice=lambda bucket: bucket[0],
            rng_uniform=lambda a, b: 0.0,
        )
        self.assertIsNotNone(got)
        self.assertFalse(ignored)

    def test_ignores_cooldown_when_all_cooling(self) -> None:
        for item in self.entries:
            item["last_drawn_at"] = 995.0
        got, ignored = pool.pick_entry(
            self.entries,
            now=1000,
            cooldown_seconds=60,
            weights=pool.DEFAULT_WEIGHTS,
            rng_choice=lambda bucket: bucket[0],
            rng_uniform=lambda a, b: 0.0,
        )
        self.assertIsNotNone(got)
        self.assertTrue(ignored)

    def test_empty_pool(self) -> None:
        got, ignored = pool.pick_entry(
            [], now=1000, cooldown_seconds=0, weights=pool.DEFAULT_WEIGHTS
        )
        self.assertIsNone(got)
        self.assertTrue(ignored)

    def test_all_contentless(self) -> None:
        entries = [pool.new_entry("1", content={})]
        got, _ignored = pool.pick_entry(entries, now=1000, cooldown_seconds=0, weights=pool.DEFAULT_WEIGHTS)
        self.assertIsNone(got)


# ---------------------------------------------------------------------------
# 每日计数器
# ---------------------------------------------------------------------------


class DailyCounterTests(unittest.TestCase):
    def test_read_missing(self) -> None:
        self.assertEqual(pool.daily_counter({}, "free", "2026-01-01"), 0)

    def test_read_matches(self) -> None:
        self.assertEqual(pool.daily_counter({"free": {"date": "2026-01-01", "value": 2}}, "free", "2026-01-01"), 2)

    def test_read_other_day(self) -> None:
        self.assertEqual(pool.daily_counter({"free": {"date": "2025-01-01", "value": 2}}, "free", "2026-01-01"), 0)

    def test_bump_creates(self) -> None:
        state: dict[str, Any] = {}
        self.assertEqual(pool.bump_daily_counter(state, "free", "d1"), 1)
        self.assertEqual(pool.bump_daily_counter(state, "free", "d1"), 2)

    def test_bump_resets_on_new_day(self) -> None:
        state: dict[str, Any] = {"free": {"date": "d1", "value": 5}}
        self.assertEqual(pool.bump_daily_counter(state, "free", "d2"), 1)

    def test_bump_negative_floored(self) -> None:
        state: dict[str, Any] = {"free": {"date": "d1", "value": 1}}
        self.assertEqual(pool.bump_daily_counter(state, "free", "d1", -5), 0)

    def test_negative_stored_clamped(self) -> None:
        self.assertEqual(pool.daily_counter({"free": {"date": "d1", "value": -3}}, "free", "d1"), 0)


# ---------------------------------------------------------------------------
# 提示词里的规则自述
# ---------------------------------------------------------------------------


class EmptyPluginTests(Base):
    def test_fresh_state(self) -> None:
        self.assertEqual(self.plugin_instance.entries, {})
        self.assertEqual(self.plugin_instance.seq, 0)
        self.assertEqual(self.plugin_instance.likes, {})
        self.assertEqual(self.plugin_instance.banned, set())

    def test_draw_empty_pool(self) -> None:
        result = self.plugin_instance.draw("u1")
        self.assertFalse(result["ok"])
        self.assertTrue(result["empty_pool"])

    def test_disabled(self) -> None:
        plugin = self.make(enabled=False)
        self.assertFalse(plugin.submit("u", text="x")["ok"])
        self.assertFalse(plugin.draw("u")["ok"])


# ---------------------------------------------------------------------------
# 投稿
# ---------------------------------------------------------------------------


class SubmitTests(Base):
    def test_basic(self) -> None:
        result = self.plugin_instance.submit("u1", text="第一条")
        self.assertTrue(result["ok"])
        self.assertEqual(result["entry_id"], "1")
        self.assertEqual(result["pool_total"], 1)
        self.assertEqual(result["content"]["text"], "第一条")

    def test_ids_increment(self) -> None:
        self.assertEqual(self.plugin_instance.submit("u1", text="a")["entry_id"], "1")
        self.assertEqual(self.plugin_instance.submit("u1", text="b")["entry_id"], "2")

    def test_empty_content_rejected(self) -> None:
        result = self.plugin_instance.submit("u1", text="   ")
        self.assertFalse(result["ok"])
        self.assertIn("为空", result["error"])
        self.assertEqual(self.plugin_instance.entries, {})

    def test_no_uid(self) -> None:
        self.assertFalse(self.plugin_instance.submit("", text="x")["ok"])

    def test_daily_limit(self) -> None:
        plugin = self.make(daily_submit_limit=2)
        self.assertTrue(plugin.submit("u1", text="a")["ok"])
        self.assertTrue(plugin.submit("u1", text="b")["ok"])
        third = plugin.submit("u1", text="c")
        self.assertFalse(third["ok"])
        self.assertIn("上限", third["error"])

    def test_daily_limit_zero_is_unlimited(self) -> None:
        plugin = self.make(daily_submit_limit=0)
        for i in range(5):
            self.assertTrue(plugin.submit("u1", text=f"x{i}")["ok"])

    def test_daily_limit_resets(self) -> None:
        plugin = self.make(daily_submit_limit=1)
        plugin.submit("u1", text="a")
        self.clock.advance(86400)
        self.assertTrue(plugin.submit("u1", text="b")["ok"])

    def test_banned(self) -> None:
        self.plugin_instance.ban("u1")
        result = self.plugin_instance.submit("u1", text="x")
        self.assertFalse(result["ok"])
        self.assertTrue(result["banned"])

    def test_unban(self) -> None:
        self.plugin_instance.ban("u1")
        self.plugin_instance.unban("u1")
        self.assertTrue(self.plugin_instance.submit("u1", text="x")["ok"])

    def test_images_only(self) -> None:
        result = self.plugin_instance.submit("u1", content={"images": ["http://x/a.png"]})
        self.assertTrue(result["ok"])
        self.assertEqual(result["content"]["images"], ["http://x/a.png"])

    def test_new_entry_starts_at_n(self) -> None:
        result = self.plugin_instance.submit("u1", text="x")
        self.assertEqual(result["rarity"], "N")

    def test_seq_survives_reload(self) -> None:
        self.plugin_instance.submit("u1", text="a")
        reloaded = self.reload()
        self.assertEqual(reloaded.submit("u1", text="b")["entry_id"], "2")

    def test_seq_recovered_from_max_id(self) -> None:
        (self.dir / "pool.json").write_bytes(
            json.dumps({"seq": 0, "entries": {"7": {"content": {"text": "x"}}}}).encode("utf-8")
        )
        self.assertEqual(self.reload().submit("u1", text="y")["entry_id"], "8")

    def test_persisted(self) -> None:
        self.plugin_instance.submit("u1", text="保留我")
        reloaded = self.reload()
        self.assertIn("1", reloaded.entries)
        self.assertEqual(reloaded.entries["1"]["content"]["text"], "保留我")


# ---------------------------------------------------------------------------
# 点赞与稀有度联动
# ---------------------------------------------------------------------------


class LikeTests(Base):
    def test_like_and_count(self) -> None:
        self.plugin_instance.submit("author", text="x")
        self.assertTrue(self.plugin_instance.add_like("1", "a"))
        self.assertEqual(self.plugin_instance.like_count("1"), 1)

    def test_duplicate_like(self) -> None:
        self.plugin_instance.submit("author", text="x")
        self.plugin_instance.add_like("1", "a")
        self.assertFalse(self.plugin_instance.add_like("1", "a"))

    def test_like_unknown_entry(self) -> None:
        self.assertFalse(self.plugin_instance.add_like("99", "a"))

    def test_like_empty_uid(self) -> None:
        self.plugin_instance.submit("author", text="x")
        self.assertFalse(self.plugin_instance.add_like("1", "  "))

    def test_unlike(self) -> None:
        self.plugin_instance.submit("author", text="x")
        self.plugin_instance.add_like("1", "a")
        self.assertTrue(self.plugin_instance.remove_like("1", "a"))
        self.assertEqual(self.plugin_instance.like_count("1"), 0)
        self.assertNotIn("1", self.plugin_instance.likes)

    def test_unlike_absent(self) -> None:
        self.plugin_instance.submit("author", text="x")
        self.assertFalse(self.plugin_instance.remove_like("1", "a"))

    def test_like_triggers_recompute(self) -> None:
        """点赞后稀有度必须当场变化，不能等下一次手动重排。"""
        ids = self.seed(20)
        before = self.plugin_instance.entries[ids[0]]["rarity"]
        for i in range(6):
            self.plugin_instance.add_like(ids[0], f"liker{i}")
        after = self.plugin_instance.entries[ids[0]]["rarity"]
        self.assertNotEqual(before, after)
        self.assertEqual(after, "SSR")

    def test_like_persisted(self) -> None:
        self.plugin_instance.submit("author", text="x")
        self.plugin_instance.add_like("1", "a")
        self.assertEqual(self.reload().like_count("1"), 1)

    def test_reload_bad_likes_dropped(self) -> None:
        (self.dir / "likes.json").write_bytes(
            json.dumps({"1": ["a", "", "b"], "2": "nope", "3": []}).encode("utf-8")
        )
        reloaded = self.reload()
        self.assertEqual(reloaded.likes, {"1": ["a", "b"]})


class RerankTests(Base):
    def test_rerank_reports_changes(self) -> None:
        ids = self.seed(20)
        for i in range(6):
            self.plugin_instance.add_like(ids[0], f"l{i}", persist=False)
        self.plugin_instance.entries[ids[0]]["rarity"] = "N"
        result = self.plugin_instance.rerank()
        self.assertTrue(result["ok"])
        self.assertGreater(result["changed"], 0)

    def test_set_rarity_locks(self) -> None:
        self.plugin_instance.submit("u", text="x")
        result = self.plugin_instance.set_rarity("1", "SSR")
        self.assertTrue(result["ok"])
        self.assertTrue(self.plugin_instance.entries["1"]["locked"])

    def test_set_rarity_bad_value(self) -> None:
        self.plugin_instance.submit("u", text="x")
        self.assertFalse(self.plugin_instance.set_rarity("1", "UR")["ok"])

    def test_set_rarity_unknown(self) -> None:
        self.assertFalse(self.plugin_instance.set_rarity("9", "SSR")["ok"])

    def test_locked_survives_rerank(self) -> None:
        ids = self.seed(20)
        self.plugin_instance.set_rarity(ids[0], "SSR")
        for i in range(10):
            self.plugin_instance.add_like(ids[1], f"l{i}")
        self.plugin_instance.rerank()
        self.assertEqual(self.plugin_instance.entries[ids[0]]["rarity"], "SSR")

    def test_unlock_restores(self) -> None:
        ids = self.seed(20)
        self.plugin_instance.set_rarity(ids[0], "SSR")
        result = self.plugin_instance.unlock(ids[0])
        self.assertTrue(result["ok"])
        self.assertFalse(self.plugin_instance.entries[ids[0]]["locked"])

    def test_unlock_unknown(self) -> None:
        self.assertFalse(self.plugin_instance.unlock("9")["ok"])


# ---------------------------------------------------------------------------
# 抽取
# ---------------------------------------------------------------------------


class DrawTests(Base):
    def test_free_draw(self) -> None:
        self.plugin_instance.submit("u", text="x")
        result = self.plugin_instance.draw("d")
        self.assertTrue(result["ok"])
        self.assertTrue(result["used_free"])
        self.assertEqual(result["cost"], 0)
        self.assertEqual(result["free_left"], 2)

    def test_free_exhausted_then_paid(self) -> None:
        plugin = self.make(daily_free=1, draw_price=50)
        self.mora.balances["d"] = 100
        plugin.submit("u", text="x", persist=False)
        first = plugin.draw("d")
        self.assertTrue(first["used_free"])
        self.clock.advance(0)
        # 冷却保护会让内容不可抽 → 忽略冷却兜底
        second = plugin.draw("d")
        self.assertTrue(second["ok"])
        self.assertFalse(second["used_free"])
        self.assertEqual(second["cost"], 50)
        self.assertEqual(second["balance"], 50)
        self.assertTrue(second["ignored_cooldown"])

    def test_paid_disabled(self) -> None:
        plugin = self.make(daily_free=0, draw_price=0)
        plugin.submit("u", text="x", persist=False)
        result = plugin.draw("d")
        self.assertFalse(result["ok"])
        self.assertIn("付费抽取已关闭", result["error"])

    def test_mora_unavailable(self) -> None:
        plugin = pool.QuotePoolPlugin(
            config={"daily_free": 0, "draw_price": 10}, now=self.clock, mora=None, store_dir=self.dir
        )
        plugin.submit("u", text="x", persist=False)
        result = plugin.draw("d")
        self.assertFalse(result["ok"])
        self.assertTrue(result["mora_unavailable"])

    def test_insufficient_mora(self) -> None:
        plugin = self.make(daily_free=0, draw_price=100)
        self.mora.balances["d"] = 10
        plugin.submit("u", text="x", persist=False)
        result = plugin.draw("d")
        self.assertFalse(result["ok"])
        self.assertIn("摩拉也不够", result["error"])

    def test_no_charge_when_pool_empty(self) -> None:
        """池子空的时候不该扣钱 —— 选条目在扣费之前。"""
        plugin = self.make(daily_free=0, draw_price=50)
        self.mora.balances["d"] = 100
        result = plugin.draw("d")
        self.assertFalse(result["ok"])
        self.assertEqual(self.mora.balances["d"], 100)

    def test_cooldown_marks_entry(self) -> None:
        self.plugin_instance.submit("u", text="x")
        self.plugin_instance.draw("d")
        self.assertGreater(self.plugin_instance.entries["1"]["last_drawn_at"], 0)
        self.assertEqual(self.plugin_instance.entries["1"]["draw_count"], 1)

    def test_cooldown_prevents_repeat(self) -> None:
        plugin = self.make(daily_free=10, cooldown_hours=24)
        plugin.submit("a", text="A", persist=False)
        plugin.submit("b", text="B", persist=False)
        # bucket 内按插入序，取第一个 → 结果确定
        first = plugin.draw("d", rng_choice=lambda bucket: bucket[0])
        second = plugin.draw("d", rng_choice=lambda bucket: bucket[0])
        self.assertEqual(first["entry_id"], "1")
        self.assertEqual(second["entry_id"], "2")
        third = plugin.draw("d", rng_choice=lambda bucket: bucket[0])
        self.assertTrue(third["ignored_cooldown"])
        self.assertEqual(third["entry_id"], "1")

    def test_cooldown_expires(self) -> None:
        plugin = self.make(daily_free=10, cooldown_hours=1)
        plugin.submit("a", text="A", persist=False)
        plugin.draw("d")
        self.clock.advance(3601)
        result = plugin.draw("d")
        self.assertFalse(result["ignored_cooldown"])

    def test_weights_respected(self) -> None:
        plugin = self.make(daily_free=10)
        plugin.submit("a", text="A", persist=False)
        plugin.set_rarity("1", "SSR")
        result = plugin.draw("d")
        self.assertEqual(result["rarity"], "SSR")

    def test_draw_records_log(self) -> None:
        self.plugin_instance.submit("u", text="x")
        self.plugin_instance.draw("d")
        self.assertEqual(len(self.plugin_instance.logs), 1)
        self.assertEqual(self.plugin_instance.logs[0]["entry_id"], "1")

    def test_author_hidden(self) -> None:
        plugin = self.make(show_author=False)
        plugin.submit("u", text="x", author_name="某人", persist=False)
        result = plugin.draw("d")
        self.assertEqual(result["author"], "")

    def test_header_has_rarity(self) -> None:
        plugin = self.make()
        plugin.submit("u", text="正文", author_name="阿某", persist=False)
        result = plugin.draw("d")
        self.assertIn("[N]", result["text"])
        self.assertIn("正文", result["text"])
        self.assertIn("阿某", result["text"])

    def test_persisted(self) -> None:
        self.plugin_instance.submit("u", text="x")
        self.plugin_instance.draw("d")
        reloaded = self.reload()
        self.assertEqual(reloaded.user("d")["total_draws"], 1)
        self.assertEqual(reloaded.free_used("d"), 1)
        self.assertEqual(len(reloaded.logs), 1)

    def test_free_resets_next_day(self) -> None:
        plugin = self.make(daily_free=1)
        plugin.submit("u", text="x", persist=False)
        plugin.draw("d")
        self.clock.advance(86400)
        self.assertEqual(plugin.free_used("d"), 0)
        self.assertTrue(plugin.draw("d")["used_free"])

    def test_total_mora_spent(self) -> None:
        plugin = self.make(daily_free=0, draw_price=30)
        self.mora.balances["d"] = 100
        plugin.submit("u", text="x", persist=False)
        plugin.draw("d")
        plugin.draw("d")
        self.assertEqual(plugin.user("d")["total_mora_spent"], 60)


# ---------------------------------------------------------------------------
# 浏览与统计
# ---------------------------------------------------------------------------


class BrowseTests(Base):
    def test_empty(self) -> None:
        result = self.plugin_instance.browse()
        self.assertTrue(result["ok"])
        self.assertEqual(result["total"], 0)
        self.assertEqual(result["pages"], 1)

    def test_order_by_likes(self) -> None:
        ids = self.seed(3)
        self.plugin_instance.add_like(ids[2], "x")
        result = self.plugin_instance.browse()
        self.assertEqual(result["entries"][0]["entry_id"], ids[2])

    def test_paging(self) -> None:
        self.seed(5)
        first = self.plugin_instance.browse(page=1, page_size=2)
        self.assertEqual(len(first["entries"]), 2)
        self.assertEqual(first["pages"], 3)
        last = self.plugin_instance.browse(page=3, page_size=2)
        self.assertEqual(len(last["entries"]), 1)

    def test_page_clamped(self) -> None:
        self.seed(3)
        self.assertEqual(self.plugin_instance.browse(page=99, page_size=2)["page"], 2)
        self.assertEqual(self.plugin_instance.browse(page=0, page_size=2)["page"], 1)

    def test_locked_listed(self) -> None:
        self.plugin_instance.submit("u", text="x")
        self.plugin_instance.set_rarity("1", "SSR")
        result = self.plugin_instance.browse()
        self.assertTrue(result["entries"][0]["locked"])

    def test_preview_and_kinds(self) -> None:
        self.plugin_instance.submit("u", text="正文", content={"images": ["u"]})
        row = self.plugin_instance.browse()["entries"][0]
        self.assertIn("正文", row["preview"])
        self.assertIn("images", row["kinds"])


class StatsTests(Base):
    def test_empty(self) -> None:
        result = self.plugin_instance.stats()
        self.assertEqual(result["entries"], 0)
        self.assertEqual(result["draws"], 0)

    def test_counts(self) -> None:
        ids = self.seed(3)
        self.plugin_instance.set_rarity(ids[0], "SSR")
        self.plugin_instance.add_like(ids[1], "x")
        result = self.plugin_instance.stats()
        self.assertEqual(result["by_rarity"]["SSR"], 1)
        self.assertEqual(result["locked"], 1)
        self.assertEqual(result["likes_total"], 1)

    def test_paid_draws(self) -> None:
        plugin = self.make(daily_free=0, draw_price=10)
        self.mora.balances["d"] = 100
        plugin.submit("u", text="x", persist=False)
        plugin.draw("d")
        result = plugin.stats()
        self.assertEqual(result["paid_draws"], 1)
        self.assertEqual(result["mora_spent"], 10)


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------


class StoreTests(Base):
    def test_atomic_write_no_tmp(self) -> None:
        self.plugin_instance.save_pool()
        self.assertFalse((self.dir / "pool.json.tmp").exists())

    def test_bad_json_quarantined(self) -> None:
        (self.dir / "pool.json").write_bytes(b"{nope")
        reloaded = self.reload()
        self.assertTrue((self.dir / "pool.json.bad").is_file())
        self.assertEqual(reloaded.entries, {})
        self.assertTrue(reloaded.pool_store.warnings)

    def test_bad_user_json(self) -> None:
        (self.dir / "users.json").write_bytes(b"[]")
        self.assertEqual(self.reload().users, {})

    def test_bad_logs_json(self) -> None:
        (self.dir / "logs.json").write_bytes(b'{"a":1}')
        self.assertEqual(self.reload().logs, [])

    def test_entry_without_content_normalized(self) -> None:
        (self.dir / "pool.json").write_bytes(
            json.dumps({"seq": 1, "entries": {"1": {"rarity": "SR"}}}).encode("utf-8")
        )
        reloaded = self.reload()
        self.assertEqual(reloaded.entries["1"]["rarity"], "SR")
        self.assertEqual(reloaded.entries["1"]["content"]["text"], "")

    def test_bad_entry_skipped(self) -> None:
        (self.dir / "pool.json").write_bytes(
            json.dumps({"entries": {"1": "nope", "2": {"content": {"text": "x"}}}}).encode("utf-8")
        )
        self.assertEqual(sorted(self.reload().entries), ["2"])

    def test_logs_capped(self) -> None:
        logs = [{"ts": i, "uid": "u", "entry_id": "1", "rarity": "N", "cost": 0} for i in range(pool.MAX_LOGS + 50)]
        (self.dir / "logs.json").write_bytes(json.dumps(logs).encode("utf-8"))
        self.assertEqual(len(self.reload().logs), pool.MAX_LOGS)

    def test_save_failure(self) -> None:
        store = pool.Store(Path("\x00bad") / "x.json")
        self.assertFalse(store.save({}))
        self.assertTrue(store.warnings)


# ---------------------------------------------------------------------------
# 管理
# ---------------------------------------------------------------------------


class AdminTests(Base):
    def test_delete(self) -> None:
        self.plugin_instance.submit("u", text="x")
        self.plugin_instance.add_like("1", "a")
        result = self.plugin_instance.delete_entry("1")
        self.assertTrue(result["ok"])
        self.assertEqual(self.plugin_instance.entries, {})
        self.assertNotIn("1", self.plugin_instance.likes)

    def test_delete_unknown(self) -> None:
        self.assertFalse(self.plugin_instance.delete_entry("9")["ok"])

    def test_clear(self) -> None:
        self.seed(3)
        result = self.plugin_instance.clear_pool()
        self.assertEqual(result["cleared"], 3)
        self.assertEqual(self.plugin_instance.entries, {})
        self.assertEqual(self.plugin_instance.seq, 0)

    def test_ban_unknown_uid(self) -> None:
        self.assertFalse(self.plugin_instance.ban("  ")["ok"])
        self.assertFalse(self.plugin_instance.unban("  ")["ok"])

    def test_ban_persisted(self) -> None:
        self.plugin_instance.ban("u1")
        self.assertIn("u1", self.reload().banned)


# ---------------------------------------------------------------------------
# 工具层
# ---------------------------------------------------------------------------


class ToolTests(Base):
    def sh(self) -> Any:
        sh = plugin_test_support.activate(pool)
        sh.instance = self.plugin_instance
        sh.registry.bind(pool.PLUGIN_ID, sh.instance)
        return sh

    def call(self, name: str, args: dict[str, Any] | None = None) -> Any:
        return self.sh().call(name, args)

    def test_submit(self) -> None:
        result = self.call("pool_submit", {"user_id": "u1", "text": "你好"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["entry_id"], "1")

    def test_submit_empty(self) -> None:
        self.assertFalse(self.call("pool_submit", {"user_id": "u1"})["ok"])

    def test_browse(self) -> None:
        self.call("pool_submit", {"user_id": "u1", "text": "a"})
        result = self.call("pool_browse", {"page": 1, "page_size": 5})
        self.assertEqual(result["total"], 1)

    def test_draw(self) -> None:
        self.call("pool_submit", {"user_id": "u1", "text": "a"})
        result = self.call("pool_draw", {"user_id": "d"})
        self.assertTrue(result["ok"])

    def test_draw_status(self) -> None:
        result = self.call("pool_draw_status", {"user_id": "u1"})
        self.assertEqual(result["free_left"], 3)
        self.assertTrue(result["mora_available"])

    def test_draw_status_without_mora_backend(self) -> None:
        """没有摩拉后端时如实标 `mora_available=False`（原实现取不到实例时的语义）。"""
        standalone = pool.QuotePoolPlugin(config={}, now=self.clock, mora=None, store_dir=self.dir)
        sh = plugin_test_support.activate(pool)
        sh.instance = standalone
        sh.registry.bind(pool.PLUGIN_ID, sh.instance)
        result = sh.call("pool_draw_status", {"user_id": "u1"})
        self.assertFalse(result["mora_available"])
        self.assertIsNone(result["mora_balance"])

    def test_draw_status_missing_uid(self) -> None:
        self.assertFalse(self.call("pool_draw_status", {})["ok"])

    def test_like_and_unlike(self) -> None:
        self.call("pool_submit", {"user_id": "u1", "text": "a"})
        liked = self.call("pool_like", {"entry_id": "1", "user_id": "x"})
        self.assertTrue(liked["ok"])
        self.assertEqual(liked["action"], "like")
        self.assertEqual(liked["likes"], 1)
        duplicate = self.call("pool_like", {"entry_id": "1", "user_id": "x"})
        self.assertFalse(duplicate["ok"])
        unliked = self.call("pool_like", {"entry_id": "1", "user_id": "x", "action": "unlike"})
        self.assertTrue(unliked["ok"])
        self.assertEqual(unliked["likes"], 0)

    def test_like_unknown_entry(self) -> None:
        result = self.call("pool_like", {"entry_id": "9", "user_id": "x"})
        self.assertFalse(result["ok"])
        self.assertIn("没有编号", result["error"])

    def test_unlike_absent(self) -> None:
        self.call("pool_submit", {"user_id": "u1", "text": "a"})
        self.assertFalse(self.call("pool_like", {"entry_id": "1", "user_id": "x", "action": "unlike"})["ok"])

    def test_like_tool_missing_args(self) -> None:
        self.assertFalse(self.call("pool_like", {"entry_id": "1"})["ok"])

    def test_entry_detail(self) -> None:
        self.call("pool_submit", {"user_id": "u1", "text": "a"})
        self.call("pool_like", {"entry_id": "1", "user_id": "x"})
        result = self.call("pool_entry", {"entry_id": "1"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["likes"], 1)
        self.assertEqual(result["likers"], ["x"])
        self.assertIn("赞", result["reason"])

    def test_entry_unknown(self) -> None:
        self.assertFalse(self.call("pool_entry", {"entry_id": "9"})["ok"])

    def test_admin_requires_flag(self) -> None:
        denied = self.call("pool_admin", {"action": "rerank", "is_admin": False})
        self.assertFalse(denied["ok"])
        self.assertTrue(denied["denied"])

    def test_admin_actions(self) -> None:
        self.call("pool_submit", {"user_id": "u1", "text": "a"})
        self.assertTrue(self.call("pool_admin", {"action": "set_rarity", "entry_id": "1", "rarity": "SR", "is_admin": True})["ok"])
        self.assertTrue(self.call("pool_admin", {"action": "unlock", "entry_id": "1", "is_admin": True})["ok"])
        self.assertTrue(self.call("pool_admin", {"action": "rerank", "is_admin": True})["ok"])
        self.assertTrue(self.call("pool_admin", {"action": "ban", "user_id": "bad", "is_admin": True})["ok"])
        self.assertTrue(self.call("pool_admin", {"action": "unban", "user_id": "bad", "is_admin": True})["ok"])
        self.assertTrue(self.call("pool_admin", {"action": "delete", "entry_id": "1", "is_admin": True})["ok"])

    def test_admin_clear(self) -> None:
        self.call("pool_submit", {"user_id": "u1", "text": "a"})
        result = self.call("pool_admin", {"action": "clear", "is_admin": True})
        self.assertEqual(result["cleared"], 1)

    def test_admin_unknown_action(self) -> None:
        self.assertFalse(self.call("pool_admin", {"action": "nope", "is_admin": True})["ok"])

    def test_stats(self) -> None:
        self.call("pool_submit", {"user_id": "u1", "text": "a"})
        result = self.call("pool_stats", {})
        self.assertEqual(result["entries"], 1)

    def test_capabilities(self) -> None:
        result = self.call("pool_capabilities", {})
        self.assertEqual(result["status"], "partial")
        whats = [item["what"] for item in result["missing_parts"]]
        self.assertTrue(any("引用消息" in w for w in whats))
        self.assertTrue(any("贴表情" in w for w in whats))
        self.assertEqual(result["rarity_rules"]["SSR"], "前 5% 且点赞 ≥ 5")


# ---------------------------------------------------------------------------
# 注册与约束
# ---------------------------------------------------------------------------


class RegistrationTests(unittest.TestCase):
    def test_tools_registered(self) -> None:
        sh = plugin_test_support.activate(pool)
        self.assertEqual(
            sh.tool_names(),
            [
                "pool_admin",
                "pool_browse",
                "pool_capabilities",
                "pool_draw",
                "pool_draw_status",
                "pool_entry",
                "pool_like",
                "pool_stats",
                "pool_submit",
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
        source = (_PLUGIN_DIR / "main.py").read_bytes().decode("utf-8")
        for line in source.splitlines():
            if line.strip().startswith("except") and "pass" in line:
                self.fail(f"发现吞失败的 except：{line!r}")

    def test_missing_actions_not_in_catalog(self) -> None:
        """前两个动作是「宿主没有的能力」，不该出现在 CATALOG 里。"""
        for action in ("message.reply_context", "message.reaction_notice"):
            with self.subTest(action=action):
                self.assertNotIn(action, platform_api.CATALOG)

    def test_send_actions_are_in_catalog(self) -> None:
        for action in ("message.send_text", "message.send_image"):
            with self.subTest(action=action):
                self.assertIn(action, platform_api.CATALOG)


class ConfigTests(unittest.TestCase):
    def test_defaults(self) -> None:
        plugin = pool.QuotePoolPlugin(config={}, store_dir=Path(tempfile.gettempdir()) / "qp1")
        self.assertEqual(plugin.daily_free, 3)
        self.assertEqual(plugin.draw_price, 50)
        self.assertEqual(plugin.daily_submit_limit, 5)
        self.assertEqual(plugin.cooldown_hours, 24.0)

    def test_negative_clamped(self) -> None:
        plugin = pool.QuotePoolPlugin(
            config={"daily_free": -1, "draw_price": -1, "daily_submit_limit": -1, "cooldown_hours": -5},
            store_dir=Path(tempfile.gettempdir()) / "qp2",
        )
        self.assertEqual(plugin.daily_free, 0)
        self.assertEqual(plugin.draw_price, 0)
        self.assertEqual(plugin.daily_submit_limit, 0)
        self.assertEqual(plugin.cooldown_hours, 0.0)

    def test_bad_numbers(self) -> None:
        plugin = pool.QuotePoolPlugin(
            config={"daily_free": "abc", "draw_price": {}, "cooldown_hours": []},
            store_dir=Path(tempfile.gettempdir()) / "qp3",
        )
        self.assertEqual(plugin.daily_free, pool.DEFAULTS["daily_free"])
        self.assertEqual(plugin.cooldown_hours, pool.DEFAULTS["cooldown_hours"])

    def test_data_dir_states(self) -> None:
        self.assertEqual(pool.data_dir({}), _PLUGIN_DIR / "data")
        self.assertEqual(pool.data_dir({"data_dir": "var"}), _PLUGIN_DIR / "var")

    def test_toml_loads_nested_tables(self) -> None:
        """`plugin.toml` 里的 [config.rarity_weights] 等子表要能读到。"""
        config = pool._load_config()
        self.assertIn("rarity_weights", config)
        self.assertEqual(config["rarity_weights"]["SSR"], 3)
        self.assertEqual(config["rank_ratio"]["SSR"], 0.05)
        self.assertEqual(config["like_min"]["SSR"], 5)
        self.assertTrue(config["enabled"])
        self.assertEqual(config["daily_free"], 3)


if __name__ == "__main__":
    unittest.main()
