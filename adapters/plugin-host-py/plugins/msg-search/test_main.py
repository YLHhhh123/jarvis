"""``msg-search`` 的测试。

重点不在"能搜到"，而在**如实降级**：能搜什么、缺什么、缺口会怎么回。

跑法（在 ``adapters/plugin-host-py`` 下）::

    python -m unittest discover -s plugins -p "test_*.py" -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

_PLUGIN_DIR = Path(__file__).resolve().parent
# 宿主根目录：`plugin_test_support` 就在这里，要先能 import 到它。
_HOST_ROOT = _PLUGIN_DIR.parent.parent
if str(_HOST_ROOT) not in sys.path:
    sys.path.insert(0, str(_HOST_ROOT))
_SHARED = _PLUGIN_DIR.parent / "_shared"
for _p in (str(_PLUGIN_DIR), str(_SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# 用唯一模块名加载，避免不同插件的 `main` 在同一个 discover 进程里互相覆盖。
# 裸 `import main as plugin_main` 会让 `sys.modules['main']` 只有一个赢家，
# 全量跑时其余插件全部拿错模块 —— 单独跑绿、一起跑红的那类问题。
import plugin_test_support  # noqa: E402

plugin_main = plugin_test_support.load_plugin_module(_PLUGIN_DIR)
import testing  # noqa: E402


def at_msg(message_id: str, qq: str) -> dict:
    return {"message_id": message_id, "message": [{"type": "at", "data": {"qq": qq}}]}


def text_msg(message_id: str, text: str) -> dict:
    return {"message_id": message_id, "message": [{"type": "text", "data": {"text": text}}]}


# ---------------------------------------------------------------------------
# 段匹配
# ---------------------------------------------------------------------------


class SegmentMatchTests(unittest.TestCase):
    def test_at_segment_matches_exact_qq(self) -> None:
        seg = {"type": "at", "data": {"qq": "12345"}}
        self.assertTrue(plugin_main.segment_matches_at(seg, "12345"))
        self.assertFalse(plugin_main.segment_matches_at(seg, "1234"))

    def test_text_segment_with_at_sign_is_not_an_at(self) -> None:
        """文本里写 ``@12345`` 不算 @ 了人 —— 那不是 at 段。"""
        seg = {"type": "text", "data": {"text": "@12345 你好"}}
        self.assertFalse(plugin_main.segment_matches_at(seg, "12345"))

    def test_text_segment_contains(self) -> None:
        seg = {"type": "text", "data": {"text": "今天晚上吃什么"}}
        self.assertTrue(plugin_main.segment_contains_text(seg, "晚饭"[:0] or "晚上"))
        self.assertFalse(plugin_main.segment_contains_text(seg, "早上"))

    def test_image_segment_never_matches_text(self) -> None:
        seg = {"type": "image", "data": {"file": "a.jpg"}}
        self.assertFalse(plugin_main.segment_contains_text(seg, "a.jpg"))

    def test_plain_type_is_accepted_as_text(self) -> None:
        """有些适配器把文本段叫 ``plain``。两边都认。"""
        seg = {"type": "plain", "data": {"text": "原话"}}
        self.assertTrue(plugin_main.segment_contains_text(seg, "原话"))


# ---------------------------------------------------------------------------
# 倒数第 N 条
# ---------------------------------------------------------------------------


class FindNthTests(unittest.TestCase):
    def setUp(self) -> None:
        # 顺序：新的在前（reverseOrder=True 的形态）
        self.messages = [
            at_msg("m5", "42"),
            at_msg("m4", "42"),
            text_msg("m3", "中间"),
            at_msg("m2", "42"),
            at_msg("m1", "99"),  # 别人的 @
        ]

    def test_first_from_the_end(self) -> None:
        self.assertEqual(
            plugin_main.find_nth_hit(self.messages, target_id="42", nth=1), "m5"
        )

    def test_second_from_the_end(self) -> None:
        self.assertEqual(
            plugin_main.find_nth_hit(self.messages, target_id="42", nth=2), "m4"
        )

    def test_third_from_the_end(self) -> None:
        self.assertEqual(
            plugin_main.find_nth_hit(self.messages, target_id="42", nth=3), "m2"
        )

    def test_nth_beyond_hits_returns_empty(self) -> None:
        self.assertEqual(plugin_main.find_nth_hit(self.messages, target_id="42", nth=99), "")

    def test_nth_zero_is_invalid(self) -> None:
        self.assertEqual(plugin_main.find_nth_hit(self.messages, target_id="42", nth=0), "")

    def test_skips_the_command_message_itself(self) -> None:
        """命令自身也可能含目标文本，不跳会自己命中自己。"""
        messages = [text_msg("cmd", "搜消息 晚饭"), text_msg("old", "晚饭吃什么")]
        self.assertEqual(
            plugin_main.find_nth_hit(
                messages, target_text="晚饭", nth=1, skip_message_id="cmd"
            ),
            "old",
        )

    def test_text_search(self) -> None:
        # 新的在前：b 是最近那句
        messages = [text_msg("b", "第二句"), text_msg("a", "第一句")]
        self.assertEqual(plugin_main.find_nth_hit(messages, target_text="句", nth=1), "b")
        self.assertEqual(plugin_main.find_nth_hit(messages, target_text="句", nth=2), "a")

    def test_other_users_at_does_not_match(self) -> None:
        self.assertEqual(
            plugin_main.find_nth_hit([at_msg("m1", "99")], target_id="42"), ""
        )


class CursorTests(unittest.TestCase):
    def test_cursor_is_oldest_message(self) -> None:
        """``reverseOrder=True`` 时列表末尾是最旧的 —— 游标必须取它。"""
        messages = [{"message_id": "new"}, {"message_id": "mid"}, {"message_id": "old"}]
        self.assertEqual(plugin_main.cursor_of(messages), "old")

    def test_empty_page_has_no_cursor(self) -> None:
        self.assertEqual(plugin_main.cursor_of([]), "")


# ---------------------------------------------------------------------------
# 跨页累计
# ---------------------------------------------------------------------------


class CrossPageTests(unittest.TestCase):
    def test_counts_accumulate_across_pages(self) -> None:
        """第 3 次命中在第 2 页 —— 累计数要跨页加，不能每页各找一遍。"""
        page1 = [at_msg("a2", "42"), at_msg("a1", "42")]  # 2 条命中
        page2 = [at_msg("b3", "42"), text_msg("b2", "x"), at_msg("b1", "42")]  # 2 条命中
        result = plugin_main.search_across_pages(
            [page1, page2], target_id="42", nth=3, max_rounds=5
        )
        self.assertEqual(result["message_id"], "b3")
        self.assertEqual(result["rounds"], 2)
        self.assertEqual(result["hits_seen"], 4)
        self.assertFalse(result["exhausted"])

    def test_exhausted_when_pages_run_out(self) -> None:
        result = plugin_main.search_across_pages(
            [[at_msg("a1", "42")]], target_id="42", nth=5, max_rounds=5
        )
        self.assertEqual(result["message_id"], "")
        self.assertTrue(result["exhausted"])

    def test_stops_at_max_rounds(self) -> None:
        pages = [[at_msg(f"p{i}", "42")] for i in range(10)]
        result = plugin_main.search_across_pages(pages, target_id="42", nth=9, max_rounds=3)
        self.assertEqual(result["rounds"], 3)
        self.assertTrue(result["exhausted"])

    def test_empty_page_ends_the_walk(self) -> None:
        result = plugin_main.search_across_pages(
            [[at_msg("a1", "42")], []], target_id="42", nth=9, max_rounds=5
        )
        self.assertTrue(result["exhausted"])


# ---------------------------------------------------------------------------
# 会话历史检索（可用的降级路径）
# ---------------------------------------------------------------------------


class TurnSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.turns = [
            {"user": "服务器 IP 多少", "assistant": "192.0.2.10", "at_ms": 1000, "executed": False},
            {"user": "晚饭吃啥", "assistant": "火锅", "at_ms": 2000, "executed": False},
            {"user": "再确认下服务器", "assistant": "就是 192.0.2.10", "at_ms": 3000, "executed": True},
        ]

    def test_matches_both_sides(self) -> None:
        hits = plugin_main.search_turns(self.turns, "192.0.2.10")
        self.assertEqual(len(hits), 2)

    def test_newest_first(self) -> None:
        """``turns`` 是新的在后的自然顺序，返回得反过来（最新在前）。"""
        hits = plugin_main.search_turns(self.turns, "192.0.2.10")
        self.assertGreater(hits[0]["at_ms"], hits[1]["at_ms"])

    def test_reports_which_side_matched(self) -> None:
        hits = plugin_main.search_turns(self.turns, "火锅")
        self.assertEqual(hits[0]["matched"], ["assistant"])

    def test_empty_query_returns_nothing(self) -> None:
        self.assertEqual(plugin_main.search_turns(self.turns, "   "), [])

    def test_limit_respected(self) -> None:
        turns = [{"user": "x" * 5, "assistant": "", "at_ms": i} for i in range(20)]
        self.assertEqual(len(plugin_main.search_turns(turns, "x", limit=3)), 3)


    def test_shows_the_side_that_matched(self) -> None:
        """命中的是 assistant 那一侧时，展示的必须是它 —— 否则用户找不到自己搜的词。"""
        text = plugin_main.format_hits(
            [
                {
                    "at_ms": 1700000000000,
                    "user": "服务器 IP 多少",
                    "assistant": "192.0.2.10",
                    "matched": ["assistant"],
                }
            ]
        )
        self.assertIn("192.0.2.10", text)
        self.assertNotIn("服务器 IP 多少", text)

    def test_both_sides_join_with_arrow(self) -> None:
        text = plugin_main.format_hits(
            [
                {
                    "at_ms": 1,
                    "user": "查 192.0.2.10",
                    "assistant": "192.0.2.10 在跑",
                    "matched": ["user", "assistant"],
                }
            ]
        )
        self.assertIn("→", text)

    def test_empty_hits_message(self) -> None:
        self.assertIn("没有搜到", plugin_main.format_hits([]))


class SessionClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = testing.FakeKbServer()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)

    def test_missing_session_is_exists_false_not_error(self) -> None:
        """不存在的会话回 200 + exists=false —— 幂等口径，不是 404。"""
        client = plugin_main.SessionClient(self.server.base_url)
        info = client.info("nobody")
        self.assertFalse(info["exists"])
        self.assertEqual(info["turn_count"], 0)

    def test_existing_session_returns_turns(self) -> None:
        self.server.kb.seed_session(
            "qq:1",
            [{"user": "你好", "assistant": "在", "at_ms": 1700, "executed": False}],
            summary={"text": "更早聊过部署", "covered_turns": 4},
        )
        info = plugin_main.SessionClient(self.server.base_url).info("qq:1")
        self.assertTrue(info["exists"])
        self.assertEqual(info["turn_count"], 1)
        self.assertEqual(info["summary"]["covered_turns"], 4)

    def test_transport_error_is_wrapped(self) -> None:
        client = plugin_main.SessionClient("http://127.0.0.1:1", timeout=1.0)
        with self.assertRaises(plugin_main.SessionError) as ctx:
            client.info("x")
        self.assertIsNone(ctx.exception.status)

    def test_session_path_is_quoted(self) -> None:
        """session_id 里有冒号/斜杠也不能把路径打散。"""
        client = plugin_main.SessionClient(self.server.base_url)
        info = client.info("qq:12345")
        self.assertFalse(info["exists"])  # 没塞数据，但不该 404


# ---------------------------------------------------------------------------
# 插件入口
# ---------------------------------------------------------------------------


class PluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = testing.FakeKbServer()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)

    def make_plugin(self, **overrides) -> "plugin_main.MsgSearch":
        plugin = plugin_main.MsgSearch()
        plugin.cfg.update({"kb_base_url": self.server.base_url})
        plugin.cfg.update(overrides)
        return plugin

    def test_capability_report_is_honest(self) -> None:
        report = self.make_plugin().tool_capability({})
        self.assertEqual(report["status"], "partial")
        self.assertTrue(any("message_id" in item for item in report["missing"]))
        self.assertIn("get_group_msg_history", report["why"])
        self.assertEqual(report["commands_dropped"], list(plugin_main.COMMANDS))

    def test_search_without_session_id_says_so(self) -> None:
        plugin = self.make_plugin(session_id="")
        result = plugin.tool_search({"query": "x"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "no_session")

    def test_search_reports_missing_session(self) -> None:
        plugin = self.make_plugin(session_id="ghost")
        result = plugin.tool_search({"query": "x"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "not_found")
        self.assertIn("exists=false", result["message"])

    def test_search_returns_hits_with_timestamps(self) -> None:
        self.server.kb.seed_session(
            "qq:1",
            [
                {"user": "服务器 IP", "assistant": "192.0.2.10", "at_ms": 1700000000000, "executed": False},
                {"user": "别的", "assistant": "无关", "at_ms": 1700000001000, "executed": False},
            ],
        )
        plugin = self.make_plugin(session_id="qq:1")
        result = plugin.tool_search({"query": "192.0.2.10"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["hit_count"], 1)
        self.assertIn("192.0.2.10", result["message"])
        self.assertEqual(result["searched_scope"], "jarvis_session_turns")

    def test_summary_hit_is_reported_separately(self) -> None:
        """被压缩掉的历史也算"聊过"，但给不出具体轮次 —— 单独一段说明。"""
        self.server.kb.seed_session(
            "qq:1",
            [{"user": "你好", "assistant": "在", "at_ms": 1, "executed": False}],
            summary={"text": "早前讨论过知识库部署", "covered_turns": 6},
        )
        plugin = self.make_plugin(session_id="qq:1")
        result = plugin.tool_search({"query": "知识库部署"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["hit_count"], 0)
        self.assertTrue(result["summary"]["matched"])
        self.assertEqual(result["summary"]["covered_turns"], 6)

    def test_search_without_hits_says_so_plainly(self) -> None:
        self.server.kb.seed_session(
            "qq:1", [{"user": "abc", "assistant": "def", "at_ms": 1, "executed": False}]
        )
        plugin = self.make_plugin(session_id="qq:1")
        result = plugin.tool_search({"query": "完全不存在"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["hit_count"], 0)
        self.assertIn("没有搜到", result["message"])

    def test_fallback_can_be_disabled(self) -> None:
        plugin = self.make_plugin(session_id="qq:1", allow_session_fallback=False)
        result = plugin.tool_search({"query": "x"})
        self.assertEqual(result["reason"], "fallback_disabled")

    def test_session_down_is_reported_not_crashed(self) -> None:
        plugin = self.make_plugin(kb_base_url="http://127.0.0.1:1", session_id="qq:1")
        result = plugin.tool_search({"query": "x"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "session_error")
        self.assertIn("连不上", result["message"])

    def test_find_nth_tool(self) -> None:
        plugin = self.make_plugin()
        result = plugin.tool_find_nth(
            {
                "messages": [at_msg("m2", "42"), at_msg("m1", "42")],
                "target_id": "42",
                "nth": 2,
            }
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["message_id"], "m1")
        self.assertEqual(result["hits_in_batch"], 2)
        self.assertIn("引用", result["note"])

    def test_find_nth_tool_rejects_bad_args(self) -> None:
        plugin = self.make_plugin()
        self.assertFalse(plugin.tool_find_nth({"messages": "not a list"})["ok"])
        self.assertFalse(plugin.tool_find_nth({"messages": [], })["ok"])

    def test_platform_history_is_explicitly_unavailable(self) -> None:
        adapter = plugin_main.PlatformHistory()
        self.assertFalse(adapter.available)
        with self.assertRaises(plugin_main.PlatformHistoryUnavailable) as ctx:
            adapter.fetch_page("123456")
        self.assertIn("message_id", str(ctx.exception))


class DeclarationTests(unittest.TestCase):
    def test_tools_registered(self) -> None:
        import plugin_api

        registry = plugin_api.default_registry()
        self.assertIn("msg-search", registry.plugins)
        for name in ("msg_search_history", "msg_search_capability", "msg_search_find_nth"):
            self.assertIn(name, registry.tools)


if __name__ == "__main__":
    unittest.main()
