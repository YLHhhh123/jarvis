"""portrayal 的单元测试。

七块：

1. `UserProfile` —— 字段映射、`to_text` 空值过滤、`persona_id`、JSON 往返
2. 分词与词频 —— 汉字滑窗、停用词、英文词、口头禅、句尾标点
3. 统计 —— 只算目标用户、跳过非文本、活跃时段、时间戳边界
4. 缓存 —— TTL 过期整群清、群级计数、游标推进、`plan_scan` 三种结论
5. 存档 —— 读写、坏数据容错、落盘往返
6. prompt —— 画像/克隆两份、`{nickname}` 替换、样本编号、输出清洗
7. 工具层 —— 保护名单、空素材、缺能力（不假装调过模型）
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
for candidate in (str(HOST_DIR), str(HERE)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import platform_api  # noqa: E402
import plugin_test_support as sup  # noqa: E402

pt = sup.load_plugin_module(HERE, alias="portrayal")

#: 2026-08-30 10:00:00（UTC+8）。
BASE_TS = 1787104800


def msg(user_id: str, text: str = "", *, ts: int = BASE_TS, card: str = "", nickname: str = "") -> dict:
    return {
        "message_id": f"m-{user_id}-{ts}",
        "time": ts,
        "sender": {"user_id": user_id, "card": card, "nickname": nickname or user_id},
        "message": [{"type": "text", "data": {"text": text}}] if text else [],
    }


class UserProfileTest(unittest.TestCase):
    def test_from_qq_data(self):
        profile = pt.UserProfile.from_qq_data(
            "42",
            {
                "nickname": "小胡",
                "remark": "同事",
                "sex": "男",
                "birthday": "1-1",
                "phone": "110",
                "email": "a@b.c",
                "address": "上海",
                "long_nick": "签名",
            },
        )
        self.assertEqual(profile.user_id, "42")
        self.assertEqual(profile.nickname, "小胡")
        self.assertEqual(profile.phone, "110")

    def test_from_qq_data_none(self):
        profile = pt.UserProfile.from_qq_data("42", None)
        self.assertEqual(profile.user_id, "42")
        self.assertEqual(profile.nickname, "")

    def test_to_text_skips_empty(self):
        profile = pt.UserProfile(user_id="42", nickname="小胡")
        text = profile.to_text()
        self.assertIn("QQ号：42", text)
        self.assertIn("昵称：小胡", text)
        self.assertNotIn("电话", text)

    def test_persona_id(self):
        profile = pt.UserProfile(user_id="42", nickname="小胡")
        self.assertEqual(profile.persona_id, "小胡_42")

    def test_roundtrip(self):
        profile = pt.UserProfile(user_id="42", nickname="小胡", portrait="画像", clone_prompt="人格", timestamp=9)
        restored = pt.UserProfile.from_dict(profile.to_dict())
        self.assertEqual(restored, profile)

    def test_from_dict_missing_id(self):
        self.assertIsNone(pt.UserProfile.from_dict({"nickname": "x"}))
        self.assertIsNone(pt.UserProfile.from_dict("nope"))

    def test_from_dict_bad_timestamp(self):
        restored = pt.UserProfile.from_dict({"user_id": "42", "timestamp": "abc"})
        self.assertEqual(restored.timestamp, 0)

    def test_from_dict_ignores_unknown_keys(self):
        restored = pt.UserProfile.from_dict({"user_id": "42", "weird": "x"})
        self.assertEqual(restored.user_id, "42")


class TokenizeTest(unittest.TestCase):
    def test_han_bigram(self):
        self.assertEqual(pt.tokenize("今天天气"), ["今天", "天天", "天气"])

    def test_single_han_dropped(self):
        self.assertEqual(pt.tokenize("我"), [])

    def test_two_char_run_kept(self):
        self.assertEqual(pt.tokenize("地图"), ["地图"])

    def test_english_words(self):
        self.assertEqual(pt.tokenize("Hello World"), ["hello", "world"])

    def test_mixed(self):
        tokens = pt.tokenize("打游戏 lol")
        self.assertIn("游戏", tokens)
        self.assertIn("lol", tokens)

    def test_stopwords_removed(self):
        tokens = pt.tokenize("我们的")
        self.assertNotIn("我们", tokens)

    def test_empty(self):
        self.assertEqual(pt.tokenize(""), [])
        self.assertEqual(pt.tokenize(None), [])

    def test_top_tokens(self):
        # 「打游戏」按 2 字滑窗 → 打游 / 游戏；「看电影」→ 看电 / 电影。
        top = dict(pt.top_tokens(["打游戏", "打游戏", "看电影"], limit=10))
        self.assertEqual(top["打游"], 2)
        self.assertEqual(top["游戏"], 2)
        self.assertEqual(top["电影"], 1)

    def test_top_tokens_order_and_limit(self):
        top = pt.top_tokens(["打游戏", "打游戏"], limit=1)
        self.assertEqual(len(top), 1)
        self.assertEqual(top[0][1], 2)

    def test_top_tokens_zero_limit(self):
        self.assertEqual(pt.top_tokens(["x"], limit=0), [])


class CatchphraseTest(unittest.TestCase):
    def test_repeated_sentences(self):
        got = pt.catchphrases(["早", "早", "晚安"], min_count=2)
        self.assertEqual(got, ["早"])

    def test_limit(self):
        got = pt.catchphrases(["a", "a", "b", "b"], limit=1, min_count=2)
        self.assertEqual(len(got), 1)

    def test_strips_blank(self):
        self.assertEqual(pt.catchphrases(["", "  "], min_count=1), [])


class PunctuationTest(unittest.TestCase):
    def test_tail_marks(self):
        got = pt.punctuation_style(["走！", "来！", "好~"])
        self.assertEqual(got["！"], 2)
        self.assertEqual(got["~"], 1)

    def test_no_tail(self):
        self.assertEqual(pt.punctuation_style(["没标点"]), {})


class HourBucketTest(unittest.TestCase):
    def test_known_timestamp(self):
        # 1787104800 = 2026-08-30 10:00:00 +08:00
        self.assertEqual(pt.hour_bucket(BASE_TS), 10)

    def test_bad_input(self):
        for value in (None, "x", 0, -5):
            with self.subTest(value=value):
                self.assertIsNone(pt.hour_bucket(value))

    def test_peak_hours_ordering(self):
        from collections import Counter

        hours = Counter({9: 1, 10: 3, 11: 3})
        self.assertEqual(pt.peak_hours(hours, limit=2), [10, 11])


class MessageTextTest(unittest.TestCase):
    def test_text_segments(self):
        self.assertEqual(
            pt.message_text({"message": [{"type": "text", "data": {"text": "你好"}}]}), "你好"
        )

    def test_non_text_skipped(self):
        self.assertEqual(
            pt.message_text({"message": [{"type": "image", "data": {"url": "u"}}]}), ""
        )

    def test_plain_string(self):
        self.assertEqual(pt.message_text({"message": "原文"}), "原文")

    def test_bad_input(self):
        self.assertEqual(pt.message_text({"message": None}), "")
        self.assertEqual(pt.message_text({}), "")

    def test_sender_helpers(self):
        message = msg("42", "hi", card="卡片名")
        self.assertEqual(pt.sender_id_of(message), "42")
        self.assertEqual(pt.sender_name_of(message), "卡片名")
        self.assertEqual(pt.sender_id_of({}), "")
        self.assertEqual(pt.sender_name_of({}), "")


class AnalyzeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.messages = [
            msg("42", "今天天气不错", ts=BASE_TS),
            msg("42", "出去走走", ts=BASE_TS + 60),
            msg("43", "我不同意", ts=BASE_TS + 120),
            msg("42", "", ts=BASE_TS + 180),  # 无文本，跳过
            msg("42", "今天天气真好", ts=BASE_TS + 3600),
        ]

    def test_only_target_user(self):
        stats = pt.analyze_messages(self.messages, user_id="42")
        self.assertEqual(stats.count, 3)
        self.assertEqual(stats.chars, len("今天天气不错") + len("出去走走") + len("今天天气真好"))

    def test_avg_length(self):
        stats = pt.analyze_messages(self.messages, user_id="42")
        self.assertAlmostEqual(stats.avg_length, stats.chars / 3)

    def test_hours(self):
        stats = pt.analyze_messages(self.messages, user_id="42")
        self.assertIn(10, stats.hours)
        self.assertIn(11, stats.hours)

    def test_first_last_seen(self):
        stats = pt.analyze_messages(self.messages, user_id="42")
        self.assertEqual(stats.first_seen, BASE_TS)
        self.assertEqual(stats.last_seen, BASE_TS + 3600)

    def test_top_words_has_repeats(self):
        stats = pt.analyze_messages(self.messages, user_id="42")
        words = dict(stats.top_words)
        self.assertIn("今天", words)
        self.assertGreaterEqual(words["今天"], 2)

    def test_empty_for_unknown_user(self):
        stats = pt.analyze_messages(self.messages, user_id="999")
        self.assertEqual(stats.count, 0)
        self.assertEqual(stats.avg_length, 0.0)

    def test_bad_messages_ignored(self):
        stats = pt.analyze_messages([None, "x", {}], user_id="42")
        self.assertEqual(stats.count, 0)

    def test_render_contains_key_facts(self):
        stats = pt.analyze_messages(self.messages, user_id="42", nickname="小胡")
        text = stats.render()
        self.assertIn("发言 3 条", text)
        self.assertIn("活跃时段", text)
        self.assertIn("高频词", text)

    def test_to_dict_serializable(self):
        import json

        stats = pt.analyze_messages(self.messages, user_id="42")
        json.dumps(stats.to_dict(), ensure_ascii=False)


class MessageCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self.now = {"t": 1000.0}
        self.cache = pt.MessageCache(
            ttl_seconds=60, per_page=10, max_msg_count=5, clock=lambda: self.now["t"]
        )

    def test_collect_all_users(self):
        added = self.cache.collect("g", [msg("1", "a"), msg("2", "b")])
        self.assertEqual(added, 2)
        self.assertEqual(self.cache.get("g", "1"), ["a"])
        self.assertEqual(self.cache.get("g", "2"), ["b"])

    def test_collect_skips_non_text(self):
        self.assertEqual(self.cache.collect("g", [msg("1")]), 0)

    def test_group_count(self):
        self.cache.collect("g", [msg("1", "a"), msg("2", "b")])
        self.assertEqual(self.cache.group_count("g"), 2)
        self.assertEqual(self.cache.group_count("other"), 0)

    def test_ttl_expires_whole_group(self):
        self.cache.collect("g", [msg("1", "a"), msg("2", "b")])
        self.now["t"] += 61
        self.assertEqual(self.cache.get("g", "1"), [])
        # 整群一起清掉，不只是被查的那个
        self.assertEqual(self.cache.group_count("g"), 0)

    def test_invalidate_group(self):
        self.cache.collect("g", [msg("1", "a"), msg("2", "b")])
        self.cache.advance_cursor("g", 77)
        self.assertEqual(self.cache.invalidate_group("g"), 2)
        self.assertEqual(self.cache.cursor("g"), 0)

    def test_cursor(self):
        self.cache.advance_cursor("g", "55")
        self.assertEqual(self.cache.cursor("g"), 55)

    def test_cursor_rejects_bad(self):
        self.cache.advance_cursor("g", "abc")
        self.cache.advance_cursor("g", -1)
        self.assertEqual(self.cache.cursor("g"), 0)

    def test_plan_scan_user_cache_sufficient(self):
        self.cache.collect("g", [msg("1", f"t{i}") for i in range(5)])
        plan = self.cache.plan_scan(group_id="g", user_id="1", max_rounds=3)
        self.assertEqual(plan["rounds"], 0)
        self.assertEqual(plan["reason"], "user_cache_sufficient")

    def test_plan_scan_group_cache_sufficient(self):
        # per_page=10，max_rounds=1 → 只需 10 条；直接塞满
        self.cache.collect("g", [msg("2", f"t{i}") for i in range(10)])
        plan = self.cache.plan_scan(group_id="g", user_id="1", max_rounds=1)
        self.assertEqual(plan["rounds"], 0)
        self.assertEqual(plan["reason"], "group_cache_sufficient")

    def test_plan_scan_needs_rounds(self):
        plan = self.cache.plan_scan(group_id="g", user_id="1", max_rounds=3)
        self.assertEqual(plan["rounds"], 3)
        self.assertEqual(plan["reason"], "scan_needed")

    def test_plan_scan_partial_rounds(self):
        # 已缓存 10 条，max_rounds=2 → 需 20 条，缺 10 条 = 1 页
        self.cache.collect("g", [msg("2", f"t{i}") for i in range(10)])
        plan = self.cache.plan_scan(group_id="g", user_id="1", max_rounds=2)
        self.assertEqual(plan["rounds"], 1)

    def test_roundtrip(self):
        self.cache.collect("g", [msg("1", "a")])
        self.cache.advance_cursor("g", 9)
        restored = pt.MessageCache.from_dict(
            self.cache.to_dict(), ttl_seconds=60, clock=lambda: self.now["t"]
        )
        self.assertEqual(restored.get("g", "1"), ["a"])
        self.assertEqual(restored.cursor("g"), 9)

    def test_from_dict_garbage(self):
        for value in (None, [], "x", {"entries": "bad", "cursors": []}):
            with self.subTest(value=value):
                self.assertEqual(pt.MessageCache.from_dict(value).entries, {})

    def test_clear(self):
        self.cache.collect("g", [msg("1", "a")])
        self.cache.clear()
        self.assertEqual(self.cache.entries, {})


class ProfileStoreTest(unittest.TestCase):
    def test_set_get_remove(self):
        store = pt.ProfileStore()
        profile = pt.UserProfile(user_id="42", nickname="小胡")
        store.set(profile)
        self.assertIs(store.get("42"), profile)
        self.assertIsNone(store.get("43"))
        self.assertTrue(store.remove("42"))
        self.assertFalse(store.remove("42"))

    def test_roundtrip(self):
        store = pt.ProfileStore()
        store.set(pt.UserProfile(user_id="42", nickname="小胡"))
        restored = pt.ProfileStore.from_dict(store.to_dict())
        self.assertEqual(restored.get("42").nickname, "小胡")

    def test_from_dict_garbage(self):
        for value in (None, [], "x", {"profiles": "bad"}):
            with self.subTest(value=value):
                self.assertEqual(pt.ProfileStore.from_dict(value).profiles, {})

    def test_file_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "portrayal.json"
            store = pt.ProfileStore(path)
            store.set(pt.UserProfile(user_id="42", nickname="小胡"))
            self.assertTrue(store.save())
            reloaded = pt.ProfileStore(path)
            self.assertEqual(reloaded.get("42").nickname, "小胡")

    def test_load_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(pt.ProfileStore(Path(tmp) / "nope.json").profiles, {})

    def test_load_bad_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.json"
            path.write_bytes(b"not json")
            self.assertEqual(pt.ProfileStore(path).profiles, {})

    def test_save_without_path(self):
        self.assertFalse(pt.ProfileStore().save())


class PromptTest(unittest.TestCase):
    def setUp(self) -> None:
        self.stats = pt.MessageStats(
            user_id="42", nickname="小胡", count=2, chars=6, avg_length=3.0,
            peak_hours=[10], top_words=[("游戏", 2)],
        )

    def test_portrait_prompt(self):
        prompt = pt.build_persona_prompt(self.stats, texts=["打游戏", "看电影"], kind="portrait")
        self.assertEqual(prompt["kind"], "portrait")
        self.assertIn("小胡", prompt["system"])
        self.assertIn("{nickname}", pt.DEFAULT_PORTRAIT_PROMPT)
        self.assertNotIn("{nickname}", prompt["system"])
        self.assertIn("1. 打游戏", prompt["user"])
        self.assertIn("2. 看电影", prompt["user"])
        self.assertIn("统计", prompt["user"])

    def test_clone_prompt(self):
        prompt = pt.build_persona_prompt(self.stats, texts=["打游戏"], kind="clone")
        self.assertEqual(prompt["kind"], "clone")
        self.assertIn("扮演群友", prompt["system"])

    def test_profile_name_wins(self):
        profile = pt.UserProfile(user_id="42", nickname="真名")
        prompt = pt.build_persona_prompt(self.stats, profile=profile)
        self.assertIn("真名", prompt["system"])

    def test_sample_limit(self):
        prompt = pt.build_persona_prompt(self.stats, texts=["a", "b", "c"], max_samples=2)
        self.assertIn("1. a", prompt["user"])
        self.assertNotIn("3. c", prompt["user"])

    def test_no_samples(self):
        prompt = pt.build_persona_prompt(self.stats, texts=[])
        self.assertIn("（无）", prompt["user"])

    def test_no_profile_uses_stats_basics(self):
        prompt = pt.build_persona_prompt(self.stats, profile=None)
        self.assertIn("QQ号：42", prompt["user"])

    def test_clean_fence(self):
        self.assertEqual(pt.clean_model_output("```\n正文\n```"), "正文")
        self.assertEqual(pt.clean_model_output("```python\nbody\n```"), "body")

    def test_clean_lead_in(self):
        self.assertEqual(pt.clean_model_output("好的，以下是画像：正文"), "正文")

    def test_clean_quotes(self):
        self.assertEqual(pt.clean_model_output('"正文"'), "正文")

    def test_clean_plain(self):
        self.assertEqual(pt.clean_model_output("  正文  "), "正文")
        self.assertEqual(pt.clean_model_output(""), "")


class HelperTest(unittest.TestCase):
    def test_is_protected(self):
        self.assertTrue(pt.is_protected(42, ["42"]))
        self.assertTrue(pt.is_protected("42", [42]))
        self.assertFalse(pt.is_protected("43", ["42"]))
        self.assertFalse(pt.is_protected("42", []))

    def test_parse_query_rounds(self):
        self.assertEqual(pt.parse_query_rounds("3"), 3)
        self.assertEqual(pt.parse_query_rounds(3), 3)
        self.assertEqual(pt.parse_query_rounds(None), 3)
        self.assertEqual(pt.parse_query_rounds("abc"), 3)
        self.assertEqual(pt.parse_query_rounds("0"), 3)
        self.assertEqual(pt.parse_query_rounds("999"), 3)
        self.assertEqual(pt.parse_query_rounds("999", maximum=1000), 999)

    def test_render_profile(self):
        profile = pt.UserProfile(user_id="42", nickname="小胡", portrait="画像正文", clone_prompt="人格")
        text = pt.render_profile(profile)
        self.assertIn("【小胡】的画像", text)
        self.assertIn("画像正文", text)
        self.assertIn("已保存克隆人格", text)

    def test_render_profile_minimal(self):
        text = pt.render_profile(pt.UserProfile(user_id="42"))
        self.assertIn("【42】的画像", text)
        self.assertNotIn("克隆人格", text)


class PluginTest(unittest.TestCase):
    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(pt)
        self.plugin = self.shell.instance
        self.plugin.protected = []
        self.plugin.inject_prompt = True
        self.plugin.store = pt.ProfileStore()

    def tearDown(self) -> None:
        platform_api.reset_client()

    def _messages(self) -> list[dict]:
        return [
            msg("42", "今天天气不错", ts=BASE_TS),
            msg("42", "出去走走", ts=BASE_TS + 60),
            msg("43", "我不同意", ts=BASE_TS + 120),
        ]

    def test_tools_registered(self):
        names = self.shell.tool_names()
        for expected in (
            "portrait_analyze",
            "portrait_save",
            "portrait_view",
            "portrait_fetch_info",
            "portrait_switch_persona",
            "portrait_inject",
            "portrait_cache_plan",
            "portrait_capabilities",
        ):
            self.assertIn(expected, names)

    def test_analyze_basic(self):
        result = self.shell.call(
            "portrait_analyze", {"user_id": "42", "messages": self._messages()}
        )
        self.assertTrue(result["ok"])
        self.assertFalse(result["empty"])
        self.assertEqual(result["stats"]["count"], 2)
        self.assertIn("prompt", result)
        self.assertIn("没有调用模型", result["note"])

    def test_analyze_requires_user_id(self):
        result = self.shell.call("portrait_analyze", {"user_id": "", "messages": []})
        self.assertFalse(result["ok"])

    def test_analyze_requires_messages(self):
        result = self.shell.call("portrait_analyze", {"user_id": "42"})
        self.assertFalse(result["ok"])
        self.assertIn("qq.get_group_msg_history", result["missing"])

    def test_analyze_empty_when_no_speech(self):
        result = self.shell.call(
            "portrait_analyze", {"user_id": "999", "messages": self._messages()}
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["empty"])
        self.assertIn("没有在这批消息里找到", result["message"])

    def test_analyze_respects_protection(self):
        self.plugin.protected = ["42"]
        result = self.shell.call(
            "portrait_analyze", {"user_id": "42", "messages": self._messages()}
        )
        self.assertFalse(result["ok"])
        self.assertIn("保护名单", result["error"])

    def test_analyze_clone_kind(self):
        result = self.shell.call(
            "portrait_analyze",
            {"user_id": "42", "messages": self._messages(), "kind": "clone"},
        )
        self.assertEqual(result["kind"], "clone")
        self.assertIn("扮演群友", result["prompt"]["system"])

    def test_analyze_collects_cache_with_group(self):
        self.shell.call(
            "portrait_analyze",
            {"user_id": "42", "messages": self._messages(), "group_id": "g1"},
        )
        self.assertEqual(len(self.plugin.cache.get("g1", "42")), 2)
        self.assertEqual(len(self.plugin.cache.get("g1", "43")), 1)

    def test_save_portrait(self):
        result = self.shell.call(
            "portrait_save", {"user_id": "42", "content": "```\n画像正文\n```", "nickname": "小胡"}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["kind"], "portrait")
        profile = self.plugin.store.get("42")
        self.assertEqual(profile.portrait, "画像正文")
        self.assertEqual(profile.clone_prompt, "")
        self.assertEqual(profile.nickname, "小胡")

    def test_save_clone(self):
        self.shell.call("portrait_save", {"user_id": "42", "content": "人格", "kind": "clone"})
        profile = self.plugin.store.get("42")
        self.assertEqual(profile.clone_prompt, "人格")
        self.assertEqual(profile.portrait, "人格")

    def test_save_requires_content(self):
        result = self.shell.call("portrait_save", {"user_id": "42", "content": "  "})
        self.assertFalse(result["ok"])

    def test_save_respects_protection(self):
        self.plugin.protected = ["42"]
        result = self.shell.call("portrait_save", {"user_id": "42", "content": "x"})
        self.assertFalse(result["ok"])

    def test_view_missing(self):
        result = self.shell.call("portrait_view", {"user_id": "42"})
        self.assertFalse(result["ok"])
        self.assertIn("暂无", result["error"])

    def test_view_ok(self):
        self.plugin.store.set(pt.UserProfile(user_id="42", nickname="小胡", portrait="正文"))
        result = self.shell.call("portrait_view", {"user_id": "42"})
        self.assertTrue(result["ok"])
        self.assertIn("正文", result["text"])

    def test_fetch_info_without_platform(self):
        result = self.shell.call("portrait_fetch_info", {"user_id": "42"})
        self.assertFalse(result["ok"])
        self.assertIn("qq.get_stranger_info", result["error"])
        self.assertIn("qq.get_stranger_info", result["missing"])

    def test_fetch_info_with_platform(self):
        client = sup.RecordingClient(
            supported=("qq.get_stranger_info",),
            results={"qq.get_stranger_info": {"nickname": "小胡", "sex": "男"}},
        )
        with sup.fake_platform(client):
            result = self.shell.call("portrait_fetch_info", {"user_id": "42"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["profile"]["nickname"], "小胡")
        self.assertEqual(client.params_of("qq.get_stranger_info")[0]["user_id"], "42")

    def test_fetch_info_keeps_existing_portrait(self):
        self.plugin.store.set(pt.UserProfile(user_id="42", portrait="老画像", clone_prompt="老人格"))
        client = sup.RecordingClient(
            supported=("qq.get_stranger_info",),
            results={"qq.get_stranger_info": {"nickname": "小胡"}},
        )
        with sup.fake_platform(client):
            self.shell.call("portrait_fetch_info", {"user_id": "42"})
        profile = self.plugin.store.get("42")
        self.assertEqual(profile.portrait, "老画像")
        self.assertEqual(profile.clone_prompt, "老人格")
        self.assertEqual(profile.nickname, "小胡")

    def test_switch_persona_without_clone(self):
        result = self.shell.call("portrait_switch_persona", {"user_id": "42"})
        self.assertFalse(result["ok"])
        self.assertIn("克隆人格", result["error"])

    def test_switch_persona_returns_plan(self):
        self.plugin.store.set(
            pt.UserProfile(user_id="42", nickname="小胡", clone_prompt="我是小胡")
        )
        result = self.shell.call("portrait_switch_persona", {"user_id": "42"})
        self.assertTrue(result["ok"])
        self.assertFalse(result["executed"])
        self.assertEqual(result["persona_id"], "小胡_42")
        self.assertIn("dst_uin=42", result["avatar_url"])
        self.assertIn("host.set_session_persona", result["missing"])

    def test_inject(self):
        self.plugin.store.set(pt.UserProfile(user_id="42", nickname="小胡"))
        result = self.shell.call("portrait_inject", {"user_id": "42"})
        self.assertTrue(result["ok"])
        self.assertIn("当前对话用户的背景信息", result["inject"])
        self.assertIn("小胡", result["inject"])

    def test_inject_disabled_by_config(self):
        self.plugin.inject_prompt = False
        result = self.shell.call("portrait_inject", {"user_id": "42"})
        self.assertEqual(result["inject"], "")
        self.assertIn("配置关闭", result["reason"])

    def test_inject_no_profile(self):
        result = self.shell.call("portrait_inject", {"user_id": "42"})
        self.assertEqual(result["inject"], "")

    def test_inject_protected(self):
        self.plugin.store.set(pt.UserProfile(user_id="42", nickname="小胡"))
        self.plugin.protected = ["42"]
        result = self.shell.call("portrait_inject", {"user_id": "42"})
        self.assertEqual(result["inject"], "")
        self.assertIn("保护名单", result["reason"])

    def test_cache_plan(self):
        result = self.shell.call(
            "portrait_cache_plan", {"group_id": "g1", "user_id": "42"}
        )
        self.assertTrue(result["ok"])
        self.assertGreater(result["rounds"], 0)
        self.assertIn("qq.get_group_msg_history", result["missing"])

    def test_cache_plan_requires_ids(self):
        result = self.shell.call("portrait_cache_plan", {"group_id": "", "user_id": "42"})
        self.assertFalse(result["ok"])

    def test_capabilities(self):
        result = self.shell.call("portrait_capabilities", {})
        self.assertIn("qq.get_stranger_info", result["required"])
        self.assertIn("qq.get_stranger_info", result["missing"])
        self.assertIn("llm.generate", result["unimplemented_actions"])
        self.assertIn("qq.get_group_msg_history", result["unimplemented_actions"])


class ManifestTest(unittest.TestCase):
    def test_manifest_matches_code(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(tuple(data["requires_actions"]), pt.REQUIRED_ACTIONS)
        self.assertEqual(data["status"], "partial")

    def test_actions_in_catalog(self):
        for action in pt.REQUIRED_ACTIONS:
            with self.subTest(action=action):
                platform_api.spec(action)

    def test_missing_actions_absent_from_catalog(self):
        for action in pt.MISSING_ACTIONS:
            with self.subTest(action=action):
                self.assertNotIn(action, platform_api.CATALOG)


if __name__ == "__main__":
    unittest.main()
