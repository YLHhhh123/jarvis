"""``game_vm`` 的单元测试。

**不发任何外部请求**：控制桥用内存 `FakeBridge`；视觉模型用本地
``http.server`` 假服务（真跑一把 urllib，URL 拼装/鉴权头/JSON 解码都过一遍），
错误分支用 ``mock.patch`` 掉 ``urllib.request.urlopen``。

跑法（在 ``adapters/plugin-host-py`` 下）::

    python -m unittest discover -s plugins -p "test_*.py"
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

_PLUGIN_DIR = Path(__file__).resolve().parent
_HOST_ROOT = _PLUGIN_DIR.parent.parent
if str(_HOST_ROOT) not in sys.path:
    sys.path.insert(0, str(_HOST_ROOT))

import plugin_api  # noqa: E402
import plugin_test_support  # noqa: E402
import platform_api  # noqa: E402

vm = plugin_test_support.load_plugin_module(_PLUGIN_DIR)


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
        self.bridge = vm.FakeBridge()
        self.plugin_instance = self.make()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def make(self, **overrides: Any) -> Any:
        return vm.GameVmPlugin(
            config=overrides, now=self.clock, bridge=self.bridge, store_dir=self.dir
        )

    def reload(self) -> Any:
        return self.make()


# ---------------------------------------------------------------------------
# 纯函数：总开关
# ---------------------------------------------------------------------------


class SwitchStateTests(unittest.TestCase):
    def test_config_always_on(self) -> None:
        state = vm.SwitchState(always_on=True)
        self.assertTrue(state.is_on(0))
        self.assertIn("配置文件常开", state.describe(0))

    def test_off_by_default(self) -> None:
        state = vm.SwitchState()
        self.assertFalse(state.is_on(1000))
        self.assertEqual(state.describe(1000), "关闭（默认）")

    def test_temporary_on(self) -> None:
        state = vm.SwitchState()
        state.turn_on(20, "admin", "2026-01-01 00:00", now=1000)
        self.assertTrue(state.is_on(1000))
        self.assertTrue(state.is_on(2199))
        self.assertFalse(state.is_on(2201))
        self.assertEqual(state.remaining(1000), 1200)

    def test_describe_contains_who_and_remaining(self) -> None:
        state = vm.SwitchState()
        state.turn_on(10, "admin", "2026-01-01 00:00", now=1000)
        text = state.describe(1000)
        self.assertIn("admin", text)
        self.assertIn("剩余 10 分 0 秒", text)

    def test_zero_minutes_does_not_open(self) -> None:
        """`minutes <= 0` 不能变成「现在开启」—— 那会让空参数等于永久开着。"""
        state = vm.SwitchState()
        state.turn_on(0, "admin", "", now=1000)
        self.assertFalse(state.is_on(1000))
        self.assertEqual(state.until, 0.0)

    def test_negative_minutes(self) -> None:
        state = vm.SwitchState()
        state.turn_on(-5, "", "", now=1000)
        self.assertEqual(state.until, 0.0)

    def test_turn_off_clears(self) -> None:
        state = vm.SwitchState()
        state.turn_on(10, "admin", "t", now=1000)
        state.turn_off()
        self.assertFalse(state.is_on(1000))
        self.assertEqual((state.enabled_by, state.enabled_at), ("", ""))

    def test_remaining_never_negative(self) -> None:
        state = vm.SwitchState(until=500)
        self.assertEqual(state.remaining(1000), 0)


# ---------------------------------------------------------------------------
# 纯函数：权限与闸门
# ---------------------------------------------------------------------------


class UserAllowedTests(unittest.TestCase):
    def test_admin_always(self) -> None:
        self.assertTrue(vm.is_user_allowed("x", is_admin=True, allowed_users=["a"]))

    def test_empty_list_allows_all(self) -> None:
        self.assertTrue(vm.is_user_allowed("x", is_admin=False, allowed_users=[]))

    def test_bare_id(self) -> None:
        self.assertTrue(vm.is_user_allowed("a", is_admin=False, allowed_users=["a"]))

    def test_full_umo(self) -> None:
        self.assertTrue(
            vm.is_user_allowed("a", is_admin=False, allowed_users=["qq:a"], umo="qq:a")
        )

    def test_platform_prefix_stripped(self) -> None:
        self.assertTrue(vm.is_user_allowed("a", is_admin=False, allowed_users=["qq:a"]))

    def test_not_allowed(self) -> None:
        self.assertFalse(vm.is_user_allowed("b", is_admin=False, allowed_users=["a"]))

    def test_blank_entries_ignored(self) -> None:
        self.assertTrue(vm.is_user_allowed("x", is_admin=False, allowed_users=["", "  "]))


class GateTests(unittest.TestCase):
    def allowed(self, **overrides: Any) -> vm.GateResult:
        base = {
            "switch_on": True,
            "user_allowed": True,
            "bridge_ready": True,
            "has_session": True,
            "require_session": True,
            "game_names": ["2048"],
        }
        base.update(overrides)
        return vm.gate(**base)

    def test_all_good(self) -> None:
        result = self.allowed()
        self.assertTrue(result.allowed)
        self.assertEqual(result.reason, "")

    def test_switch_first(self) -> None:
        """顺序有意义：功能没开时先说「没开」，不是「你没权限」。"""
        result = self.allowed(switch_on=False, user_allowed=False, bridge_ready=False)
        self.assertFalse(result.allowed)
        self.assertIn("关闭", result.reason)

    def test_user_second(self) -> None:
        result = self.allowed(user_allowed=False, bridge_ready=False)
        self.assertIn("权限", result.reason)

    def test_bridge_third(self) -> None:
        result = self.allowed(bridge_ready=False, has_session=False)
        self.assertIn("控制桥", result.reason)

    def test_session_last(self) -> None:
        result = self.allowed(has_session=False, game_names=["2048", "扫雷"])
        self.assertFalse(result.allowed)
        self.assertTrue(result.need_session)
        self.assertIn("2048", result.reason)

    def test_no_session_not_required(self) -> None:
        result = self.allowed(has_session=False, require_session=False)
        self.assertTrue(result.allowed)

    def test_no_games_message(self) -> None:
        result = self.allowed(has_session=False, game_names=[])
        self.assertIn("暂无注册游戏", result.reason)


# ---------------------------------------------------------------------------
# 纯函数：会话
# ---------------------------------------------------------------------------


class SessionKeyTests(unittest.TestCase):
    def test_platform_and_uid(self) -> None:
        self.assertEqual(vm.session_key(platform="qq", uid="42"), "qq:42")

    def test_falls_back_to_umo(self) -> None:
        self.assertEqual(vm.session_key(umo="qq:42"), "qq:42")

    def test_missing_platform_uses_umo(self) -> None:
        self.assertEqual(vm.session_key(uid="42", umo="mo"), "mo")

    def test_all_empty(self) -> None:
        self.assertEqual(vm.session_key(), "")


class SessionTests(unittest.TestCase):
    def test_log_capacity(self) -> None:
        session = vm.Session(key="k")
        for i in range(5):
            session.log(f"line{i}", capacity=3)
        self.assertEqual(session.console, ["line2", "line3", "line4"])

    def test_bump_counts(self) -> None:
        session = vm.Session(key="k", last_at=0.0)
        session.bump(now=100, console_line="动作", capacity=10)
        self.assertEqual(session.actions, 1)
        self.assertEqual(session.last_at, 100)
        self.assertEqual(session.console, ["动作"])

    def test_bump_without_line(self) -> None:
        session = vm.Session(key="k")
        session.bump(now=100)
        self.assertEqual(session.console, [])

    def test_bump_observe(self) -> None:
        session = vm.Session(key="k")
        session.bump_observe(now=50)
        self.assertEqual(session.observes, 1)

    def test_idle_and_stale(self) -> None:
        session = vm.Session(key="k", last_at=100.0)
        self.assertEqual(session.idle_seconds(160), 60.0)
        self.assertFalse(session.is_stale(160, 10))
        self.assertTrue(session.is_stale(1000, 10))

    def test_prune(self) -> None:
        sessions = {
            "fresh": vm.Session(key="fresh", last_at=1000),
            "old": vm.Session(key="old", last_at=0),
        }
        gone = vm.prune_sessions(sessions, now=1000, idle_minutes=10)
        self.assertEqual(gone, ["old"])
        self.assertEqual(list(sessions), ["fresh"])


# ---------------------------------------------------------------------------
# 纯函数：观测模式
# ---------------------------------------------------------------------------


class ObserveModeTests(unittest.TestCase):
    def test_explicit_wins(self) -> None:
        self.assertEqual(vm.resolve_observe_mode({"observe": "ui"}, "proc"), "proc")

    def test_auto_uses_game_config(self) -> None:
        self.assertEqual(vm.resolve_observe_mode({"observe": "ui"}, "auto"), "ui")

    def test_auto_without_game(self) -> None:
        self.assertEqual(vm.resolve_observe_mode(None, "auto"), "hybrid")

    def test_auto_game_without_observe(self) -> None:
        self.assertEqual(vm.resolve_observe_mode({}, "auto"), "hybrid")

    def test_unknown_value_falls_back(self) -> None:
        self.assertEqual(vm.resolve_observe_mode({}, "nope"), "hybrid")

    def test_game_observe_auto_is_ignored(self) -> None:
        self.assertEqual(vm.resolve_observe_mode({"observe": "auto"}, "auto"), "hybrid")


# ---------------------------------------------------------------------------
# 纯函数：键与组合键
# ---------------------------------------------------------------------------


class NormalizeKeyTests(unittest.TestCase):
    def test_named(self) -> None:
        self.assertEqual(vm.normalize_key("enter"), "KEYCODE_ENTER")
        self.assertEqual(vm.normalize_key("BACK"), "KEYCODE_BACK")
        self.assertEqual(vm.normalize_key("dpad_up"), "KEYCODE_DPAD_UP")

    def test_single_char(self) -> None:
        self.assertEqual(vm.normalize_key("a"), "KEYCODE_A")
        self.assertEqual(vm.normalize_key("7"), "7")

    def test_already_prefixed(self) -> None:
        self.assertEqual(vm.normalize_key("KEYCODE_HOME"), "KEYCODE_HOME")
        self.assertEqual(vm.normalize_key("keycode_home"), "KEYCODE_HOME")

    def test_numeric_passthrough(self) -> None:
        self.assertEqual(vm.normalize_key("66"), "66")

    def test_empty(self) -> None:
        self.assertEqual(vm.normalize_key(""), "")
        self.assertEqual(vm.normalize_key(None), "")

    def test_unknown_uppercased(self) -> None:
        self.assertEqual(vm.normalize_key("weird_key"), "WEIRD_KEY")


class ParseComboTests(unittest.TestCase):
    def test_single_key(self) -> None:
        got = vm.parse_combo("S")
        self.assertEqual(got["key"], "KEYCODE_S")
        self.assertEqual(got["meta"], 0)

    def test_ctrl_s(self) -> None:
        got = vm.parse_combo("CTRL+S")
        self.assertEqual(got["modifiers"], ["CTRL"])
        self.assertEqual(got["meta"], 0x1000)
        self.assertEqual(got["key"], "KEYCODE_S")

    def test_multiple_modifiers(self) -> None:
        got = vm.parse_combo("CTRL+SHIFT+S")
        self.assertEqual(got["modifiers"], ["CTRL", "SHIFT"])
        self.assertEqual(got["meta"], 0x1000 | 0x40)
        self.assertEqual(got["key"], "KEYCODE_S")

    def test_named_key(self) -> None:
        self.assertEqual(vm.parse_combo("CTRL+ENTER")["key"], "KEYCODE_ENTER")

    def test_empty(self) -> None:
        for value in ("", None, "   "):
            with self.subTest(value=value):
                self.assertEqual(vm.parse_combo(value)["key"], "")

    def test_alt_alias(self) -> None:
        self.assertEqual(vm.parse_combo("ALT+F4")["meta"], 0x02)


class ParseCoordsTests(unittest.TestCase):
    def test_ints(self) -> None:
        self.assertEqual(vm.parse_coords(10, 20), [10, 20])

    def test_strings_and_commas(self) -> None:
        self.assertEqual(vm.parse_coords("10,20"), [10, 20])
        self.assertEqual(vm.parse_coords("10 20"), [10, 20])

    def test_nested(self) -> None:
        self.assertEqual(vm.parse_coords([1, 2], (3, 4)), [1, 2, 3, 4])

    def test_floats_truncated(self) -> None:
        self.assertEqual(vm.parse_coords(10.7), [10])

    def test_garbage_skipped(self) -> None:
        self.assertEqual(vm.parse_coords("abc", None, True, 5), [5])


# ---------------------------------------------------------------------------
# 纯函数：动作规范化
# ---------------------------------------------------------------------------


class BuildActionTests(unittest.TestCase):
    def test_unknown_kind(self) -> None:
        got = vm.build_action("fly", {})
        self.assertFalse(got["ok"])
        self.assertIn("未知动作", got["error"])

    def test_key(self) -> None:
        got = vm.build_action("key", {"key": "enter"})
        self.assertTrue(got["ok"])
        self.assertEqual(got["params"]["keycode"], "KEYCODE_ENTER")
        self.assertEqual(got["action"], "vm.adb_keyevent")
        self.assertTrue(got["input"])
        self.assertFalse(got["command"])

    def test_key_missing(self) -> None:
        self.assertFalse(vm.build_action("key", {})["ok"])

    def test_keyevent_alias(self) -> None:
        self.assertEqual(
            vm.build_action("keyevent", {"code": "home"})["params"]["keycode"], "KEYCODE_HOME"
        )

    def test_combo(self) -> None:
        got = vm.build_action("combo", {"combo": "CTRL+S"})
        self.assertTrue(got["ok"])
        self.assertEqual(got["params"]["meta"], 0x1000)
        self.assertEqual(got["action"], "vm.adb_key_combo")

    def test_combo_missing(self) -> None:
        self.assertFalse(vm.build_action("combo", {})["ok"])

    def test_text(self) -> None:
        got = vm.build_action("text", {"text": "hello"})
        self.assertEqual(got["params"]["text"], "hello")

    def test_text_missing(self) -> None:
        self.assertFalse(vm.build_action("text", {})["ok"])

    def test_whitespace_text_allowed(self) -> None:
        """纯空格是合法的键入内容（原实现同样只拒空串）。

        原文 `if not text` —— `"  "` 在 Python 里是真值，所以两个空格能打出去。
        这不是 bug：有人就是要往输入框里敲空格。
        """
        got = vm.build_action("text", {"text": "  "})
        self.assertTrue(got["ok"])
        self.assertEqual(got["params"]["text"], "  ")

    def test_tap(self) -> None:
        got = vm.build_action("tap", {"x": 10, "y": 20})
        self.assertEqual((got["params"]["x"], got["params"]["y"]), (10, 20))

    def test_tap_from_coords_string(self) -> None:
        got = vm.build_action("tap", {"coords": "10,20"})
        self.assertEqual((got["params"]["x"], got["params"]["y"]), (10, 20))

    def test_tap_missing(self) -> None:
        got = vm.build_action("tap", {"x": 10})
        self.assertFalse(got["ok"])
        self.assertIn("x 与 y", got["error"])

    def test_click_same_as_tap(self) -> None:
        self.assertEqual(
            vm.build_action("click", {"x": 1, "y": 2})["action"],
            vm.build_action("tap", {"x": 1, "y": 2})["action"],
        )

    def test_tap_text(self) -> None:
        got = vm.build_action("tap_text", {"text": "START NEW GAME", "exact": True})
        self.assertEqual(got["params"]["text"], "START NEW GAME")
        self.assertTrue(got["params"]["exact"])
        self.assertEqual(got["action"], "vm.ui_tap_text")

    def test_tap_text_missing(self) -> None:
        self.assertFalse(vm.build_action("tap_text", {})["ok"])

    def test_longpress_min_duration(self) -> None:
        got = vm.build_action("longpress", {"x": 1, "y": 2, "duration": 10})
        self.assertEqual(got["params"]["duration_ms"], 400)

    def test_longpress_default(self) -> None:
        self.assertEqual(
            vm.build_action("longpress", {"x": 1, "y": 2})["params"]["duration_ms"], 1000
        )

    def test_swipe(self) -> None:
        got = vm.build_action("swipe", {"x1": 1, "y1": 2, "x2": 3, "y2": 4})
        self.assertTrue(got["ok"])
        self.assertEqual(
            (got["params"]["x1"], got["params"]["y1"], got["params"]["x2"], got["params"]["y2"]),
            (1, 2, 3, 4),
        )

    def test_swipe_from_string(self) -> None:
        got = vm.build_action("swipe", {"coords": "1 2 3 4"})
        self.assertEqual(got["params"]["x2"], 3)

    def test_swipe_missing(self) -> None:
        got = vm.build_action("swipe", {"x1": 1})
        self.assertFalse(got["ok"])
        self.assertIn("四个坐标", got["error"])

    def test_swipe_min_duration(self) -> None:
        got = vm.build_action("swipe", {"x1": 1, "y1": 2, "x2": 3, "y2": 4, "duration": 1})
        self.assertEqual(got["params"]["duration_ms"], 50)

    def test_mouse(self) -> None:
        got = vm.build_action("mouse", {"x": 1, "y": 2, "button": "right"})
        self.assertEqual(got["params"]["button"], "right")
        self.assertEqual(got["action"], "vm.vnc_pointer")

    def test_mouse_bad_button(self) -> None:
        self.assertFalse(vm.build_action("mouse", {"x": 1, "y": 2, "button": "thumb"})["ok"])

    def test_start(self) -> None:
        got = vm.build_action("start", {"package": "com.x", "activity": "com.x/.Main"})
        self.assertEqual(got["params"]["package"], "com.x")
        self.assertEqual(got["params"]["activity"], "com.x/.Main")
        self.assertTrue(got["command"])

    def test_start_missing(self) -> None:
        self.assertFalse(vm.build_action("start", {})["ok"])

    def test_launch_and_exec(self) -> None:
        for kind in ("launch", "exec"):
            with self.subTest(kind=kind):
                got = vm.build_action(kind, {"command": "echo hi"})
                self.assertTrue(got["ok"])
                self.assertEqual(got["params"]["command"], "echo hi")
                self.assertEqual(got["action"], "vm.guest_exec")

    def test_exec_missing(self) -> None:
        self.assertFalse(vm.build_action("exec", {})["ok"])

    def test_every_kind_maps_to_an_action(self) -> None:
        for kind in vm.ACT_KINDS:
            with self.subTest(kind=kind):
                self.assertIn(kind, vm.ACTION_ACTIONS)


# ---------------------------------------------------------------------------
# 纯函数：游戏注册
# ---------------------------------------------------------------------------


class ParseKvTests(unittest.TestCase):
    def test_plain(self) -> None:
        self.assertEqual(vm.parse_kv_args("vm=b1 package=com.x"), {"vm": "b1", "package": "com.x"})

    def test_quoted_with_spaces(self) -> None:
        got = vm.parse_kv_args('vm=b1 launch="am start -n com.x/.Y"')
        self.assertEqual(got["launch"], "am start -n com.x/.Y")

    def test_single_quotes(self) -> None:
        self.assertEqual(vm.parse_kv_args("a='x y'")["a"], "x y")

    def test_empty(self) -> None:
        self.assertEqual(vm.parse_kv_args(""), {})
        self.assertEqual(vm.parse_kv_args(None), {})

    def test_no_pairs(self) -> None:
        self.assertEqual(vm.parse_kv_args("garbage"), {})


class BuildGameTests(unittest.TestCase):
    def test_basic(self) -> None:
        got = vm.build_game("测试", {"vm": "b1", "package": "com.x", "observe": "ui"})
        self.assertEqual(got["name"], "测试")
        self.assertEqual(got["vm"], "b1")
        self.assertEqual(got["observe"], "ui")

    def test_requires_vm(self) -> None:
        self.assertIsNone(vm.build_game("测试", {}))

    def test_requires_name(self) -> None:
        self.assertIsNone(vm.build_game("   ", {"vm": "b1"}))

    def test_bad_observe_falls_back(self) -> None:
        self.assertEqual(vm.build_game("x", {"vm": "b1", "observe": "nope"})["observe"], "hybrid")

    def test_commands_captured(self) -> None:
        got = vm.build_game("x", {"vm": "b1", "launch": "am start", "stream": "logcat", "path": "/sdcard/a"})
        self.assertEqual(
            got["commands"], {"launch": "am start", "stream": "logcat", "path": "/sdcard/a"}
        )


class PresetTests(unittest.TestCase):
    def test_known_preset(self) -> None:
        got = vm.preset_entry("2048", "b1")
        self.assertEqual(got["package"], "org.secuso.privacyfriendly2048")
        self.assertEqual(got["vm"], "b1")
        self.assertEqual(got["observe"], "hybrid")
        self.assertTrue(got["howto"])

    def test_unknown_preset(self) -> None:
        self.assertIsNone(vm.preset_entry("不存在", "b1"))

    def test_all_presets_expand(self) -> None:
        for name in vm.SIMPLE_GAME_PRESETS:
            with self.subTest(name=name):
                self.assertIsNotNone(vm.preset_entry(name, "b1"))

    def test_preset_without_vm_still_returned(self) -> None:
        """演练：预设展开不校验 vm（由调用方补默认）；空 vm 由 start_session 拒绝。"""
        self.assertEqual(vm.preset_entry("2048", "")["vm"], "")


# ---------------------------------------------------------------------------
# 视觉模型：纯函数
# ---------------------------------------------------------------------------


class VisionPayloadTests(unittest.TestCase):
    def test_shape(self) -> None:
        payload = vm.build_vision_payload(
            model="m", system_prompt="sys", image_b64="AAA", max_tokens=10
        )
        self.assertEqual(payload["model"], "m")
        self.assertEqual(payload["messages"][0]["content"], "sys")
        content = payload["messages"][1]["content"]
        self.assertEqual(content[0]["type"], "text")
        self.assertEqual(content[1]["image_url"]["url"], "data:image/png;base64,AAA")
        self.assertEqual(payload["max_tokens"], 10)

    def test_max_tokens_floor(self) -> None:
        self.assertEqual(
            vm.build_vision_payload(model="m", system_prompt="", image_b64="A", max_tokens=0)[
                "max_tokens"
            ],
            1,
        )


class VisionResponseTests(unittest.TestCase):
    def test_ok(self) -> None:
        payload = {"choices": [{"message": {"content": " 界面有 START 按钮 "}}]}
        self.assertEqual(vm.parse_vision_response(payload), ("界面有 START 按钮", None))

    def test_empty_choices(self) -> None:
        text, error = vm.parse_vision_response({"choices": []})
        self.assertIsNone(text)
        self.assertIn("空结果", error)

    def test_bad_shapes(self) -> None:
        for payload in (None, [], {}, {"choices": "x"}, {"choices": [1]}, {"choices": [{}]}):
            with self.subTest(payload=payload):
                text, error = vm.parse_vision_response(payload)
                self.assertIsNone(text)
                self.assertTrue(error)

    def test_blank_content(self) -> None:
        text, error = vm.parse_vision_response({"choices": [{"message": {"content": "  "}}]})
        self.assertIsNone(text)
        self.assertIn("空文本", error)


class VisionErrorTextTests(unittest.TestCase):
    def test_known_codes(self) -> None:
        self.assertIn("鉴权", vm.describe_vision_error(401))
        self.assertIn("404", vm.describe_vision_error(404))
        self.assertIn("限流", vm.describe_vision_error(429))
        self.assertIn("服务端出错", vm.describe_vision_error(500))

    def test_unknown_code_includes_body(self) -> None:
        text = vm.describe_vision_error(418, "teapot")
        self.assertIn("418", text)
        self.assertIn("teapot", text)

    def test_body_truncated(self) -> None:
        self.assertLessEqual(len(vm.describe_vision_error(400, "x" * 500)), 200)


class CallVisionTests(unittest.TestCase):
    def test_no_base_returns_hint(self) -> None:
        text, error = vm.call_vision(api_base="", api_key="k", model="m", image_b64="A")
        self.assertIsNone(text)
        self.assertIn("还没登记视觉模型", error)

    def test_no_key_returns_hint(self) -> None:
        text, error = vm.call_vision(api_base="http://x", api_key="", model="m", image_b64="A")
        self.assertIsNone(text)
        self.assertIn("还没登记", error)

    def test_url_error(self) -> None:
        def boom(*_a, **_k):
            raise urllib.error.URLError("refused")

        with mock.patch.object(vm.urllib.request, "urlopen", boom):
            text, error = vm.call_vision(
                api_base="http://x/v1", api_key="k", model="m", image_b64="A"
            )
        self.assertIsNone(text)
        self.assertIn("连不上", error)

    def test_timeout(self) -> None:
        def boom(*_a, **_k):
            raise TimeoutError("slow")

        with mock.patch.object(vm.urllib.request, "urlopen", boom):
            text, error = vm.call_vision(
                api_base="http://x/v1", api_key="k", model="m", image_b64="A", timeout=3
            )
        self.assertIn("超时", error)

    def test_http_error(self) -> None:
        class _Err(Exception):
            code = 401

            def read(self) -> bytes:
                return b'{"error":"bad key"}'

            def close(self) -> None:
                pass

        with mock.patch.object(vm.urllib.error, "HTTPError", _Err):
            with mock.patch.object(
                vm.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(_Err())
            ):
                text, error = vm.call_vision(
                    api_base="http://x/v1", api_key="k", model="m", image_b64="A"
                )
        self.assertIsNone(text)
        self.assertIn("鉴权", error)

    def test_non_json(self) -> None:
        class _Resp:
            status = 200

            def read(self, amount: int = -1) -> bytes:
                return b"<html>"

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        with mock.patch.object(vm.urllib.request, "urlopen", lambda *a, **k: _Resp()):
            text, error = vm.call_vision(
                api_base="http://x/v1", api_key="k", model="m", image_b64="A"
            )
        self.assertIn("不是合法 JSON", error)

    def test_non_200_status(self) -> None:
        class _Resp:
            status = 503

            def read(self, amount: int = -1) -> bytes:
                return b"down"

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        with mock.patch.object(vm.urllib.request, "urlopen", lambda *a, **k: _Resp()):
            text, error = vm.call_vision(
                api_base="http://x/v1", api_key="k", model="m", image_b64="A"
            )
        self.assertIn("503", error)

    def test_success(self) -> None:
        class _Resp:
            status = 200

            def read(self, amount: int = -1) -> bytes:
                return json.dumps({"choices": [{"message": {"content": "棋盘 4x4"}}]}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        seen: dict = {}

        def spy(request, timeout=None):
            seen["url"] = request.full_url
            seen["auth"] = request.get_header("Authorization")
            seen["body"] = json.loads(request.data.decode())
            return _Resp()

        with mock.patch.object(vm.urllib.request, "urlopen", spy):
            text, error = vm.call_vision(
                api_base="http://x/v1/", api_key="sk-1", model="m", image_b64="AAA"
            )
        self.assertEqual(text, "棋盘 4x4")
        self.assertIsNone(error)
        self.assertEqual(seen["url"], "http://x/v1/chat/completions")
        self.assertEqual(seen["auth"], "Bearer sk-1")
        self.assertEqual(seen["body"]["model"], "m")


# ---------------------------------------------------------------------------
# 控制桥
# ---------------------------------------------------------------------------


class HttpBridgeTests(unittest.TestCase):
    def client(self, **overrides: Any) -> Any:
        config = {"urls": ["http://b1"], "token": "tok"}
        config.update(overrides)
        return vm.HttpBridgeClient(config.pop("urls"), config.pop("token"), **config)

    def test_no_urls(self) -> None:
        with self.assertRaises(vm.BridgeError) as ctx:
            vm.HttpBridgeClient([], "tok").post("/x", {})
        self.assertIn("bridge_url", str(ctx.exception))

    def test_no_token(self) -> None:
        with self.assertRaises(vm.BridgeError) as ctx:
            vm.HttpBridgeClient(["http://b1"], "").post("/x", {})
        self.assertIn("bridge_token", str(ctx.exception))

    def test_success(self) -> None:
        class _Resp:
            status = 200

            def read(self, amount: int = -1) -> bytes:
                return b'{"ok": true, "data": 1}'

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        with mock.patch.object(vm.urllib.request, "urlopen", lambda *a, **k: _Resp()):
            got = vm.HttpBridgeClient(["http://b1"], "tok").post("/vm/info", {"vm": "b1"})
        self.assertTrue(got["ok"])

    def test_401(self) -> None:
        class _Err(Exception):
            code = 401

            def close(self) -> None:
                pass

        with mock.patch.object(vm.urllib.error, "HTTPError", _Err):
            with mock.patch.object(
                vm.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(_Err())
            ):
                with self.assertRaises(vm.BridgeError) as ctx:
                    vm.HttpBridgeClient(["http://b1"], "tok").post("/x", {})
        self.assertIn("鉴权失败", str(ctx.exception))

    def test_403(self) -> None:
        class _Err(Exception):
            code = 403

            def close(self) -> None:
                pass

        with mock.patch.object(vm.urllib.error, "HTTPError", _Err):
            with mock.patch.object(
                vm.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(_Err())
            ):
                with self.assertRaises(vm.BridgeError) as ctx:
                    vm.HttpBridgeClient(["http://b1"], "tok").post("/x", {})
        self.assertIn("白名单", str(ctx.exception))

    def test_other_status_tries_next_url(self) -> None:
        """第一个 base 500、第二个 200 → 整体成功。这是原实现的 URL 轮询。"""
        seen: list[str] = []

        class _Err(Exception):
            code = 500

            def close(self) -> None:
                pass

        class _Resp:
            status = 200

            def read(self, amount: int = -1) -> bytes:
                return b'{"ok": true}'

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        def fake(request, timeout=None):
            seen.append(request.full_url)
            if "b1" in request.full_url:
                raise _Err()
            return _Resp()

        with mock.patch.object(vm.urllib.error, "HTTPError", _Err):
            with mock.patch.object(vm.urllib.request, "urlopen", fake):
                got = vm.HttpBridgeClient(["http://b1", "http://b2"], "tok").post("/x", {})
        self.assertTrue(got["ok"])
        self.assertEqual(seen, ["http://b1/x", "http://b2/x"])

    def test_all_fail_message(self) -> None:
        def boom(*_a, **_k):
            raise urllib.error.URLError("refused")

        with mock.patch.object(vm.urllib.request, "urlopen", boom):
            with self.assertRaises(vm.BridgeError) as ctx:
                vm.HttpBridgeClient(["http://b1", "http://b2"], "tok").post("/x", {})
        text = str(ctx.exception)
        self.assertIn("不可达", text)
        self.assertIn("http://b1", text)
        self.assertIn("；", text)

    def test_non_json_tries_next(self) -> None:
        class _Resp:
            status = 200

            def read(self, amount: int = -1) -> bytes:
                return b"<html>"

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        with mock.patch.object(vm.urllib.request, "urlopen", lambda *a, **k: _Resp()):
            with self.assertRaises(vm.BridgeError) as ctx:
                vm.HttpBridgeClient(["http://b1"], "tok").post("/x", {})
        self.assertIn("非 JSON", str(ctx.exception))

    def test_non_object_response(self) -> None:
        class _Resp:
            status = 200

            def read(self, amount: int = -1) -> bytes:
                return b"[1,2]"

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        with mock.patch.object(vm.urllib.request, "urlopen", lambda *a, **k: _Resp()):
            with self.assertRaises(vm.BridgeError) as ctx:
                vm.HttpBridgeClient(["http://b1"], "tok").post("/x", {})
        self.assertIn("格式异常", str(ctx.exception))

    def test_timeout_branch(self) -> None:
        def boom(*_a, **_k):
            raise TimeoutError("slow")

        with mock.patch.object(vm.urllib.request, "urlopen", boom):
            with self.assertRaises(vm.BridgeError) as ctx:
                vm.HttpBridgeClient(["http://b1"], "tok", timeout=2).post("/x", {})
        self.assertIn("超时", str(ctx.exception))

    def test_token_header_sent(self) -> None:
        seen: dict = {}

        class _Resp:
            status = 200

            def read(self, amount: int = -1) -> bytes:
                return b"{}"

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        def spy(request, timeout=None):
            seen["token"] = request.get_header("X-bridge-token")
            return _Resp()

        with mock.patch.object(vm.urllib.request, "urlopen", spy):
            vm.HttpBridgeClient(["http://b1"], "tok").post("/x", {})
        self.assertEqual(seen["token"], "tok")


class FakeBridgeTests(unittest.TestCase):
    def test_unregistered_path(self) -> None:
        bridge = vm.FakeBridge()
        result = bridge.post("/nope", {})
        self.assertFalse(result["ok"])
        self.assertIn("没有", result["error"])

    def test_registered_dict(self) -> None:
        bridge = vm.FakeBridge({"/x": {"ok": True, "data": 1}})
        self.assertEqual(bridge.post("/x", {}), {"ok": True, "data": 1})

    def test_registered_callable(self) -> None:
        bridge = vm.FakeBridge({"/x": lambda payload: {"ok": True, "echo": payload}})
        self.assertEqual(bridge.post("/x", {"a": 1})["echo"], {"a": 1})

    def test_records_calls(self) -> None:
        bridge = vm.FakeBridge()
        bridge.post("/a", {"x": 1})
        bridge.post("/b", {})
        self.assertEqual(bridge.paths(), ["/a", "/b"])
        self.assertEqual(bridge.payload_of("/a"), [{"x": 1}])


# ---------------------------------------------------------------------------
# 插件：开关 / 会话 / 闸门
# ---------------------------------------------------------------------------


class SwitchTests(Base):
    def test_default_off(self) -> None:
        self.assertFalse(self.plugin_instance.switch_status()["on"])

    def test_turn_on(self) -> None:
        result = self.plugin_instance.turn_on(15, "admin")
        self.assertTrue(result["ok"])
        self.assertEqual(result["remaining"], 900)
        self.assertTrue(self.plugin_instance.switch_status()["on"])

    def test_turn_on_default_minutes(self) -> None:
        result = self.plugin_instance.turn_on(None, "admin")
        self.assertEqual(result["minutes"], self.plugin_instance.default_enable_minutes)

    def test_expires(self) -> None:
        self.plugin_instance.turn_on(1, "admin")
        self.clock.advance(61)
        self.assertFalse(self.plugin_instance.switch_status()["on"])

    def test_turn_off(self) -> None:
        self.plugin_instance.turn_on(10, "admin")
        self.plugin_instance.turn_off()
        self.assertFalse(self.plugin_instance.switch_status()["on"])

    def test_config_always_on(self) -> None:
        plugin = self.make(enabled=True)
        self.assertTrue(plugin.switch_status()["always_on"])
        self.assertTrue(plugin.switch_status()["on"])
        self.plugin_instance = plugin

    def test_persisted(self) -> None:
        self.plugin_instance.turn_on(10, "admin")
        self.assertTrue(self.reload().switch_status()["on"])

    def test_describe(self) -> None:
        self.assertIn("关闭", self.plugin_instance.switch_status()["state"])


class SessionTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.plugin_instance.add_preset("2048", "b1")

    def test_start(self) -> None:
        result = self.plugin_instance.start_session(key="qq:1", game="2048", uid="1")
        self.assertTrue(result["ok"])
        self.assertEqual(result["vm"], "b1")
        self.assertIn("开局", result["console"][0])

    def test_start_unknown_game(self) -> None:
        result = self.plugin_instance.start_session(key="qq:1", game="不存在")
        self.assertFalse(result["ok"])
        self.assertIn("没有注册", result["error"])

    def test_start_without_vm(self) -> None:
        """`add_game` 要求 vm，所以「注册了但没 vm」只能手工造一条，
        用来覆盖 `start_session` 里那道兜底检查。"""
        self.plugin_instance.games["裸游戏"] = {
            "name": "裸游戏",
            "display": "裸游戏",
            "vm": "",
            "observe": "hybrid",
        }
        result = self.plugin_instance.start_session(key="qq:1", game="裸游戏")
        self.assertFalse(result["ok"])
        self.assertIn("虚拟机", result["error"])

    def test_add_game_requires_vm(self) -> None:
        self.assertFalse(self.plugin_instance.add_game("裸游戏", "package=com.x")["ok"])

    def test_start_explicit_vm(self) -> None:
        self.plugin_instance.add_preset("2048", "b1")
        result = self.plugin_instance.start_session(key="k", game="2048", vm="b2")
        self.assertEqual(result["vm"], "b2")

    def test_status_active(self) -> None:
        self.plugin_instance.start_session(key="k", game="2048")
        view = self.plugin_instance.session_view("k")
        self.assertTrue(view["active"])
        self.assertEqual(view["game"], "2048")

    def test_status_inactive(self) -> None:
        self.assertFalse(self.plugin_instance.session_view("k")["active"])

    def test_end(self) -> None:
        self.plugin_instance.start_session(key="k", game="2048")
        result = self.plugin_instance.end_session("k")
        self.assertTrue(result["ok"])
        self.assertFalse(self.plugin_instance.session_view("k")["active"])

    def test_end_absent(self) -> None:
        self.assertFalse(self.plugin_instance.end_session("k")["ok"])

    def test_idle_pruned(self) -> None:
        self.plugin_instance.start_session(key="k", game="2048")
        self.clock.advance(self.plugin_instance.session_idle_minutes * 60 + 1)
        self.assertFalse(self.plugin_instance.session_view("k")["active"])

    def test_console_capacity(self) -> None:
        plugin = self.make(console_lines=10)
        plugin.add_preset("2048", "b1")
        plugin.start_session(key="k", game="2048")
        for i in range(30):
            plugin.get_session("k").log(f"line{i}", capacity=plugin.console_lines)
        self.assertEqual(len(plugin.get_session("k").console), 10)
        self.plugin_instance = plugin

    def test_default_vm_used(self) -> None:
        plugin = self.make(default_vm="b9")
        plugin.add_preset("2048", "")
        result = plugin.start_session(key="k", game="2048")
        self.assertEqual(result["vm"], "b9")
        self.plugin_instance = plugin


class GateTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.plugin_instance.add_preset("2048", "b1")
        self.plugin_instance.bridge_urls = ["http://b1"]
        self.plugin_instance.bridge_token = "tok"

    def test_all_blocked_by_switch(self) -> None:
        result = self.plugin_instance.check(uid="1", platform="qq")
        self.assertFalse(result.allowed)
        self.assertIn("关闭", result.reason)

    def test_allowed_after_on_and_start(self) -> None:
        self.plugin_instance.turn_on(10, "admin")
        self.plugin_instance.start_session(key="qq:1", game="2048")
        result = self.plugin_instance.check(uid="1", platform="qq")
        self.assertTrue(result.allowed)

    def test_needs_session(self) -> None:
        self.plugin_instance.turn_on(10, "admin")
        result = self.plugin_instance.check(uid="2", platform="qq")
        self.assertFalse(result.allowed)
        self.assertTrue(result.need_session)

    def test_need_session_false(self) -> None:
        self.plugin_instance.turn_on(10, "admin")
        result = self.plugin_instance.check(uid="2", platform="qq", need_session=False)
        self.assertTrue(result.allowed)

    def test_allowed_users(self) -> None:
        plugin = self.make(allowed_users=["only"])
        plugin.add_preset("2048", "b1")
        plugin.turn_on(10, "admin")
        self.assertFalse(plugin.check(uid="other", platform="qq", need_session=False).allowed)
        self.assertTrue(plugin.check(uid="only", platform="qq", need_session=False).allowed)
        self.plugin_instance = plugin

    def test_admin_bypasses_whitelist(self) -> None:
        plugin = self.make(allowed_users=["only"])
        plugin.add_preset("2048", "b1")
        plugin.turn_on(10, "admin")
        self.assertTrue(
            plugin.check(uid="other", platform="qq", is_admin=True, need_session=False).allowed
        )
        self.plugin_instance = plugin

    def test_bridge_missing(self) -> None:
        """没有注入桥、也没配 url/token 时，闸门在「控制桥」这一步拒绝。"""
        plugin = vm.GameVmPlugin(config={}, now=self.clock, store_dir=self.dir)
        plugin.add_preset("2048", "b1")
        plugin.turn_on(10, "admin")
        result = plugin.check(uid="1", platform="qq", need_session=False)
        self.assertFalse(result.allowed)
        self.assertIn("控制桥", result.reason)

    def test_bridge_ready_needs_both_url_and_token(self) -> None:
        plugin = vm.GameVmPlugin(config={}, now=self.clock, store_dir=self.dir)
        self.assertFalse(plugin.bridge_ready())
        plugin.bridge_urls = ["http://b1"]
        self.assertFalse(plugin.bridge_ready())
        plugin.bridge_token = "tok"
        self.assertTrue(plugin.bridge_ready())

    def test_injected_bridge_counts_as_ready(self) -> None:
        """注入的客户端本身就意味着「桥是可达的」，不需要再配 url/token。"""
        self.plugin_instance.turn_on(10, "admin")
        result = self.plugin_instance.check(uid="1", platform="qq", need_session=False)
        self.assertTrue(result.allowed)


# ---------------------------------------------------------------------------
# 插件：游戏注册表
# ---------------------------------------------------------------------------


class GameRegistryTests(Base):
    def test_add_game(self) -> None:
        result = self.plugin_instance.add_game("测试", "vm=b1 package=com.x observe=ui")
        self.assertTrue(result["ok"])
        self.assertEqual(result["game"]["observe"], "ui")

    def test_add_game_missing_vm(self) -> None:
        self.assertFalse(self.plugin_instance.add_game("测试", "package=com.x")["ok"])

    def test_add_preset(self) -> None:
        result = self.plugin_instance.add_preset("2048", "b1")
        self.assertTrue(result["ok"])
        self.assertIn("2048", self.plugin_instance.games)

    def test_add_preset_alias(self) -> None:
        self.plugin_instance.add_preset("2048", "b1", "数字游戏")
        self.assertIn("数字游戏", self.plugin_instance.games)

    def test_add_unknown_preset(self) -> None:
        result = self.plugin_instance.add_preset("不存在", "b1")
        self.assertFalse(result["ok"])
        self.assertIn("没有这个预设", result["error"])

    def test_remove(self) -> None:
        self.plugin_instance.add_preset("2048", "b1")
        self.assertTrue(self.plugin_instance.remove_game("2048")["ok"])
        self.assertEqual(self.plugin_instance.games, {})

    def test_remove_absent(self) -> None:
        self.assertFalse(self.plugin_instance.remove_game("nope")["ok"])

    def test_list(self) -> None:
        self.plugin_instance.add_preset("2048", "b1")
        rows = self.plugin_instance.list_game_records()
        self.assertEqual(rows[0]["name"], "2048")
        self.assertTrue(rows[0]["howto"])

    def test_persisted(self) -> None:
        self.plugin_instance.add_game("测试", "vm=b1")
        self.assertIn("测试", self.reload().games)

    def test_reload_drops_bad_entries(self) -> None:
        (self.dir / "games.json").write_bytes(
            json.dumps({"games": {"a": "nope", "b": {"vm": "b1"}}}).encode()
        )
        reloaded = self.reload()
        self.assertEqual(sorted(reloaded.games), ["b"])


# ---------------------------------------------------------------------------
# 插件：用户模型
# ---------------------------------------------------------------------------


class UserModelTests(Base):
    def test_set_and_get(self) -> None:
        result = self.plugin_instance.set_model(
            "u1", base="http://x/v1/", key="sk-1234567890", model="gpt-4o", note="n"
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["base"], "http://x/v1")
        self.assertIn("*", result["key"])
        self.assertNotIn("1234567890", result["key"])

    def test_set_missing_fields(self) -> None:
        self.assertFalse(self.plugin_instance.set_model("u1", base="", key="k", model="m")["ok"])
        self.assertFalse(self.plugin_instance.set_model("u1", base="b", key="", model="m")["ok"])
        self.assertFalse(self.plugin_instance.set_model("u1", base="b", key="k", model="")["ok"])

    def test_set_missing_uid(self) -> None:
        self.assertFalse(self.plugin_instance.set_model("", base="b", key="k", model="m")["ok"])

    def test_describe_unconfigured(self) -> None:
        result = self.plugin_instance.describe_model("u1")
        self.assertFalse(result["configured"])
        self.assertIn("还没登记", result["hint"])

    def test_describe_configured(self) -> None:
        self.plugin_instance.set_model("u1", base="b", key="abcdefghij", model="m")
        result = self.plugin_instance.describe_model("u1")
        self.assertTrue(result["configured"])
        self.assertEqual(result["model"], "m")

    def test_delete(self) -> None:
        self.plugin_instance.set_model("u1", base="b", key="k", model="m")
        self.assertTrue(self.plugin_instance.delete_model("u1")["ok"])
        self.assertIsNone(self.plugin_instance.get_model("u1"))

    def test_delete_absent(self) -> None:
        self.assertFalse(self.plugin_instance.delete_model("u1")["ok"])

    def test_persisted(self) -> None:
        self.plugin_instance.set_model("u1", base="b", key="k", model="m")
        self.assertEqual(self.reload().get_model("u1")["model"], "m")

    def test_reload_drops_incomplete(self) -> None:
        (self.dir / "user_models.json").write_bytes(
            json.dumps({"u1": {"base": "b"}, "u2": {"base": "b", "key": "k", "model": "m"}}).encode()
        )
        self.assertEqual(sorted(self.reload().user_models), ["u2"])


class MaskTokenTests(unittest.TestCase):
    def test_long(self) -> None:
        self.assertEqual(vm.mask_token("sk-1234567890"), "sk-1********7890")

    def test_short(self) -> None:
        self.assertEqual(vm.mask_token("abc"), "***")
        self.assertEqual(vm.mask_token("12345678"), "********")

    def test_empty(self) -> None:
        self.assertEqual(vm.mask_token(""), "")
        self.assertEqual(vm.mask_token(None), "")


# ---------------------------------------------------------------------------
# 观测 / 动作计划
# ---------------------------------------------------------------------------


class ObservePlanTests(Base):
    def test_auto_uses_game(self) -> None:
        self.plugin_instance.add_game("测试", "vm=b1 observe=ui")
        plan = self.plugin_instance.observe_plan(game="测试")
        self.assertEqual(plan["mode"], "ui")
        self.assertIn("vm.ui_dump", plan["needed_actions"])

    def test_screenshot_only(self) -> None:
        plan = self.plugin_instance.observe_plan(requested="screenshot")
        self.assertEqual(plan["needed_actions"], ["vm.screenshot"])

    def test_proc_only(self) -> None:
        plan = self.plugin_instance.observe_plan(requested="proc")
        self.assertEqual(plan["needed_actions"], ["vm.proc_list"])

    def test_hybrid_needs_three(self) -> None:
        plan = self.plugin_instance.observe_plan(requested="hybrid")
        self.assertEqual(
            plan["needed_actions"],
            ["vm.screenshot", "vm.ui_dump", "vm.datastream"],
        )

    def test_all_missing(self) -> None:
        platform_api.reset_client()
        plan = self.plugin_instance.observe_plan(requested="hybrid")
        self.assertFalse(plan["executable"])
        self.assertEqual(len(plan["missing_actions"]), 3)

    def test_no_game_still_works(self) -> None:
        plan = self.plugin_instance.observe_plan()
        self.assertEqual(plan["game"], "")
        self.assertEqual(plan["mode"], "hybrid")


class ActPlanTests(Base):
    def test_plan_ok_and_missing(self) -> None:
        platform_api.reset_client()
        plan = self.plugin_instance.act_plan("key", {"key": "enter"})
        self.assertTrue(plan["ok"])
        self.assertFalse(plan["executable"])
        self.assertEqual(plan["missing_actions"], ["vm.adb_keyevent"])

    def test_plan_bad_param(self) -> None:
        plan = self.plugin_instance.act_plan("tap", {"x": 1})
        self.assertFalse(plan["ok"])
        self.assertIn("x 与 y", plan["error"])

    def test_execute_raises_missing(self) -> None:
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            self.plugin_instance.execute_action("tap", {"x": 1, "y": 2})
        self.assertEqual(ctx.exception.action, "vm.adb_tap")
        self.assertIn("CATALOG", str(ctx.exception))


# ---------------------------------------------------------------------------
# 工具层
# ---------------------------------------------------------------------------


class ToolTests(Base):
    def sh(self) -> Any:
        sh = plugin_test_support.activate(vm)
        sh.instance = self.plugin_instance
        sh.registry.bind(vm.PLUGIN_ID, sh.instance)
        return sh

    def call(self, name: str, args: dict[str, Any] | None = None) -> Any:
        return self.sh().call(name, args)

    def test_switch_tool(self) -> None:
        self.assertTrue(self.call("play_switch", {"action": "on", "minutes": 5, "by": "a"})["ok"])
        self.assertTrue(self.call("play_switch", {"action": "status"})["on"])
        self.assertTrue(self.call("play_switch", {"action": "off"})["ok"])
        self.assertFalse(self.call("play_switch", {"action": "status"})["on"])

    def test_switch_unknown_action(self) -> None:
        self.assertFalse(self.call("play_switch", {"action": "nope"})["ok"])

    def test_session_tool(self) -> None:
        self.call("play_games", {"action": "preset", "name": "2048", "vm": "b1"})
        started = self.call(
            "play_session", {"action": "start", "game": "2048", "user_id": "1", "platform": "qq"}
        )
        self.assertTrue(started["ok"])
        self.assertEqual(started["session_key"], "qq:1")
        status = self.call(
            "play_session", {"action": "status", "user_id": "1", "platform": "qq"}
        )
        self.assertTrue(status["active"])
        ended = self.call(
            "play_session", {"action": "end", "user_id": "1", "platform": "qq"}
        )
        self.assertTrue(ended["ok"])

    def test_session_unknown_action(self) -> None:
        self.assertFalse(self.call("play_session", {"action": "nope"})["ok"])

    def test_gate_tool_blocked_by_switch(self) -> None:
        result = self.call("play_gate", {"user_id": "1", "platform": "qq"})
        self.assertFalse(result["ok"])
        self.assertIn("关闭", result["reason"])

    def test_observe_tool(self) -> None:
        result = self.call("play_observe", {"mode": "ui"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], "ui")

    def test_act_tool_reports_missing(self) -> None:
        platform_api.reset_client()
        result = self.call("play_act", {"kind": "text", "kw": {"text": "hi"}})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "platform_capability_missing")
        self.assertEqual(result["action"], "vm.adb_text")

    def test_act_tool_bad_params(self) -> None:
        result = self.call("play_act", {"kind": "swipe", "kw": {"x1": 1}})
        self.assertFalse(result["ok"])
        self.assertIn("四个坐标", result["error"])

    def test_act_tool_unknown_kind(self) -> None:
        self.assertFalse(self.call("play_act", {"kind": "fly"})["ok"])

    def test_games_tool(self) -> None:
        presets = self.call("play_games", {"action": "presets"})
        self.assertEqual(len(presets["presets"]), len(vm.SIMPLE_GAME_PRESETS))
        added = self.call("play_games", {"action": "add", "name": "测试", "kv": "vm=b1"})
        self.assertTrue(added["ok"])
        listed = self.call("play_games", {"action": "list"})
        self.assertEqual(listed["count"], 1)
        self.assertTrue(self.call("play_games", {"action": "remove", "name": "测试"})["ok"])

    def test_games_tool_unknown_action(self) -> None:
        self.assertFalse(self.call("play_games", {"action": "nope"})["ok"])

    def test_model_tool(self) -> None:
        self.assertFalse(self.call("play_model", {"action": "get", "user_id": "u"})["configured"])
        self.assertTrue(
            self.call(
                "play_model",
                {"action": "set", "user_id": "u", "base": "http://x", "key": "k123456789", "model": "m"},
            )["ok"]
        )
        got = self.call("play_model", {"action": "get", "user_id": "u"})
        self.assertTrue(got["configured"])
        listed = self.call("play_model", {"action": "list"})
        self.assertEqual(listed["count"], 1)
        self.assertTrue(self.call("play_model", {"action": "delete", "user_id": "u"})["ok"])

    def test_model_tool_unknown_action(self) -> None:
        self.assertFalse(self.call("play_model", {"action": "nope"})["ok"])

    def test_vision_tool_no_model(self) -> None:
        result = self.call("play_vision", {"user_id": "u", "image_base64": "AAA"})
        self.assertFalse(result["ok"])
        self.assertTrue(result["no_model"])

    def test_vision_tool_missing_image(self) -> None:
        self.assertFalse(self.call("play_vision", {"user_id": "u"})["ok"])

    def test_vision_tool_disabled(self) -> None:
        plugin = self.make(vision_enabled=False)
        self.plugin_instance = plugin
        result = self.call("play_vision", {"user_id": "u", "image_base64": "AAA"})
        self.assertTrue(result["ok"])
        self.assertTrue(result["skipped"])

    def test_vision_tool_success(self) -> None:
        self.plugin_instance.set_model("u", base="http://x/v1", key="k", model="m")

        payload = {"choices": [{"message": {"content": "棋盘 4x4"}}]}

        class _Resp:
            status = 200

            def read(self, amount: int = -1) -> bytes:
                import json as _json

                return _json.dumps(payload).encode()

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        with mock.patch.object(vm.urllib.request, "urlopen", lambda *a, **k: _Resp()):
            result = self.call("play_vision", {"user_id": "u", "image_base64": "AAA"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["text"], "棋盘 4x4")

    def test_vm_call_tool(self) -> None:
        plugin = self.make()
        plugin.bridge_urls = ["http://b1"]
        plugin.bridge_token = "tok"
        self.plugin_instance = plugin
        self.bridge.responses["/vm/info"] = {"ok": True, "data": {"name": "b1"}}
        result = self.call("play_vm_call", {"path": "/vm/info", "payload": {"vm": "b1"}})
        self.assertTrue(result["ok"])
        self.assertEqual(self.bridge.payload_of("/vm/info"), [{"vm": "b1"}])

    def test_vm_call_unconfigured(self) -> None:
        plugin = self.make()
        self.plugin_instance = plugin
        # 注入的 FakeBridge 恒可用；这里换成没有桥、也没有 url/token 的实例
        bare = vm.GameVmPlugin(config={}, now=self.clock, store_dir=self.dir)
        sh = plugin_test_support.activate(vm)
        sh.instance = bare
        sh.registry.bind(vm.PLUGIN_ID, sh.instance)
        result = sh.call("play_vm_call", {"path": "/x"})
        self.assertFalse(result["ok"])
        self.assertIn("bridge_url", result["error"])

    def test_vm_call_missing_path(self) -> None:
        self.assertFalse(self.call("play_vm_call", {})["ok"])

    def test_capabilities(self) -> None:
        result = self.call("play_capabilities", {})
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(result["missing_actions"]), len(vm.MISSING_ACTIONS))
        whats = [item["what"] for item in result["missing_parts"]]
        self.assertTrue(any("截图" in w for w in whats))
        self.assertTrue(any("ADB" in w for w in whats))


# ---------------------------------------------------------------------------
# 注册与约束
# ---------------------------------------------------------------------------


class RegistrationTests(unittest.TestCase):
    def test_tools_registered(self) -> None:
        sh = plugin_test_support.activate(vm)
        self.assertEqual(
            sh.tool_names(),
            [
                "play_act",
                "play_capabilities",
                "play_games",
                "play_gate",
                "play_model",
                "play_observe",
                "play_session",
                "play_switch",
                "play_vision",
                "play_vm_call",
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

    def test_vm_actions_absent_from_catalog(self) -> None:
        """全部 VM 动作都不在 CATALOG 里 —— 那是缺口本身，测试钉住它。"""
        for action in vm.MISSING_ACTIONS:
            with self.subTest(action=action):
                self.assertNotIn(action, platform_api.CATALOG)


class ConfigTests(unittest.TestCase):
    def test_defaults(self) -> None:
        plugin = vm.GameVmPlugin(
            config={}, now=Clock(), store_dir=Path(tempfile.gettempdir()) / "gvm1"
        )
        self.assertFalse(plugin.enabled_config)
        self.assertTrue(plugin.require_user_session)
        self.assertEqual(plugin.session_idle_minutes, 10)
        self.assertEqual(plugin.default_enable_minutes, 20)

    def test_floors(self) -> None:
        plugin = vm.GameVmPlugin(
            config={"default_enable_minutes": 0, "session_idle_minutes": 0, "console_lines": 1},
            now=Clock(),
            store_dir=Path(tempfile.gettempdir()) / "gvm2",
        )
        self.assertEqual(plugin.default_enable_minutes, 1)
        self.assertEqual(plugin.session_idle_minutes, 1)
        self.assertEqual(plugin.console_lines, 10)

    def test_bad_numbers(self) -> None:
        plugin = vm.GameVmPlugin(
            config={"session_idle_minutes": "abc", "bridge_timeout": {}},
            now=Clock(),
            store_dir=Path(tempfile.gettempdir()) / "gvm3",
        )
        self.assertEqual(plugin.session_idle_minutes, 10)
        self.assertEqual(plugin.bridge_timeout, 30.0)

    def test_data_dir_states(self) -> None:
        self.assertEqual(vm.data_dir({}), _PLUGIN_DIR / "data")
        self.assertEqual(vm.data_dir({"data_dir": "var"}), _PLUGIN_DIR / "var")

    def test_toml_vision_subtable_flattened(self) -> None:
        """`[config.vision]` 子表要摊平成 `vision_*` 键。"""
        config = vm._load_config()
        self.assertIn("vision_enabled", config)
        self.assertIn("vision_max_tokens", config)
        self.assertIn("vision_system_prompt", config)
        self.assertNotIn("vision", config)
        self.assertFalse(config["enabled"])
        self.assertTrue(config["require_user_session"])


class StoreTests(Base):
    def test_atomic_write(self) -> None:
        self.plugin_instance.save_state()
        self.assertFalse((self.dir / "state.json.tmp").exists())

    def test_bad_json_quarantined(self) -> None:
        (self.dir / "state.json").write_bytes(b"{nope")
        reloaded = self.reload()
        self.assertTrue((self.dir / "state.json.bad").is_file())
        self.assertTrue(reloaded.state_store.warnings)

    def test_save_failure(self) -> None:
        store = vm.Store(Path("\x00bad") / "x.json")
        self.assertFalse(store.save({}))
        self.assertTrue(store.warnings)

    def test_state_roundtrip(self) -> None:
        self.plugin_instance.turn_on(30, "admin")
        reloaded = self.reload()
        self.assertTrue(reloaded.switch_status()["on"])
        self.assertEqual(reloaded.switch.enabled_by, "admin")


if __name__ == "__main__":
    unittest.main()
