"""``kb-topic-ask`` 的测试。

覆盖：命名契约（与 chat_memory_kb 一致）、文档名匹配（档案精确 + 子串 +
短名保护）、提示块与注入块（排序 / 只列标题 / 截断策略）、日期与标题反解、
应答词解析、新对话判定、状态与缓存（TTL / 淘汰 / 换人失效）、命令判据、
身份解析、钩子（注入 / 各条跳过路径）、四个工具、KB 503。

知识库走**本地回环假服务**，不发任何外部 HTTP。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

_PLUGIN_DIR = Path(__file__).resolve().parent
_HOST_ROOT = _PLUGIN_DIR.parent.parent
_SHARED = _PLUGIN_DIR.parent / "_shared"
for _p in (str(_HOST_ROOT), str(_PLUGIN_DIR), str(_SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import kb_client  # noqa: E402
import plugin_api  # noqa: E402
import plugin_test_support  # noqa: E402
import testing  # noqa: E402

ta = plugin_test_support.load_plugin_module(_PLUGIN_DIR)


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


class HookCtx:
    def __init__(self, hook: str, payload: dict) -> None:
        self.hook = hook
        self.payload = payload

    def get(self, key, default=None):
        return self.payload.get(key, default)


def hook_outcome(instance, payload: dict) -> dict:
    outcome = plugin_api.run_sync(plugin_api.invoke(instance.gate, HookCtx("on_llm_request", payload)))
    return outcome.to_json()


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ---------------------------------------------------------------------------
# 命名契约
# ---------------------------------------------------------------------------


class SafeNameTest(unittest.TestCase):
    def test_same_as_chat_memory_kb(self) -> None:
        """与 chat_memory_kb.safe_name **逐字一致** —— 差一个字符就召不回。"""
        self.assertEqual(ta.safe_name('a/b\\c:d*e?f"g<h>i|j'), "a_b_c_d_e_f_g_h_i_j")
        self.assertEqual(ta.safe_name("  ..名字.. "), "名字")
        self.assertEqual(ta.safe_name(""), "未知")
        self.assertEqual(len(ta.safe_name("字" * 100)), 20)
        self.assertEqual(len(ta.safe_name("字" * 100, 5)), 5)


class MatchUserDocsTest(unittest.TestCase):
    def test_profile_exact_match(self) -> None:
        names = ["张三_记忆档案.md", "20261212_话题_抽卡_张三.md"]
        profile, others = ta.match_user_docs(names, "张三")
        self.assertEqual(profile, "张三_记忆档案.md")
        self.assertEqual(others, ["20261212_话题_抽卡_张三.md"])

    def test_profile_requires_exact(self) -> None:
        """档案必须精确匹配：`张三_记忆档案.md` 不该被 `李张三` 匹上。"""
        names = ["李张三_记忆档案.md"]
        profile, others = ta.match_user_docs(names, "张三")
        self.assertIsNone(profile)
        self.assertEqual(others, ["李张三_记忆档案.md"], "子串还是能匹到，这是设计")

    def test_short_name_disables_substring(self) -> None:
        """单字名会把所有文档都匹上 —— 那比召回不到更糟。"""
        names = ["20261212_话题_抽卡_张.md", "20261212_话题_别的_李.md"]
        profile, others = ta.match_user_docs(names, "张", min_name_len=2)
        self.assertIsNone(profile)
        self.assertEqual(others, [])

    def test_short_name_profile_still_exact(self) -> None:
        names = ["张_记忆档案.md", "20261212_话题_别的_李.md"]
        profile, others = ta.match_user_docs(names, "张", min_name_len=2)
        self.assertEqual(profile, "张_记忆档案.md")
        self.assertEqual(others, [])

    def test_empty_name(self) -> None:
        self.assertEqual(ta.match_user_docs(["a"], ""), (None, []))

    def test_skips_empty_entries(self) -> None:
        profile, others = ta.match_user_docs(["", None, "张三_记忆档案.md"], "张三")
        self.assertEqual(profile, "张三_记忆档案.md")
        self.assertEqual(others, [])


class DateTitleTest(unittest.TestCase):
    def test_date_from_name(self) -> None:
        self.assertEqual(ta.date_from_doc_name("20261212_话题_抽卡.md"), "12-12")
        self.assertEqual(ta.date_from_doc_name("张三_记忆档案.md"), "")

    def test_title_from_topic(self) -> None:
        self.assertEqual(ta.title_from_doc_name("20261212_话题_讨论抽卡_张三_李四.md"), "讨论抽卡")

    def test_title_from_topic_no_users(self) -> None:
        self.assertEqual(ta.title_from_doc_name("20261212_话题_讨论抽卡.md"), "讨论抽卡")

    def test_title_from_overview(self) -> None:
        """`{yyyymmdd}_{会话}_{非日总结}` 形态按第一段取 —— 这是原实现的正则。

        它把 `qq_1` 切成 `qq`：因为 `_OTHER_NAME` 是
        `^\\d{8}_(.+?)_(?:日总结|.+)$` 的**非贪婪**第一组。上游就这样，
        保留（改它会让 `/话题记录` 的展示与旧版本不一致）。
        """
        self.assertEqual(ta.title_from_doc_name("20261212_qq_1_日总结.md"), "qq")

    def test_title_from_overview_simple(self) -> None:
        self.assertEqual(ta.title_from_doc_name("20261212_群聊_日总结.md"), "群聊")

    def test_title_fallback(self) -> None:
        self.assertEqual(ta.title_from_doc_name("张三_记忆档案.md"), "张三_记忆档案")

    def test_latest_day(self) -> None:
        names = ["20261210_a.md", "20261212_b.md", "张三_记忆档案.md"]
        self.assertEqual(ta.extract_latest_day(names), "2026-12-12")

    def test_latest_day_none(self) -> None:
        self.assertEqual(ta.extract_latest_day(["张三_记忆档案.md"]), "")
        self.assertEqual(ta.extract_latest_day([]), "")


# ---------------------------------------------------------------------------
# 提示块
# ---------------------------------------------------------------------------


class HintTest(unittest.TestCase):
    def test_profile_first(self) -> None:
        names = ["20261212_话题_A.md", "张三_记忆档案.md", "20261213_话题_B.md"]
        lines = ta.build_hint_lines(names, 3)
        self.assertIn("张三_记忆档案", lines[0])

    def test_others_newest_first(self) -> None:
        names = ["20261210_话题_旧.md", "20261212_话题_新.md"]
        lines = ta.build_hint_lines(names, 5)
        self.assertIn("12-12", lines[0])
        self.assertIn("12-10", lines[1])

    def test_max_items(self) -> None:
        names = [f"202612{i:02d}_话题_T{i}.md" for i in range(1, 10)]
        self.assertEqual(len(ta.build_hint_lines(names, 3)), 3)

    def test_empty(self) -> None:
        self.assertEqual(ta.build_hint_lines([], 5), [])

    def test_block_has_header_and_no_body(self) -> None:
        block = ta.build_hint_block("张三", ["20261212_话题_抽卡_张三.md"], 5)
        self.assertIn("【话题记录 · 可用清单】", block)
        self.assertIn("recall_topic_memory", block)
        self.assertIn("抽卡", block)

    def test_block_empty_when_no_names(self) -> None:
        self.assertEqual(ta.build_hint_block("张三", [], 5), "")


class InjectBlockTest(unittest.TestCase):
    def test_has_delimiters(self) -> None:
        block = ta.build_inject_block("张三", [("a.md", "正文")])
        self.assertIn("【话题记录 · 张三】", block)
        self.assertIn("【话题记录结束】", block)
        self.assertIn("正文", block)

    def test_empty_entries(self) -> None:
        self.assertEqual(ta.build_inject_block("张三", []), "")

    def test_skips_empty_text(self) -> None:
        self.assertEqual(ta.build_inject_block("张三", [("a.md", "  ")]), "")

    def test_truncates_but_keeps_tail(self) -> None:
        block = ta.build_inject_block("张三", [("a.md", "字" * 200), ("b.md", "字" * 200)], 100)
        self.assertIn("…", block)
        self.assertIn("【话题记录结束】", block)

    def test_stops_when_remainder_too_small(self) -> None:
        """剩余不足 80 字就停 —— 残块会诱导模型编造。"""
        block = ta.build_inject_block(
            "张三", [("a.md", "字" * 100), ("b.md", "字" * 100), ("c.md", "字" * 100)], 150
        )
        self.assertNotIn("c.md", block)


# ---------------------------------------------------------------------------
# 关键词与判定
# ---------------------------------------------------------------------------


class KeywordTest(unittest.TestCase):
    def test_list_input(self) -> None:
        self.assertEqual(ta.parse_keywords(["开", "ON", "开"]), ["开", "on"])

    def test_string_input(self) -> None:
        self.assertEqual(ta.parse_keywords("开,启用、1；yes"), ["开", "启用", "1", "yes"])

    def test_empty(self) -> None:
        self.assertEqual(ta.parse_keywords(""), [])
        self.assertEqual(ta.parse_keywords(None), [])


class DecisionTest(unittest.TestCase):
    def test_exact_match(self) -> None:
        self.assertEqual(ta.match_decision("开", ["开"], ["关"]), "yes")
        self.assertEqual(ta.match_decision(" OFF ", ["开"], ["off"]), "no")

    def test_long_sentence_not_hijacked(self) -> None:
        """整句精确匹配 —— 否则「关了吧，今天不聊这个」会被当成「关」。"""
        self.assertIsNone(ta.match_decision("关了吧今天不聊这个", ["开"], ["关"]))

    def test_empty(self) -> None:
        self.assertIsNone(ta.match_decision("", ["开"], ["关"]))


class NewConversationTest(unittest.TestCase):
    def test_first_time(self) -> None:
        self.assertTrue(ta.is_new_conversation(0.0, 1000.0, 600))

    def test_within_idle(self) -> None:
        self.assertFalse(ta.is_new_conversation(1000.0, 1100.0, 600))

    def test_after_idle(self) -> None:
        self.assertTrue(ta.is_new_conversation(1000.0, 1700.0, 600))

    def test_exactly_at_boundary(self) -> None:
        self.assertTrue(ta.is_new_conversation(1000.0, 1600.0, 600))

    def test_command_text(self) -> None:
        for prefix in ("/", "!", "#", "／", "！", "＃"):
            with self.subTest(prefix=prefix):
                self.assertTrue(ta.is_command_text(f"{prefix}话题记录"))
        self.assertFalse(ta.is_command_text("普通聊天"))
        self.assertFalse(ta.is_command_text(""))


# ---------------------------------------------------------------------------
# 状态与缓存
# ---------------------------------------------------------------------------


class GateStateTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="topic-state-")
        self.root = Path(self._tmp.name)
        # 清理判据用同一时间轴 —— 假时钟写、真时钟判会把刚写的条目当古董清掉。
        self.clock = FakeClock(2.0e9)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_key_includes_session_and_user(self) -> None:
        """同一个人在不同会话里是两段独立对话。"""
        self.assertNotEqual(
            ta.GateState.key("s1", "u1"),
            ta.GateState.key("s2", "u1"),
        )

    def test_note_activity_returns_prev(self) -> None:
        state = ta.GateState(self.root / "s.json", clock=self.clock).load()
        self.assertEqual(state.note_activity("k", 100.0), 0.0)
        self.assertEqual(state.note_activity("k", 200.0), 100.0)

    def test_roundtrip(self) -> None:
        path = self.root / "s.json"
        state = ta.GateState(path, clock=self.clock).load()
        state.note_activity("k", self.clock() + 5)
        state.save()
        again = ta.GateState(path, clock=self.clock).load()
        self.assertIn("k", again.last_active)

    def test_corrupt_degrades(self) -> None:
        path = self.root / "s.json"
        path.write_bytes(b"{bad")
        state = ta.GateState(path, clock=self.clock).load()
        self.assertIn("读不出来", state.load_error)

    def test_prune_stale(self) -> None:
        path = self.root / "s.json"
        state = ta.GateState(path, clock=self.clock).load()
        state.last_active["old"] = self.clock() - ta.GateState.STALE_SECONDS - 1
        state.last_active["new"] = self.clock()
        state.save()
        again = ta.GateState(path, clock=self.clock).load()
        self.assertNotIn("old", again.last_active)
        self.assertIn("new", again.last_active)

    def test_prune_uses_injected_clock(self) -> None:
        """写与判必须同一时间轴：否则刚写进去的条目会被当成 31 天前的清掉。

        症状很隐蔽 —— 状态文件里看起来是空的，日志里一切正常，表现是
        「每次都被判成新对话」。
        """
        path = self.root / "s.json"
        state = ta.GateState(path, clock=self.clock).load()
        state.note_activity("k", self.clock())
        state.save()
        again = ta.GateState(path, clock=self.clock).load()
        self.assertIn("k", again.last_active)

    def test_prune_would_drop_a_stale_timestamp(self) -> None:
        """反证：真的旧条目必须被清掉，而不是「什么都留」。"""
        path = self.root / "s.json"
        state = ta.GateState(path, clock=self.clock).load()
        state.note_activity("k", self.clock() - ta.GateState.STALE_SECONDS - 1)
        state.save()
        again = ta.GateState(path, clock=self.clock).load()
        self.assertNotIn("k", again.last_active)


class DocCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()

    def test_hit_and_expire(self) -> None:
        cache = ta.DocCache(ttl=10, max_entries=4, clock=self.clock)
        cache.put("k", "张三", ["a"])
        self.assertEqual(cache.get("k", "张三"), ["a"])
        self.clock.advance(11)
        self.assertIsNone(cache.get("k", "张三"))

    def test_name_change_invalidates(self) -> None:
        cache = ta.DocCache(ttl=100, clock=self.clock)
        cache.put("k", "张三", ["a"])
        self.assertIsNone(cache.get("k", "李四"))

    def test_eviction_by_oldest(self) -> None:
        cache = ta.DocCache(ttl=10_000, max_entries=2, clock=self.clock)
        cache.put("a", "u", ["1"])
        self.clock.advance(1)
        cache.put("b", "u", ["2"])
        self.clock.advance(1)
        cache.put("c", "u", ["3"])
        self.assertEqual(len(cache), 2)
        self.assertIsNone(cache.get("a", "u"))

    def test_drop_and_clear(self) -> None:
        cache = ta.DocCache(ttl=100, clock=self.clock)
        cache.put("k", "u", ["a"])
        cache.drop("k")
        self.assertIsNone(cache.get("k", "u"))
        cache.put("k2", "u", ["a"])
        cache.clear()
        self.assertEqual(len(cache), 0)

    def test_returns_copy(self) -> None:
        cache = ta.DocCache(ttl=100, clock=self.clock)
        cache.put("k", "u", ["a"])
        got = cache.get("k", "u")
        got.append("mutated")
        self.assertEqual(cache.get("k", "u"), ["a"])


# ---------------------------------------------------------------------------
# 现场：假知识库
# ---------------------------------------------------------------------------


class TopicCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = testing.FakeKbServer()
        cls.server.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.__exit__(None, None, None)

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="topic-")
        self.root = Path(self._tmp.name)
        self.server.kb.documents.clear()
        self.server.kb.requests.clear()
        self.server.kb.fail_next.clear()
        self.server.kb.enabled = True
        self.plugin = ta.KbTopicAskPlugin()
        # 先有假时钟再有状态：`GateState` 的清理判据必须与写入同一时间轴。
        self.clock = FakeClock(2.0e9)
        self.plugin.clock = self.clock
        self.plugin.state = ta.GateState(self.root / "state.json", clock=self.clock).load()
        self.plugin.cache = ta.DocCache(ttl=300, max_entries=8, clock=self.clock)
        self.plugin.cfg.update(
            {
                "enabled": True,
                "hint_enabled": True,
                "tool_enabled": True,
                "idle_minutes": 60,
                "kb_base_url": self.server.base_url,
                "kb_api_key": "",
            }
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def seed(self, username: str = "张三") -> None:
        self.server.kb.seed(f"{username}_记忆档案.md", "喜欢雷电将军，攒了 80 抽")
        self.server.kb.seed(
            f"20261212_话题_讨论抽卡配队_{username}.md", "结论是先堆精通"
        )
        self.server.kb.seed("20261210_qq_1_日总结.md", "别的会话的总结")
        self.server.kb.seed("别人的_记忆档案.md", "不是这个人")


# ---------------------------------------------------------------------------
# 工具：清单 / 召回
# ---------------------------------------------------------------------------


class ListToolTest(TopicCase):
    def test_lists_profile_and_others(self) -> None:
        self.seed()
        out = call(self.plugin, "tool_list", {"user_name": "张三"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["profile"], "张三_记忆档案.md")
        self.assertIn("20261212_话题_讨论抽卡配队_张三.md", out["others"])
        self.assertEqual(out["latest_day"], "2026-12-12")

    def test_no_records(self) -> None:
        out = call(self.plugin, "tool_list", {"user_name": "查无此人"})
        self.assertTrue(out["ok"])
        self.assertIsNone(out["profile"])
        self.assertEqual(out["others"], [])
        self.assertIn("未找到", out["message"])

    def test_short_name_no_substring(self) -> None:
        self.seed("张三")
        out = call(self.plugin, "tool_list", {"user_name": "张", "min_name_len": 2})
        self.assertIsNone(out["profile"])
        self.assertEqual(out["others"], [])

    def test_name_source_sender_id(self) -> None:
        out = call(self.plugin, "tool_list", {"sender_id": "12345"})
        self.assertEqual(out["user_name"], "12345")
        self.assertEqual(out["name_source"], "sender_id")

    def test_name_source_arg(self) -> None:
        out = call(self.plugin, "tool_list", {"sender_id": "1", "user_name": "张三"})
        self.assertEqual(out["user_name"], "张三")
        self.assertEqual(out["name_source"], "arg")

    def test_no_identity(self) -> None:
        out = call(self.plugin, "tool_list", {})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "no_identity")

    def test_limit(self) -> None:
        for i in range(10):
            self.server.kb.seed(f"202612{i:02d}_话题_T{i}_张三.md", f"内容 {i}")
        out = call(self.plugin, "tool_list", {"user_name": "张三", "limit": 3})
        self.assertEqual(len(out["others"]), 3)
        self.assertEqual(out["others_total"], 10)

    def test_kb_disabled(self) -> None:
        server = testing.FakeKbServer(enabled=False)
        with server:
            self.plugin.cfg["kb_base_url"] = server.base_url
            out = call(self.plugin, "tool_list", {"user_name": "张三"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "kb_disabled")
        self.assertIn("[knowledge]", out["message"])


class RecallToolTest(TopicCase):
    def test_recalls_partial(self) -> None:
        self.seed()
        out = call(self.plugin, "tool_recall", {"keyword": "抽卡", "user_name": "张三"})
        self.assertTrue(out["ok"], out)
        self.assertGreaterEqual(out["count"], 1)
        self.assertTrue(out["partial"], "取不到全文，如实标 partial")

    def test_keyword_matches_profile(self) -> None:
        self.seed()
        out = call(self.plugin, "tool_recall", {"keyword": "记忆档案", "user_name": "张三"})
        self.assertGreaterEqual(out["count"], 1)

    def test_no_match(self) -> None:
        self.seed()
        out = call(self.plugin, "tool_recall", {"keyword": "完全不存在的词", "user_name": "张三"})
        self.assertEqual(out["count"], 0)

    def test_does_not_match_others_docs(self) -> None:
        """只召回**这个人**的文档，别人的档案不能被捞出来。"""
        self.seed()
        out = call(self.plugin, "tool_recall", {"keyword": "别人的", "user_name": "张三"})
        self.assertEqual(out["count"], 0)

    def test_disabled(self) -> None:
        self.plugin.cfg["tool_enabled"] = False
        out = call(self.plugin, "tool_recall", {"keyword": "x", "user_name": "张三"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "disabled")

    def test_no_identity(self) -> None:
        out = call(self.plugin, "tool_recall", {"keyword": "x"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "no_identity")

    def test_bad_keyword(self) -> None:
        out = call(self.plugin, "tool_recall", {"keyword": "  ", "user_name": "张三"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "bad_keyword")

    def test_kb_disabled(self) -> None:
        server = testing.FakeKbServer(enabled=False)
        with server:
            self.plugin.cfg["kb_base_url"] = server.base_url
            out = call(self.plugin, "tool_recall", {"keyword": "x", "user_name": "张三"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "kb_disabled")


# ---------------------------------------------------------------------------
# 工单：开关 / 状态
# ---------------------------------------------------------------------------


class ToggleTest(TopicCase):
    def test_status(self) -> None:
        out = call(self.plugin, "tool_toggle", {"action": "status"})
        self.assertTrue(out["hint_enabled"])
        self.assertIn("提示注入", out["message"])

    def test_off(self) -> None:
        out = call(self.plugin, "tool_toggle", {"action": "关"})
        self.assertTrue(out["ok"])
        self.assertFalse(out["hint_enabled"])
        self.assertFalse(out["tool_enabled"])
        self.assertFalse(out["persisted"], "进程内生效，写盘要改 toml")

    def test_on(self) -> None:
        self.plugin.cfg["hint_enabled"] = False
        out = call(self.plugin, "tool_toggle", {"action": "on"})
        self.assertTrue(out["hint_enabled"])

    def test_bad_action(self) -> None:
        out = call(self.plugin, "tool_toggle", {"action": "乱七八糟"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "bad_action")


class StatusToolTest(TopicCase):
    def test_reports_degradations(self) -> None:
        out = call(self.plugin, "tool_status", {})
        self.assertTrue(out["ok"])
        self.assertFalse(out["command_gate_supported"])
        self.assertFalse(out["user_name_available"])
        self.assertFalse(out["full_doc_read_supported"])
        self.assertTrue(out["kb_available"])

    def test_counts(self) -> None:
        self.plugin.state.note_activity("k", 1.0)
        out = call(self.plugin, "tool_status", {})
        self.assertEqual(out["tracked_sessions"], 1)

    def test_kb_disabled(self) -> None:
        server = testing.FakeKbServer(enabled=False)
        with server:
            self.plugin.cfg["kb_base_url"] = server.base_url
            out = call(self.plugin, "tool_status", {})
        self.assertFalse(out["kb_available"])
        self.assertTrue(any("知识库未启用" in n for n in out["notes"]))


# ---------------------------------------------------------------------------
# 钩子
# ---------------------------------------------------------------------------


class GateHookTest(TopicCase):
    def payload(self, text: str = "雷电将军怎么配队", **idkw) -> dict:
        ident = {"session_id": "qq:1", "sender_id": "12345", "platform": "qq"}
        ident.update(idkw)
        return {"stage": "decide", "user_text": text, "ident": ident, "messages": []}

    def test_injects_on_new_conversation(self) -> None:
        self.seed("12345")
        out = hook_outcome(self.plugin, self.payload())
        self.assertEqual(out["decision"], "modified", out)
        self.assertIn("【话题记录 · 可用清单】", out["payload"]["system_append"])

    def test_uses_system_append_not_messages(self) -> None:
        self.seed("12345")
        out = hook_outcome(self.plugin, self.payload())
        self.assertNotIn("messages", out["payload"])

    def test_second_message_same_conversation_no_inject(self) -> None:
        self.seed("12345")
        hook_outcome(self.plugin, self.payload())
        self.clock.advance(10)
        out = hook_outcome(self.plugin, self.payload())
        self.assertEqual(out, {"decision": "continue"})

    def test_after_idle_injects_again(self) -> None:
        self.seed("12345")
        hook_outcome(self.plugin, self.payload())
        self.clock.advance(61 * 60)
        out = hook_outcome(self.plugin, self.payload())
        self.assertEqual(out["decision"], "modified")

    def test_command_text_skipped(self) -> None:
        self.seed("12345")
        out = hook_outcome(self.plugin, self.payload("/话题记录"))
        self.assertEqual(out, {"decision": "continue"})

    def test_hint_disabled(self) -> None:
        self.seed("12345")
        self.plugin.cfg["hint_enabled"] = False
        self.assertEqual(hook_outcome(self.plugin, self.payload()), {"decision": "continue"})

    def test_plugin_disabled(self) -> None:
        self.seed("12345")
        self.plugin.cfg["enabled"] = False
        self.assertEqual(hook_outcome(self.plugin, self.payload()), {"decision": "continue"})

    def test_no_records_no_inject(self) -> None:
        out = hook_outcome(self.plugin, self.payload())
        self.assertEqual(out, {"decision": "continue"})

    def test_no_identity(self) -> None:
        payload = {"stage": "decide", "user_text": "x", "messages": []}
        self.assertEqual(hook_outcome(self.plugin, payload), {"decision": "continue"})

    def test_kb_down_passes(self) -> None:
        """钩子失败必须放行 —— 钩子是加分项，不能拖垮一轮对话。"""
        self.plugin.cfg["kb_base_url"] = "http://127.0.0.1:1"
        out = hook_outcome(self.plugin, self.payload())
        self.assertEqual(out, {"decision": "continue"})

    def test_note_activity_even_when_skipped(self) -> None:
        """被跳过的请求也要记活动时间 —— 否则每次都判成新对话。"""
        hook_outcome(self.plugin, self.payload("/命令"))
        key = ta.GateState.key("qq:1", "12345")
        self.assertIn(key, self.plugin.state.last_active)

    def test_messages_fallback(self) -> None:
        self.seed("12345")
        payload = {
            "stage": "decide",
            "ident": {"session_id": "qq:1", "sender_id": "12345"},
            "messages": [{"role": "user", "content": "雷电将军配队"}],
        }
        out = hook_outcome(self.plugin, payload)
        self.assertEqual(out["decision"], "modified")

    def test_cache_dropped_on_new_conversation(self) -> None:
        self.seed("12345")
        key = ta.GateState.key("qq:1", "12345")
        self.plugin.cache.put(key, "12345", ["旧列表"])
        hook_outcome(self.plugin, self.payload())
        # 新对话会清缓存再拉最新，所以缓存里应该是新拉到的内容
        cached = self.plugin.cache.get(key, "12345")
        self.assertIsNotNone(cached)
        self.assertNotEqual(cached, ["旧列表"])

    def test_bad_payload(self) -> None:
        outcome = plugin_api.run_sync(plugin_api.invoke(self.plugin.gate, HookCtx("x", None)))
        self.assertEqual(outcome.to_json(), {"decision": "continue"})

    def test_different_session_treated_separately(self) -> None:
        self.seed("12345")
        hook_outcome(self.plugin, self.payload(session_id="qq:1"))
        self.clock.advance(10)
        out = hook_outcome(self.plugin, self.payload(session_id="qq:2"))
        self.assertEqual(out["decision"], "modified", "另一个会话也是新对话")


# ---------------------------------------------------------------------------
# 身份解析
# ---------------------------------------------------------------------------


class IdentityTest(unittest.TestCase):
    def test_from_ident(self) -> None:
        out = ta.KbTopicAskPlugin.identity(
            {"ident": {"session_id": "qq:1", "sender_id": "42", "platform": "qq"}}
        )
        self.assertEqual(out["session_id"], "qq:1")
        self.assertEqual(out["sender_id"], "42")
        self.assertEqual(out["user_name"], "42", "没有名字就退 id")
        self.assertEqual(out["source"], "sender_id")

    def test_explicit_arg_wins(self) -> None:
        out = ta.KbTopicAskPlugin.identity(
            {"ident": {"sender_id": "42"}}, {"sender_id": "99", "user_name": "张三"}
        )
        self.assertEqual(out["user_name"], "张三")
        self.assertEqual(out["sender_id"], "99")
        self.assertEqual(out["source"], "arg")

    def test_empty(self) -> None:
        out = ta.KbTopicAskPlugin.identity(None, None)
        self.assertEqual(out["user_name"], "")
        self.assertEqual(out["source"], "none")

    def test_no_ident_key(self) -> None:
        out = ta.KbTopicAskPlugin.identity({"user_text": "x"})
        self.assertEqual(out["user_name"], "")


# ---------------------------------------------------------------------------
# 注册
# ---------------------------------------------------------------------------


class RegistrationTest(unittest.TestCase):
    def test_registered(self) -> None:
        registry = plugin_api.default_registry()
        self.assertIn("kb-topic-ask", registry.plugins)
        expected = {"recall_topic_memory", "topic_list", "topic_toggle", "topic_status"}
        self.assertTrue(expected.issubset(set(registry.tools)), sorted(registry.tools))
        hooks = [r for r in registry.hooks.get("on_llm_request", []) if r.plugin_id == "kb-topic-ask"]
        self.assertTrue(hooks)

    def test_tools_documented(self) -> None:
        registry = plugin_api.default_registry()
        for name, record in registry.tools.items():
            if record.plugin_id != "kb-topic-ask":
                continue
            with self.subTest(tool=name):
                self.assertTrue(record.description)
                self.assertEqual(record.schema.get("type"), "object")


class KbErrorTextTest(unittest.TestCase):
    def test_shapes(self) -> None:
        self.assertIn("未启用", ta.explain_kb_error(kb_client.KbDisabled("x", status=503)))
        self.assertIn("401", ta.explain_kb_error(kb_client.KbError("x", status=401)))
        self.assertIn("未预期", ta.explain_kb_error(ValueError("boom")))


if __name__ == "__main__":
    unittest.main()
