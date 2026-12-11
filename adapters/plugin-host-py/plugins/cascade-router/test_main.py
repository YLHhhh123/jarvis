"""cascade-router 的单元测试。

覆盖：文本归一化、classify 的判定顺序（工具轮 → 复杂标记 → 长度 → 寒暄 →
安全兜底）、风格注入的位置与去重、钩子只处理 decide、统计、工具、注册结果。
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


cr = _load_main()


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


class HookCtx:
    def __init__(self, hook: str, payload: dict) -> None:
        self.hook = hook
        self.payload = payload

    def get(self, key, default=None):
        return self.payload.get(key, default)


class NormalizeTest(unittest.TestCase):
    def test_strips_punctuation_and_space(self):
        self.assertEqual(cr.normalize("你好！！！ "), "你好")

    def test_strips_chinese_punctuation(self):
        self.assertEqual(cr.normalize("好的，谢谢。"), "好的谢谢")

    def test_keeps_content(self):
        """只剥标点与空白；数字、字母、`+` `=` 这类内容字符要留着。"""
        self.assertEqual(cr.normalize(" 1+1=2 "), "1+1=2")
        self.assertEqual(cr.normalize("hello world"), "helloworld")

    def test_empty(self):
        self.assertEqual(cr.normalize(""), "")
        self.assertEqual(cr.normalize("   "), "")


class ClassifyTest(unittest.TestCase):
    def test_greeting_is_small(self):
        for text in ("你好", "在吗", "早", "谢谢", "好的", "哈哈哈", "666"):
            with self.subTest(text=text):
                self.assertEqual(cr.classify(text)["route"], cr.SMALL)

    def test_greeting_with_punctuation_is_small(self):
        self.assertEqual(cr.classify("你好！！！")["route"], cr.SMALL)

    def test_english_greeting_is_small(self):
        for text in ("hi", "hello", "thanks", "ok"):
            with self.subTest(text=text):
                self.assertEqual(cr.classify(text)["route"], cr.SMALL)

    def test_question_mark_forces_big(self):
        self.assertEqual(cr.classify("你好？")["route"], cr.BIG)

    def test_complex_marker_forces_big(self):
        for text in ("为什么天是蓝的", "怎么部署", "帮我写个脚本", "这个报错啥意思"):
            with self.subTest(text=text):
                self.assertEqual(cr.classify(text)["route"], cr.BIG)

    def test_long_text_is_big(self):
        self.assertEqual(cr.classify("随便说点什么" * 40)["route"], cr.BIG)

    def test_short_non_greeting_is_big(self):
        """「我要走了」很短但不是寒暄 —— 拿不准就安全侧。"""
        self.assertEqual(cr.classify("我要走了")["route"], cr.BIG)

    def test_empty_is_big(self):
        self.assertEqual(cr.classify("")["route"], cr.BIG)

    def test_tool_stage_forces_big(self):
        decision = cr.classify("你好", force_big_on_tools=True, stage="summarize")
        self.assertEqual(decision["route"], cr.BIG)
        self.assertIn("stage", decision["reason"])

    def test_tool_stage_ignored_when_switch_off(self):
        decision = cr.classify("你好", force_big_on_tools=False, stage="summarize")
        self.assertEqual(decision["route"], cr.SMALL)

    def test_decide_stage_not_treated_as_tool(self):
        decision = cr.classify("你好", force_big_on_tools=True, stage="decide")
        self.assertEqual(decision["route"], cr.SMALL)

    def test_reason_and_chars_present(self):
        decision = cr.classify("你好")
        self.assertIn("reason", decision)
        self.assertEqual(decision["chars"], 2)

    def test_threshold_is_respected(self):
        cr_low = cr.classify("你好", small_max_chars=1)
        self.assertEqual(cr_low["route"], cr.BIG)
        cr_high = cr.classify("随便说点什么吧", small_max_chars=50)
        self.assertEqual(cr_high["route"], cr.BIG)  # 不是寒暄词，仍然 BIG


class LastUserTextTest(unittest.TestCase):
    def test_takes_last_user(self):
        messages = [
            {"role": "user", "content": "第一句"},
            {"role": "assistant", "content": "回答"},
            {"role": "user", "content": "第二句"},
        ]
        self.assertEqual(cr.last_user_text(messages), "第二句")

    def test_none_when_no_user(self):
        self.assertEqual(cr.last_user_text([{"role": "system", "content": "x"}]), "")
        self.assertEqual(cr.last_user_text([]), "")
        self.assertEqual(cr.last_user_text(None), "")


class InjectStyleTest(unittest.TestCase):
    def test_inserts_after_system(self):
        messages = [
            {"role": "system", "content": "人格"},
            {"role": "user", "content": "你好"},
        ]
        out = cr.inject_style(messages, "简短点")
        self.assertEqual(len(out), 3)
        self.assertEqual(out[1], {"role": "system", "content": "简短点"})
        self.assertEqual(out[2]["content"], "你好")

    def test_inserts_at_front_without_system(self):
        messages = [{"role": "user", "content": "你好"}]
        out = cr.inject_style(messages, "简短点")
        self.assertEqual(out[0]["content"], "简短点")

    def test_does_not_mutate_input(self):
        messages = [{"role": "user", "content": "你好"}]
        cr.inject_style(messages, "简短点")
        self.assertEqual(len(messages), 1)

    def test_dedupes_same_style(self):
        messages = [{"role": "user", "content": "你好"}]
        once = cr.inject_style(messages, "简短点")
        twice = cr.inject_style(once, "简短点")
        self.assertEqual(len(once), len(twice))

    def test_empty_style_is_noop(self):
        messages = [{"role": "user", "content": "你好"}]
        self.assertEqual(cr.inject_style(messages, ""), messages)
        self.assertEqual(cr.inject_style(messages, "   "), messages)


class RouteHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.plugin = cr.CascadeRouterPlugin(config={"log_decision": False})

    def _run(self, messages, stage="decide"):
        return plugin_api.run_sync(
            plugin_api.invoke(
                self.plugin.route, HookCtx("on_llm_request", {"messages": messages, "stage": stage})
            )
        )

    def test_small_injects_style(self):
        outcome = self._run([{"role": "user", "content": "你好"}])
        self.assertIsInstance(outcome, plugin_api.Modified)
        self.assertEqual(outcome.payload["messages"][0]["content"], self.plugin.small_reply_style)

    def test_big_continues(self):
        outcome = self._run([{"role": "user", "content": "帮我写个 Python 脚本"}])
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_summarize_stage_continues(self):
        """工具轮的组织回复不能被塞「简短口语化」，否则执行结果没法看。"""
        outcome = self._run([{"role": "user", "content": "你好"}], stage="summarize")
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_disabled_continues(self):
        inst = cr.CascadeRouterPlugin(config={"enable": False})
        outcome = plugin_api.run_sync(
            plugin_api.invoke(
                inst.route, HookCtx("on_llm_request", {"messages": [{"role": "user", "content": "你好"}], "stage": "decide"})
            )
        )
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_empty_messages_continues(self):
        for messages in ([], None, [{"role": "system", "content": "x"}]):
            with self.subTest(messages=messages):
                self.assertIsInstance(self._run(messages), plugin_api.Continue)

    def test_stats_accumulate(self):
        self._run([{"role": "user", "content": "你好"}])
        self._run([{"role": "user", "content": "帮我查一下天气"}])
        stats = self.plugin._total
        self.assertEqual(stats, 2)
        self.assertEqual(self.plugin._small, 1)
        self.assertEqual(self.plugin._big, 1)

    def test_last_decisions_capped(self):
        for _ in range(30):
            self._run([{"role": "user", "content": "你好"}])
        self.assertLessEqual(len(self.plugin._last), 20)

    def test_style_not_duplicated_across_turns(self):
        """同一会话里 messages 会累积 —— 重复插会把上下文撑爆。"""
        messages = [{"role": "user", "content": "你好"}]
        first = self._run(messages)
        second = self._run(first.payload["messages"])
        self.assertIsInstance(second, plugin_api.Continue)


class ToolTest(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = plugin_api.Registry()
        with plugin_api.use_registry(self.registry):
            plugin_api.plugin(
                id=cr.PLUGIN_ID,
                version=cr.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
            )(cr.CascadeRouterPlugin)
        self.plugin = cr.CascadeRouterPlugin(config={"log_decision": False})
        self.registry.bind(cr.PLUGIN_ID, self.plugin)

    def _tool(self, name: str, args: dict | None = None):
        record = self.registry.get_tool(name)
        self.assertIsNotNone(record, f"工具 {name} 没注册")
        return plugin_api.run_sync(plugin_api.invoke(record.callable(), args or {}))

    def test_classify_tool(self):
        result = self._tool("cascade_classify", {"text": "你好"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["route"], cr.SMALL)
        self.assertTrue(result["style_would_inject"])

    def test_classify_tool_big(self):
        result = self._tool("cascade_classify", {"text": "帮我写脚本"})
        self.assertEqual(result["route"], cr.BIG)
        self.assertFalse(result["style_would_inject"])

    def test_classify_tool_with_stage(self):
        result = self._tool("cascade_classify", {"text": "你好", "stage": "summarize"})
        self.assertEqual(result["route"], cr.BIG)

    def test_classify_tool_rejects_empty(self):
        self.assertFalse(self._tool("cascade_classify", {"text": "  "})["ok"])

    def test_status_declares_missing(self):
        result = self._tool("cascade_status")
        self.assertFalse(result["can_switch_model"])
        self.assertTrue(any("provider/model" in item for item in result["missing"]))
        self.assertEqual(result["stats"], {"total": 0, "small": 0, "big": 0})


class RegistrationTest(unittest.TestCase):
    def test_hooks_and_tools(self):
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            plugin_api.plugin(
                id=cr.PLUGIN_ID,
                version=cr.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
            )(cr.CascadeRouterPlugin)
        self.assertEqual(sorted(registry.hooks), ["on_llm_request"])
        self.assertEqual(sorted(registry.tools), ["cascade_classify", "cascade_status"])

    def test_priority_range(self):
        """路由判定要早于注入类钩子（默认 100），晚于纯判定类（5/10）。"""
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            plugin_api.plugin(
                id=cr.PLUGIN_ID,
                version=cr.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS],
            )(cr.CascadeRouterPlugin)
        priority = registry.hooks["on_llm_request"][0].priority
        self.assertGreater(priority, 10)
        self.assertLess(priority, 100)

    def test_manifest_id_matches(self):
        raw = (HERE / "plugin.toml").read_bytes().decode("utf-8")
        self.assertIn(f'id = "{cr.PLUGIN_ID}"', raw)

    def test_no_network_imports(self):
        """决策必须本地完成 —— `on_llm_request` 是同步的，网络调用会把管道堵死。"""
        source = (HERE / "main.py").read_bytes().decode("utf-8")
        for banned in ("urllib.request", "http.client", "aiohttp", "requests", "socket"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)


if __name__ == "__main__":
    unittest.main()
