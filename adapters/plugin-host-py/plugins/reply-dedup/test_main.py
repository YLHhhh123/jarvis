"""reply-dedup 的单元测试。

覆盖三块：分块与过渡语判定（纯函数）、去重策略（keep_last / merge / off）、
三个钩子的协同（轮次标记 → 调过工具 → 改写 text）。

   为什么每个插件的测试自己加载 main.py
   ------------------------------------
   `unittest discover -s plugins` 把每个插件目录当独立包，模块名是
   `<plugin>.test_main`，但它们里面的 `main` 会撞名 —— 同一进程里 `import main`
   只成功一次。所以用 spec_from_file_location 起唯一名字，和宿主 loader 同路子。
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


rd = _load_main()


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


class HookCtx:
    """测试用的钩子上下文，形状与 host.py 的 _HookContext 一致。"""

    def __init__(self, hook: str, payload: dict) -> None:
        self.hook = hook
        self.payload = payload

    def get(self, key, default=None):
        return self.payload.get(key, default)


class SplitBlocksTest(unittest.TestCase):
    def test_single_block(self):
        self.assertEqual(rd.split_blocks("只有一段"), ["只有一段"])

    def test_blank_line_splits(self):
        self.assertEqual(rd.split_blocks("a\n\nb"), ["a", "b"])

    def test_multiple_blank_lines_and_spaces(self):
        """空行里带空格/制表符也算分隔 —— 模型输出常见。"""
        self.assertEqual(rd.split_blocks("a\n  \t\n\nb"), ["a", "b"])

    def test_single_newline_is_not_a_split(self):
        self.assertEqual(rd.split_blocks("第一行\n第二行"), ["第一行\n第二行"])

    def test_crlf(self):
        self.assertEqual(rd.split_blocks("a\r\n\r\nb"), ["a", "b"])

    def test_empty_and_whitespace(self):
        for value in ("", "   ", "\n\n", None):
            with self.subTest(value=value):
                self.assertEqual(rd.split_blocks(value), [])  # type: ignore[arg-type]


class PreambleTest(unittest.TestCase):
    def test_prefix_words(self):
        for text in ("好的，我来帮你查一下。", "让我看看。", "稍等", "我先查查"):
            with self.subTest(text=text):
                self.assertTrue(rd.looks_like_preamble(text))

    def test_colon_and_verb(self):
        self.assertTrue(rd.looks_like_preamble("我去查一下："))
        self.assertTrue(rd.looks_like_preamble("帮你看看…"))

    def test_real_answer_is_not_preamble(self):
        for text in ("今天家里晴，25℃。", "北京今天多云转晴，最高 28 度，注意防晒。"):
            with self.subTest(text=text):
                self.assertFalse(rd.looks_like_preamble(text))

    def test_long_block_is_never_preamble(self):
        """长块宁可留着 —— 删掉真答复比留着过渡语糟得多。"""
        text = "让我" + "很长的内容" * 20
        self.assertFalse(rd.looks_like_preamble(text))

    def test_empty(self):
        self.assertFalse(rd.looks_like_preamble(""))
        self.assertFalse(rd.looks_like_preamble("   "))


class DedupKeepLastTest(unittest.TestCase):
    def test_two_blocks_keeps_last(self):
        new, info = rd.dedup_text("好的，我来查一下。\n\n今天家里晴，25℃。")
        self.assertEqual(new, "今天家里晴，25℃。")
        self.assertTrue(info["changed"])
        self.assertEqual(info["blocks_before"], 2)
        self.assertEqual(info["blocks_after"], 1)
        self.assertEqual(info["dropped"], ["好的，我来查一下。"])

    def test_single_block_untouched(self):
        new, info = rd.dedup_text("只有一段答复")
        self.assertEqual(new, "只有一段答复")
        self.assertFalse(info["changed"])
        self.assertIn("阈值", info["reason"])

    def test_three_blocks_keeps_only_last(self):
        new, info = rd.dedup_text("a\n\nb\n\nc")
        self.assertEqual(new, "c")
        self.assertEqual(info["dropped"], ["a", "b"])

    def test_min_blocks_gate(self):
        new, info = rd.dedup_text("a\n\nb", min_blocks=3)
        self.assertEqual(new, "a\n\nb")
        self.assertFalse(info["changed"])

    def test_min_blocks_floor_is_two(self):
        """阈值写成 1 也要按 2 处理：单段不能因为阈值被当成「多段」删。"""
        new, info = rd.dedup_text("a\n\nb", min_blocks=1)
        self.assertEqual(new, "b")
        self.assertTrue(info["changed"])


class DedupMergeTest(unittest.TestCase):
    def test_merge_keeps_all_blocks(self):
        new, info = rd.dedup_text("第一段\n\n第二段", mode=rd.MODE_MERGE, strip_leading_preamble=False)
        self.assertEqual(new, "第一段\n第二段")
        self.assertTrue(info["changed"])
        self.assertEqual(info["blocks_after"], 2)

    def test_merge_strips_leading_preamble(self):
        new, info = rd.dedup_text("让我查一下。\n\n今天晴。\n\n注意防晒。", mode=rd.MODE_MERGE)
        self.assertEqual(new, "今天晴。\n注意防晒。")
        self.assertEqual(info["dropped"], ["让我查一下。"])

    def test_merge_strips_multiple_preambles(self):
        new, info = rd.dedup_text("让我看看\n\n稍等\n\n结果是这样的。", mode=rd.MODE_MERGE)
        self.assertEqual(new, "结果是这样的。")

    def test_merge_never_empties(self):
        """全是过渡语时至少留最后一段，不能变成空回复。"""
        new, info = rd.dedup_text("让我看看\n\n稍等", mode=rd.MODE_MERGE)
        self.assertEqual(new, "稍等")
        self.assertTrue(info["changed"])


class DedupOffTest(unittest.TestCase):
    def test_off_changes_nothing(self):
        new, info = rd.dedup_text("a\n\nb", mode=rd.MODE_OFF)
        self.assertEqual(new, "a\n\nb")
        self.assertFalse(info["changed"])
        self.assertEqual(info["reason"], "mode=off")


class HookFlowTest(unittest.TestCase):
    """三个钩子的协同：on_turn_begin 清标记、on_llm_request 置标记、response 改写。"""

    def setUp(self) -> None:
        self.plugin = rd.ReplyDedupPlugin(config={"log_enabled": False})

    def _response(self, text: str):
        return plugin_api.run_sync(
            plugin_api.invoke(
                self.plugin.dedup_reply,
                HookCtx("on_llm_response", {"text": text, "user_text": "帮我查天气"}),
            )
        )

    def test_plain_turn_is_untouched(self):
        """没调过工具的一轮：多段回复是刻意的风格，不能动。"""
        plugin_api.run_sync(plugin_api.invoke(self.plugin.reset_turn, HookCtx("on_turn_begin", {})))
        outcome = self._response("第一段\n\n第二段")
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_tool_turn_is_rewritten(self):
        plugin_api.run_sync(plugin_api.invoke(self.plugin.reset_turn, HookCtx("on_turn_begin", {})))
        plugin_api.run_sync(
            plugin_api.invoke(
                self.plugin.note_tool_stage,
                HookCtx("on_llm_request", {"stage": "summarize", "messages": []}),
            )
        )
        outcome = self._response("好的，我来查一下。\n\n今天家里晴，25℃。")
        self.assertIsInstance(outcome, plugin_api.Modified)
        self.assertEqual(outcome.payload["text"], "今天家里晴，25℃。")
        # 其它 payload 字段必须原样带回去，否则内核拿不到 user_text。
        self.assertEqual(outcome.payload["user_text"], "帮我查天气")

    def test_turn_begin_clears_mark(self):
        """上一轮调过工具，这一轮只是闲聊 —— 标记必须被清掉。"""
        plugin_api.run_sync(
            plugin_api.invoke(
                self.plugin.note_tool_stage, HookCtx("on_llm_request", {"stage": "summarize"})
            )
        )
        self.assertTrue(self.plugin._turn_had_tool)
        plugin_api.run_sync(plugin_api.invoke(self.plugin.reset_turn, HookCtx("on_turn_begin", {})))
        self.assertFalse(self.plugin._turn_had_tool)

    def test_decide_stage_is_not_a_tool_mark(self):
        """`decide` 是每轮第一步，看到它绝不等于调过工具。"""
        plugin_api.run_sync(plugin_api.invoke(self.plugin.reset_turn, HookCtx("on_turn_begin", {})))
        plugin_api.run_sync(
            plugin_api.invoke(
                self.plugin.note_tool_stage,
                HookCtx("on_llm_request", {"stage": "decide", "messages": []}),
            )
        )
        self.assertFalse(self.plugin._turn_had_tool)

    def test_summarize_internal_also_marks(self):
        plugin_api.run_sync(plugin_api.invoke(self.plugin.reset_turn, HookCtx("on_turn_begin", {})))
        plugin_api.run_sync(
            plugin_api.invoke(
                self.plugin.note_tool_stage,
                HookCtx("on_llm_request", {"stage": "summarize_internal"}),
            )
        )
        self.assertTrue(self.plugin._turn_had_tool)

    def test_disabled_plugin_continues(self):
        inst = rd.ReplyDedupPlugin(config={"enabled": False})
        inst._turn_had_tool = True
        outcome = plugin_api.run_sync(
            plugin_api.invoke(
                inst.dedup_reply, HookCtx("on_llm_response", {"text": "a\n\nb"})
            )
        )
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_empty_text_continues(self):
        self.plugin._turn_had_tool = True
        for text in ("", "   "):
            with self.subTest(text=text):
                outcome = plugin_api.run_sync(
                    plugin_api.invoke(
                        self.plugin.dedup_reply, HookCtx("on_llm_response", {"text": text})
                    )
                )
                self.assertIsInstance(outcome, plugin_api.Continue)

    def test_only_when_tool_called_off_rewrites_everything(self):
        inst = rd.ReplyDedupPlugin(config={"only_when_tool_called": False})
        outcome = plugin_api.run_sync(
            plugin_api.invoke(
                inst.dedup_reply, HookCtx("on_llm_response", {"text": "a\n\nb"})
            )
        )
        self.assertIsInstance(outcome, plugin_api.Modified)
        self.assertEqual(outcome.payload["text"], "b")

    def test_hits_counter(self):
        plugin_api.run_sync(plugin_api.invoke(self.plugin.reset_turn, HookCtx("on_turn_begin", {})))
        plugin_api.run_sync(
            plugin_api.invoke(self.plugin.note_tool_stage, HookCtx("on_llm_request", {"stage": "summarize"}))
        )
        self._response("a\n\nb")
        self._response("c\n\nd")
        self.assertEqual(self.plugin._hits, 2)


class ToolTest(unittest.TestCase):
    """工具按**注册名**调用，顺带验证装饰器里的名字与方法能对上。

    `host.py` 是拿注册表里的 `ToolRecord.callable()` 去调的，所以测试也走
    同一条路 —— 只按方法名调会漏掉「注册名写错」这种问题。
    """

    def setUp(self) -> None:
        self.registry = plugin_api.Registry()
        with plugin_api.use_registry(self.registry):
            plugin_api.plugin(
                id=rd.PLUGIN_ID,
                version=rd.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
            )(rd.ReplyDedupPlugin)
        self.plugin = rd.ReplyDedupPlugin(config={})
        self.registry.bind(rd.PLUGIN_ID, self.plugin)

    def _tool(self, name: str, args: dict | None = None):
        record = self.registry.get_tool(name)
        self.assertIsNotNone(record, f"工具 {name} 没注册")
        return plugin_api.run_sync(plugin_api.invoke(record.callable(), args or {}))

    def test_status_shape(self):
        result = self._tool("reply_dedup_status")
        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], rd.MODE_KEEP_LAST)
        self.assertIn("hits", result)

    def test_preview_reports_result(self):
        result = self._tool("reply_dedup_preview", {"text": "让我查。\n\n今天晴。"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["result"], "今天晴。")
        self.assertTrue(result["changed"])

    def test_preview_with_mode_override(self):
        result = self._tool("reply_dedup_preview", {"text": "a\n\nb", "mode": rd.MODE_MERGE})
        self.assertEqual(result["result"], "a\nb")

    def test_preview_rejects_empty_and_bad_mode(self):
        self.assertFalse(self._tool("reply_dedup_preview", {"text": "  "})["ok"])
        bad = self._tool("reply_dedup_preview", {"text": "a\n\nb", "mode": "nope"})
        self.assertFalse(bad["ok"])
        self.assertIn("keep_last", bad["error"])


class RegistrationTest(unittest.TestCase):
    def test_hooks_and_tools_registered(self):
        registry = plugin_api.Registry()
        module = {"id": rd.PLUGIN_ID}
        with plugin_api.use_registry(registry):
            plugin_api.plugin(
                id=rd.PLUGIN_ID,
                version=rd.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
            )(rd.ReplyDedupPlugin)
        self.assertEqual(
            sorted(registry.hooks),
            ["on_llm_request", "on_llm_response", "on_turn_begin"],
        )
        self.assertEqual(
            sorted(registry.tools), ["reply_dedup_preview", "reply_dedup_status"]
        )
        record = registry.plugins[rd.PLUGIN_ID]
        self.assertTrue(record.accepts(plugin_api.CAP_HOOKS))
        self.assertTrue(record.accepts(plugin_api.CAP_TOOLS))
        self.assertFalse(record.accepts(plugin_api.CAP_CHAT))
        self.assertTrue(module)

    def test_manifest_id_matches_module(self):
        raw = (HERE / "plugin.toml").read_bytes().decode("utf-8")
        self.assertIn(f'id = "{rd.PLUGIN_ID}"', raw)

    def test_config_defaults_loaded(self):
        cfg = rd._load_config()
        self.assertIn("mode", cfg)
        self.assertEqual(cfg["mode"], "keep_last")
        self.assertEqual(cfg["min_text_blocks"], 2)

    def test_no_network_imports(self):
        source = (HERE / "main.py").read_bytes().decode("utf-8")
        for banned in ("urllib.request", "http.client", "aiohttp", "requests", "socket"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)


if __name__ == "__main__":
    unittest.main()
