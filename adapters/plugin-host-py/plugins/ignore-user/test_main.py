"""ignore-user 的单元测试。

覆盖：模式/范围归一化、名单清洗、身份解析（六+五键 + 文本兜底）、指令名解析、
自救豁免、状态存储（热加载/原子写/BOM/坏文件保留/名单增删）、
三层钩子（turn_begin / llm_request / llm_response）、六个工具。
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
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


iu = _load_main()


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


class HookCtx:
    def __init__(self, hook: str, payload: dict) -> None:
        self.hook = hook
        self.payload = payload

    def get(self, key, default=None):
        return self.payload.get(key, default)


class NormalizeTest(unittest.TestCase):
    def test_mode(self):
        self.assertEqual(iu.normalize_mode("chat"), iu.MODE_CHAT)
        self.assertEqual(iu.normalize_mode("仅聊天"), iu.MODE_CHAT)
        self.assertEqual(iu.normalize_mode("full"), iu.MODE_FULL)
        self.assertEqual(iu.normalize_mode(""), iu.MODE_FULL)
        self.assertEqual(iu.normalize_mode(None), iu.MODE_FULL)

    def test_scope(self):
        self.assertEqual(iu.normalize_scope("all"), iu.SCOPE_ALL)
        self.assertEqual(iu.normalize_scope("全局"), iu.SCOPE_ALL)
        self.assertEqual(iu.normalize_scope("user"), iu.SCOPE_USER)
        self.assertEqual(iu.normalize_scope("乱写"), iu.SCOPE_USER)


class CleanListTest(unittest.TestCase):
    def test_list_and_text(self):
        self.assertEqual(iu.clean_list(["a", " b ", ""]), ["a", "b"])
        self.assertEqual(iu.clean_list("a,b，c、d;e\nf"), ["a", "b", "c", "d", "e", "f"])

    def test_negative_and_dedupe(self):
        self.assertEqual(iu.clean_list(["-1004294040703", "-1004294040703", "1"]), ["-1004294040703", "1"])

    def test_empty(self):
        for value in ([], "", None):
            with self.subTest(value=value):
                self.assertEqual(iu.clean_list(value), [])


class IdentityTest(unittest.TestCase):
    def test_sender_keys(self):
        for key in iu.SENDER_KEYS:
            with self.subTest(key=key):
                got = iu.identity_from({key: "42"})
                self.assertEqual(got["sender"], "42")
                self.assertEqual(got["sender_source"], f"payload.{key}")

    def test_group_keys(self):
        for key in iu.GROUP_KEYS:
            with self.subTest(key=key):
                self.assertEqual(iu.identity_from({key: "9"})["group"], "9")

    def test_both(self):
        got = iu.identity_from({"sender_id": "1", "group_id": "2"})
        self.assertEqual((got["sender"], got["group"]), ("1", "2"))

    def test_empty(self):
        for payload in ({}, None, [], {"user_text": "你好"}):
            with self.subTest(payload=payload):
                got = iu.identity_from(payload)
                self.assertEqual(got["sender"], "")
                self.assertEqual(got["group"], "")

    def test_blank_skipped(self):
        self.assertEqual(iu.identity_from({"sender_id": "   "})["sender"], "")


class GroupFromTextTest(unittest.TestCase):
    def test_prefixed(self):
        self.assertEqual(iu.group_from_text("[群 1098173324] 你好"), "1098173324")

    def test_negative(self):
        self.assertEqual(iu.group_from_text("-1004294040703 hi"), "-1004294040703")

    def test_short_ignored(self):
        self.assertEqual(iu.group_from_text("我有 1234 块"), "")

    def test_empty(self):
        self.assertEqual(iu.group_from_text(""), "")
        self.assertEqual(iu.group_from_text(None), "")  # type: ignore[arg-type]


class LookalikeTest(unittest.TestCase):
    def test_user_text(self):
        self.assertEqual(iu.lookalike_group_from_payload({"user_text": "[群 1098173324] x"}), "1098173324")

    def test_messages(self):
        payload = {"messages": [{"role": "user", "content": "群 1234567 说话"}]}
        self.assertEqual(iu.lookalike_group_from_payload(payload), "1234567")

    def test_none(self):
        self.assertEqual(iu.lookalike_group_from_payload({"user_text": "你好"}), "")
        self.assertEqual(iu.lookalike_group_from_payload(None), "")


class CommandNameTest(unittest.TestCase):
    def test_prefixes(self):
        self.assertEqual(iu.command_name("/全局静默 on"), "全局静默")
        self.assertEqual(iu.command_name("!忽略开关"), "忽略开关")
        self.assertEqual(iu.command_name("／忽略开关"), "忽略开关")

    def test_bare_prefix(self):
        self.assertEqual(iu.command_name("/"), "")
        self.assertEqual(iu.command_name(""), "")

    def test_no_prefix(self):
        self.assertEqual(iu.command_name("全局静默"), "")


class EscapeTest(unittest.TestCase):
    def test_escape_commands(self):
        self.assertTrue(iu.is_escape(["/全局静默 on"]))
        self.assertTrue(iu.is_escape(["!忽略开关"]))

    def test_non_escape(self):
        self.assertFalse(iu.is_escape(["/抽卡"]))
        self.assertFalse(iu.is_escape(["你好"]))
        self.assertFalse(iu.is_escape([]))


class IgnoreStateTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "ignore_list.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_defaults_when_missing(self):
        state = iu.IgnoreState(self.path, ignore_list=["1"], group_list=["2"])
        self.assertEqual(state.ignore_set, {"1"})
        self.assertEqual(state.ignore_groups, {"2"})

    def test_add_remove_users(self):
        state = iu.IgnoreState(self.path)
        self.assertEqual(state.add_users(["1", "1", "2"]), ["1", "2"])
        self.assertEqual(state.add_users(["1"]), [])  # 已在名单
        self.assertEqual(state.remove_users(["1", "9"]), ["1"])

    def test_add_remove_groups(self):
        state = iu.IgnoreState(self.path)
        self.assertEqual(state.add_groups(["-100"]), ["-100"])
        self.assertEqual(state.remove_groups(["-100"]), ["-100"])

    def test_persists_to_disk(self):
        state = iu.IgnoreState(self.path)
        state.add_users(["1"])
        data = json.loads(self.path.read_bytes().decode("utf-8"))
        self.assertEqual(data["ignore_list"], ["1"])

    def test_hot_reload(self):
        state = iu.IgnoreState(self.path)
        self.assertEqual(state.ignore_set, set())
        self.path.write_bytes(json.dumps({"ignore_list": ["7"]}).encode("utf-8"))
        state.refresh()
        self.assertEqual(state.ignore_set, {"7"})

    def test_bom_tolerated(self):
        self.path.write_bytes(b"\xef\xbb\xbf" + json.dumps({"enabled": False}).encode("utf-8"))
        state = iu.IgnoreState(self.path)
        self.assertFalse(state.enabled)

    def test_bad_json_keeps_memory(self):
        state = iu.IgnoreState(self.path, ignore_list=["1"])
        self.path.write_bytes(b"{ bad")
        state.refresh()
        self.assertEqual(state.ignore_set, {"1"})
        self.assertTrue(state.load_error)

    def test_non_object_rejected(self):
        self.path.write_bytes(b"[]")
        state = iu.IgnoreState(self.path)
        self.assertTrue(state.load_error)

    def test_mode_scope_setters(self):
        state = iu.IgnoreState(self.path)
        state.set_mode("chat")
        state.set_scope("all")
        state.set_enabled(False)
        reloaded = iu.IgnoreState(self.path)
        self.assertEqual(reloaded.mode, iu.MODE_CHAT)
        self.assertEqual(reloaded.scope, iu.SCOPE_ALL)
        self.assertFalse(reloaded.enabled)

    def test_no_tmp_left(self):
        state = iu.IgnoreState(self.path)
        state.add_users(["1"])
        self.assertFalse(self.path.with_suffix(".json.tmp").exists())

    def test_snapshot(self):
        state = iu.IgnoreState(self.path, ignore_list=["1"], group_list=["2"])
        snap = state.snapshot()
        self.assertEqual(snap["ignore_list"], ["1"])
        self.assertEqual(snap["group_list"], ["2"])


class MatchedTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "ignore_list.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _plugin(self, **cfg):
        base = {"state_path": str(self.path), "log_blocked": False}
        base.update(cfg)
        return iu.IgnoreUserPlugin(config=base)

    def test_user_match(self):
        inst = self._plugin()
        inst.state.add_users(["42"])
        self.assertTrue(inst.matched({"sender_id": "42"})["matched"])

    def test_group_match(self):
        inst = self._plugin()
        inst.state.add_groups(["999"])
        self.assertTrue(inst.matched({"group_id": "999"})["matched"])

    def test_group_matches_all_members(self):
        """群维度命中时该群所有成员都算 —— 不需要知道是谁发的。"""
        inst = self._plugin()
        inst.state.add_groups(["999"])
        self.assertTrue(inst.matched({"group_id": "999", "sender_id": "anyone"})["matched"])

    def test_scope_all_matches_everything(self):
        inst = self._plugin()
        inst.state.set_scope("all")
        self.assertTrue(inst.matched({})["matched"])

    def test_disabled_never_matches(self):
        inst = self._plugin()
        inst.state.set_enabled(False)
        inst.state.set_scope("all")
        self.assertFalse(inst.matched({})["matched"])

    def test_no_identity_explains_why(self):
        """拿不到身份时必须说清「判不了」，不能假装判过了。"""
        inst = self._plugin()
        inst.state.add_users(["42"])
        decision = inst.matched({"user_text": "你好"})
        self.assertFalse(decision["matched"])
        self.assertIn("拿不到", decision["reason"])

    def test_lookalike_group_enables_match(self):
        inst = self._plugin()
        inst.state.add_groups(["1098173324"])
        decision = inst.matched({"user_text": "[群 1098173324] 你好"})
        self.assertTrue(decision["matched"])
        self.assertIn("lookalike", decision["group_source"])

    def test_unmatched_reason(self):
        inst = self._plugin()
        inst.state.add_users(["42"])
        self.assertEqual(inst.matched({"sender_id": "7"})["reason"], "未命中任何名单")


class ShouldBlockTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.plugin = iu.IgnoreUserPlugin(
            config={"state_path": str(Path(self._tmp.name) / "s.json"), "log_blocked": False}
        )
        self.plugin.state.add_users(["42"])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_full_mode_blocks(self):
        self.assertTrue(self.plugin._should_block({"sender_id": "42"})["matched"])

    def test_chat_mode_does_not_block_turn(self):
        """chat 模式只该影响 AI 对话，不拦整轮。"""
        self.plugin.state.set_mode("chat")
        self.assertFalse(self.plugin._should_block({"sender_id": "42"})["matched"])

    def test_escape_command_exempts(self):
        self.plugin.state.set_scope("all")
        decision = self.plugin._should_block({"user_text": "/全局静默 off"})
        self.assertFalse(decision["matched"])
        self.assertIn("豁免", decision["reason"])

    def test_non_escape_still_blocked_in_scope_all(self):
        self.plugin.state.set_scope("all")
        self.assertTrue(self.plugin._should_block({"user_text": "/抽卡"})["matched"])


class HookTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.plugin = iu.IgnoreUserPlugin(
            config={"state_path": str(Path(self._tmp.name) / "s.json"), "log_blocked": False}
        )
        self.plugin.state.add_users(["42"])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _turn(self, payload):
        return plugin_api.run_sync(
            plugin_api.invoke(self.plugin.guard_turn, HookCtx("on_turn_begin", payload))
        )

    def _request(self, payload):
        return plugin_api.run_sync(
            plugin_api.invoke(self.plugin.guard_request, HookCtx("on_llm_request", payload))
        )

    def _response(self, payload):
        return plugin_api.run_sync(
            plugin_api.invoke(self.plugin.guard_response, HookCtx("on_llm_response", payload))
        )

    def test_turn_blocks(self):
        outcome = self._turn({"sender_id": "42", "user_text": "你好"})
        self.assertIsInstance(outcome, plugin_api.Blocked)

    def test_turn_passes_other(self):
        self.assertIsInstance(self._turn({"sender_id": "7", "user_text": "你好"}), plugin_api.Continue)

    def test_request_blocks(self):
        outcome = self._request({"sender_id": "42", "messages": [{"role": "user", "content": "你好"}]})
        self.assertIsInstance(outcome, plugin_api.Blocked)

    def test_response_clears_text(self):
        """层3：命中就把 text 清空，而不是发一句解释。"""
        outcome = self._response({"sender_id": "42", "text": "我是回复", "user_text": "你好"})
        self.assertIsInstance(outcome, plugin_api.Modified)
        self.assertEqual(outcome.payload["text"], "")

    def test_response_keeps_other_payload_fields(self):
        outcome = self._response({"sender_id": "42", "text": "回复", "user_text": "原话"})
        self.assertEqual(outcome.payload["user_text"], "原话")

    def test_response_passes_unmatched(self):
        self.assertIsInstance(self._response({"sender_id": "7", "text": "回复"}), plugin_api.Continue)

    def test_response_escape_command(self):
        self.plugin.state.set_scope("all")
        outcome = self._response({"text": "回复", "user_text": "/忽略开关 off"})
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_response_blocked_when_silence_disabled(self):
        plugin = iu.IgnoreUserPlugin(
            config={
                "state_path": str(Path(self._tmp.name) / "s2.json"),
                "log_blocked": False,
                "silence_outbound": False,
            }
        )
        plugin.state.add_users(["42"])
        outcome = plugin_api.run_sync(
            plugin_api.invoke(plugin.guard_response, HookCtx("on_llm_response", {"sender_id": "42", "text": "x"}))
        )
        self.assertIsInstance(outcome, plugin_api.Blocked)

    def test_counters(self):
        self._turn({"sender_id": "42"})
        self._request({"sender_id": "42"})
        self._response({"sender_id": "42", "text": "x"})
        self.assertEqual(self.plugin._blocks, 2)
        self.assertEqual(self.plugin._outbound, 1)

    def test_identity_seen_flag(self):
        self.assertFalse(self.plugin._identity_seen)
        self._turn({"sender_id": "7"})
        self.assertTrue(self.plugin._identity_seen)

    def test_last_capped(self):
        for _ in range(30):
            self._turn({"sender_id": "7"})
        self.assertLessEqual(len(self.plugin._last), 20)


class ToolTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.registry = plugin_api.Registry()
        with plugin_api.use_registry(self.registry):
            plugin_api.plugin(
                id=iu.PLUGIN_ID,
                version=iu.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
            )(iu.IgnoreUserPlugin)
        self.plugin = iu.IgnoreUserPlugin(
            config={"state_path": str(Path(self._tmp.name) / "s.json"), "log_blocked": False}
        )
        self.registry.bind(iu.PLUGIN_ID, self.plugin)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _tool(self, name: str, args: dict | None = None):
        record = self.registry.get_tool(name)
        self.assertIsNotNone(record, f"工具 {name} 没注册")
        return plugin_api.run_sync(plugin_api.invoke(record.callable(), args or {}))

    def test_list_empty(self):
        result = self._tool("ignore_user_list")
        self.assertTrue(result["ok"])
        self.assertEqual(result["user_count"], 0)
        self.assertEqual(result["group_count"], 0)

    def test_add_and_remove_users(self):
        added = self._tool("ignore_user_add", {"ids": ["42", "43"]})
        self.assertEqual(added["added"], ["42", "43"])
        removed = self._tool("ignore_user_remove", {"ids": ["42"]})
        self.assertEqual(removed["removed"], ["42"])
        self.assertEqual(removed["total"], 1)

    def test_add_groups(self):
        result = self._tool("ignore_user_add", {"target": "group", "ids": ["-100"]})
        self.assertEqual(result["target"], "group")
        self.assertEqual(result["added"], ["-100"])

    def test_add_rejects_bad_args(self):
        self.assertFalse(self._tool("ignore_user_add", {"ids": []})["ok"])
        self.assertFalse(self._tool("ignore_user_add", {"ids": ["1"], "target": "world"})["ok"])

    def test_toggle_enabled(self):
        result = self._tool("ignore_user_toggle", {"value": "off"})
        self.assertTrue(result["ok"])
        self.assertFalse(result["value"])
        self.assertFalse(self.plugin.state.enabled)

    def test_toggle_mode(self):
        result = self._tool("ignore_user_toggle", {"kind": "mode", "value": "chat"})
        self.assertEqual(result["value"], iu.MODE_CHAT)

    def test_toggle_scope_all_warns(self):
        result = self._tool("ignore_user_toggle", {"kind": "scope", "value": "all"})
        self.assertEqual(result["value"], iu.SCOPE_ALL)
        self.assertIn("恢复", result["note"])

    def test_toggle_rejects_bad(self):
        self.assertFalse(self._tool("ignore_user_toggle", {"value": ""})["ok"])
        self.assertFalse(self._tool("ignore_user_toggle", {"value": "maybe"})["ok"])
        self.assertFalse(self._tool("ignore_user_toggle", {"kind": "mode", "value": "x"})["ok"])
        self.assertFalse(self._tool("ignore_user_toggle", {"kind": "scope", "value": "x"})["ok"])
        self.assertFalse(self._tool("ignore_user_toggle", {"kind": "nope", "value": "on"})["ok"])

    def test_check_tool(self):
        self.plugin.state.add_users(["42"])
        result = self._tool("ignore_user_check", {"sender_id": "42"})
        self.assertTrue(result["ok"])
        self.assertTrue(result["matched"])
        self.assertTrue(result["would_block_turn"])

    def test_check_tool_escape(self):
        self.plugin.state.set_scope("all")
        result = self._tool("ignore_user_check", {"text": "/全局静默 off"})
        self.assertTrue(result["escape"])
        self.assertFalse(result["would_block_turn"])

    def test_status_declares_missing(self):
        result = self._tool("ignore_user_status")
        self.assertFalse(result["identity_available"])
        self.assertFalse(result["silent_supported"])
        self.assertTrue(any("sender_id" in item for item in result["missing"]))
        self.assertTrue(any("丢弃回复" in item for item in result["missing"]))
        self.assertTrue(any("handler 分发器" in item for item in result["missing"]))

    def test_persistence_across_instances(self):
        self._tool("ignore_user_add", {"ids": ["42"]})
        fresh = iu.IgnoreUserPlugin(
            config={"state_path": str(Path(self._tmp.name) / "s.json"), "log_blocked": False}
        )
        self.assertEqual(fresh.state.ignore_set, {"42"})


class RegistrationTest(unittest.TestCase):
    def test_hooks_and_tools(self):
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            plugin_api.plugin(
                id=iu.PLUGIN_ID,
                version=iu.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
            )(iu.IgnoreUserPlugin)
        self.assertEqual(
            sorted(registry.hooks), ["on_llm_request", "on_llm_response", "on_turn_begin"]
        )
        self.assertEqual(len(registry.tools), 6)

    def test_priority_is_first(self):
        """「完全不例外」要求它排在所有判定类钩子之前。"""
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            plugin_api.plugin(
                id=iu.PLUGIN_ID,
                version=iu.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS],
            )(iu.IgnoreUserPlugin)
        for name, records in registry.hooks.items():
            for record in records:
                self.assertEqual(record.priority, 1, f"{name} 的 priority 应为 1")

    def test_state_file_name_matches_original(self):
        """与原插件同名，方便直接搬文件过来。"""
        self.assertEqual(iu.STATE_FILE, "ignore_list.json")

    def test_manifest_id_matches(self):
        raw = (HERE / "plugin.toml").read_bytes().decode("utf-8")
        self.assertIn(f'id = "{iu.PLUGIN_ID}"', raw)

    def test_no_network_imports(self):
        source = (HERE / "main.py").read_bytes().decode("utf-8")
        for banned in ("urllib.request", "http.client", "aiohttp", "requests", "socket"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)


if __name__ == "__main__":
    unittest.main()
