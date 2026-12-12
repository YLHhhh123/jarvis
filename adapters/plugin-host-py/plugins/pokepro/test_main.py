"""``pokepro`` 的测试。

覆盖：事件解析三层判定、语义属性、冷却（用户级/群级/只读查询）、权重抽取、
目标解析、禁言权限矩阵、cron 解析与触发判定、素材收集、统计、七个工具。

发戳走 ``RecordingClient``，**不发任何外部 HTTP**。
"""

from __future__ import annotations

import random
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

_PLUGIN_DIR = Path(__file__).resolve().parent
_HOST_ROOT = _PLUGIN_DIR.parent.parent
_SHARED = _PLUGIN_DIR.parent / "_shared"
for _p in (str(_HOST_ROOT), str(_PLUGIN_DIR), str(_SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import platform_api  # noqa: E402,F401 - 保留以便将来 CATALOG 补上戳动作时切换
import plugin_api  # noqa: E402
import plugin_test_support  # noqa: E402

pk = plugin_test_support.load_plugin_module(_PLUGIN_DIR)


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


def notice(**kw) -> dict:
    base = {
        "time": 1770684953,
        "self_id": 1000,
        "post_type": "notice",
        "notice_type": "notify",
        "sub_type": "poke",
        "user_id": 2000,
        "target_id": 1000,
        "group_id": 9000,
        "raw_info": [],
    }
    base.update(kw)
    return base


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeTransport:
    """假的发戳传输层。记下每次戳，并可在需要时抛异常。"""

    def __init__(self, supported=("qq.group_poke", "qq.friend_poke"), error: str = "") -> None:
        self.supported = set(supported)
        self.calls: list[dict] = []
        self.error = error

    def supports(self, action: str) -> bool:
        return action in self.supported

    def poke(self, *, group_id, user_id):
        self.calls.append({"group_id": group_id, "user_id": user_id})
        if self.error:
            raise RuntimeError(self.error)
        return None

    def actions(self) -> list[str]:
        return ["qq.group_poke" if c["group_id"] else "qq.friend_poke" for c in self.calls]

    def count(self, action: str) -> int:
        return self.actions().count(action)


class PokeCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="pokepro-")
        self.root = Path(self._tmp.name)
        self.plugin = pk.PokeproPlugin()
        self.plugin.state = pk.PokeState(self.root / "state.json").load()
        self.plugin.cfg.update(
            {
                "enabled": True,
                "on_poke": True,
                "poke_cd": 0,
                "group_poke_cd": 0,
                "follow_prob": 0.0,
                "poke_max_times": 5,
                "weight_antipoke": 0,
                "weight_llm": 0,
                "weight_face": 0,
                "weight_meme": 0,
                "weight_record": 0,
                "weight_ban": 0,
                "weight_command": 0,
            }
        )
        self.clock = FakeClock()
        self.plugin.clock = self.clock
        self.plugin.cooldown = pk.Cooldown(user_cd=0, group_cd=0, clock=self.clock)
        self.plugin._rng = random.Random(20261212)
        # 默认不带任何能力：与「宿主没注入传输层」一致
        self.transport = FakeTransport(supported=())
        self.plugin.sender.set_transport(self.transport)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def use_transport(self, **kw) -> FakeTransport:
        transport = FakeTransport(**kw)
        self.plugin.sender.set_transport(transport)
        return transport

    def set_weight(self, module: str, weight: int) -> None:
        self.plugin.cfg[f"weight_{module}"] = weight


# ---------------------------------------------------------------------------
# 事件解析
# ---------------------------------------------------------------------------


class PokeEventTest(unittest.TestCase):
    def test_full_notice_parses(self) -> None:
        event = pk.PokeEvent.from_dict(notice())
        self.assertIsNotNone(event)
        self.assertEqual(event.user_id, 2000)
        self.assertEqual(event.target_id, 1000)
        self.assertEqual(event.group_id, 9000)

    def test_three_layer_gate(self) -> None:
        """三层判定一条不减：post_type → notice_type → sub_type。"""
        self.assertIsNone(pk.PokeEvent.from_dict(notice(post_type="message")))
        self.assertIsNone(pk.PokeEvent.from_dict(notice(notice_type="group_upload")))
        self.assertIsNone(pk.PokeEvent.from_dict(notice(sub_type="shake")))
        self.assertIsNotNone(pk.PokeEvent.from_dict(notice()))

    def test_non_mapping(self) -> None:
        for bad in (None, "x", [], 3):
            with self.subTest(bad=bad):
                self.assertIsNone(pk.PokeEvent.from_dict(bad))

    def test_group_id_absent_is_private(self) -> None:
        raw = notice()
        del raw["group_id"]
        event = pk.PokeEvent.from_dict(raw)
        self.assertIsNotNone(event)
        self.assertIsNone(event.group_id)
        self.assertTrue(event.is_private_poke)
        self.assertFalse(event.is_group_poke)

    def test_semantic_flags(self) -> None:
        event = pk.PokeEvent.from_dict(notice(self_id=1000, target_id=1000, user_id=2000))
        self.assertTrue(event.is_self_poked)
        self.assertFalse(event.is_self_send)

        own = pk.PokeEvent.from_dict(notice(self_id=1000, target_id=2000, user_id=1000))
        self.assertTrue(own.is_self_send)
        self.assertFalse(own.is_self_poked)

    def test_garbage_ids_do_not_crash(self) -> None:
        raw = notice()
        raw["user_id"] = "abc"
        self.assertIsNone(pk.PokeEvent.from_dict(raw))


# ---------------------------------------------------------------------------
# 冷却
# ---------------------------------------------------------------------------


class CooldownTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()

    def test_user_cooldown_blocks_then_allows(self) -> None:
        cd = pk.Cooldown(user_cd=5, group_cd=0, clock=self.clock)
        self.assertTrue(cd.allow(9000, 2000))
        self.clock.advance(1)
        self.assertFalse(cd.allow(9000, 2000))
        self.clock.advance(5)
        self.assertTrue(cd.allow(9000, 2000))

    def test_group_cooldown_blocks_across_users(self) -> None:
        cd = pk.Cooldown(user_cd=0, group_cd=10, clock=self.clock)
        self.assertTrue(cd.allow(9000, 1))
        self.clock.advance(1)
        self.assertFalse(cd.allow(9000, 2), "群级冷却对同群所有人都生效")
        self.clock.advance(10)
        self.assertTrue(cd.allow(9000, 2))

    def test_private_poke_ignores_group_cooldown(self) -> None:
        cd = pk.Cooldown(user_cd=0, group_cd=10, clock=self.clock)
        self.assertTrue(cd.allow(None, 1))
        self.clock.advance(1)
        self.assertTrue(cd.allow(None, 1), "私聊没有群，群级冷却不适用")

    def test_remaining_is_readonly(self) -> None:
        """查冷却剩多久不能把冷却重置掉。"""
        cd = pk.Cooldown(user_cd=10, group_cd=0, clock=self.clock)
        cd.allow(9000, 1)
        self.clock.advance(2)
        self.assertAlmostEqual(cd.remaining(9000, 1), 8.0)
        self.assertAlmostEqual(cd.remaining(9000, 1), 8.0, msg="第二次查询结果不变")

    def test_remaining_takes_max_of_user_and_group(self) -> None:
        cd = pk.Cooldown(user_cd=5, group_cd=20, clock=self.clock)
        cd.allow(9000, 1)
        self.clock.advance(1)
        self.assertAlmostEqual(cd.remaining(9000, 1), 19.0)

    def test_reset(self) -> None:
        cd = pk.Cooldown(user_cd=10, group_cd=10, clock=self.clock)
        cd.allow(9000, 1)
        self.assertGreater(cd.remaining(9000, 1), 0)
        cd.reset(9000, 1, include_group=True)
        self.assertEqual(cd.remaining(9000, 1), 0.0)
        self.assertTrue(cd.allow(9000, 1), "清掉冷却后能再戳")

    def test_reset_user_only_keeps_group_cooldown(self) -> None:
        cd = pk.Cooldown(user_cd=10, group_cd=10, clock=self.clock)
        cd.allow(9000, 1)
        cd.reset(9000, 1)
        self.assertAlmostEqual(cd.remaining(9000, 1), 10.0, msg="include_group=False 时群冷却保留")


# ---------------------------------------------------------------------------
# 权重
# ---------------------------------------------------------------------------


class WeightTest(unittest.TestCase):
    def test_pool_drops_zero_and_negative(self) -> None:
        weights = {m: 0 for m in pk.MODELS}
        weights["antipoke"] = 5
        weights["llm"] = -1
        models, values = pk.build_pool(weights)
        self.assertEqual(models, ("antipoke",))
        self.assertEqual(values, (5,))

    def test_empty_pool(self) -> None:
        weights = {m: 0 for m in pk.MODELS}
        self.assertEqual(pk.build_pool(weights), ((), ()))
        self.assertEqual(pk.pick_module(weights), "")

    def test_pick_respects_weights(self) -> None:
        weights = {m: 0 for m in pk.MODELS}
        weights["antipoke"] = 1000
        weights["ban"] = 1
        rng = random.Random(7)
        picked = [pk.pick_module(weights, rng=rng) for _ in range(50)]
        self.assertEqual(set(picked), {"antipoke"}, "1/1001 的概率不该在这 50 次里出现")

    def test_weight_map_reads_flat_config(self) -> None:
        cfg = {f"weight_{m}": i for i, m in enumerate(pk.MODELS)}
        self.assertEqual(pk.weight_map(cfg)["antipoke"], 0)
        self.assertEqual(pk.weight_map(cfg)["command"], 6)

    def test_weight_map_missing_keys_default_zero(self) -> None:
        self.assertEqual(pk.weight_map({}), {m: 0 for m in pk.MODELS})


# ---------------------------------------------------------------------------
# 目标解析
# ---------------------------------------------------------------------------


class TargetTest(unittest.TestCase):
    def test_at_segments(self) -> None:
        self.assertEqual(pk.parse_targets(["12345", "67890"]), ["12345", "67890"])

    def test_inline_at_text(self) -> None:
        self.assertEqual(pk.parse_targets([], "戳 @12345 和 @67890"), ["12345", "67890"])

    def test_excludes_self(self) -> None:
        self.assertEqual(pk.parse_targets(["12345", "999"], self_id="999"), ["12345"])

    def test_dedup_preserves_order(self) -> None:
        self.assertEqual(pk.parse_targets(["2", "1", "2"], "@1"), ["2", "1"])

    def test_non_digit_ignored(self) -> None:
        self.assertEqual(pk.parse_targets(["abc", "", None]), [])

    def test_schedule_targets(self) -> None:
        out = pk.parse_schedule_targets(["9000:2000", "bad", "1:2", ":3", "4:"])
        self.assertEqual(out, [("9000", "2000"), ("1", "2")])

    def test_schedule_targets_accepts_string(self) -> None:
        self.assertEqual(pk.parse_schedule_targets("9000:2000"), [("9000", "2000")])

    def test_normalize_times(self) -> None:
        self.assertEqual(pk.normalize_times(3, maximum=5), 3)
        self.assertEqual(pk.normalize_times(99, maximum=5), 5)
        self.assertEqual(pk.normalize_times(0, maximum=5), 1)
        self.assertEqual(pk.normalize_times("abc", maximum=5), 1)
        self.assertEqual(pk.normalize_times(None, maximum=5), 1)


# ---------------------------------------------------------------------------
# 禁言权限
# ---------------------------------------------------------------------------


class BanPermissionTest(unittest.TestCase):
    def test_full_matrix(self) -> None:
        cases = [
            ("member", "member", False, "Bot不是群管理员"),
            ("member", "admin", False, "Bot不是群管理员"),
            ("member", "owner", False, "Bot不是群管理员"),
            ("admin", "member", True, ""),
            ("admin", "admin", False, "无法禁言管理员"),
            ("admin", "owner", False, "目标用户是群主"),
            ("owner", "member", True, ""),
            ("owner", "admin", True, ""),
            ("owner", "owner", False, "目标用户是群主"),
        ]
        for bot, target, expected, fragment in cases:
            with self.subTest(bot=bot, target=target):
                can, reason = pk.check_ban_permission(bot, target)
                self.assertEqual(can, expected)
                if fragment:
                    self.assertIn(fragment, reason)

    def test_unknown_role_treated_as_member(self) -> None:
        can, _ = pk.check_ban_permission("weird", "member")
        self.assertFalse(can)

    def test_ban_seconds_jitter(self) -> None:
        rng = random.Random(1)
        values = {pk.ban_seconds(60, 10, rng=rng) for _ in range(50)}
        self.assertTrue(all(50 <= v <= 70 for v in values), values)

    def test_ban_seconds_clamped_to_zero(self) -> None:
        rng = random.Random(1)
        self.assertGreaterEqual(min(pk.ban_seconds(5, 100, rng=rng) for _ in range(30)), 0)

    def test_ban_seconds_no_delta(self) -> None:
        self.assertEqual(pk.ban_seconds(60, 0), 60)


# ---------------------------------------------------------------------------
# cron
# ---------------------------------------------------------------------------


class CronTest(unittest.TestCase):
    def test_parse_basic(self) -> None:
        parsed = pk.parse_cron("0 12 * * *")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["minute"], {0})
        self.assertEqual(parsed["hour"], {12})
        self.assertEqual(len(parsed["dom"]), 31)

    def test_parse_step_range_list(self) -> None:
        parsed = pk.parse_cron("*/15 9-17 1,15 * 1-5")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["minute"], {0, 15, 30, 45})
        self.assertEqual(parsed["hour"], set(range(9, 18)))
        self.assertEqual(parsed["dom"], {1, 15})
        self.assertEqual(parsed["dow"], {1, 2, 3, 4, 5})

    def test_parse_rejects_garbage(self) -> None:
        for bad in ("", "* * * *", "* * * * * *", "60 * * * *", "*/0 * * * *",
                    "* 24 * * *", "5-1 * * * *", "a * * * *", "1,,2 * * * *"):
            with self.subTest(bad=bad):
                self.assertIsNone(pk.parse_cron(bad))

    def test_matches_weekday(self) -> None:
        parsed = pk.parse_cron("0 12 * * 0")
        sunday = datetime(2026, 12, 13, 12, 0)   # 2026-12-13 是周日
        monday = datetime(2026, 12, 14, 12, 0)
        self.assertTrue(pk.cron_matches(parsed, sunday))
        self.assertFalse(pk.cron_matches(parsed, monday))

    def test_should_fire_happy_path(self) -> None:
        fire, why = pk.should_fire("0 12 * * *", last_fired_at=0.0, now=datetime(2026, 12, 12, 12, 0))
        self.assertTrue(fire, why)

    def test_should_fire_bad_cron_reports_why(self) -> None:
        fire, why = pk.should_fire("bad", last_fired_at=0.0, now=datetime(2026, 12, 12, 12, 0))
        self.assertFalse(fire)
        self.assertIn("cron 表达式非法", why)

    def test_should_fire_not_matching_minute(self) -> None:
        fire, why = pk.should_fire("0 12 * * *", last_fired_at=0.0, now=datetime(2026, 12, 12, 12, 1))
        self.assertFalse(fire)
        self.assertIn("不匹配", why)

    def test_should_fire_same_minute_not_twice(self) -> None:
        """内核 cron 可能一分钟调两次（重启 / 双实例），不能戳两次。"""
        moment = datetime(2026, 12, 12, 12, 0, 30)
        first, _ = pk.should_fire("0 12 * * *", last_fired_at=0.0, now=moment)
        self.assertTrue(first)
        fire, why = pk.should_fire(
            "0 12 * * *", last_fired_at=moment.timestamp(), now=datetime(2026, 12, 12, 12, 0, 50)
        )
        self.assertFalse(fire)
        self.assertIn("已经触发过", why)

    def test_should_fire_next_minute_after_fire(self) -> None:
        moment = datetime(2026, 12, 12, 12, 0)
        fire, _ = pk.should_fire("*/1 * * * *", last_fired_at=moment.timestamp(), now=datetime(2026, 12, 12, 12, 1))
        self.assertTrue(fire)


# ---------------------------------------------------------------------------
# 素材
# ---------------------------------------------------------------------------


class AssetTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="pokepro-assets-")
        self.base = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_collect_from_dir(self) -> None:
        (self.base / "meme.png").write_bytes(b"x")
        (self.base / "readme.txt").write_bytes(b"x")
        found, skipped = pk.collect_images(["."], base=self.base)
        self.assertEqual([p.name for p in found], ["meme.png"])
        self.assertTrue(any("不支持" in s for s in skipped))

    def test_missing_path_reported_not_raised(self) -> None:
        found, skipped = pk.collect_images(["nope.png"], base=self.base)
        self.assertEqual(found, [])
        self.assertTrue(any("不存在" in s for s in skipped))

    def test_dedup(self) -> None:
        (self.base / "a.png").write_bytes(b"x")
        found, _ = pk.collect_images(["a.png", "./a.png"], base=self.base)
        self.assertEqual(len(found), 1)

    def test_resolve_asset_absolute(self) -> None:
        self.assertEqual(pk.resolve_asset(str(self.base / "x.png"), base=self.base), self.base / "x.png")

    def test_resolve_asset_empty(self) -> None:
        self.assertIsNone(pk.resolve_asset("", base=self.base))


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------


class StatsTest(unittest.TestCase):
    def test_counts(self) -> None:
        stats = pk.Stats()
        stats.record(module="antipoke", target="1", sender="2", now=100)
        stats.record(module="antipoke", target="1", sender="3", now=101)
        out = stats.to_dict()
        self.assertEqual(out["total"], 2)
        self.assertEqual(out["by_module"], {"antipoke": 2})
        self.assertEqual(out["by_target"], {"1": 2})
        self.assertEqual(out["last_at"], 101)

    def test_top_sorted(self) -> None:
        stats = pk.Stats()
        for item in ("a", "b", "b", "c", "c", "c"):
            stats.record(module="", target=item, sender="")
        top = stats.top(stats.to_dict()["by_target"], 2)
        self.assertEqual(top, [("c", 3), ("b", 2)])

    def test_roundtrip(self) -> None:
        stats = pk.Stats()
        stats.record(module="llm", target="1", sender="2", now=5)
        again = pk.Stats().load(stats.to_dict())
        self.assertEqual(again.to_dict()["by_module"], {"llm": 1})

    def test_load_skips_garbage(self) -> None:
        again = pk.Stats().load({"total": "x", "by_module": {"a": "y", "b": 2}})
        self.assertEqual(again.total, 0)
        self.assertEqual(again.by_module, {"b": 2})


# ---------------------------------------------------------------------------
# 响应决策
# ---------------------------------------------------------------------------


class RespondTest(PokeCase):
    def test_disabled(self) -> None:
        self.plugin.cfg["enabled"] = False
        out = self.plugin.respond_to_poke(pk.PokeEvent.from_dict(notice()))
        self.assertFalse(out["respond"])

    def test_on_poke_off(self) -> None:
        self.plugin.cfg["on_poke"] = False
        out = self.plugin.respond_to_poke(pk.PokeEvent.from_dict(notice()))
        self.assertFalse(out["respond"])
        self.assertIn("on_poke", out["reason"])

    def test_empty_pool_disables(self) -> None:
        out = self.plugin.respond_to_poke(pk.PokeEvent.from_dict(notice()))
        self.assertFalse(out["respond"])
        self.assertIn("权重均为 0", out["reason"])

    def test_self_send_ignored(self) -> None:
        self.set_weight("antipoke", 10)
        out = self.plugin.respond_to_poke(pk.PokeEvent.from_dict(notice(user_id=1000, self_id=1000)))
        self.assertFalse(out["respond"])
        self.assertIn("自己发出的戳", out["reason"])

    def test_cooldown_blocks(self) -> None:
        self.set_weight("antipoke", 10)
        self.plugin.cooldown = pk.Cooldown(user_cd=10, group_cd=0, clock=self.clock)
        event = pk.PokeEvent.from_dict(notice())
        self.assertTrue(self.plugin.respond_to_poke(event)["respond"])
        self.clock.advance(1)
        out = self.plugin.respond_to_poke(event)
        self.assertFalse(out["respond"])
        self.assertIn("冷却", out["reason"])

    def test_picks_module_when_poked(self) -> None:
        self.set_weight("ban", 10)
        out = self.plugin.respond_to_poke(pk.PokeEvent.from_dict(notice()))
        self.assertTrue(out["respond"])
        self.assertEqual(out["module"], "ban")

    def test_follow_poke_when_other_target(self) -> None:
        self.set_weight("antipoke", 10)
        self.plugin.cfg["follow_prob"] = 1.0
        out = self.plugin.respond_to_poke(
            pk.PokeEvent.from_dict(notice(user_id=2000, target_id=3000, self_id=1000))
        )
        self.assertTrue(out["respond"])
        self.assertTrue(out["follow"])
        self.assertEqual(out["target"], "3000")

    def test_no_follow_below_prob(self) -> None:
        self.set_weight("antipoke", 10)
        self.plugin.cfg["follow_prob"] = 0.0
        out = self.plugin.respond_to_poke(
            pk.PokeEvent.from_dict(notice(user_id=2000, target_id=3000, self_id=1000))
        )
        self.assertFalse(out["respond"])


# ---------------------------------------------------------------------------
# 工具：发戳
# ---------------------------------------------------------------------------


class SendToolTest(PokeCase):
    def test_no_target(self) -> None:
        out = call(self.plugin, "tool_send", {"user_ids": []})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "no_target")

    def test_missing_capability_reports_action(self) -> None:
        """没有传输层 / 平台目录里没这个动作 → 如实报缺什么，不假装成功。"""
        out = call(self.plugin, "tool_send", {"user_ids": ["123"], "group_id": "9000"})
        self.assertTrue(out["ok"])
        self.assertEqual(out["delivered"], 0)
        self.assertIn("qq.group_poke", out["missing_actions"])
        self.assertIn("qq.group_poke", out["message"])

    def test_delivers_with_group_poke(self) -> None:
        transport = self.use_transport()
        out = call(
            self.plugin,
            "tool_send",
            {"user_ids": ["123", "456"], "times": 2, "group_id": "9000", "sender_id": "1"},
        )
        self.assertEqual(out["delivered"], 4, out)
        self.assertTrue(out["delivered_all"])
        self.assertEqual(transport.count("qq.group_poke"), 4)

    def test_private_uses_friend_poke(self) -> None:
        transport = self.use_transport()
        out = call(self.plugin, "tool_send", {"user_ids": ["123"]})
        self.assertTrue(out["delivered_all"], out)
        self.assertEqual(transport.count("qq.friend_poke"), 1)
        self.assertEqual(transport.count("qq.group_poke"), 0)

    def test_times_clamped(self) -> None:
        self.plugin.cfg["poke_max_times"] = 2
        transport = self.use_transport()
        out = call(self.plugin, "tool_send", {"user_ids": ["1"], "times": 99, "group_id": "9"})
        self.assertEqual(out["times"], 2)
        self.assertEqual(transport.count("qq.group_poke"), 2)

    def test_bad_id_reported_per_target(self) -> None:
        self.use_transport()
        out = call(self.plugin, "tool_send", {"user_ids": ["abc"], "group_id": "9"})
        self.assertEqual(out["delivered"], 0)
        self.assertIn("纯数字", out["results"][0]["note"])

    def test_transport_error_does_not_crash(self) -> None:
        self.use_transport(error="连接断了")
        out = call(self.plugin, "tool_send", {"user_ids": ["123"], "group_id": "9"})
        self.assertEqual(out["delivered"], 0)
        self.assertIn("连接断了", out["results"][0]["note"])

    def test_stats_recorded(self) -> None:
        self.use_transport()
        call(self.plugin, "tool_send", {"user_ids": ["123"], "group_id": "9", "sender_id": "7"})
        stats = self.plugin.state.stats.to_dict()
        self.assertEqual(stats["by_target"], {"123": 1})
        self.assertEqual(stats["by_sender"], {"7": 1})

    def test_disabled(self) -> None:
        self.plugin.cfg["enabled"] = False
        out = call(self.plugin, "tool_send", {"user_ids": ["1"]})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "disabled")


# ---------------------------------------------------------------------------
# 工具：响应事件
# ---------------------------------------------------------------------------


class RespondToolTest(PokeCase):
    def test_rejects_non_poke(self) -> None:
        out = call(self.plugin, "tool_respond", {"notice": notice(sub_type="shake")})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "not_poke")

    def test_no_answer_when_pool_empty(self) -> None:
        out = call(self.plugin, "tool_respond", {"notice": notice()})
        self.assertTrue(out["ok"])
        self.assertEqual(out["action"], "none")

    def test_follow_poke_sends(self) -> None:
        self.set_weight("antipoke", 10)
        self.plugin.cfg["follow_prob"] = 1.0
        transport = self.use_transport()
        out = call(
            self.plugin,
            "tool_respond",
            {"notice": notice(user_id=2000, target_id=3000)},
        )
        self.assertEqual(out["action"], "follow_poke")
        self.assertTrue(out["delivered"], out)
        self.assertEqual(transport.calls[0]["user_id"], "3000")

    def test_antipoke_module_sends_back(self) -> None:
        self.set_weight("antipoke", 10)
        transport = self.use_transport()
        out = call(self.plugin, "tool_respond", {"notice": notice()})
        self.assertEqual(out["module"], "antipoke")
        self.assertTrue(out["delivered"], out)
        self.assertGreaterEqual(transport.count("qq.group_poke"), 1)

    def test_llm_module_hands_off_prompt(self) -> None:
        self.set_weight("llm", 10)
        self.plugin.cfg["llm_template"] = "（{username} 戳了你）"
        out = call(self.plugin, "tool_respond", {"notice": notice()})
        self.assertEqual(out["module"], "llm")
        self.assertIn("2000", out["prompt"])
        self.assertEqual(out["reason"], "handoff_to_llm")

    def test_llm_empty_template(self) -> None:
        self.set_weight("llm", 10)
        self.plugin.cfg["llm_template"] = ""
        out = call(self.plugin, "tool_respond", {"notice": notice()})
        self.assertEqual(out["reason"], "no_template")

    def test_face_module(self) -> None:
        self.set_weight("face", 10)
        self.plugin.cfg["face_pool"] = [14]
        out = call(self.plugin, "tool_respond", {"notice": notice()})
        self.assertEqual(out["module"], "face")
        self.assertEqual(out["face_id"], 14)
        self.assertEqual(out["reason"], "platform_capability_missing")

    def test_face_empty_pool(self) -> None:
        self.set_weight("face", 10)
        self.plugin.cfg["face_pool"] = []
        out = call(self.plugin, "tool_respond", {"notice": notice()})
        self.assertEqual(out["reason"], "no_asset")

    def test_meme_module_with_asset(self) -> None:
        self.set_weight("meme", 10)
        image = self.root / "poke.png"
        image.write_bytes(b"x")
        self.plugin.cfg["meme_pool"] = [str(image)]
        out = call(self.plugin, "tool_respond", {"notice": notice()})
        self.assertEqual(out["module"], "meme")
        self.assertEqual(out["path"], str(image))
        self.assertEqual(out["reason"], "platform_capability_missing")

    def test_meme_empty_pool(self) -> None:
        self.set_weight("meme", 10)
        self.plugin.cfg["meme_pool"] = []
        self.plugin.cfg["meme_paths"] = []
        out = call(self.plugin, "tool_respond", {"notice": notice()})
        self.assertEqual(out["reason"], "no_asset")

    def test_record_module(self) -> None:
        self.set_weight("record", 10)
        audio = self.root / "a.silk"
        audio.write_bytes(b"x")
        self.plugin.cfg["record_pool"] = [str(audio)]
        out = call(self.plugin, "tool_respond", {"notice": notice()})
        self.assertEqual(out["module"], "record")
        self.assertEqual(out["path"], str(audio))

    def test_ban_module_reports_needed_lookup(self) -> None:
        self.set_weight("ban", 10)
        out = call(self.plugin, "tool_respond", {"notice": notice()})
        self.assertEqual(out["module"], "ban")
        self.assertEqual(out["reason"], "needs_role_lookup")
        self.assertGreaterEqual(out["seconds"], 0)

    def test_command_module_suggests(self) -> None:
        self.set_weight("command", 10)
        self.plugin.cfg["command_pool"] = ["盒"]
        out = call(self.plugin, "tool_respond", {"notice": notice()})
        self.assertEqual(out["module"], "command")
        self.assertEqual(out["suggested_command"], "盒")
        self.assertEqual(out["reason"], "no_event_queue")


# ---------------------------------------------------------------------------
# 工具：定时
# ---------------------------------------------------------------------------


class ScheduleToolTest(PokeCase):
    def test_disabled(self) -> None:
        out = call(self.plugin, "tool_schedule_tick", {})
        self.assertTrue(out["ok"])
        self.assertFalse(out["fired"])
        self.assertIn("schedule_enabled", out["message"])

    def test_fires_at_matching_minute(self) -> None:
        self.plugin.cfg["schedule_enabled"] = True
        self.plugin.cfg["schedule_cron"] = "0 12 * * *"
        self.plugin.cfg["schedule_targets"] = ["9000:2000"]
        transport = self.use_transport()
        out = call(self.plugin, "tool_schedule_tick", {"now": "2026-12-12T12:00:00"})
        self.assertTrue(out["fired"], out)
        self.assertEqual(out["delivered"], 1)
        self.assertEqual(transport.calls[0]["group_id"], "9000")

    def test_no_double_fire_same_minute(self) -> None:
        self.plugin.cfg["schedule_enabled"] = True
        self.plugin.cfg["schedule_cron"] = "0 12 * * *"
        self.plugin.cfg["schedule_targets"] = ["9000:2000"]
        transport = self.use_transport()
        call(self.plugin, "tool_schedule_tick", {"now": "2026-12-12T12:00:00"})
        second = call(self.plugin, "tool_schedule_tick", {"now": "2026-12-12T12:00:30"})
        self.assertFalse(second["fired"])
        self.assertIn("已经触发过", second["message"])
        self.assertEqual(transport.count("qq.group_poke"), 1)

    def test_no_target(self) -> None:
        self.plugin.cfg["schedule_enabled"] = True
        self.plugin.cfg["schedule_cron"] = "0 12 * * *"
        self.plugin.cfg["schedule_targets"] = []
        out = call(self.plugin, "tool_schedule_tick", {"now": "2026-12-12T12:00:00"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "no_target")

    def test_bad_cron(self) -> None:
        self.plugin.cfg["schedule_enabled"] = True
        self.plugin.cfg["schedule_cron"] = "bad"
        out = call(self.plugin, "tool_schedule_tick", {"now": "2026-12-12T12:00:00"})
        self.assertFalse(out["fired"])
        self.assertIn("非法", out["message"])

    def test_bad_time(self) -> None:
        self.plugin.cfg["schedule_enabled"] = True
        out = call(self.plugin, "tool_schedule_tick", {"now": "not-a-time"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "bad_time")

    def test_missing_platform_still_marks_fired(self) -> None:
        """缺平台能力也要落盘触发时刻，否则每分钟重试刷日志、接上平台后补一整天。"""
        self.use_transport(supported=())
        self.plugin.cfg["schedule_enabled"] = True
        self.plugin.cfg["schedule_cron"] = "0 12 * * *"
        self.plugin.cfg["schedule_targets"] = ["9000:2000"]
        out = call(self.plugin, "tool_schedule_tick", {"now": "2026-12-12T12:00:00"})
        self.assertTrue(out["fired"])
        self.assertEqual(out["delivered"], 0)
        self.assertGreater(self.plugin.state.schedule_last_fired_at, 0)


# ---------------------------------------------------------------------------
# 工具：设置 / 统计 / 冷却 / 权限
# ---------------------------------------------------------------------------


class SettingsToolTest(PokeCase):
    def test_reports_degradations(self) -> None:
        self.use_transport(supported=())
        out = call(self.plugin, "tool_settings", {})
        self.assertTrue(out["ok"])
        self.assertFalse(out["can_poke_group"])
        self.assertFalse(out["can_poke_friend"])
        self.assertFalse(out["event_entry_supported"])
        self.assertFalse(out["command_module_supported"])
        self.assertFalse(out["scheduler_supported"])

    def test_reports_capability_when_transport_present(self) -> None:
        self.use_transport()
        out = call(self.plugin, "tool_settings", {})
        self.assertTrue(out["can_poke_group"])
        self.assertTrue(out["can_poke_friend"])
        self.assertFalse(out["notes"] and any("未注入" in n for n in out["notes"]))

    def test_warns_empty_pool(self) -> None:
        out = call(self.plugin, "tool_settings", {})
        self.assertTrue(any("权重为 0" in n for n in out["notes"]))

    def test_asset_counts(self) -> None:
        image = self.root / "a.png"
        image.write_bytes(b"x")
        self.plugin.cfg["meme_pool"] = [str(image)]
        out = call(self.plugin, "tool_settings", {})
        self.assertEqual(out["assets"]["memes"], 1)

    def test_cron_validity(self) -> None:
        self.plugin.cfg["schedule_cron"] = "bad"
        out = call(self.plugin, "tool_settings", {})
        self.assertFalse(out["schedule"]["cron_valid"])


class MiscToolTest(PokeCase):
    def test_stats_tool(self) -> None:
        self.plugin.state.stats.record(module="llm", target="1", sender="2", now=100)
        out = call(self.plugin, "tool_stats", {"limit": 3})
        self.assertEqual(out["total"], 1)
        self.assertEqual(out["top_modules"], [("llm", 1)])

    def test_stats_empty(self) -> None:
        out = call(self.plugin, "tool_stats", {})
        self.assertEqual(out["total"], 0)
        self.assertIn("0", out["message"])

    def test_cooldown_query(self) -> None:
        self.plugin.cooldown = pk.Cooldown(user_cd=10, group_cd=0, clock=self.clock)
        self.plugin.cooldown.allow(9000, 1)
        self.clock.advance(2)
        out = call(self.plugin, "tool_cooldown", {"user_id": "1", "group_id": "9000"})
        self.assertAlmostEqual(out["remaining"], 8.0)

    def test_cooldown_reset(self) -> None:
        self.plugin.cooldown = pk.Cooldown(user_cd=10, group_cd=10, clock=self.clock)
        self.plugin.cooldown.allow(9000, 1)
        out = call(self.plugin, "tool_cooldown", {"user_id": "1", "group_id": "9000", "reset": True})
        self.assertTrue(out["reset"])
        self.assertEqual(self.plugin.cooldown.remaining(9000, 1), 0.0)

    def test_cooldown_bad_id(self) -> None:
        out = call(self.plugin, "tool_cooldown", {"user_id": "abc"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "bad_id")

    def test_ban_check_tool(self) -> None:
        out = call(self.plugin, "tool_ban_check", {"bot_role": "admin", "target_role": "member"})
        self.assertTrue(out["can_ban"])
        self.assertGreater(out["seconds"], 0)

    def test_ban_check_denied(self) -> None:
        out = call(self.plugin, "tool_ban_check", {"bot_role": "member", "target_role": "member"})
        self.assertFalse(out["can_ban"])
        self.assertEqual(out["seconds"], 0)


# ---------------------------------------------------------------------------
# 持久化 / 注册
# ---------------------------------------------------------------------------


class StateTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="pokepro-state-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_roundtrip(self) -> None:
        path = self.root / "state.json"
        state = pk.PokeState(path).load()
        state.stats.record(module="llm", target="1", sender="2", now=5)
        state.schedule_last_fired_at = 123.0
        state.save()
        again = pk.PokeState(path).load()
        self.assertEqual(again.stats.total, 1)
        self.assertEqual(again.schedule_last_fired_at, 123.0)

    def test_corrupt_degrades(self) -> None:
        path = self.root / "state.json"
        path.write_bytes(b"{not json")
        state = pk.PokeState(path).load()
        self.assertIn("读不出来", state.load_error)
        self.assertEqual(state.stats.total, 0)

    def test_missing_file_is_clean(self) -> None:
        state = pk.PokeState(self.root / "nope.json").load()
        self.assertEqual(state.load_error, "")
        self.assertEqual(state.schedule_last_fired_at, 0.0)


class RegistrationTest(unittest.TestCase):
    def test_registered(self) -> None:
        registry = plugin_api.default_registry()
        self.assertIn("pokepro", registry.plugins)
        expected = {
            "poke_send",
            "poke_respond",
            "poke_schedule_tick",
            "poke_settings",
            "poke_stats",
            "poke_cooldown",
            "poke_ban_check",
        }
        self.assertTrue(expected.issubset(set(registry.tools)))
        self.assertEqual(registry.plugins["pokepro"].capabilities, frozenset({"tools"}))

    def test_tools_documented(self) -> None:
        registry = plugin_api.default_registry()
        for name, record in registry.tools.items():
            if record.plugin_id != "pokepro":
                continue
            with self.subTest(tool=name):
                self.assertTrue(record.description)
                self.assertEqual(record.schema.get("type"), "object")


if __name__ == "__main__":
    unittest.main()
