"""group-llm-guard 的单元测试。

覆盖：名单归一化（含负数 chat_id）、模式归一化、五候选比对、黑/白名单判定、
群上下文解析（显式键 / 文本捞取 / 无群上下文）、指令放行、两级钩子、四个工具。

关键点：**群标识缺失时的行为必须被锁住** —— 默认放行、`block_when_no_group`
开启时拦截。这是 partial 状态下最容易出错的地方。
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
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


gl = _load_main()


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


class HookCtx:
    def __init__(self, hook: str, payload: dict) -> None:
        self.hook = hook
        self.payload = payload

    def get(self, key, default=None):
        return self.payload.get(key, default)


class NormalizeGroupsTest(unittest.TestCase):
    def test_list(self):
        self.assertEqual(gl.normalize_groups(["1", " 2 ", ""]), ["1", "2"])

    def test_text_separators(self):
        self.assertEqual(
            gl.normalize_groups("1,2，3、4;5\n6"), ["1", "2", "3", "4", "5", "6"]
        )

    def test_negative_chat_id(self):
        """Telegram 的 chat_id 是负数，不能被过滤掉。"""
        self.assertEqual(gl.normalize_groups(["-1004294040703"]), ["-1004294040703"])

    def test_dedupes(self):
        self.assertEqual(gl.normalize_groups(["1", "1", "2"]), ["1", "2"])

    def test_empty(self):
        for value in ([], "", None, ()):
            with self.subTest(value=value):
                self.assertEqual(gl.normalize_groups(value), [])


class NormalizeModeTest(unittest.TestCase):
    def test_whitelist_spellings(self):
        for value in ("white", "whitelist", "白名单", "白", " WHITE "):
            with self.subTest(value=value):
                self.assertEqual(gl.normalize_mode(value), gl.MODE_WHITELIST)

    def test_blacklist_default(self):
        for value in ("black", "blacklist", "黑名单", "", None, "nonsense"):
            with self.subTest(value=value):
                self.assertEqual(gl.normalize_mode(value), gl.MODE_BLACKLIST)


class GroupCandidatesTest(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(gl.group_candidates("123"), {"123"})

    def test_with_platform(self):
        self.assertEqual(
            gl.group_candidates("123", platform="aiocqhttp"),
            {"123", "aiocqhttp:123"},
        )

    def test_with_platform_id(self):
        self.assertEqual(
            gl.group_candidates("123", platform_id="qq_official"),
            {"123", "qq_official:123"},
        )

    def test_empty(self):
        self.assertEqual(gl.group_candidates(""), set())


class IsGroupListedTest(unittest.TestCase):
    def test_plain_hit(self):
        self.assertTrue(gl.is_group_listed("123", ["123", "456"]))

    def test_platform_prefixed_hit(self):
        """名单里写 `aiocqhttp:123` 时，纯群号 123 也要命中。"""
        self.assertTrue(gl.is_group_listed("123", ["aiocqhttp:123"], platform="aiocqhttp"))

    def test_wrong_platform_miss(self):
        """同一个群号、不同平台 —— 不能命中，这正是五候选的意义。"""
        self.assertFalse(gl.is_group_listed("123", ["qq_official:123"], platform="aiocqhttp"))

    def test_empty_list(self):
        self.assertFalse(gl.is_group_listed("123", []))

    def test_empty_group_id(self):
        self.assertFalse(gl.is_group_listed("", ["123"]))


class IsGroupBlockedTest(unittest.TestCase):
    def test_blacklist_mode(self):
        self.assertTrue(
            gl.is_group_blocked("1", whitelist_mode=False, enabled_groups=[], disabled_groups=["1"])
        )
        self.assertFalse(
            gl.is_group_blocked("2", whitelist_mode=False, enabled_groups=[], disabled_groups=["1"])
        )

    def test_whitelist_mode(self):
        self.assertFalse(
            gl.is_group_blocked("1", whitelist_mode=True, enabled_groups=["1"], disabled_groups=[])
        )
        self.assertTrue(
            gl.is_group_blocked("2", whitelist_mode=True, enabled_groups=["1"], disabled_groups=[])
        )

    def test_empty_whitelist_blocks_everything(self):
        """白名单为空 = 所有群都拦。这是原插件的语义，容易被忽略。"""
        self.assertTrue(
            gl.is_group_blocked("999", whitelist_mode=True, enabled_groups=[], disabled_groups=[])
        )


class LookalikeTest(unittest.TestCase):
    def test_extracts_from_prefixed_text(self):
        self.assertEqual(gl.lookalike_group_id("[群 1098173324] 你好"), "1098173324")

    def test_extracts_negative(self):
        self.assertEqual(gl.lookalike_group_id("-1004294040703 hi"), "-1004294040703")

    def test_short_numbers_ignored(self):
        """4 位数不算群号 —— 否则「我有 1234 块钱」会被当成群。"""
        self.assertEqual(gl.lookalike_group_id("我有 1234 块钱"), "")

    def test_empty(self):
        for text in ("", "   ", "没有数字"):
            with self.subTest(text=text):
                self.assertEqual(gl.lookalike_group_id(text), "")


class ResolveGroupTest(unittest.TestCase):
    def test_explicit_keys_win(self):
        for key in gl.GROUP_KEYS:
            with self.subTest(key=key):
                got = gl.resolve_group({key: "123", "user_text": "[群 999] hi"})
                self.assertEqual(got["group_id"], "123")
                self.assertEqual(got["source"], f"payload.{key}")

    def test_platform_captured(self):
        got = gl.resolve_group({"group_id": "1", "platform": "aiocqhttp", "platform_id": "pid"})
        self.assertEqual(got["platform"], "aiocqhttp")
        self.assertEqual(got["platform_id"], "pid")

    def test_falls_back_to_user_text(self):
        got = gl.resolve_group({"user_text": "[群 1098173324] 你好"})
        self.assertEqual(got["group_id"], "1098173324")
        self.assertIn("lookalike", got["source"])

    def test_falls_back_to_messages(self):
        got = gl.resolve_group({"messages": [{"role": "user", "content": "群 123456789 说话"}]})
        self.assertEqual(got["group_id"], "123456789")

    def test_no_group(self):
        for payload in ({}, None, [], {"user_text": "你好"}):
            with self.subTest(payload=payload):
                got = gl.resolve_group(payload)
                self.assertEqual(got["group_id"], "")
                self.assertEqual(got["source"], "")


class LooksLikeCommandTest(unittest.TestCase):
    def test_prefixes(self):
        for text in ("/抽卡", "!签到", "#help", "／抽卡", "！签到"):
            with self.subTest(text=text):
                self.assertTrue(gl.looks_like_command(text))

    def test_bare_prefix(self):
        for text in ("/", "   ", ""):
            with self.subTest(text=text):
                self.assertFalse(gl.looks_like_command(text))

    def test_plain(self):
        self.assertFalse(gl.looks_like_command("今天天气"))


class JudgeTest(unittest.TestCase):
    def _plugin(self, **cfg):
        base = {"log_blocked": False}
        base.update(cfg)
        return gl.GroupLlmGuardPlugin(config=base)

    def test_blacklist_hit_blocks(self):
        inst = self._plugin(disabled_group_ids=["123"])
        decision = inst.judge({"group_id": "123", "user_text": "你好"})
        self.assertTrue(decision["blocked"])

    def test_blacklist_other_group_passes(self):
        inst = self._plugin(disabled_group_ids=["123"])
        self.assertFalse(inst.judge({"group_id": "456", "user_text": "你好"})["blocked"])

    def test_whitelist_blocks_unlisted(self):
        inst = self._plugin(whitelist_mode=True, enabled_group_ids=["123"])
        self.assertTrue(inst.judge({"group_id": "456", "user_text": "你好"})["blocked"])
        self.assertFalse(inst.judge({"group_id": "123", "user_text": "你好"})["blocked"])

    def test_command_passes_in_blocked_group(self):
        """被拦群里的指令要放行 —— 原插件 allow_command_llm 的语义。"""
        inst = self._plugin(disabled_group_ids=["123"], allow_command_llm=True)
        decision = inst.judge({"group_id": "123", "user_text": "/抽卡"})
        self.assertFalse(decision["blocked"])
        self.assertTrue(decision["is_command"])

    def test_command_blocked_when_disallowed(self):
        inst = self._plugin(disabled_group_ids=["123"], allow_command_llm=False)
        self.assertTrue(inst.judge({"group_id": "123", "user_text": "/抽卡"})["blocked"])

    def test_command_detected_in_messages(self):
        inst = self._plugin(disabled_group_ids=["123"], allow_command_llm=True)
        decision = inst.judge(
            {"group_id": "123", "messages": [{"role": "user", "content": "/签到"}]}
        )
        self.assertFalse(decision["blocked"])
        self.assertTrue(decision["is_command"])

    def test_no_group_passes_by_default(self):
        """群标识缺失时默认放行 —— partial 状态下最安全的选择。"""
        inst = self._plugin(disabled_group_ids=["123"])
        decision = inst.judge({"user_text": "你好"})
        self.assertFalse(decision["blocked"])
        self.assertTrue(decision.get("no_group"))
        self.assertIn("无从判断", decision["reason"])

    def test_no_group_blocks_when_configured(self):
        inst = self._plugin(disabled_group_ids=["123"], block_when_no_group=True)
        decision = inst.judge({"user_text": "你好"})
        self.assertTrue(decision["blocked"])
        self.assertTrue(decision.get("no_group"))

    def test_disabled_plugin_passes(self):
        inst = self._plugin(enabled=False, disabled_group_ids=["123"])
        decision = inst.judge({"group_id": "123"})
        self.assertFalse(decision["blocked"])
        self.assertIn("停用", decision["reason"])

    def test_platform_specific_listing(self):
        """名单写 `aiocqhttp:123`，带平台名时命中、不带时不命中。"""
        inst = self._plugin(disabled_group_ids=["aiocqhttp:123"])
        self.assertTrue(inst.judge({"group_id": "123", "platform": "aiocqhttp"})["blocked"])
        self.assertFalse(inst.judge({"group_id": "123", "platform": "qq_official"})["blocked"])


class HookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.plugin = gl.GroupLlmGuardPlugin(
            config={"log_blocked": False, "disabled_group_ids": ["123"]}
        )

    def _turn(self, payload):
        return plugin_api.run_sync(
            plugin_api.invoke(self.plugin.guard_turn, HookCtx("on_turn_begin", payload))
        )

    def _request(self, payload):
        return plugin_api.run_sync(
            plugin_api.invoke(self.plugin.guard_request, HookCtx("on_llm_request", payload))
        )

    def test_turn_begin_blocks(self):
        outcome = self._turn({"group_id": "123", "user_text": "你好"})
        self.assertIsInstance(outcome, plugin_api.Blocked)
        self.assertTrue(outcome.reason)

    def test_turn_begin_passes(self):
        self.assertIsInstance(self._turn({"group_id": "456", "user_text": "你好"}), plugin_api.Continue)

    def test_llm_request_blocks(self):
        """兜底点独立工作 —— 前面的钩子可能改写文本。"""
        outcome = self._request({"group_id": "123", "messages": [{"role": "user", "content": "你好"}]})
        self.assertIsInstance(outcome, plugin_api.Blocked)

    def test_both_phases_counted(self):
        self._turn({"group_id": "123"})
        self._request({"group_id": "123", "messages": []})
        self.assertEqual(self.plugin._checks, 2)
        self.assertEqual(self.plugin._blocks, 2)

    def test_lookalike_text_enables_guard(self):
        """宿主不给群号，但消息里带群号 → 守卫仍然生效。

        用 9 位群号（真实形态）：4 位以下的数字不算群号，
        否则「我有 1234 块钱」会被当成群。
        """
        plugin = gl.GroupLlmGuardPlugin(
            config={"log_blocked": False, "disabled_group_ids": ["1098173324"]}
        )
        outcome = plugin_api.run_sync(
            plugin_api.invoke(plugin.guard_turn, HookCtx("on_turn_begin", {"user_text": "[群 1098173324] 你好"}))
        )
        self.assertIsInstance(outcome, plugin_api.Blocked)

    def test_group_seen_flag(self):
        self.assertFalse(self.plugin._group_seen)
        self._turn({"group_id": "456"})
        self.assertTrue(self.plugin._group_seen)

    def test_last_capped(self):
        for _ in range(30):
            self._turn({"group_id": "456"})
        self.assertLessEqual(len(self.plugin._last), 20)


class ToolTest(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = plugin_api.Registry()
        with plugin_api.use_registry(self.registry):
            plugin_api.plugin(
                id=gl.PLUGIN_ID,
                version=gl.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
            )(gl.GroupLlmGuardPlugin)
        self.plugin = gl.GroupLlmGuardPlugin(
            config={"log_blocked": False, "disabled_group_ids": ["123"]}
        )
        self.registry.bind(gl.PLUGIN_ID, self.plugin)

    def _tool(self, name: str, args: dict | None = None):
        record = self.registry.get_tool(name)
        self.assertIsNotNone(record, f"工具 {name} 没注册")
        return plugin_api.run_sync(plugin_api.invoke(record.callable(), args or {}))

    def test_status_without_group(self):
        result = self._tool("group_llm_status")
        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], gl.MODE_BLACKLIST)
        self.assertEqual(result["disabled_group_ids"], ["123"])
        self.assertNotIn("group", result)

    def test_status_with_group(self):
        result = self._tool("group_llm_status", {"group_id": "123"})
        self.assertTrue(result["group"]["blocked"])
        self.assertEqual(result["group"]["listed_as"], ["123"])

    def test_status_declares_missing(self):
        result = self._tool("group_llm_status")
        self.assertFalse(result["group_scoped"])
        self.assertTrue(any("group_id" in item for item in result["missing"]))
        self.assertTrue(any("静默" in item for item in result["missing"]))

    def test_set_group_blacklist(self):
        result = self._tool("group_llm_set", {"group_id": "999", "enabled": False})
        self.assertTrue(result["ok"])
        self.assertEqual(result["list_name"], "disabled_group_ids")
        self.assertIn("999", result["mode_list"])
        # 不假装持久化
        self.assertFalse(result["persisted"])

    def test_set_group_removes_from_list(self):
        self._tool("group_llm_set", {"group_id": "123", "enabled": True})
        self.assertNotIn("123", self.plugin.disabled_groups)

    def test_set_group_whitelist_mode(self):
        self.plugin.whitelist_mode = True
        self.plugin.enabled_groups = []
        result = self._tool("group_llm_set", {"group_id": "999", "enabled": True})
        self.assertEqual(result["list_name"], "enabled_group_ids")
        self.assertEqual(self.plugin.enabled_groups, ["999"])

    def test_set_group_rejects_bad_args(self):
        self.assertFalse(self._tool("group_llm_set", {"group_id": "", "enabled": False})["ok"])
        self.assertFalse(self._tool("group_llm_set", {"group_id": "1", "enabled": "no"})["ok"])

    def test_switch_mode_read(self):
        result = self._tool("group_llm_switch_mode")
        self.assertEqual(result["mode"], gl.MODE_BLACKLIST)
        self.assertIn("hint", result)

    def test_switch_mode_write(self):
        result = self._tool("group_llm_switch_mode", {"mode": "白名单"})
        self.assertEqual(result["mode"], gl.MODE_WHITELIST)
        self.assertTrue(self.plugin.whitelist_mode)
        self.assertFalse(result["persisted"])

    def test_check_tool(self):
        result = self._tool("group_llm_check", {"group_id": "123"})
        self.assertTrue(result["ok"])
        self.assertTrue(result["blocked"])
        self.assertEqual(result["listed_as"], ["123"])

    def test_check_tool_with_command_text(self):
        result = self._tool("group_llm_check", {"group_id": "123", "text": "/抽卡"})
        self.assertTrue(result["is_command"])
        self.assertFalse(result["blocked"])

    def test_check_tool_rejects_empty(self):
        self.assertFalse(self._tool("group_llm_check", {"group_id": ""})["ok"])


class RegistrationTest(unittest.TestCase):
    def test_hooks_and_tools(self):
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            plugin_api.plugin(
                id=gl.PLUGIN_ID,
                version=gl.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
            )(gl.GroupLlmGuardPlugin)
        self.assertEqual(sorted(registry.hooks), ["on_llm_request", "on_turn_begin"])
        self.assertEqual(
            sorted(registry.tools),
            [
                "group_llm_check",
                "group_llm_set",
                "group_llm_status",
                "group_llm_switch_mode",
            ],
        )

    def test_manifest_id_matches(self):
        raw = (HERE / "plugin.toml").read_bytes().decode("utf-8")
        self.assertIn(f'id = "{gl.PLUGIN_ID}"', raw)

    def test_no_network_imports(self):
        source = (HERE / "main.py").read_bytes().decode("utf-8")
        for banned in ("urllib.request", "http.client", "aiohttp", "requests", "socket"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)


if __name__ == "__main__":
    unittest.main()
