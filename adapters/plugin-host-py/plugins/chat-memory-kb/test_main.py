"""``chat-memory-kb`` 的测试。

覆盖：名字清洗（与 kb_topic_ask 的契约）、JSON 三级提取、记录行与跳过规则、
日志存储（追加/读/坏行、排除会话）、转写与分段、四类文档拼装（命名约定是
跨插件契约）、按用户素材归集、间隔检查、采集/总结/回填/检索/档案/状态、
注入钩子，以及 KB 的 503 / 判重 / 先删后传。

知识库走**本地回环假服务**，不发任何外部 HTTP。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime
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

cm = plugin_test_support.load_plugin_module(_PLUGIN_DIR)


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


class HookCtx:
    def __init__(self, hook: str, payload: dict) -> None:
        self.hook = hook
        self.payload = payload

    def get(self, key, default=None):
        return self.payload.get(key, default)


def hook_outcome(instance, payload: dict) -> dict:
    outcome = plugin_api.run_sync(
        plugin_api.invoke(instance.inject_memory, HookCtx("on_llm_request", payload))
    )
    return outcome.to_json()


def topic(title="讨论抽卡配队", **kw) -> dict:
    base = {
        "title": title,
        "time": "20:10-20:40",
        "users": ["张三", "李四"],
        "summary": "两人讨论雷电将军配队，结论是先堆精通。",
        "quotes": ["张三: 我觉得先堆精通", "李四：同意"],
        "details": ["张三说周五要考高数"],
        "user_facts": {"张三": ["喜欢雷电将军，攒了 80 抽"]},
        "keywords": ["原神", "配队"],
        "image_notes": ["一张抽卡截图"],
    }
    base.update(kw)
    return base


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------


class SafeNameTest(unittest.TestCase):
    def test_cleans_unsafe_chars(self) -> None:
        self.assertEqual(cm.safe_name('a/b\\c:d*e?f"g<h>i|j'), "a_b_c_d_e_f_g_h_i_j")

    def test_strips_leading_dots_and_spaces(self) -> None:
        self.assertEqual(cm.safe_name("  ..名字.. "), "名字")

    def test_empty_falls_back(self) -> None:
        self.assertEqual(cm.safe_name(""), "未知")
        self.assertEqual(cm.safe_name(None), "未知")

    def test_default_truncation_is_20(self) -> None:
        """**跨插件契约**：kb_topic_ask 也用 20 做子串匹配。"""
        self.assertEqual(len(cm.safe_name("字" * 100)), 20)

    def test_explicit_max_len(self) -> None:
        self.assertEqual(len(cm.safe_name("字" * 100, 5)), 5)


class ExtractJsonTest(unittest.TestCase):
    def test_plain(self) -> None:
        self.assertEqual(cm.extract_json('{"a":1}'), {"a": 1})

    def test_fenced(self) -> None:
        self.assertEqual(cm.extract_json('```json\n{"a":1}\n```'), {"a": 1})

    def test_with_preamble(self) -> None:
        self.assertEqual(cm.extract_json('好的，结果如下：{"a":1} 希望有用'), {"a": 1})

    def test_list(self) -> None:
        self.assertEqual(cm.extract_json("[1,2]"), [1, 2])

    def test_garbage(self) -> None:
        self.assertIsNone(cm.extract_json("完全不是 JSON"))
        self.assertIsNone(cm.extract_json(""))


class RecordLineTest(unittest.TestCase):
    def test_shape(self) -> None:
        line = cm.record_line(text="你好", user="张三", uid="1", at="12:00:00")
        self.assertEqual(line["t"], "12:00:00")
        self.assertEqual(line["user"], "张三")
        self.assertEqual(line["role"], "user")

    def test_user_text_cap(self) -> None:
        line = cm.record_line(text="字" * 5000, user="a")
        self.assertEqual(len(line["text"]), 1500)

    def test_bot_text_cap(self) -> None:
        line = cm.record_line(text="字" * 5000, user="a", role="bot")
        self.assertEqual(len(line["text"]), 600)

    def test_images_filtered(self) -> None:
        line = cm.record_line(text="x", user="a", images=["图1", "", "  "])
        self.assertEqual(line["images"], ["图1"])


class SkippableTest(unittest.TestCase):
    def test_empty(self) -> None:
        self.assertTrue(cm.is_skippable(""))
        self.assertTrue(cm.is_skippable("   "))

    def test_command(self) -> None:
        self.assertTrue(cm.is_skippable("/抽卡"))
        self.assertFalse(cm.is_skippable("说到 /抽卡 这个命令"))

    def test_image_only_not_skipped(self) -> None:
        self.assertFalse(cm.is_skippable("", ["一张图"]))

    def test_normal(self) -> None:
        self.assertFalse(cm.is_skippable("你好"))

    def test_excluded_prefix(self) -> None:
        self.assertTrue(cm.session_excluded("qq:1", ["qq:"]))
        self.assertFalse(cm.session_excluded("qq:1", ["tg:"]))

    def test_empty_patterns_never_exclude(self) -> None:
        """空串 / None 必须被跳过 —— 否则任何空条目都会把所有会话排掉。"""
        self.assertFalse(cm.session_excluded("qq:1", ["", None]))
        self.assertFalse(cm.session_excluded("qq:1", []))


# ---------------------------------------------------------------------------
# 日志存储
# ---------------------------------------------------------------------------


class LogStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="chatmem-log-")
        self.root = Path(self._tmp.name)
        self.store = cm.LogStore(self.root / "logs")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_append_and_read(self) -> None:
        self.store.append("qq:1", "2026-12-12", {"t": "10:00:00", "text": "a"})
        self.store.append("qq:1", "2026-12-12", {"t": "09:00:00", "text": "b"})
        rows = self.store.read_day("qq:1", "2026-12-12")
        self.assertEqual([r["text"] for r in rows], ["b", "a"], "读出来要按时间排序")

    def test_missing_day_is_empty(self) -> None:
        self.assertEqual(self.store.read_day("qq:1", "1999-01-01"), [])

    def test_bad_line_skipped(self) -> None:
        path = self.store.path_for("qq:1", "2026-12-12")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'{"t":"10:00:00","text":"ok"}\n{broken\n\n')
        rows = self.store.read_day("qq:1", "2026-12-12")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["text"], "ok")

    def test_session_name_sanitized(self) -> None:
        path = self.store.path_for("qq/1:x", "2026-12-12")
        self.assertEqual(path.parent.name, "qq_1_x", "会话名要能被当成目录名")

    def test_sessions_and_days(self) -> None:
        self.store.append("a", "2026-12-12", {"t": "1", "text": "x"})
        self.store.append("b", "2026-12-11", {"t": "1", "text": "y"})
        self.assertEqual(self.store.sessions(), ["a", "b"])
        self.assertEqual(self.store.days_of("a"), ["2026-12-12"])
        self.assertEqual(self.store.available_days(), ["2026-12-11", "2026-12-12"])

    def test_empty_root(self) -> None:
        store = cm.LogStore(self.root / "nope")
        self.assertEqual(store.sessions(), [])
        self.assertEqual(store.available_days(), [])


# ---------------------------------------------------------------------------
# 转写与分段
# ---------------------------------------------------------------------------


class TranscriptTest(unittest.TestCase):
    def test_line_format(self) -> None:
        line = cm.line_of({"t": "10:00:00", "user": "张三", "text": "你好", "images": ["一张图"]})
        self.assertEqual(line, "10:00:00 张三: 你好 [图片：一张图]")

    def test_line_without_images(self) -> None:
        self.assertEqual(cm.line_of({"t": "1", "user": "a", "text": "b"}), "1 a: b")

    def test_single_chunk(self) -> None:
        records = [{"t": f"10:00:0{i}", "user": "a", "text": "x"} for i in range(3)]
        chunks = cm.build_transcript(records, max_chars=10_000)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(len(chunks[0]), 3)

    def test_splits_when_over_limit(self) -> None:
        records = [{"t": "10:00:00", "user": "a", "text": "字" * 50} for _ in range(10)]
        chunks = cm.build_transcript(records, max_chars=100)
        self.assertGreater(len(chunks), 1)
        self.assertEqual(sum(len(c) for c in chunks), 10, "不能丢行")

    def test_never_splits_a_line(self) -> None:
        """一行就是一条消息 —— 拆开会让模型把同一件事总结成两个话题。"""
        records = [{"t": "10:00:00", "user": "a", "text": "字" * 500}]
        chunks = cm.build_transcript(records, max_chars=10)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(len(chunks[0]), 1)

    def test_empty(self) -> None:
        self.assertEqual(cm.build_transcript([]), [])

    def test_prompt_shape(self) -> None:
        task = cm.build_summary_prompt("qq:1", "2026-12-12", ["10:00:00 a: b"])
        self.assertEqual(task["session"], "qq:1")
        self.assertEqual(task["day"], "2026-12-12")
        self.assertIn("qq:1", task["user"])
        self.assertIn("10:00:00 a: b", task["user"])
        self.assertIn("聊天记录", task["user"])


# ---------------------------------------------------------------------------
# 文档拼装（命名是跨插件契约）
# ---------------------------------------------------------------------------


class TopicDocTest(unittest.TestCase):
    def test_name_convention(self) -> None:
        doc = cm.topic_doc("qq:1", "2026-12-12", topic(), ts="2026-12-12 23:50")
        self.assertEqual(doc["name"], "20261212_话题_讨论抽卡配队_张三_李四.md")

    def test_date_prefix_first(self) -> None:
        """`kb_topic_ask._date_from_doc_name` 用 `^(\\d{8})_`，日期必须在最前。"""
        doc = cm.topic_doc("s", "2026-01-02", topic())
        self.assertTrue(doc["name"].startswith("20260102_"))

    def test_users_in_name_for_topic_ask(self) -> None:
        """参与用户不能省：kb_topic_ask 靠「文档名包含用户名」召回。"""
        doc = cm.topic_doc("s", "2026-12-12", topic())
        self.assertIn("张三", doc["name"])

    def test_long_name_truncated_to_20(self) -> None:
        doc = cm.topic_doc("s", "2026-12-12", topic(title="字" * 50))
        self.assertIn(cm.safe_name("字" * 50, 20), doc["name"])

    def test_no_users(self) -> None:
        doc = cm.topic_doc("s", "2026-12-12", topic(users=[]))
        self.assertTrue(doc["name"].endswith("_话题_讨论抽卡配队.md"))

    def test_content_sections(self) -> None:
        doc = cm.topic_doc("s", "2026-12-12", topic(), ts="T")
        for marker in ("# 讨论抽卡配队", "- 日期: 2026-12-12", "## 内容总结", "## 关键细节",
                       "## 原话摘录", "## 图片内容", "## 用户相关记忆"):
            with self.subTest(marker=marker):
                self.assertIn(marker, doc["content"])

    def test_empty_summary_placeholder(self) -> None:
        doc = cm.topic_doc("s", "2026-12-12", topic(summary=""))
        self.assertIn("（无）", doc["content"])


class UserDocTest(unittest.TestCase):
    def test_name_convention(self) -> None:
        doc = cm.user_day_doc("张三", "2026-12-12", ["事实"], [], ts="T")
        self.assertEqual(doc["name"], "20261212_用户_张三.md")

    def test_no_facts_placeholder(self) -> None:
        doc = cm.user_day_doc("张三", "2026-12-12", [], [], ts="T")
        self.assertIn("当天无长期有效信息", doc["content"])

    def test_optional_sections(self) -> None:
        doc = cm.user_day_doc("张三", "2026-12-12", ["f"], ["话题A"], ["张三: 原话"], ["细节"], ts="T")
        self.assertIn("## 原话摘录", doc["content"])
        self.assertIn("## 相关细节", doc["content"])
        self.assertIn("参与话题: 话题A", doc["content"])


class OverviewDocTest(unittest.TestCase):
    def test_name_convention(self) -> None:
        doc = cm.overview_doc("qq:1", "2026-12-12", [topic()], ts="T")
        self.assertEqual(doc["name"], "20261212_qq_1_日总结.md")

    def test_lists_topics(self) -> None:
        doc = cm.overview_doc("s", "2026-12-12", [topic(), topic("第二个话题")], ts="T")
        self.assertIn("讨论抽卡配队", doc["content"])
        self.assertIn("第二个话题", doc["content"])


class MaterialTest(unittest.TestCase):
    def test_collects_four_channels(self) -> None:
        material = cm.collect_user_material([topic()])
        self.assertIn("张三", material)
        self.assertEqual(material["张三"]["facts"], ["喜欢雷电将军，攒了 80 抽"])
        self.assertEqual(material["张三"]["topics"], ["讨论抽卡配队"])
        self.assertTrue(any("原话" not in q and "精通" in q for q in material["张三"]["quotes"]))

    def test_quote_speaker_split_both_colons(self) -> None:
        material = cm.collect_user_material([topic(quotes=["张三: 半角", "李四：全角"])])
        self.assertTrue(material["张三"]["quotes"])
        self.assertTrue(material["李四"]["quotes"])

    def test_detail_substring_attribution(self) -> None:
        material = cm.collect_user_material([topic(details=["张三说周五要考高数"])])
        self.assertIn("张三说周五要考高数", material["张三"]["details"])
        self.assertEqual(material["李四"]["details"], [])

    def test_empty_topics(self) -> None:
        self.assertEqual(cm.collect_user_material([]), {})


class BuildDocsTest(unittest.TestCase):
    def test_order_and_counts(self) -> None:
        docs = cm.build_docs("s", "2026-12-12", [topic()], ts="T")
        names = [d["name"] for d in docs]
        self.assertTrue(names[0].endswith("_话题_讨论抽卡配队_张三_李四.md"))
        self.assertIn("20261212_s_日总结.md", names)
        self.assertTrue(any("_用户_张三.md" in n for n in names))

    def test_switches(self) -> None:
        docs = cm.build_docs(
            "s", "2026-12-12", [topic()], write_topic_files=False, write_user_files=False, ts="T"
        )
        self.assertEqual(len(docs), 1)
        self.assertIn("日总结", docs[0]["name"])

    def test_bot_user_excluded_from_user_docs(self) -> None:
        """机器人自己不建档案、不建当天文档；但它会出现在话题文档的参与者里
        （原实现也不过滤话题文档的 `users`）。"""
        topics = [topic(users=["机器人(1000)", "张三"])]
        docs = cm.build_docs("s", "2026-12-12", topics, ts="T")
        user_docs = [d["name"] for d in docs if "_用户_" in d["name"]]
        self.assertTrue(user_docs)
        self.assertFalse(any("机器人" in n for n in user_docs))
        # 张三与李四都出现在 quotes 里，所以两份用户文档
        self.assertEqual(len(user_docs), 2)
        self.assertTrue(any("张三" in n for n in user_docs))
        # 档案只按有 facts 的人建，机器人自己不在里面
        self.assertEqual([t[0] for t in cm.profile_targets(topics)], ["张三"])

    def test_profile_targets_only_with_facts(self) -> None:
        targets = cm.profile_targets([topic()])
        self.assertEqual([t[0] for t in targets], ["张三"])
        self.assertEqual(cm.profile_targets([topic(user_facts={})]), [])

    def test_profile_doc_name_has_no_date(self) -> None:
        """滚动档案「一直更新」，带日期就变成每天一份新档案。"""
        self.assertEqual(cm.profile_doc_name("张三"), "张三_记忆档案.md")

    def test_merge_profile_first_time(self) -> None:
        text = cm.merge_profile_text("张三", "2026-12-12", ["事实一"])
        self.assertIn("# 张三 记忆档案", text)
        self.assertIn("## 2026-12-12", text)

    def test_merge_profile_appends(self) -> None:
        text = cm.merge_profile_text("张三", "2026-12-13", ["新事实"], old="# 张三 记忆档案\n\n旧内容")
        self.assertIn("旧内容", text)
        self.assertIn("## 2026-12-13", text)


# ---------------------------------------------------------------------------
# 时间与间隔
# ---------------------------------------------------------------------------


class TimeTest(unittest.TestCase):
    def test_target_day(self) -> None:
        now = datetime(2026, 12, 12, 10, 0)
        self.assertEqual(cm.target_day("today", now), "2026-12-12")
        self.assertEqual(cm.target_day("yesterday", now), "2026-12-11")
        self.assertEqual(cm.target_day("昨天", now), "2026-12-11")
        self.assertEqual(cm.target_day("乱写", now), "2026-12-12")

    def test_due_never_run(self) -> None:
        due, why = cm.due_for_summary(0.0, 1000.0, 24)
        self.assertTrue(due)
        self.assertIn("从未跑过", why)

    def test_due_interval_zero_always(self) -> None:
        self.assertTrue(cm.due_for_summary(1000.0, 1000.0, 0)[0])

    def test_due_not_yet(self) -> None:
        due, why = cm.due_for_summary(1000.0, 1000.0 + 3600, 24)
        self.assertFalse(due)
        self.assertIn("未到", why)

    def test_due_after_interval(self) -> None:
        due, _ = cm.due_for_summary(1000.0, 1000.0 + 25 * 3600, 24)
        self.assertTrue(due)


class InjectGateTest(unittest.TestCase):
    def test_disabled(self) -> None:
        ok, why = cm.should_inject("你好", enabled=False)
        self.assertFalse(ok)
        self.assertIn("inject_enabled", why)

    def test_stage_filter(self) -> None:
        ok, why = cm.should_inject("你好", stage="summarize", stages=["decide"])
        self.assertFalse(ok)
        self.assertIn("summarize", why)
        self.assertTrue(cm.should_inject("你好", stage="decide", stages=["decide"])[0])

    def test_too_short(self) -> None:
        ok, why = cm.should_inject("好", min_chars=2)
        self.assertFalse(ok)
        self.assertIn("太短", why)

    def test_empty_stage_passes(self) -> None:
        self.assertTrue(cm.should_inject("你好", stage="", stages=["decide"])[0])


class MemoryBlockTest(unittest.TestCase):
    def test_block_has_delimiters(self) -> None:
        block = cm.build_memory_block([{"doc_title": "T", "text": "内容"}])
        self.assertIn(cm.MEMORY_HEADER, block)
        self.assertIn(cm.MEMORY_FOOTER, block)
        self.assertIn("内容", block)

    def test_empty_hits(self) -> None:
        self.assertEqual(cm.build_memory_block([]), "")

    def test_skips_empty_text(self) -> None:
        self.assertEqual(cm.build_memory_block([{"doc_title": "T", "text": "  "}]), "")

    def test_truncates(self) -> None:
        hits = [{"doc_title": f"T{i}", "text": "字" * 500} for i in range(20)]
        block = cm.build_memory_block(hits, max_chars=300)
        self.assertLessEqual(len(block), 300 + len(cm.MEMORY_HEADER) + len(cm.MEMORY_FOOTER) + 100)


# ---------------------------------------------------------------------------
# 现场：假知识库
# ---------------------------------------------------------------------------


class MemCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = testing.FakeKbServer()

        cls.server.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.__exit__(None, None, None)

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="chatmem-")
        self.root = Path(self._tmp.name)
        self.server.kb.documents.clear()
        self.server.kb.requests.clear()
        self.server.kb.fail_next.clear()
        self.server.kb.enabled = True
        self.plugin = cm.ChatMemoryKbPlugin()
        self.plugin.logs = cm.LogStore(self.root / "logs")
        self.plugin.state = cm.MemState(self.root / "state.json").load()
        self.plugin.cfg.update(
            {
                "enabled": True,
                "kb_base_url": self.server.base_url,
                "kb_api_key": "",
                "summary_interval_hours": 24,
                "min_session_messages": 1,
                "max_transcript_chars": 30000,
            }
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def seed(self, session: str, day: str, count: int = 3) -> None:
        for i in range(count):
            self.plugin.logs.append(
                session,
                day,
                {"t": f"10:00:0{i}", "role": "user", "user": "张三", "text": f"第 {i} 条"},
            )


# ---------------------------------------------------------------------------
# 采集
# ---------------------------------------------------------------------------


class RecordTest(MemCase):
    def test_records(self) -> None:
        out = call(self.plugin, "tool_record", {"session": "qq:1", "text": "你好", "user": "张三"})
        self.assertTrue(out["ok"], out)
        self.assertFalse(out["skipped"])
        rows = self.plugin.logs.read_day("qq:1", out["day"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["text"], "你好")

    def test_skips_command(self) -> None:
        out = call(self.plugin, "tool_record", {"session": "qq:1", "text": "/抽卡"})
        self.assertTrue(out["skipped"])
        self.assertEqual(out["reason"], "skippable")

    def test_skips_empty(self) -> None:
        out = call(self.plugin, "tool_record", {"session": "qq:1", "text": ""})
        self.assertTrue(out["skipped"])

    def test_excluded_session(self) -> None:
        self.plugin.cfg["exclude_sessions"] = ["qq:9"]
        out = call(self.plugin, "tool_record", {"session": "qq:9", "text": "x"})
        self.assertTrue(out["skipped"])
        self.assertEqual(out["reason"], "excluded")

    def test_no_session(self) -> None:
        out = call(self.plugin, "tool_record", {"text": "x"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "no_session")

    def test_disabled(self) -> None:
        self.plugin.cfg["enabled"] = False
        out = call(self.plugin, "tool_record", {"session": "s", "text": "x"})
        self.assertFalse(out["ok"])

    def test_images_dropped_when_disabled(self) -> None:
        self.plugin.cfg["record_images"] = False
        out = call(
            self.plugin,
            "tool_record",
            {"session": "s", "text": "看图", "images": ["一张图"]},
        )
        self.assertEqual(out["images"], 0)
        rows = self.plugin.logs.read_day("s", out["day"])
        self.assertEqual(rows[0]["images"], [])

    def test_bot_role(self) -> None:
        out = call(self.plugin, "tool_record", {"session": "s", "text": "回复", "role": "bot"})
        rows = self.plugin.logs.read_day("s", out["day"])
        self.assertEqual(rows[0]["role"], "bot")


# ---------------------------------------------------------------------------
# 总结
# ---------------------------------------------------------------------------


class RunTest(MemCase):
    def test_not_due(self) -> None:
        self.plugin.state.last_summary_at = datetime.now().timestamp()
        out = call(self.plugin, "tool_run", {})
        self.assertTrue(out["ok"])
        self.assertFalse(out["ran"])
        self.assertEqual(out["reason"], "not_due")

    def test_force_runs(self) -> None:
        self.plugin.state.last_summary_at = datetime.now().timestamp()
        self.seed("qq:1", cm.target_day("today", self.plugin.now()))
        out = call(self.plugin, "tool_run", {"force": True})
        self.assertTrue(out["ran"], out)
        self.assertGreaterEqual(len(out["tasks"]), 1)

    def test_no_records_does_not_mark_archived(self) -> None:
        """没有记录时**不能**记「已归档」——否则这一天的消息再也不会被总结。"""
        out = call(self.plugin, "tool_run", {"force": True, "days": ["2026-12-12"]})
        self.assertTrue(out["ran"])
        self.assertEqual(out["tasks"], [])
        self.assertNotIn("2026-12-12", self.plugin.state.days)

    def test_tasks_contain_prompt(self) -> None:
        self.seed("qq:1", "2026-12-12")
        out = call(self.plugin, "tool_run", {"force": True, "days": ["2026-12-12"]})
        task = out["tasks"][0]
        self.assertIn("system", task)
        self.assertIn("user", task)
        self.assertIn("第 0 条", task["user"])

    def test_multiple_sessions(self) -> None:
        self.seed("a", "2026-12-12")
        self.seed("b", "2026-12-12")
        out = call(self.plugin, "tool_run", {"force": True, "days": ["2026-12-12"]})
        self.assertEqual(len(out["tasks"]), 2)

    def test_min_messages_skips(self) -> None:
        self.plugin.cfg["min_session_messages"] = 5
        self.seed("a", "2026-12-12", count=2)
        out = call(self.plugin, "tool_run", {"force": True, "days": ["2026-12-12"]})
        self.assertEqual(out["tasks"], [])
        self.assertTrue(any("低于" in s["reason"] for s in out["skipped"]))

    def test_chunking_creates_multiple_tasks(self) -> None:
        self.plugin.cfg["max_transcript_chars"] = 1000
        self.seed("a", "2026-12-12", count=200)
        out = call(self.plugin, "tool_run", {"force": True, "days": ["2026-12-12"]})
        self.assertGreater(len(out["tasks"]), 1)
        self.assertTrue(out["tasks"][0]["chunks"] > 1)

    def test_disabled(self) -> None:
        self.plugin.cfg["enabled"] = False
        out = call(self.plugin, "tool_run", {"force": True})
        self.assertFalse(out["ok"])


# ---------------------------------------------------------------------------
# 回填
# ---------------------------------------------------------------------------


class PolishTest(MemCase):
    def test_writes_topic_overview_user(self) -> None:
        out = call(
            self.plugin,
            "tool_polish",
            {"session": "qq:1", "day": "2026-12-12", "topics": [topic()]},
        )
        self.assertTrue(out["ok"], out)
        self.assertGreaterEqual(out["written"], 3)
        titles = self.server.titles()
        self.assertTrue(any("20261212_话题_" in t for t in titles))
        self.assertTrue(any("20261212_qq_1_日总结" in t for t in titles))
        self.assertTrue(any("20261212_用户_张三" in t for t in titles))

    def test_profile_rollup(self) -> None:
        out = call(
            self.plugin,
            "tool_polish",
            {"session": "qq:1", "day": "2026-12-12", "topics": [topic()]},
        )
        self.assertGreaterEqual(out["profiles"], 1)
        self.assertIn("张三_记忆档案.md", self.server.titles())

    def test_profile_has_no_date(self) -> None:
        call(self.plugin, "tool_polish", {"session": "s", "day": "2026-12-12", "topics": [topic()]})
        self.assertNotIn("20261212_张三_记忆档案.md", self.server.titles())

    def test_model_output_parsed(self) -> None:
        payload = json.dumps({"topics": [topic()]}, ensure_ascii=False)
        out = call(
            self.plugin,
            "tool_polish",
            {"session": "s", "day": "2026-12-12", "model_output": payload},
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["topics"], 1)

    def test_model_output_in_fence(self) -> None:
        payload = "```json\n" + json.dumps({"topics": [topic()]}, ensure_ascii=False) + "\n```"
        out = call(
            self.plugin, "tool_polish", {"session": "s", "day": "2026-12-12", "model_output": payload}
        )
        self.assertEqual(out["topics"], 1)

    def test_empty_topics_writes_nothing(self) -> None:
        out = call(self.plugin, "tool_polish", {"session": "s", "day": "2026-12-12", "topics": []})
        self.assertEqual(out["written"], 0)
        self.assertEqual(self.server.kb.documents, {})

    def test_topics_without_summary_or_title_dropped(self) -> None:
        out = call(
            self.plugin,
            "tool_polish",
            {"session": "s", "day": "2026-12-12", "topics": [{"time": "x"}, topic()]},
        )
        self.assertEqual(out["topics"], 1)

    def test_max_topics_cap(self) -> None:
        self.plugin.cfg["max_topics_per_day"] = 1
        out = call(
            self.plugin,
            "tool_polish",
            {"session": "s", "day": "2026-12-12", "topics": [topic("A"), topic("B")]},
        )
        self.assertEqual(out["topics"], 1)

    def test_bad_topics(self) -> None:
        out = call(self.plugin, "tool_polish", {"session": "s", "day": "d", "topics": "x"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "bad_topics")

    def test_missing_args(self) -> None:
        out = call(self.plugin, "tool_polish", {"session": "s"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "bad_args")

    def test_upsert_replaces_same_title(self) -> None:
        """先删后传：同名文档不能变成两份。"""
        args = {"session": "s", "day": "2026-12-12", "topics": [topic()]}
        call(self.plugin, "tool_polish", args)
        before = self.server.count_of("20261212_话题_讨论抽卡配队_张三_李四.md")
        call(self.plugin, "tool_polish", args)
        after = self.server.count_of("20261212_话题_讨论抽卡配队_张三_李四.md")
        self.assertEqual(before, 1)
        self.assertEqual(after, 1, "重复归档不该堆出第二份")

    def test_content_updated_on_second_run(self) -> None:
        args = {"session": "s", "day": "2026-12-12", "topics": [topic(summary="第一版")]}
        call(self.plugin, "tool_polish", args)
        name = "20261212_话题_讨论抽卡配队_张三_李四.md"
        self.assertIn("第一版", self.server.content_of(name))

        args["topics"] = [topic(summary="第二版")]
        call(self.plugin, "tool_polish", args)
        self.assertIn("第二版", self.server.content_of(name))
        self.assertNotIn("第一版", self.server.content_of(name))

    def test_deduped_flag_present_in_docs(self) -> None:
        """`deduped` 是服务端的判重信号，逐份文档带出来。

        正常路径下不会命中（先删后传已经把同标题的清掉了），但字段必须在 ——
        一旦服务端因为「另一个标题下有同样字节」判重，调用方要能看见。
        """
        out = call(
            self.plugin,
            "tool_polish",
            {"session": "s", "day": "2026-12-12", "topics": [topic()]},
        )
        self.assertTrue(out["docs"])
        for doc in out["docs"]:
            self.assertIn("deduped", doc)
            self.assertFalse(doc["deduped"])

    def test_deduped_hit_when_same_bytes_under_other_title(self) -> None:
        """同字节、不同标题 → 服务端判重命中，插件把 `deduped=true` 带出来。"""
        content = None
        first = call(
            self.plugin,
            "tool_polish",
            {"session": "s", "day": "2026-12-12", "topics": [topic()]},
        )
        for doc in first["docs"]:
            if "日总结" in doc["title"]:
                content = self.server.content_of(doc["title"])
                break
        self.assertIsNotNone(content)
        # 换一个标题塞同样的字节，模拟「别处已经有一模一样的内容」
        self.server.kb.seed("别处的一份", content)
        again = call(
            self.plugin,
            "tool_polish",
            {"session": "s", "day": "2026-12-12", "topics": [topic()]},
        )
        self.assertTrue(any(d["deduped"] for d in again["docs"]), again["docs"])

    def test_marks_archived(self) -> None:
        call(self.plugin, "tool_polish", {"session": "s", "day": "2026-12-12", "topics": [topic()]})
        self.assertIn("2026-12-12", self.plugin.state.days)
        self.assertGreater(self.plugin.state.last_summary_at, 0)


# ---------------------------------------------------------------------------
# KB 错误
# ---------------------------------------------------------------------------


class KbErrorTest(MemCase):
    def test_disabled_kb_raises_out_of_polish(self) -> None:
        server = testing.FakeKbServer(enabled=False)
        with server:
            self.plugin.cfg["kb_base_url"] = server.base_url
            with self.assertRaises(kb_client.KbDisabled):
                call(
                    self.plugin,
                    "tool_polish",
                    {"session": "s", "day": "2026-12-12", "topics": [topic()]},
                )

    def test_search_reports_disabled(self) -> None:
        server = testing.FakeKbServer(enabled=False)
        with server:
            self.plugin.cfg["kb_base_url"] = server.base_url
            out = call(self.plugin, "tool_search", {"query": "x"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "kb_disabled")
        self.assertIn("[knowledge]", out["message"])

    def test_profile_reports_disabled(self) -> None:
        server = testing.FakeKbServer(enabled=False)
        with server:
            self.plugin.cfg["kb_base_url"] = server.base_url
            out = call(self.plugin, "tool_profile", {"username": "张三"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "kb_disabled")

    def test_list_docs_reports_network_error(self) -> None:
        self.plugin.cfg["kb_base_url"] = "http://127.0.0.1:1"
        out = call(self.plugin, "tool_list_docs", {})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "kb_error")
        self.assertIn("连不上", out["message"])

    def test_explain_shapes(self) -> None:
        self.assertIn("未启用", cm.explain_kb_error(kb_client.KbDisabled("x", status=503)))
        self.assertIn("401", cm.explain_kb_error(kb_client.KbError("x", status=401)))
        self.assertIn("未预期", cm.explain_kb_error(ValueError("boom")))


# ---------------------------------------------------------------------------
# 检索 / 档案 / 状态 / 列表
# ---------------------------------------------------------------------------


class QueryTest(MemCase):
    def test_search_hits(self) -> None:
        call(self.plugin, "tool_polish", {"session": "s", "day": "2026-12-12", "topics": [topic()]})
        out = call(self.plugin, "tool_search", {"query": "雷电将军"})
        self.assertTrue(out["ok"], out)
        self.assertGreaterEqual(out["count"], 1)
        self.assertIn(cm.MEMORY_HEADER, out["block"])

    def test_search_no_hits(self) -> None:
        out = call(self.plugin, "tool_search", {"query": "完全不存在的词"})
        self.assertEqual(out["count"], 0)

    def test_search_empty(self) -> None:
        out = call(self.plugin, "tool_search", {"query": "  "})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "empty_query")

    def test_profile_found(self) -> None:
        call(self.plugin, "tool_polish", {"session": "s", "day": "2026-12-12", "topics": [topic()]})
        out = call(self.plugin, "tool_profile", {"username": "张三"})
        self.assertTrue(out["ok"])
        self.assertTrue(out["found"])
        self.assertTrue(out["partial"], "取不到全文，如实标 partial")

    def test_profile_missing(self) -> None:
        out = call(self.plugin, "tool_profile", {"username": "查无此人"})
        self.assertFalse(out["found"])

    def test_profile_needs_name(self) -> None:
        out = call(self.plugin, "tool_profile", {})
        self.assertFalse(out["ok"])

    def test_list_docs(self) -> None:
        call(self.plugin, "tool_polish", {"session": "s", "day": "2026-12-12", "topics": [topic()]})
        out = call(self.plugin, "tool_list_docs", {})
        self.assertTrue(out["ok"])
        self.assertGreaterEqual(out["count"], 3)

    def test_list_docs_filter_day(self) -> None:
        call(self.plugin, "tool_polish", {"session": "s", "day": "2026-12-12", "topics": [topic()]})
        out = call(self.plugin, "tool_list_docs", {"day": "2026-12-12"})
        self.assertGreaterEqual(out["count"], 1)
        self.assertTrue(all(t.startswith("20261212") for t in out["titles"]))

    def test_list_docs_empty(self) -> None:
        out = call(self.plugin, "tool_list_docs", {})
        self.assertEqual(out["count"], 0)


class StatusTest(MemCase):
    def test_reports_degradations(self) -> None:
        out = call(self.plugin, "tool_status", {})
        self.assertTrue(out["ok"])
        self.assertFalse(out["scheduler_supported"])
        self.assertFalse(out["full_doc_read_supported"])
        self.assertFalse(out["session_config_gate_supported"])
        self.assertTrue(out["kb_available"])

    def test_counts_today(self) -> None:
        today = cm.target_day("today", self.plugin.now())
        self.seed("qq:1", today, count=3)
        out = call(self.plugin, "tool_status", {})
        self.assertEqual(out["sessions"], 1)
        # 键是**落盘目录名**（safe_name 洗过的），因为日志目录就是按它分的。
        self.assertEqual(out["today_records"][cm.safe_name("qq:1", 120)], 3)

    def test_session_names_preserved_in_records(self) -> None:
        """目录名被洗过，但记录里的 `s` 保留原会话名 —— 否则原会话就找不回来了。"""
        out = call(self.plugin, "tool_record", {"session": "qq:1", "text": "x"})
        rows = self.plugin.logs.read_day("qq:1", out["day"])
        self.assertEqual(rows[0]["s"], "qq:1")

    def test_no_logs_dir_note(self) -> None:
        out = call(self.plugin, "tool_status", {})
        self.assertFalse(out["logs_dir_exists"])
        self.assertTrue(any("日志目录" in n for n in out["notes"]))

    def test_kb_disabled_note(self) -> None:
        server = testing.FakeKbServer(enabled=False)
        with server:
            self.plugin.cfg["kb_base_url"] = server.base_url
            out = call(self.plugin, "tool_status", {})
        self.assertFalse(out["kb_available"])
        self.assertTrue(any("知识库未启用" in n for n in out["notes"]))


# ---------------------------------------------------------------------------
# 注入钩子
# ---------------------------------------------------------------------------


class InjectTest(MemCase):
    def test_injects_system_append(self) -> None:
        call(self.plugin, "tool_polish", {"session": "s", "day": "2026-12-12", "topics": [topic()]})
        # 假知识库按「查询串出现在正文里」判命中，所以查询用正文里的连续片段。
        out = hook_outcome(
            self.plugin, {"stage": "decide", "user_text": "雷电将军配队", "messages": []}
        )
        self.assertEqual(out["decision"], "modified")
        self.assertIn(cm.MEMORY_HEADER, out["payload"]["system_append"])

    def test_does_not_touch_messages(self) -> None:
        """用 system_append 而不是改 messages —— 原生支持，不怕没有 system 消息。"""
        call(self.plugin, "tool_polish", {"session": "s", "day": "2026-12-12", "topics": [topic()]})
        out = hook_outcome(
            self.plugin,
            {"stage": "decide", "user_text": "雷电将军配队", "messages": [{"role": "user", "content": "x"}]},
        )
        self.assertNotIn("messages", out["payload"])

    def test_skips_summarize_stage(self) -> None:
        call(self.plugin, "tool_polish", {"session": "s", "day": "2026-12-12", "topics": [topic()]})
        out = hook_outcome(self.plugin, {"stage": "summarize", "user_text": "雷电将军"})
        self.assertEqual(out, {"decision": "continue"})

    def test_skips_short_query(self) -> None:
        out = hook_outcome(self.plugin, {"stage": "decide", "user_text": "好"})
        self.assertEqual(out, {"decision": "continue"})

    def test_no_hits_passes(self) -> None:
        out = hook_outcome(self.plugin, {"stage": "decide", "user_text": "完全不相干的问题"})
        self.assertEqual(out, {"decision": "continue"})

    def test_kb_down_passes(self) -> None:
        """钩子失败必须放行 —— 钩子是加分项，不能拖垮一轮对话。"""
        self.plugin.cfg["kb_base_url"] = "http://127.0.0.1:1"
        out = hook_outcome(self.plugin, {"stage": "decide", "user_text": "雷电将军配队"})
        self.assertEqual(out, {"decision": "continue"})

    def test_disabled_passes(self) -> None:
        self.plugin.cfg["enabled"] = False
        out = hook_outcome(self.plugin, {"stage": "decide", "user_text": "雷电将军配队"})
        self.assertEqual(out, {"decision": "continue"})

    def test_falls_back_to_messages_for_text(self) -> None:
        call(self.plugin, "tool_polish", {"session": "s", "day": "2026-12-12", "topics": [topic()]})
        out = hook_outcome(
            self.plugin,
            {"stage": "decide", "messages": [{"role": "user", "content": "雷电将军配队"}]},
        )
        self.assertEqual(out["decision"], "modified")

    def test_bad_payload_passes(self) -> None:
        out = plugin_api.run_sync(
            plugin_api.invoke(self.plugin.inject_memory, HookCtx("on_llm_request", None))
        )
        self.assertEqual(out.to_json(), {"decision": "continue"})


# ---------------------------------------------------------------------------
# 状态持久化 / 注册
# ---------------------------------------------------------------------------


class StateFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="chatmem-state-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_roundtrip(self) -> None:
        path = self.root / "state.json"
        state = cm.MemState(path).load()
        state.mark_done("2026-12-12", when="2026-12-12 23:50:00")
        state.save()
        again = cm.MemState(path).load()
        self.assertIn("2026-12-12", again.days)
        self.assertGreater(again.last_summary_at, 0)

    def test_corrupt_degrades(self) -> None:
        path = self.root / "state.json"
        path.write_bytes(b"{bad")
        state = cm.MemState(path).load()
        self.assertIn("读不出来", state.load_error)
        self.assertEqual(state.days, {})

    def test_missing_is_clean(self) -> None:
        state = cm.MemState(self.root / "nope.json").load()
        self.assertEqual(state.load_error, "")


class RegistrationTest(unittest.TestCase):
    def test_registered(self) -> None:
        registry = plugin_api.default_registry()
        self.assertIn("chat-memory-kb", registry.plugins)
        expected = {
            "chatmem_record",
            "chatmem_run",
            "chatmem_polish",
            "chatmem_search",
            "chatmem_profile",
            "chatmem_status",
            "chatmem_list_docs",
        }
        self.assertTrue(expected.issubset(set(registry.tools)), sorted(registry.tools))
        hooks = [r for r in registry.hooks.get("on_llm_request", []) if r.plugin_id == "chat-memory-kb"]
        self.assertTrue(hooks)

    def test_tools_documented(self) -> None:
        registry = plugin_api.default_registry()
        for name, record in registry.tools.items():
            if record.plugin_id != "chat-memory-kb":
                continue
            with self.subTest(tool=name):
                self.assertTrue(record.description)
                self.assertEqual(record.schema.get("type"), "object")


if __name__ == "__main__":
    unittest.main()
