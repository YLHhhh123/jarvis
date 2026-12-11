"""cmd-guard 的单元测试。

覆盖：指令识别（前缀 / 已知指令名 / 全角 / 中文名 / 光前缀不拦）、白名单、
两级钩子（on_turn_begin 省整轮、on_llm_request 兜底）、空 reply 的降级、
工具返回形状、注册结果。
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


cg = _load_main()


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


class HookCtx:
    def __init__(self, hook: str, payload: dict) -> None:
        self.hook = hook
        self.payload = payload

    def get(self, key, default=None):
        return self.payload.get(key, default)


class ParseListTest(unittest.TestCase):
    def test_splits_on_all_separators(self):
        """原插件 `_parse_list` 的分隔符集合要完整保留，配置迁移才不用改。"""
        self.assertEqual(cg.parse_list("抽卡,点歌，签到、帮助;状态\n菜单"), ["抽卡", "点歌", "签到", "帮助", "状态", "菜单"])

    def test_accepts_list(self):
        self.assertEqual(cg.parse_list(["/", "!", "  ", "/"]), ["/", "!"])

    def test_empty(self):
        for value in ("", None, [], ()):
            with self.subTest(value=value):
                self.assertEqual(cg.parse_list(value), [])


class DetectCommandTest(unittest.TestCase):
    def test_half_width_prefix(self):
        hit = cg.detect_command("/抽卡")
        self.assertIsNotNone(hit)
        self.assertEqual(hit["name"], "抽卡")
        self.assertEqual(hit["prefix"], "/")
        self.assertEqual(hit["source"], "prefix")

    def test_full_width_prefix(self):
        """中文输入法下很容易打出全角斜杠，必须同样识别。"""
        hit = cg.detect_command("／抽卡")
        self.assertIsNotNone(hit)
        self.assertEqual(hit["name"], "抽卡")

    def test_bang_and_hash(self):
        for text in ("!签到", "#help"):
            with self.subTest(text=text):
                self.assertIsNotNone(cg.detect_command(text))

    def test_ascii_command_name(self):
        hit = cg.detect_command("/groupllm off 123456")
        self.assertEqual(hit["name"], "groupllm")

    def test_prefix_with_space_after(self):
        hit = cg.detect_command("/ 抽卡")
        self.assertIsNotNone(hit)
        self.assertEqual(hit["name"], "抽卡")

    def test_bare_prefix_is_not_a_command(self):
        """光一个 `/` 什么都没跟 —— 那是正文，不是指令。"""
        for text in ("/", "//", "/  ", "!"):
            with self.subTest(text=text):
                self.assertIsNone(cg.detect_command(text))

    def test_plain_text_is_not_a_command(self):
        for text in ("今天天气不错", "你好呀", "1+1 等于几"):
            with self.subTest(text=text):
                self.assertIsNone(cg.detect_command(text))

    def test_known_names_without_prefix(self):
        hit = cg.detect_command("抽卡 十连", command_names=("抽卡", "点歌"))
        self.assertIsNotNone(hit)
        self.assertEqual(hit["name"], "抽卡")
        self.assertEqual(hit["source"], "name")

    def test_known_names_head_only(self):
        """只有**首词**算指令名 —— 句中出现不算，否则正常对话全被误拦。"""
        self.assertIsNone(cg.detect_command("我想抽卡", command_names=("抽卡",)))

    def test_overlong_text_is_not_a_command(self):
        self.assertIsNone(cg.detect_command("/" + "长" * 5000))

    def test_empty(self):
        for text in ("", "   ", None):
            with self.subTest(text=text):
                self.assertIsNone(cg.detect_command(text))  # type: ignore[arg-type]


class ConfigTest(unittest.TestCase):
    def test_defaults_from_manifest(self):
        inst = cg.CmdGuardPlugin()
        self.assertTrue(inst.enabled)
        self.assertIn("/", inst.prefixes)
        self.assertIn("／", inst.prefixes)
        self.assertEqual(inst.whitelist, set())

    def test_empty_reply_falls_back_to_human_text(self):
        """空 reply 不能原样交给内核 —— 它会被换成「（本轮已被拦下）」。"""
        inst = cg.CmdGuardPlugin(config={"blocked_reply": "   "})
        self.assertEqual(inst.blocked_reply, cg.DEFAULT_BLOCKED_REPLY)
        self.assertTrue(inst.silent_requested)

    def test_custom_reply_wins(self):
        inst = cg.CmdGuardPlugin(config={"blocked_reply": "别吵，忙着呢"})
        self.assertEqual(inst.blocked_reply, "别吵，忙着呢")
        self.assertFalse(inst.silent_requested)


class TurnBeginHookTest(unittest.TestCase):
    """第一级：一轮刚开始就拦，内核一次模型都不调。"""

    def setUp(self) -> None:
        self.plugin = cg.CmdGuardPlugin(config={"log_blocked": False})

    def _run(self, text: str):
        return plugin_api.run_sync(
            plugin_api.invoke(self.plugin.guard_turn, HookCtx("on_turn_begin", {"user_text": text}))
        )

    def test_blocks_command(self):
        outcome = self._run("/抽卡")
        self.assertIsInstance(outcome, plugin_api.Blocked)
        self.assertTrue(outcome.reason)

    def test_continues_plain_text(self):
        self.assertIsInstance(self._run("今天天气不错"), plugin_api.Continue)

    def test_hits_counter(self):
        self._run("/抽卡")
        self._run("!签到")
        self.assertEqual(self.plugin._hits, 2)

    def test_last_records_phase(self):
        self._run("/抽卡")
        self.assertEqual(self.plugin._last["phase"], "turn_begin")
        self.assertEqual(self.plugin._last["name"], "抽卡")

    def test_disabled_continues(self):
        inst = cg.CmdGuardPlugin(config={"enabled": False})
        outcome = plugin_api.run_sync(
            plugin_api.invoke(inst.guard_turn, HookCtx("on_turn_begin", {"user_text": "/抽卡"}))
        )
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_whitelist_passes(self):
        inst = cg.CmdGuardPlugin(config={"whitelist_commands": "抽卡,点歌", "log_blocked": False})
        outcome = plugin_api.run_sync(
            plugin_api.invoke(inst.guard_turn, HookCtx("on_turn_begin", {"user_text": "/抽卡"}))
        )
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_empty_text_continues(self):
        for text in ("", "   "):
            with self.subTest(text=text):
                self.assertIsInstance(self._run(text), plugin_api.Continue)


class LlmRequestHookTest(unittest.TestCase):
    """第二级：请求已构造时的兜底。payload 没有 user_text，只能从 messages 取。"""

    def setUp(self) -> None:
        self.plugin = cg.CmdGuardPlugin(config={"log_blocked": False})

    def _run(self, messages, stage="decide"):
        return plugin_api.run_sync(
            plugin_api.invoke(
                self.plugin.guard_request,
                HookCtx("on_llm_request", {"messages": messages, "stage": stage}),
            )
        )

    def test_blocks_from_messages(self):
        outcome = self._run([{"role": "user", "content": "/抽卡"}])
        self.assertIsInstance(outcome, plugin_api.Blocked)

    def test_takes_last_user_message(self):
        """历史里有旧消息，判定只看最后一条 user —— 与本轮语义一致。"""
        outcome = self._run(
            [
                {"role": "user", "content": "先聊点别的"},
                {"role": "assistant", "content": "好"},
                {"role": "user", "content": "/签到"},
            ]
        )
        self.assertIsInstance(outcome, plugin_api.Blocked)
        self.assertEqual(self.plugin._last["name"], "签到")

    def test_continues_plain(self):
        self.assertIsInstance(self._run([{"role": "user", "content": "你好"}]), plugin_api.Continue)

    def test_empty_messages_continues(self):
        for messages in ([], None, [{"role": "system", "content": "只有系统提示"}]):
            with self.subTest(messages=messages):
                self.assertIsInstance(self._run(messages), plugin_api.Continue)

    def test_user_text_field_wins_over_messages(self):
        """两个字段都在时优先 user_text —— 它是内核给的原话，未经历史拼接。"""
        outcome = plugin_api.run_sync(
            plugin_api.invoke(
                self.plugin.guard_request,
                HookCtx(
                    "on_llm_request",
                    {
                        "user_text": "/抽卡",
                        "messages": [{"role": "user", "content": "不是指令"}],
                        "stage": "summarize",
                    },
                ),
            )
        )
        self.assertIsInstance(outcome, plugin_api.Blocked)


class ToolTest(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = plugin_api.Registry()
        with plugin_api.use_registry(self.registry):
            plugin_api.plugin(
                id=cg.PLUGIN_ID,
                version=cg.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
            )(cg.CmdGuardPlugin)
        self.plugin = cg.CmdGuardPlugin(config={"log_blocked": False})
        self.registry.bind(cg.PLUGIN_ID, self.plugin)

    def _tool(self, name: str, args: dict | None = None):
        record = self.registry.get_tool(name)
        self.assertIsNotNone(record, f"工具 {name} 没注册")
        return plugin_api.run_sync(plugin_api.invoke(record.callable(), args or {}))

    def test_check_reports_blocked(self):
        result = self._tool("cmd_guard_check", {"text": "/抽卡"})
        self.assertTrue(result["blocked"])
        self.assertEqual(result["match"]["name"], "抽卡")
        self.assertTrue(result["reply"])

    def test_check_reports_pass_through(self):
        result = self._tool("cmd_guard_check", {"text": "今天天气"})
        self.assertFalse(result["blocked"])
        self.assertEqual(result["reply"], "")

    def test_check_rejects_empty(self):
        self.assertFalse(self._tool("cmd_guard_check", {"text": "  "})["ok"])

    def test_status_declares_missing_capabilities(self):
        """partial 的诚实性靠这里守住：状态里必须写清缺什么。"""
        result = self._tool("cmd_guard_status")
        self.assertTrue(result["ok"])
        self.assertFalse(result["silent_supported"])
        self.assertTrue(any("指令分发器" in item for item in result["missing"]))
        self.assertTrue(any("Blocked" in item for item in result["missing"]))


class RegistrationTest(unittest.TestCase):
    def test_hooks_and_tools(self):
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            plugin_api.plugin(
                id=cg.PLUGIN_ID,
                version=cg.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
            )(cg.CmdGuardPlugin)
        self.assertEqual(sorted(registry.hooks), ["on_llm_request", "on_turn_begin"])
        self.assertEqual(sorted(registry.tools), ["cmd_guard_check", "cmd_guard_status"])

    def test_hook_priorities_are_early(self):
        """指令判定最便宜，必须排在人设注入/上下文拼接之前。"""
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            plugin_api.plugin(
                id=cg.PLUGIN_ID,
                version=cg.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS],
            )(cg.CmdGuardPlugin)
        for records in registry.hooks.values():
            for record in records:
                self.assertLess(record.priority, 100)

    def test_manifest_id_matches(self):
        raw = (HERE / "plugin.toml").read_bytes().decode("utf-8")
        self.assertIn(f'id = "{cg.PLUGIN_ID}"', raw)

    def test_no_network_imports(self):
        source = (HERE / "main.py").read_bytes().decode("utf-8")
        for banned in ("urllib.request", "http.client", "aiohttp", "requests", "socket"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)


if __name__ == "__main__":
    unittest.main()
