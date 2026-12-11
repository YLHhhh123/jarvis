"""model-switch 的单元测试。

覆盖：时段窗口解析（含坏配置）、is_peak 边界（左闭右开）、规则解析（三种形态）、
pick_target 的分组语义、decide 的完整决策、钩子只处理 decide、announce 可选、
工具、注册结果。
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

import plugin_api  # noqa: E402


def _load_main():
    name = f"port_{HERE.name.replace('-', '_')}_main"
    spec = importlib.util.spec_from_file_location(name, HERE / "main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with plugin_api.use_registry(plugin_api.Registry()):
        spec.loader.exec_module(module)
    return module


ms = _load_main()

BJ = timezone(timedelta(hours=8), "Asia/Shanghai")


def bj(hour: int, minute: int = 0) -> datetime:
    """造一个北京时间，便于读。"""
    return datetime(2026, 1, 2, hour, minute, tzinfo=BJ)


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


class HookCtx:
    def __init__(self, hook: str, payload: dict) -> None:
        self.hook = hook
        self.payload = payload

    def get(self, key, default=None):
        return self.payload.get(key, default)


class ParseWindowTest(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(ms.parse_window("09:00-12:00"), (time(9, 0), time(12, 0)))

    def test_with_spaces(self):
        self.assertEqual(ms.parse_window(" 14:30 - 18:45 "), (time(14, 30), time(18, 45)))

    def test_bad_formats(self):
        for spec in ("", "900-1200", "09:00", "abc-def", "09:xx-12:00", "-"):
            with self.subTest(spec=spec):
                self.assertIsNone(ms.parse_window(spec))


class IsPeakTest(unittest.TestCase):
    WIN = ((time(9, 0), time(12, 0)), (time(14, 0), time(18, 0)))

    def test_inside(self):
        for hour, minute in ((9, 0), (10, 30), (11, 59), (14, 0), (17, 59)):
            with self.subTest(hour=hour, minute=minute):
                self.assertTrue(ms.is_peak(self.WIN, now=bj(hour, minute)))

    def test_outside(self):
        for hour, minute in ((0, 0), (8, 59), (12, 0), (13, 59), (18, 0), (23, 59)):
            with self.subTest(hour=hour, minute=minute):
                self.assertFalse(ms.is_peak(self.WIN, now=bj(hour, minute)))

    def test_left_closed_right_open(self):
        """与原插件 `start <= x < end` 一致：12:00 不算高峰，9:00 算。"""
        self.assertTrue(ms.is_peak(self.WIN, now=bj(9, 0)))
        self.assertFalse(ms.is_peak(self.WIN, now=bj(12, 0)))

    def test_empty_windows(self):
        self.assertFalse(ms.is_peak((), now=bj(10, 0)))


class ParseRulesTest(unittest.TestCase):
    def test_dict_form(self):
        """原插件 `provider_switch_rules` 的 template_list 形态。"""
        rules = ms.parse_rules(
            [
                {"deepseek_provider_id": "pro", "peak_provider_id": "flash"},
                {"deepseek_provider_id": "a", "peak_provider_id": ""},
            ]
        )
        self.assertEqual(rules, [("pro", "flash")])

    def test_equals_form(self):
        self.assertEqual(ms.parse_rules(["pro=flash", "a = b"]), [("pro", "flash"), ("a", "b")])

    def test_pair_form(self):
        self.assertEqual(ms.parse_rules([("pro", "flash"), ["a", "b"]]), [("pro", "flash"), ("a", "b")])

    def test_drops_invalid(self):
        self.assertEqual(ms.parse_rules(["", "noequals", ("only",), {"x": 1}]), [])

    def test_empty(self):
        self.assertEqual(ms.parse_rules([]), [])
        self.assertEqual(ms.parse_rules(None), [])


class PickTargetTest(unittest.TestCase):
    RULES = [("pro", "flash"), ("pro2", "flash2")]

    def test_peak_picks_second(self):
        result = ms.pick_target(self.RULES, peak=True)
        self.assertEqual(result["target"], "flash")

    def test_offpeak_picks_first(self):
        result = ms.pick_target(self.RULES, peak=False)
        self.assertEqual(result["target"], "pro")

    def test_current_model_selects_group(self):
        """当前用的是第二组的低峰模型 —— 只在第二组内切，不能跨组。"""
        result = ms.pick_target(self.RULES, peak=True, current_model="pro2")
        self.assertEqual(result["target"], "flash2")
        self.assertEqual(tuple(result["rule"]), ("pro2", "flash2"))

    def test_current_model_can_hit_high_side(self):
        result = ms.pick_target(self.RULES, peak=False, current_model="flash2")
        self.assertEqual(result["target"], "pro2")

    def test_unknown_current_model_falls_back_to_first_group(self):
        result = ms.pick_target(self.RULES, peak=True, current_model="something-else")
        self.assertEqual(result["target"], "flash")
        self.assertIn("未命中", result["reason"])

    def test_no_rules(self):
        result = ms.pick_target([], peak=True)
        self.assertEqual(result["target"], "")
        self.assertIsNone(result["rule"])


class DecideTest(unittest.TestCase):
    def _plugin(self, **cfg):
        base = {"log_decision": False, "switch_rules": ["pro=flash"]}
        base.update(cfg)
        return ms.ModelSwitchPlugin(config=base)

    def test_peak_switches_to_flash(self):
        inst = self._plugin(current_model="pro")
        decision = inst.decide(now=bj(10, 0))
        self.assertTrue(decision["peak"])
        self.assertEqual(decision["period"], "高峰期")
        self.assertEqual(decision["target"], "flash")
        self.assertTrue(decision["needs_switch"])

    def test_offpeak_switches_back(self):
        inst = self._plugin(current_model="flash")
        decision = inst.decide(now=bj(20, 0))
        self.assertEqual(decision["period"], "低峰期")
        self.assertEqual(decision["target"], "pro")
        self.assertTrue(decision["needs_switch"])

    def test_no_switch_when_already_on_target(self):
        inst = self._plugin(current_model="flash")
        self.assertFalse(inst.decide(now=bj(10, 0))["needs_switch"])

    def test_no_rules_no_target(self):
        inst = self._plugin(switch_rules=[])
        decision = inst.decide(now=bj(10, 0))
        self.assertEqual(decision["target"], "")
        self.assertFalse(decision["needs_switch"])

    def test_legacy_single_config_is_used(self):
        """旧版 deepseek_provider_id / peak_provider_id 必须还能生效。"""
        inst = self._plugin(
            switch_rules=[],
            deepseek_provider_id="legacy-pro",
            peak_provider_id="legacy-flash",
        )
        self.assertEqual(inst.rules, [("legacy-pro", "legacy-flash")])
        self.assertEqual(inst.decide(now=bj(10, 0))["target"], "legacy-flash")

    def test_explicit_rules_win_over_legacy(self):
        inst = self._plugin(deepseek_provider_id="legacy", peak_provider_id="legacy2")
        self.assertEqual(inst.rules, [("pro", "flash")])

    def test_default_windows_match_original(self):
        """不给 peak_windows 时要与原插件硬编码的两个窗口一致。"""
        inst = ms.ModelSwitchPlugin(config={"log_decision": False, "peak_windows": []})
        rendered = [f"{s.strftime('%H:%M')}-{e.strftime('%H:%M')}" for s, e in inst.peak_windows]
        self.assertEqual(rendered, ["09:00-12:00", "14:00-18:00"])

    def test_bad_windows_are_reported_and_skipped(self):
        inst = self._plugin(peak_windows=["09:00-12:00", "坏配置"])
        self.assertEqual(len(inst.peak_windows), 1)
        self.assertEqual(inst.bad_windows, ["坏配置"])

    def test_all_bad_windows_fall_back_to_default(self):
        inst = self._plugin(peak_windows=["坏", "也坏"])
        self.assertEqual(len(inst.peak_windows), 2)

    def test_custom_timezone(self):
        """tz_offset_hours 可调 —— 原插件硬编码 +8。"""
        inst = self._plugin(tz_offset_hours=0, current_model="pro")
        # UTC 02:00 = 北京 10:00，但按 UTC 算是低峰
        utc_2 = datetime(2026, 1, 2, 2, 0, tzinfo=timezone.utc)
        self.assertFalse(inst.decide(now=utc_2)["peak"])


class HookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.plugin = ms.ModelSwitchPlugin(
            config={"log_decision": False, "switch_rules": ["pro=flash"], "current_model": "pro"}
        )

    def _run(self, stage="decide", messages=None, **extra):
        payload = {"stage": stage, "messages": messages or [{"role": "user", "content": "你好"}]}
        payload.update(extra)
        return plugin_api.run_sync(
            plugin_api.invoke(self.plugin.route_model, HookCtx("on_llm_request", payload))
        )

    def test_announce_off_continues(self):
        self.assertIsInstance(self._run(), plugin_api.Continue)

    def test_announce_on_injects_note(self):
        inst = ms.ModelSwitchPlugin(
            config={
                "log_decision": False,
                "switch_rules": ["pro=flash"],
                "current_model": "pro",
                "announce_model": True,
            }
        )
        outcome = plugin_api.run_sync(
            plugin_api.invoke(
                inst.route_model,
                HookCtx(
                    "on_llm_request",
                    {"stage": "decide", "messages": [{"role": "user", "content": "你好"}]},
                ),
            )
        )
        self.assertIsInstance(outcome, plugin_api.Modified)
        self.assertIn("模型路由", outcome.payload["messages"][0]["content"])

    def test_summarize_stage_continues(self):
        self.assertIsInstance(self._run(stage="summarize"), plugin_api.Continue)

    def test_disabled_continues(self):
        inst = ms.ModelSwitchPlugin(config={"enabled": False, "log_decision": False})
        outcome = plugin_api.run_sync(
            plugin_api.invoke(
                inst.route_model,
                HookCtx("on_llm_request", {"stage": "decide", "messages": [{"role": "user", "content": "x"}]}),
            )
        )
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_stats_recorded(self):
        self._run()
        self._run()
        self.assertEqual(self.plugin._total, 2)

    def test_last_capped(self):
        for _ in range(30):
            self._run()
        self.assertLessEqual(len(self.plugin._last), 20)


class ToolTest(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = plugin_api.Registry()
        with plugin_api.use_registry(self.registry):
            plugin_api.plugin(
                id=ms.PLUGIN_ID,
                version=ms.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
            )(ms.ModelSwitchPlugin)
        self.plugin = ms.ModelSwitchPlugin(
            config={"log_decision": False, "switch_rules": ["pro=flash"], "current_model": "pro"}
        )
        self.registry.bind(ms.PLUGIN_ID, self.plugin)

    def _tool(self, name: str, args: dict | None = None):
        record = self.registry.get_tool(name)
        self.assertIsNotNone(record, f"工具 {name} 没注册")
        return plugin_api.run_sync(plugin_api.invoke(record.callable(), args or {}))

    def test_status_shape(self):
        result = self._tool("model_switch_status")
        self.assertTrue(result["ok"])
        self.assertEqual(result["rules"], [["pro", "flash"]])
        self.assertIn("decision", result)

    def test_status_with_time(self):
        result = self._tool("model_switch_status", {"at": "2026-01-02T10:30:00+08:00"})
        self.assertTrue(result["decision"]["peak"])
        self.assertEqual(result["decision"]["target"], "flash")

    def test_status_rejects_bad_time(self):
        self.assertFalse(self._tool("model_switch_status", {"at": "not-a-time"})["ok"])

    def test_preview(self):
        result = self._tool("model_switch_preview", {"at": "2026-01-02T20:00:00+08:00"})
        self.assertTrue(result["ok"])
        self.assertFalse(result["peak"])
        self.assertEqual(result["target"], "pro")

    def test_preview_rejects_empty_and_bad(self):
        self.assertFalse(self._tool("model_switch_preview", {"at": ""})["ok"])
        self.assertFalse(self._tool("model_switch_preview", {"at": "x"})["ok"])

    def test_status_declares_missing(self):
        result = self._tool("model_switch_status")
        self.assertFalse(result["can_apply_switch"])
        self.assertTrue(any("model/provider" in item for item in result["missing"]))


class RegistrationTest(unittest.TestCase):
    def test_hooks_and_tools(self):
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            plugin_api.plugin(
                id=ms.PLUGIN_ID,
                version=ms.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
            )(ms.ModelSwitchPlugin)
        self.assertEqual(sorted(registry.hooks), ["on_llm_request"])
        self.assertEqual(
            sorted(registry.tools), ["model_switch_preview", "model_switch_status"]
        )

    def test_manifest_id_matches(self):
        raw = (HERE / "plugin.toml").read_bytes().decode("utf-8")
        self.assertIn(f'id = "{ms.PLUGIN_ID}"', raw)

    def test_no_network_imports(self):
        source = (HERE / "main.py").read_bytes().decode("utf-8")
        for banned in ("urllib.request", "http.client", "aiohttp", "requests", "socket"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)


if __name__ == "__main__":
    unittest.main()
