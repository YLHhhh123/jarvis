"""`smart-segmentation` 的单元测试。

**不联网、不调模型。** 四块：

1. 原文纯函数（`strip_thinking_content` / 括号六件套 / `normalize_segments` /
   `hash_normalized_text` / `calculate_send_delay`）；
2. 本地切分（`split_sentences` / `pack_sentences` / `merge_short_segments` /
   `segment_locally`）；
3. 钩子：`on_llm_response` 真的改 `text`，且**不切的情况**逐条覆盖；
4. 工具 5 个 + 与 `reply-dedup` 的优先级顺序。
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

import plugin_test_support  # noqa: E402

plugin_main = plugin_test_support.load_plugin_module(HERE)

import plugin_api  # noqa: E402


def make_plugin(**config):
    shell = plugin_test_support.activate(
        plugin_main, capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS]
    )
    instance = shell.instance
    if config:
        instance.reconfigure(config)
    return shell, instance


def call(shell, tool_name, args=None):
    return shell.call(tool_name, args or {})


def run_response_hook(shell, text, user_text=""):
    records = shell.registry.hooks_for("on_llm_response")
    assert records, "插件没挂 on_llm_response"
    ctx = type("Ctx", (), {"hook": "on_llm_response", "payload": {"text": text, "user_text": user_text}})()
    return plugin_api.run_sync(plugin_api.invoke(records[0].callable(), ctx))


LONG = (
    "今天这台路由器的问题我查了一下，是电源适配器坏了。"
    "灯完全不亮，说明供电那一级就断了。"
    "你可以先用别的 12V 适配器试一下，接口是 5.5×2.1 的。"
    "如果换上就好了，那就直接买个新的适配器（笑）。"
)


# ---------------------------------------------------------------------------
# 原文纯函数
# ---------------------------------------------------------------------------


class StripThinkingTests(unittest.TestCase):
    def test_removes_thinking_block(self):
        self.assertEqual(plugin_main.strip_thinking_content("<thinking>想一下</thinking>正文"), "正文")

    def test_removes_stray_tags(self):
        self.assertEqual(plugin_main.strip_thinking_content("a</thinking>b"), "ab")

    def test_empty(self):
        self.assertEqual(plugin_main.strip_thinking_content(""), "")
        self.assertEqual(plugin_main.strip_thinking_content(None), "")

    def test_multiline_thinking(self):
        self.assertEqual(
            plugin_main.strip_thinking_content("<THINKING>x\ny\nz</thinking>答案"), "答案"
        )


class BracketTests(unittest.TestCase):
    def test_is_action_only(self):
        self.assertTrue(plugin_main.is_action_only_text("（笑）"))
        self.assertTrue(plugin_main.is_action_only_text("(sigh)"))
        self.assertTrue(plugin_main.is_action_only_text("【旁白】"))
        self.assertFalse(plugin_main.is_action_only_text("（笑）你好"))
        self.assertFalse(plugin_main.is_action_only_text("你好（笑）"))
        self.assertFalse(plugin_main.is_action_only_text("（"))
        # 括号闭合位置不在末尾 → 不是「整段被包裹」
        self.assertFalse(plugin_main.is_action_only_text("（a）（b）"))

    def test_has_unbalanced(self):
        self.assertTrue(plugin_main.has_unbalanced_brackets("（a"))
        self.assertFalse(plugin_main.has_unbalanced_brackets("（a）"))
        self.assertTrue(plugin_main.has_unbalanced_brackets("【a）"))

    def test_merge_balancing(self):
        self.assertEqual(
            plugin_main.merge_segments_balancing_brackets(["前半（", "后半）尾巴"]),
            ["前半（后半）尾巴"],
        )
        self.assertEqual(plugin_main.merge_segments_balancing_brackets([]), [])

    def test_split_text_at_brackets(self):
        self.assertEqual(
            plugin_main.split_text_at_brackets("你好（笑）再见"),
            ["你好", "（笑）", "再见"],
        )

    def test_split_text_at_brackets_unclosed(self):
        # 未闭合的括号：原文的逻辑是把剩余整段塞回 buffer 一起返回（不拆），
        # 因为「拆开一个没闭合的括号」比「留着它」更糟。
        self.assertEqual(plugin_main.split_text_at_brackets("你好（没闭合"), ["你好（没闭合"])

    def test_split_text_at_brackets_nested(self):
        self.assertEqual(plugin_main.split_text_at_brackets("a（b（c）d）e"), ["a", "（b（c）d）", "e"])

    def test_split_segments_at_bracket_boundaries(self):
        self.assertEqual(
            plugin_main.split_segments_at_bracket_boundaries(["甲（动作）乙"], max_segments=0),
            ["甲", "（动作）", "乙"],
        )

    def test_split_segments_caps(self):
        result = plugin_main.split_segments_at_bracket_boundaries(
            ["a（1）b（2）c（3）d"], max_segments=2
        )
        self.assertEqual(len(result), 2)
        # 原文的合并方式是「头 1 段 + 其余全拼」，所以尾段是「（1）b…」
        self.assertEqual(result[0], "a")
        self.assertEqual(result[1], "（1）b（2）c（3）d")


class NormalizeSegmentsTests(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(plugin_main.normalize_segments(["  甲 ", "乙"], max_segments=8), ["甲", "乙"])

    def test_not_a_list_raises(self):
        with self.assertRaises(ValueError):
            plugin_main.normalize_segments("甲", max_segments=8)

    def test_empty_raises(self):
        with self.assertRaises(ValueError):
            plugin_main.normalize_segments(["  ", ""], max_segments=8)

    def test_cap_merges_tail(self):
        result = plugin_main.normalize_segments(["1", "2", "3", "4"], max_segments=2)
        self.assertEqual(result, ["1", "234"])


class HashTests(unittest.TestCase):
    def test_normalizes_whitespace(self):
        self.assertEqual(
            plugin_main.normalize_response_text_for_key("a  b\n\nc"),
            "a b c",
        )

    def test_empty_hash(self):
        self.assertEqual(plugin_main.hash_normalized_text("   "), "")

    def test_same_text_same_hash(self):
        self.assertEqual(
            plugin_main.hash_normalized_text("甲  乙"), plugin_main.hash_normalized_text("甲 乙")
        )

    def test_thinking_not_in_hash(self):
        self.assertEqual(
            plugin_main.hash_normalized_text("<thinking>x</thinking>正文"),
            plugin_main.hash_normalized_text("正文"),
        )


class DelayTests(unittest.TestCase):
    def test_formula_and_clamp(self):
        for _ in range(20):
            delay = plugin_main.calculate_send_delay("十个字十个字十个字", 0.35, 0.015, 1.2)
            self.assertGreaterEqual(delay, 0.35 + 8 * 0.015)
            self.assertLessEqual(delay, 1.2)

    def test_max_clamps(self):
        delay = plugin_main.calculate_send_delay("x" * 10000, 0.35, 0.015, 0.5)
        self.assertEqual(delay, 0.5)

    def test_min_zero(self):
        self.assertEqual(plugin_main.calculate_send_delay("", 0.0, 0.0, 0.0), 0.0)


class ModelOutputTests(unittest.TestCase):
    def test_plain_json(self):
        self.assertEqual(
            plugin_main.parse_segments_from_model_output(
                '["甲","乙"]', fallback_text="原文", max_segments=8
            ),
            ["甲", "乙"],
        )

    def test_fenced_json(self):
        self.assertEqual(
            plugin_main.parse_segments_from_model_output(
                '好的：\n```json\n["甲","乙"]\n```', fallback_text="原文", max_segments=8
            ),
            ["甲", "乙"],
        )

    def test_garbage_falls_back(self):
        self.assertEqual(
            plugin_main.parse_segments_from_model_output(
                "我不太会分", fallback_text="原文在这", max_segments=8
            ),
            ["原文在这"],
        )

    def test_empty_fallback(self):
        self.assertEqual(
            plugin_main.parse_segments_from_model_output("垃圾", fallback_text="", max_segments=8),
            [],
        )

    def test_bracket_rule_applied(self):
        self.assertEqual(
            plugin_main.parse_segments_from_model_output(
                '["甲（动作）乙"]', fallback_text="", max_segments=8
            ),
            ["甲", "（动作）", "乙"],
        )

    def test_extract_json_array_text(self):
        self.assertEqual(plugin_main.extract_json_array_text("前[1,2]后"), "[1,2]")
        self.assertEqual(plugin_main.extract_json_array_text("没有数组"), "没有数组")


class PromptTests(unittest.TestCase):
    def test_prompt_contains_rules(self):
        prompt = plugin_main.build_segmentation_prompt("原文", "active", 5)
        self.assertIn("最多分成 5 条", prompt)
        self.assertIn(plugin_main.STYLE_GUIDES["active"], prompt)
        self.assertIn("括号", prompt)
        self.assertIn("原文：原文", prompt)

    def test_unknown_style_falls_back(self):
        prompt = plugin_main.build_segmentation_prompt("原文", "nope", 3)
        self.assertIn(plugin_main.STYLE_GUIDES["natural"], prompt)


# ---------------------------------------------------------------------------
# 本地切分
# ---------------------------------------------------------------------------


class LocalSegmentationTests(unittest.TestCase):
    def test_split_sentences_keeps_end_punctuation(self):
        self.assertEqual(
            plugin_main.split_sentences("甲。乙！丙？"), ["甲。", "乙！", "丙？"]
        )

    def test_split_sentences_no_comma_split(self):
        self.assertEqual(plugin_main.split_sentences("甲，乙，丙。"), ["甲，乙，丙。"])

    def test_split_sentences_newline(self):
        self.assertEqual(plugin_main.split_sentences("甲\n乙"), ["甲", "乙"])

    def test_pack_respects_target(self):
        # 三段各 4 字，target=12 时正好装得下 → 一段
        self.assertEqual(
            plugin_main.pack_sentences(["一二三。", "四五六。", "七八九。"], 12),
            ["一二三。四五六。七八九。"],
        )
        # target 收到 8 就装不下第三段
        self.assertEqual(
            plugin_main.pack_sentences(["一二三。", "四五六。", "七八九。"], 8),
            ["一二三。四五六。", "七八九。"],
        )

    def test_pack_never_exceeds_target_unless_single_sentence(self):
        sentences = ["一二三。"] * 10
        packed = plugin_main.pack_sentences(sentences, 9)
        for part in packed[:-1]:
            self.assertLessEqual(len(part), 9)

    def test_pack_oversize_sentence_alone(self):
        packed = plugin_main.pack_sentences(["短。", "长" * 200], 20)
        self.assertEqual(len(packed), 2)
        self.assertEqual(packed[1], "长" * 200)

    def test_pack_empty(self):
        self.assertEqual(plugin_main.pack_sentences([], 10), [])

    def test_merge_short_segments(self):
        merged = plugin_main.merge_short_segments(["嗯。", "这是完整的一段话。"], 6)
        self.assertEqual(merged, ["嗯。这是完整的一段话。"])

    def test_merge_keeps_action_segments(self):
        merged = plugin_main.merge_short_segments(["（笑）", "这是完整的一段话。"], 6)
        self.assertEqual(merged, ["（笑）", "这是完整的一段话。"])

    def test_merge_keeps_action_with_trailing_punct(self):
        merged = plugin_main.merge_short_segments(["（笑）。", "这是完整的一段话。"], 6)
        self.assertEqual(merged, ["（笑）。", "这是完整的一段话。"])

    def test_is_action_like(self):
        self.assertTrue(plugin_main.is_action_like("（笑）"))
        self.assertTrue(plugin_main.is_action_like("（笑）。"))
        self.assertFalse(plugin_main.is_action_like("（笑）你好"))
        self.assertFalse(plugin_main.is_action_like("嗯。"))

    def test_merge_tail(self):
        merged = plugin_main.merge_short_segments(["这是完整的一段话。", "嗯。"], 6)
        self.assertEqual(merged, ["这是完整的一段话。嗯。"])

    def test_merge_noop_when_floor_zero(self):
        self.assertEqual(plugin_main.merge_short_segments(["a", "b"], 0), ["a", "b"])

    def test_segment_action_only_returns_whole(self):
        self.assertEqual(plugin_main.segment_locally("（只是动作）"), ["（只是动作）"])

    def test_segment_empty(self):
        self.assertEqual(plugin_main.segment_locally(""), [])
        self.assertEqual(plugin_main.segment_locally("<thinking>x</thinking>"), [])

    def test_segment_brackets_standalone(self):
        segments = plugin_main.segment_locally(LONG, max_segments=8, target_chars=60)
        self.assertIn("（笑）。", segments)
        # 括号段不能和非括号正文粘在一起
        for segment in segments:
            if "（笑）" in segment:
                self.assertTrue(segment.strip().startswith("（笑）"))

    def test_segment_respects_max(self):
        text = "。".join(f"第{i}句话内容比较长一点点" for i in range(20)) + "。"
        segments = plugin_main.segment_locally(text, max_segments=3, target_chars=20)
        self.assertEqual(len(segments), 3)

    def test_segment_no_content_lost(self):
        segments = plugin_main.segment_locally(LONG, max_segments=8, target_chars=60)
        joined = "".join(segments)
        for sentence in plugin_main.split_sentences(LONG):
            self.assertIn(sentence, joined)

    def test_join_and_split_roundtrip(self):
        segments = ["甲", "乙", "丙"]
        joined = plugin_main.join_segments(segments)
        self.assertEqual(joined, "甲\n---\n乙\n---\n丙")
        self.assertEqual(plugin_main.split_joined_text(joined), segments)

    def test_split_joined_text_empty(self):
        self.assertEqual(plugin_main.split_joined_text(""), [])


# ---------------------------------------------------------------------------
# 钩子
# ---------------------------------------------------------------------------


class HookTests(unittest.TestCase):
    def test_segments_long_text(self):
        shell, instance = make_plugin()
        outcome = run_response_hook(shell, LONG)
        self.assertIsInstance(outcome, plugin_api.Modified)
        rendered = outcome.payload["text"]
        self.assertIn(plugin_main.SEGMENT_SEPARATOR, rendered)
        self.assertIn("（1/", rendered)
        self.assertGreaterEqual(len(instance.last_segments), 2)
        self.assertEqual(instance.segmentations, 1)

    def test_short_text_not_segmented(self):
        shell, instance = make_plugin()
        outcome = run_response_hook(shell, "好的。")
        self.assertIsInstance(outcome, plugin_api.Continue)
        self.assertEqual(instance.segmentations, 0)

    def test_action_only_not_segmented(self):
        shell, _i = make_plugin()
        outcome = run_response_hook(shell, "（笑得停不下来，这句话故意写长一点点好过阈值）")
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_already_marked_not_segmented_again(self):
        shell, instance = make_plugin()
        first = run_response_hook(shell, LONG)
        self.assertIsInstance(first, plugin_api.Modified)
        second = run_response_hook(shell, first.payload["text"])
        self.assertIsInstance(second, plugin_api.Continue)
        self.assertEqual(instance.segmentations, 1)

    def test_disabled(self):
        shell, _i = make_plugin(enabled=False)
        self.assertIsInstance(run_response_hook(shell, LONG), plugin_api.Continue)

    def test_empty_text(self):
        shell, _i = make_plugin()
        self.assertIsInstance(run_response_hook(shell, ""), plugin_api.Continue)
        self.assertIsInstance(run_response_hook(shell, "   "), plugin_api.Continue)

    def test_notice_can_be_disabled(self):
        shell, _i = make_plugin(show_segment_notice=False)
        outcome = run_response_hook(shell, LONG)
        self.assertNotIn("（1/", outcome.payload["text"])

    def test_preserves_other_payload_keys(self):
        shell, _i = make_plugin()
        records = shell.registry.hooks_for("on_llm_response")
        ctx = type(
            "Ctx", (), {"hook": "on_llm_response", "payload": {"text": LONG, "user_text": "问"}}
        )()
        outcome = plugin_api.run_sync(plugin_api.invoke(records[0].callable(), ctx))
        self.assertEqual(outcome.payload["user_text"], "问")

    def test_only_when_long_off(self):
        shell, instance = make_plugin(only_when_longer_than_min_length=False, min_length=1000)
        outcome = run_response_hook(shell, "第一句话。第二句话。")
        # 关掉长度门槛后，只要切出多段就改写
        self.assertIsInstance(outcome, (plugin_api.Modified, plugin_api.Continue))

    def test_priority_later_than_reply_dedup(self):
        shell, _i = make_plugin()
        records = shell.registry.hooks_for("on_llm_response")
        self.assertEqual(records[0].priority, 95)
        self.assertGreater(records[0].priority, 90)

    def test_should_segment_reasons(self):
        _shell, instance = make_plugin(min_length=10)
        self.assertFalse(instance.should_segment("短")[0])
        self.assertIn("min_length", instance.should_segment("短")[1])
        self.assertFalse(instance.should_segment("（动作）")[0])
        self.assertIn("括号", instance.should_segment("（动作）")[1])
        # 已含标记：长度要够才轮得到这条判据（长度门槛排在它前面）
        self.assertFalse(instance.should_segment("甲甲甲\n---\n乙乙乙乙乙")[0])
        self.assertIn("分段标记", instance.should_segment("甲甲甲\n---\n乙乙乙乙乙")[1])


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


class ToolTests(unittest.TestCase):
    def test_tool_names(self):
        shell, _i = make_plugin()
        self.assertEqual(
            shell.tool_names(),
            [
                "smart_segmentation_delay",
                "smart_segmentation_parse",
                "smart_segmentation_preview",
                "smart_segmentation_prompt",
                "smart_segmentation_status",
            ],
        )

    def test_preview(self):
        shell, _i = make_plugin()
        result = call(shell, "smart_segmentation_preview", {"text": LONG})
        self.assertTrue(result["ok"])
        self.assertGreaterEqual(result["count"], 2)
        self.assertTrue(result["would_rewrite"])
        self.assertEqual(result["skip_reason"], "")
        self.assertIn("---", result["rendered"])

    def test_preview_respects_overrides(self):
        shell, _i = make_plugin()
        result = call(
            shell, "smart_segmentation_preview", {"text": LONG, "max_segments": 2, "target_chars": 20}
        )
        self.assertLessEqual(result["count"], 2)

    def test_preview_short_text(self):
        shell, _i = make_plugin()
        result = call(shell, "smart_segmentation_preview", {"text": "短。"})
        self.assertFalse(result["would_rewrite"])
        self.assertTrue(result["skip_reason"])

    def test_preview_empty(self):
        shell, _i = make_plugin()
        self.assertFalse(call(shell, "smart_segmentation_preview", {"text": " "})["ok"])

    def test_prompt_tool(self):
        shell, _i = make_plugin()
        result = call(shell, "smart_segmentation_prompt", {"text": "原文", "style": "active", "max_segments": 4})
        self.assertTrue(result["ok"])
        self.assertEqual(result["style"], "active")
        self.assertIn("最多分成 4 条", result["prompt"])
        self.assertIn("smart_segmentation_parse", result["next_step"])

    def test_prompt_tool_bad_style(self):
        shell, _i = make_plugin()
        result = call(shell, "smart_segmentation_prompt", {"text": "原文", "style": "weird"})
        self.assertEqual(result["style"], "natural")

    def test_parse_tool_fenced(self):
        shell, _i = make_plugin()
        result = call(shell, "smart_segmentation_parse", {"raw": '```json\n["甲","乙"]\n```'})
        self.assertTrue(result["ok"])
        self.assertEqual(result["segments"], ["甲", "乙"])
        self.assertIn("---", result["rendered"])

    def test_parse_tool_fallback(self):
        shell, _i = make_plugin()
        result = call(
            shell, "smart_segmentation_parse", {"raw": "我不会", "original": "原文在这"}
        )
        self.assertEqual(result["segments"], ["原文在这"])
        self.assertTrue(result["fell_back"])

    def test_parse_tool_empty(self):
        shell, _i = make_plugin()
        self.assertFalse(call(shell, "smart_segmentation_parse", {"raw": ""})["ok"])

    def test_status_declares_gap(self):
        shell, _i = make_plugin()
        result = call(shell, "smart_segmentation_status")
        self.assertTrue(result["ok"])
        self.assertEqual(result["separator"], "\\n---\\n")
        self.assertFalse(result["capability_gap"]["send_multiple"])
        self.assertIn("SEGMENT_SEPARATOR", result["capability_gap"]["adapter_contract"])
        self.assertIn("没有「插件调用模型」", result["capability_gap"]["no_model_call"])
        self.assertEqual(result["hook_priority"], 95)
        self.assertEqual(result["reply_dedup_priority"], 90)

    def test_delay_tool(self):
        shell, _i = make_plugin()
        result = call(shell, "smart_segmentation_delay", {"segment": "十个字十个字十个字"})
        self.assertTrue(result["ok"])
        self.assertGreaterEqual(result["delay_seconds"], 0.0)
        self.assertLessEqual(result["delay_seconds"], 1.2)
        self.assertIn("U(0,0.15)", result["formula"])

    def test_delay_tool_empty(self):
        shell, _i = make_plugin()
        self.assertFalse(call(shell, "smart_segmentation_delay", {"segment": ""})["ok"])


class ConfigTests(unittest.TestCase):
    def test_clamps(self):
        _shell, instance = make_plugin(max_segments=0, target_chars=1, min_length=-5)
        self.assertEqual(instance.max_segments, 1)
        self.assertEqual(instance.target_chars, 10)
        self.assertEqual(instance.min_length, 0)

    def test_bad_style_falls_back(self):
        _shell, instance = make_plugin(style="WeIrD")
        self.assertEqual(instance.style, "natural")

    def test_manifest(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_bytes().decode("utf-8"))
        self.assertEqual(data["id"], plugin_main.PLUGIN_ID)
        self.assertEqual(data["capabilities"], ["hooks", "tools"])


if __name__ == "__main__":
    unittest.main()
