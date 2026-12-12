"""emoji-like 的单元测试。

七块：

1. 情绪归一 —— 别名、包含匹配、未知原样
2. prompt 与解析 —— 限定/不限标签、``` 围栏、各类坏 JSON
3. 关键词降级 —— 命中顺序、没命中
4. 映射解析 —— 中英文冒号、坏项跳过、id 范围、去重
5. 表情挑选 —— 情绪命中/未命中、补足、上限、种子可复现
6. 概率与跟随 —— 五道闸、自己排掉、去重窗口
7. 工具层 —— 缺能力如实上报、TG reaction 真的调

所有随机都靠 `random.Random(seed)`，测试不靠运气。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
for candidate in (str(HOST_DIR), str(HERE)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import platform_api  # noqa: E402
import plugin_test_support as sup  # noqa: E402

el = sup.load_plugin_module(HERE, alias="emoji_like")


class NormalizeTest(unittest.TestCase):
    def test_canonical_passthrough(self):
        self.assertEqual(el.normalize_emotion("开心"), "开心")

    def test_alias(self):
        self.assertEqual(el.normalize_emotion("高兴"), "开心")
        self.assertEqual(el.normalize_emotion("愤怒"), "生气")

    def test_contains(self):
        self.assertEqual(el.normalize_emotion("有点开心"), "开心")

    def test_unknown_passthrough(self):
        self.assertEqual(el.normalize_emotion("莫名"), "莫名")

    def test_empty(self):
        self.assertEqual(el.normalize_emotion(None), "")
        self.assertEqual(el.normalize_emotion("  "), "")


class PromptTest(unittest.TestCase):
    def test_with_labels(self):
        prompt = el.build_emotion_prompt("你好", ["开心", "生气"])
        self.assertIn("只能从以下情感标签中选择一个", prompt["system"])
        self.assertIn("开心", prompt["system"])
        self.assertEqual(prompt["user"], "文本内容：你好")

    def test_without_labels(self):
        prompt = el.build_emotion_prompt("你好")
        self.assertIn("不限制情感标签", prompt["system"])

    def test_json_hint(self):
        self.assertIn('{"emotion": "开心"}', el.build_emotion_prompt("x")["system"])


class ParseEmotionTest(unittest.TestCase):
    def test_plain_json(self):
        self.assertEqual(el.parse_emotion_json('{"emotion": "开心"}'), "开心")

    def test_fenced_json(self):
        self.assertEqual(el.parse_emotion_json('```json\n{"emotion": "生气"}\n```'), "生气")

    def test_fenced_no_lang(self):
        self.assertEqual(el.parse_emotion_json('```\n{"emotion": "难过"}\n```'), "难过")

    def test_alias_normalized(self):
        self.assertEqual(el.parse_emotion_json('{"emotion": "高兴"}'), "开心")

    def test_not_json_raises(self):
        with self.assertRaises(ValueError):
            el.parse_emotion_json("开心")

    def test_missing_field_raises(self):
        with self.assertRaises(ValueError):
            el.parse_emotion_json('{"mood": "开心"}')

    def test_non_string_field_raises(self):
        with self.assertRaises(ValueError):
            el.parse_emotion_json('{"emotion": 1}')

    def test_not_object_raises(self):
        with self.assertRaises(ValueError):
            el.parse_emotion_json('["开心"]')

    def test_empty_raises(self):
        with self.assertRaises(ValueError):
            el.parse_emotion_json("")


class KeywordTest(unittest.TestCase):
    def test_happy(self):
        emotion, matched = el.guess_emotion_by_keywords("哈哈太好了")
        self.assertEqual(emotion, "开心")
        self.assertIn(matched, ("哈哈", "太好了"))

    def test_angry(self):
        emotion, _ = el.guess_emotion_by_keywords("你给我滚")
        self.assertEqual(emotion, "生气")

    def test_pain_before_happy(self):
        """「难过」比「哈哈」排前 —— 先匹配情绪更强的。"""
        emotion, _ = el.guess_emotion_by_keywords("难过但也哈哈")
        self.assertEqual(emotion, "难过")

    def test_no_match(self):
        self.assertEqual(el.guess_emotion_by_keywords("今天吃了米饭"), ("", ""))

    def test_empty(self):
        self.assertEqual(el.guess_emotion_by_keywords(""), ("", ""))


class MappingTest(unittest.TestCase):
    def test_chinese_colon(self):
        self.assertEqual(el.parse_emotion_mapping(["开心：1 2 3"]), {"开心": [1, 2, 3]})

    def test_english_colon(self):
        self.assertEqual(el.parse_emotion_mapping(["开心:1 2"]), {"开心": [1, 2]})

    def test_multiline_string(self):
        got = el.parse_emotion_mapping("开心：1\n生气：2")
        self.assertEqual(got, {"开心": [1], "生气": [2]})

    def test_bad_items_skipped(self):
        got = el.parse_emotion_mapping(["没有冒号", "：1 2", "开心："])
        self.assertEqual(got, {})

    def test_out_of_range_filtered(self):
        got = el.parse_emotion_mapping(["开心：0 1 435 500 2"])
        self.assertEqual(got["开心"], [1, 2])

    def test_non_numeric_filtered(self):
        got = el.parse_emotion_mapping(["开心：a 1 b 2"])
        self.assertEqual(got["开心"], [1, 2])

    def test_dedupes(self):
        got = el.parse_emotion_mapping(["开心：1 1 2"])
        self.assertEqual(got["开心"], [1, 2])

    def test_bad_input(self):
        self.assertEqual(el.parse_emotion_mapping(None), {})
        self.assertEqual(el.parse_emotion_mapping(42), {})

    def test_default_mapping_parses(self):
        got = el.parse_emotion_mapping(list(el.DEFAULT_EMOTION_MAPPING))
        self.assertEqual(len(got), 14)
        for value in got.values():
            self.assertTrue(value)


class PickEmojiTest(unittest.TestCase):
    def test_emotion_hit(self):
        mapping = {"开心": [10, 11, 12]}
        picked = el.pick_emoji_ids("开心", 2, mapping=mapping, rng=__import__("random").Random(1))
        self.assertEqual(len(picked), 2)
        self.assertTrue(set(picked).issubset({10, 11, 12}))

    def test_pads_from_pool(self):
        mapping = {"开心": [10]}
        picked = el.pick_emoji_ids("开心", 3, mapping=mapping, rng=__import__("random").Random(1))
        self.assertEqual(len(picked), 3)
        self.assertEqual(picked[0], 10)
        self.assertEqual(len(set(picked)), 3)

    def test_unknown_emotion_uses_pool(self):
        picked = el.pick_emoji_ids("莫名", 2, mapping={}, rng=__import__("random").Random(1))
        self.assertEqual(len(picked), 2)
        for value in picked:
            self.assertGreaterEqual(value, el.MIN_EMOJI_ID)
            self.assertLessEqual(value, el.MAX_EMOJI_ID)

    def test_empty_emotion(self):
        picked = el.pick_emoji_ids("", 1, mapping={})
        self.assertEqual(len(picked), 1)

    def test_zero_count(self):
        self.assertEqual(el.pick_emoji_ids("开心", 0), [])

    def test_upper_bound(self):
        picked = el.pick_emoji_ids("开心", 999, mapping={})
        self.assertEqual(len(picked), el.MAX_EMOJI_COUNT)

    def test_seed_reproducible(self):
        import random

        first = el.pick_emoji_ids("", 5, mapping={}, rng=random.Random(42))
        second = el.pick_emoji_ids("", 5, mapping={}, rng=random.Random(42))
        self.assertEqual(first, second)

    def test_no_duplicates(self):
        picked = el.pick_emoji_ids("", 20, mapping={}, rng=__import__("random").Random(7))
        self.assertEqual(len(picked), len(set(picked)))


class TgEmojiTest(unittest.TestCase):
    def test_known(self):
        self.assertEqual(el.emotion_to_tg_emoji("开心"), "😄")

    def test_alias(self):
        self.assertEqual(el.emotion_to_tg_emoji("高兴"), "😄")

    def test_unknown(self):
        self.assertEqual(el.emotion_to_tg_emoji("莫名"), "")
        self.assertEqual(el.emotion_to_tg_emoji(""), "")


class DecideTest(unittest.TestCase):
    def test_zero_prob_never(self):
        import random

        for _ in range(20):
            self.assertFalse(el.decide_should_like(0, rng=random.Random(_)))

    def test_one_prob_always(self):
        import random

        for _ in range(20):
            self.assertTrue(el.decide_should_like(1, rng=random.Random(_)))

    def test_bad_prob(self):
        self.assertFalse(el.decide_should_like("abc"))
        self.assertFalse(el.decide_should_like(None))

    def test_clamped(self):
        self.assertTrue(el.decide_should_like(5))
        self.assertFalse(el.decide_should_like(-5))


class FollowReactionTest(unittest.TestCase):
    def _raw(self, **over) -> dict:
        base = {
            "post_type": "notice",
            "notice_type": "group_msg_emoji_like",
            "message_id": "m1",
            "user_id": "42",
            "self_id": "999",
            "is_add": True,
            "likes": [{"emoji_id": 14}],
        }
        base.update(over)
        return base

    def test_follow_ok(self):
        result = el.should_follow_reaction(self._raw(), self_id="999", prob=1.0)
        self.assertTrue(result["follow"])
        self.assertEqual(result["emoji_ids"], [14])

    def test_not_notice(self):
        result = el.should_follow_reaction(self._raw(post_type="message"), prob=1.0)
        self.assertFalse(result["follow"])
        self.assertEqual(result["reason"], "not_notice")

    def test_wrong_notice_type(self):
        result = el.should_follow_reaction(self._raw(notice_type="group_upload"), prob=1.0)
        self.assertFalse(result["follow"])
        self.assertEqual(result["reason"], "not_emoji_like")

    def test_reaction_notice_type_allowed(self):
        result = el.should_follow_reaction(self._raw(notice_type="reaction"), prob=1.0)
        self.assertTrue(result["follow"])

    def test_removal_not_followed(self):
        result = el.should_follow_reaction(self._raw(is_add=False), prob=1.0)
        self.assertFalse(result["follow"])
        self.assertEqual(result["reason"], "removal")

    def test_self_reacted_not_followed(self):
        result = el.should_follow_reaction(self._raw(user_id="999"), self_id="999", prob=1.0)
        self.assertFalse(result["follow"])
        self.assertEqual(result["reason"], "self_reacted")

    def test_self_id_from_payload(self):
        result = el.should_follow_reaction(self._raw(user_id="999"), prob=1.0)
        self.assertFalse(result["follow"])

    def test_no_message_id(self):
        result = el.should_follow_reaction(self._raw(message_id=""), prob=1.0)
        self.assertFalse(result["follow"])
        self.assertEqual(result["reason"], "no_message_id")

    def test_no_valid_emoji(self):
        result = el.should_follow_reaction(self._raw(likes=[{"emoji_id": "x"}]), prob=1.0)
        self.assertFalse(result["follow"])
        self.assertEqual(result["reason"], "no_valid_emoji")

    def test_plain_int_likes(self):
        result = el.should_follow_reaction(self._raw(likes=[14, 15]), prob=1.0)
        self.assertEqual(result["emoji_ids"], [14, 15])

    def test_out_of_range_filtered(self):
        result = el.should_follow_reaction(self._raw(likes=[0, 999, 14]), prob=1.0)
        self.assertEqual(result["emoji_ids"], [14])

    def test_probability_blocks(self):
        result = el.should_follow_reaction(self._raw(), prob=0.0)
        self.assertFalse(result["follow"])
        self.assertEqual(result["reason"], "probability")

    def test_none_raw(self):
        result = el.should_follow_reaction(None, prob=1.0)
        self.assertFalse(result["follow"])


class DedupeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.now = {"t": 1000.0}
        self.window = el.DedupeWindow(ttl=10.0, clock=lambda: self.now["t"])

    def test_first_is_new(self):
        self.assertFalse(self.window.is_recent("m1", 14))

    def test_second_is_recent(self):
        self.window.is_recent("m1", 14)
        self.assertTrue(self.window.is_recent("m1", 14))

    def test_different_emoji(self):
        self.window.is_recent("m1", 14)
        self.assertFalse(self.window.is_recent("m1", 15))

    def test_different_message(self):
        self.window.is_recent("m1", 14)
        self.assertFalse(self.window.is_recent("m2", 14))

    def test_expires(self):
        self.window.is_recent("m1", 14)
        self.now["t"] += 11
        self.assertFalse(self.window.is_recent("m1", 14))

    def test_filter_new(self):
        self.window.is_recent("m1", 14)
        self.assertEqual(self.window.filter_new("m1", [14, 15]), [15])

    def test_filter_new_skips_bad(self):
        self.assertEqual(self.window.filter_new("m1", ["x", 14]), [14])

    def test_capacity_cleanup(self):
        window = el.DedupeWindow(ttl=1.0, capacity=3, clock=lambda: self.now["t"])
        for index in range(5):
            window.is_recent("m", index)
        self.now["t"] += 2
        window.is_recent("m", 99)
        self.assertLessEqual(len(window.seen), 4)

    def test_clear(self):
        self.window.is_recent("m1", 14)
        self.window.clear()
        self.assertFalse(self.window.is_recent("m1", 14))


class PluginTest(unittest.TestCase):
    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(el)
        self.plugin = self.shell.instance
        self.plugin.mapping = el.parse_emotion_mapping(["开心：1 2 3", "生气：4 5"])
        self.plugin.labels = ["开心", "生气"]
        self.client = sup.RecordingClient(
            supported=("session.context", "telegram.set_message_reaction"),
            results={
                "session.context": sup.tg_context(),
                "telegram.set_message_reaction": None,
            },
        )
        self._platform = sup.fake_platform(self.client)
        self._platform.__enter__()

    def tearDown(self) -> None:
        self._platform.__exit__(None, None, None)
        platform_api.reset_client()

    def test_tools_registered(self):
        for expected in (
            "emoji_emotion_prompt",
            "emoji_parse_emotion",
            "emoji_guess_emotion",
            "emoji_pick",
            "emoji_apply",
            "emoji_follow_reaction",
            "emoji_thinking_state",
            "emoji_mapping",
            "emoji_capabilities",
        ):
            self.assertIn(expected, self.shell.tool_names())

    def test_emotion_prompt_tool(self):
        result = self.shell.call("emoji_emotion_prompt", {"text": "好开心"})
        self.assertTrue(result["ok"])
        self.assertIn("情感分析专家", result["prompt"]["system"])
        self.assertIn("llm.generate", result["missing"])

    def test_emotion_prompt_requires_text(self):
        self.assertFalse(self.shell.call("emoji_emotion_prompt", {"text": "  "})["ok"])

    def test_parse_emotion_tool(self):
        result = self.shell.call("emoji_parse_emotion", {"raw": '{"emotion":"开心"}'})
        self.assertTrue(result["ok"])
        self.assertEqual(result["emotion"], "开心")
        self.assertTrue(result["in_labels"])

    def test_parse_emotion_tool_error(self):
        result = self.shell.call("emoji_parse_emotion", {"raw": "不是 JSON"})
        self.assertFalse(result["ok"])
        self.assertIn("非 JSON", result["error"])

    def test_guess_tool(self):
        result = self.shell.call("emoji_guess_emotion", {"text": "笑死我了"})
        self.assertEqual(result["emotion"], "开心")
        self.assertEqual(result["source"], "keywords")

    def test_guess_tool_no_match(self):
        result = self.shell.call("emoji_guess_emotion", {"text": "吃米饭"})
        self.assertEqual(result["emotion"], "")
        self.assertEqual(result["source"], "none")

    def test_pick_tool(self):
        result = self.shell.call("emoji_pick", {"emotion": "开心", "need_count": 2, "seed": 1})
        self.assertEqual(result["count"], 2)
        self.assertTrue(set(result["emoji_ids"]).issubset({1, 2, 3}))

    def test_pick_tool_seed_reproducible(self):
        first = self.shell.call("emoji_pick", {"emotion": "", "need_count": 3, "seed": 9})
        second = self.shell.call("emoji_pick", {"emotion": "", "need_count": 5, "seed": 9})
        self.assertEqual(first["emoji_ids"], second["emoji_ids"][: len(first["emoji_ids"])])

    def test_apply_tg_reaction(self):
        result = self.shell.call(
            "emoji_apply",
            {"message_id": "m1", "text": "好开心", "platform": "telegram"},
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["channel"], "reaction")
        params = self.client.params_of("telegram.set_message_reaction")[0]
        self.assertEqual(params["emoji"], "😄")
        self.assertEqual(params["message_id"], "m1")

    def test_apply_tg_unknown_emotion_not_sent(self):
        result = self.shell.call(
            "emoji_apply",
            {"message_id": "m1", "text": "吃米饭", "platform": "telegram"},
        )
        self.assertFalse(result["ok"])
        self.assertEqual(self.client.count("telegram.set_message_reaction"), 0)

    def test_apply_qq_reports_missing_action(self):
        """QQ 侧缺 qq.set_msg_emoji_like —— 必须如实上报，不能假装贴上了。"""
        result = self.shell.call(
            "emoji_apply",
            {"message_id": "m1", "text": "好开心", "emotion": "开心", "platform": "aiocqhttp"},
        )
        self.assertFalse(result["ok"])
        self.assertIn("qq.set_msg_emoji_like", result["unsupported"])
        self.assertEqual(result["emotion"], "开心")

    def test_apply_requires_message_id(self):
        self.assertFalse(self.shell.call("emoji_apply", {"message_id": ""})["ok"])

    def test_apply_uses_provided_emotion(self):
        result = self.shell.call(
            "emoji_apply",
            {"message_id": "m1", "emotion": "生气", "platform": "telegram"},
        )
        self.assertEqual(result["source"], "provided")
        self.assertEqual(result["emotion"], "生气")
        self.assertTrue(result["ok"])

    def test_follow_reaction_tool(self):
        raw = {
            "post_type": "notice",
            "notice_type": "group_msg_emoji_like",
            "message_id": "m1",
            "user_id": "42",
            "self_id": "999",
            "likes": [{"emoji_id": 14}],
        }
        result = self.shell.call(
            "emoji_follow_reaction", {"raw": raw, "prob": 1.0, "seed": 1}
        )
        self.assertTrue(result["follow"])
        self.assertEqual(result["emoji_ids"], [14])

    def test_follow_reaction_dedupe(self):
        raw = {
            "post_type": "notice",
            "notice_type": "group_msg_emoji_like",
            "message_id": "m1",
            "user_id": "42",
            "self_id": "999",
            "likes": [{"emoji_id": 14}],
        }
        self.shell.call("emoji_follow_reaction", {"raw": raw, "prob": 1.0})
        second = self.shell.call("emoji_follow_reaction", {"raw": raw, "prob": 1.0})
        self.assertFalse(second["follow"])
        self.assertEqual(second["reason"], "deduped")

    def test_follow_reaction_disabled(self):
        self.plugin.reaction_follow_enabled = False
        result = self.shell.call(
            "emoji_follow_reaction", {"raw": {"post_type": "notice"}}
        )
        self.assertFalse(result["follow"])
        self.assertEqual(result["reason"], "reaction_follow_disabled")

    def test_follow_reaction_requires_object(self):
        self.assertFalse(self.shell.call("emoji_follow_reaction", {"raw": "x"})["ok"])

    def test_thinking_states(self):
        for state in ("thinking", "tool", "done", "error"):
            with self.subTest(state=state):
                result = self.shell.call("emoji_thinking_state", {"state": state})
                self.assertTrue(result["ok"])
                self.assertTrue(result["add"])

    def test_thinking_bad_state(self):
        result = self.shell.call("emoji_thinking_state", {"state": "zzz"})
        self.assertFalse(result["ok"])

    def test_mapping_tool(self):
        result = self.shell.call("emoji_mapping", {})
        self.assertEqual(result["mapping"]["开心"], [1, 2, 3])
        self.assertEqual(result["pool_size"], el.MAX_EMOJI_ID - el.MIN_EMOJI_ID)

    def test_capabilities(self):
        result = self.shell.call("emoji_capabilities", {})
        self.assertIn("telegram.set_message_reaction", result["available"])
        self.assertIn("qq.set_msg_emoji_like", result["unimplemented_actions"])
        self.assertIn("llm.generate", result["unimplemented_actions"])


class ManifestTest(unittest.TestCase):
    def test_manifest(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(tuple(data["requires_actions"]), el.REQUIRED_ACTIONS)
        self.assertEqual(data["status"], "partial")

    def test_actions_in_catalog(self):
        for action in el.REQUIRED_ACTIONS:
            with self.subTest(action=action):
                platform_api.spec(action)

    def test_missing_actions_absent_from_catalog(self):
        for action in el.MISSING_ACTIONS:
            with self.subTest(action=action):
                self.assertNotIn(action, platform_api.CATALOG)

    def test_config_mapping_parses(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        mapping = el.parse_emotion_mapping(data["config"]["emotions_mapping_list"])
        self.assertEqual(len(mapping), 14)


if __name__ == "__main__":
    unittest.main()
