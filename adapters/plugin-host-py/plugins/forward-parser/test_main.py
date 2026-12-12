"""`forward-parser` 的单元测试。

**不发任何外部请求**（这个插件根本不联网）。三块：

1. 纯函数：节点归一化、段落转文本、排序、参与人统计、分析输出行、注入块、
   触发决策表；
2. 钩子：`on_llm_request` 真的改 `messages`（用假时钟验 TTL）；
3. 工具层：`forward_parse` / `forward_inject_text` / `forward_trigger_decide` /
   `forward_collect_status` / `forward_archive`。

平台缺口也测：`collect_status()` 必须如实说「宿主没有这个动作」。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

import plugin_test_support  # noqa: E402

plugin_main = plugin_test_support.load_plugin_module(HERE)

import plugin_api  # noqa: E402
import platform_api  # noqa: E402

#: 一条正常的时间线：小明发起 → 小红 → 小明 → 小红
T0 = 1_700_000_000
NODES = [
    {"sender_id": "1001", "nickname": "小明", "time": T0, "text": "有人会修路由器吗"},
    {"sender_id": "1002", "nickname": "小红", "time": T0 + 60, "text": "先看看是不是网线松了"},
    {"sender_id": "1001", "nickname": "小明", "time": T0 + 120, "text": "线是好的，灯不亮"},
    {"sender_id": "1002", "nickname": "小红", "time": T0 + 180, "text": "那多半是电源坏了"},
]


def make_plugin(clock=None, **config):
    shell = plugin_test_support.activate(
        plugin_main, capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS]
    )
    instance = shell.instance
    if clock is not None:
        instance._clock = clock
        instance.reconfigure(None)  # 让 stash 用上新时钟
    if config:
        instance.reconfigure(config)
    return shell, instance


def call(shell, tool_name, args=None):
    return shell.call(tool_name, args or {})


def run_hook(shell, hook_name, payload):
    """跑一次钩子，返回 outcome（Continue / Modified / Blocked 实例）。"""
    records = shell.registry.hooks_for(hook_name)
    assert records, f"插件没挂 {hook_name}"
    ctx = type("Ctx", (), {"hook": hook_name, "payload": payload})()
    return plugin_api.run_sync(plugin_api.invoke(records[0].callable(), ctx))


# ---------------------------------------------------------------------------
# 节点归一化
# ---------------------------------------------------------------------------


class NormalizeTests(unittest.TestCase):
    def test_simplified_shape(self):
        node = plugin_main.normalize_node(
            {"sender_id": 123, "nickname": "小明", "time": "1700000000", "text": "在吗"}
        )
        self.assertEqual(node, {"sender_id": "123", "nickname": "小明", "time": T0, "text": "在吗"})

    def test_onebot_shape(self):
        node = plugin_main.normalize_node(
            {
                "sender": {"user_id": 456, "card": "群名片"},
                "time": T0,
                "message": [
                    {"type": "text", "data": {"text": "看图"}},
                    {"type": "image", "data": {"file": "a.jpg"}},
                ],
            }
        )
        self.assertEqual(node["sender_id"], "456")
        self.assertEqual(node["nickname"], "群名片")
        self.assertEqual(node["text"], "看图[图片]")

    def test_nickname_beats_card(self):
        node = plugin_main.normalize_node(
            {"sender": {"user_id": 1, "nickname": "昵称", "card": "名片"}, "message": []}
        )
        self.assertEqual(node["nickname"], "昵称")

    def test_nickname_fallback_unknown(self):
        self.assertEqual(plugin_main.normalize_node({"sender_id": "1", "text": "x"})["nickname"], "未知")

    def test_empty_node_dropped(self):
        self.assertIsNone(plugin_main.normalize_node({"message": []}))
        self.assertIsNone(plugin_main.normalize_node("不是 dict"))
        self.assertIsNone(plugin_main.normalize_node(None))

    def test_bad_time_becomes_zero(self):
        self.assertEqual(plugin_main.normalize_node({"sender_id": "1", "time": "xx"})["time"], 0)

    def test_segments_placeholders(self):
        text = plugin_main.segments_to_text(
            [
                {"type": "text", "data": {"text": "hi"}},
                {"type": "face", "data": {}},
                {"type": "at", "data": {"qq": "42"}},
                {"type": "record", "data": {}},
                {"type": "video", "data": {}},
                {"type": "file", "data": {"name": "a.zip"}},
                {"type": "reply", "data": {}},
                {"type": "forward", "data": {}},
            ]
        )
        self.assertEqual(text, "hi[表情][At:42][语音][视频][文件:a.zip][引用][转发]")

    def test_segments_non_list(self):
        self.assertEqual(plugin_main.segments_to_text("nope"), "")

    def test_parse_nodes_json_string(self):
        nodes, dropped = plugin_main.parse_nodes(json.dumps(NODES[:2]))
        self.assertEqual(len(nodes), 2)
        self.assertEqual(dropped, [])

    def test_parse_nodes_bad_json(self):
        self.assertEqual(plugin_main.parse_nodes("{not json"), ([], []))

    def test_parse_nodes_reports_dropped_indices(self):
        nodes, dropped = plugin_main.parse_nodes([NODES[0], {}, NODES[1]])
        self.assertEqual(len(nodes), 2)
        self.assertEqual(dropped, [1])


# ---------------------------------------------------------------------------
# 排序与统计
# ---------------------------------------------------------------------------


class AnalysisTests(unittest.TestCase):
    def test_sort_by_time_is_stable(self):
        shuffled = [NODES[2], NODES[0], NODES[3], NODES[1]]
        ordered = plugin_main.sort_nodes(shuffled)
        self.assertEqual([n["sender_id"] for n in ordered], ["1001", "1002", "1001", "1002"])

    def test_sort_keeps_order_when_no_time(self):
        nodes = [{"sender_id": "a", "text": "1"}, {"sender_id": "b", "text": "2"}]
        self.assertEqual([n["sender_id"] for n in plugin_main.sort_nodes(nodes)], ["a", "b"])

    def test_sort_does_not_mutate_input(self):
        original = list(NODES)
        plugin_main.sort_nodes(list(reversed(NODES)))
        self.assertEqual(NODES, original)

    def test_participants(self):
        people = plugin_main.summarize_participants(plugin_main.sort_nodes(NODES))
        self.assertEqual(list(people), ["1001", "1002"])
        self.assertEqual(people["1001"]["count"], 2)
        self.assertEqual(people["1001"]["first"], T0)
        self.assertEqual(people["1001"]["last"], T0 + 120)

    def test_missing_sender_folded_into_question_mark(self):
        people = plugin_main.summarize_participants([{"sender_id": "?", "text": "x"}])
        self.assertEqual(list(people), ["?"])

    def test_analyze_empty(self):
        self.assertEqual(
            plugin_main.analyze([]), ["ℹ️ 该转发记录为空，没有可解析的内容。"]
        )

    def test_analyze_lines_shape(self):
        lines = plugin_main.analyze(plugin_main.sort_nodes(NODES), "1001", "小明", 2)
        self.assertIn("📋 转发记录解析：共 4 条消息", lines[0])
        self.assertIn("👥 参与人（2 人）：", lines[1])
        self.assertIn("👈 发起人", lines[2])
        self.assertIn("💬 对话发起人：小明（1001）", "\n".join(lines))
        self.assertIn("ℹ️ 转发者 小明 在记录中：是", "\n".join(lines))
        self.assertIn("--- 内容摘要（前 2 条）---", "\n".join(lines))

    def test_analyze_forwarder_absent(self):
        lines = plugin_main.analyze(plugin_main.sort_nodes(NODES), "9999", "路人", 1)
        self.assertIn("ℹ️ 转发者 路人 在记录中：否", "\n".join(lines))

    def test_analyze_initiator_absent_edge(self):
        # 记录里第一个节点没 sender_id：发起人退化成 "?"
        lines = plugin_main.analyze([{"text": "无主消息"}], "", "", 1)
        self.assertIn("💬 对话发起人：未知（?）", "\n".join(lines))

    def test_summary_truncation(self):
        node = {"sender_id": "1", "nickname": "甲", "time": T0, "text": "长" * 100}
        lines = plugin_main.analyze([node], "1", "甲", 1)
        summary = [line for line in lines if line.startswith("[")]
        self.assertTrue(summary[0].endswith("…"))
        self.assertEqual(len(summary[0].split(": ", 1)[1]), plugin_main.SUMMARY_TRUNC + 1)

    def test_time_range_present(self):
        span = plugin_main.time_range(plugin_main.sort_nodes(NODES))
        self.assertIn("~", span)

    def test_time_range_empty(self):
        self.assertEqual(plugin_main.time_range([{"sender_id": "1"}]), "")


# ---------------------------------------------------------------------------
# 注入块
# ---------------------------------------------------------------------------


class InjectBlockTests(unittest.TestCase):
    def test_markers(self):
        block = plugin_main.build_forward_block(NODES)
        self.assertTrue(block.startswith("<system_reminder>"))
        self.assertTrue(block.endswith("</system_reminder>"))
        self.assertIn("--- BEGIN FORWARDED RECORD ---", block)
        self.assertIn("--- END FORWARDED RECORD ---", block)
        self.assertIn("参与人（2 人）：小明(1001)、小红(1002)", block)
        self.assertIn("对话发起人：小明（1001）", block)

    def test_omits_tail_and_says_so(self):
        block = plugin_main.build_forward_block(NODES, max_inject_messages=5)
        self.assertNotIn("已省略", block)  # 4 条 < 5，不该省
        block = plugin_main.build_forward_block(
            [dict(node, text=f"第{i}条") for i, node in enumerate(NODES * 4)], max_inject_messages=5
        )
        self.assertIn("……（共 16 条，已省略其余）", block)

    def test_limit_clamped(self):
        block = plugin_main.build_forward_block(NODES, max_inject_messages=1)
        # 夹到最小 5，所以 4 条全在
        self.assertIn("线是好的", block)

    def test_empty_nodes_empty_block(self):
        self.assertEqual(plugin_main.build_forward_block([]), "")


# ---------------------------------------------------------------------------
# 触发决策（表逐条）
# ---------------------------------------------------------------------------


class TriggerTests(unittest.TestCase):
    def decide(self, **kwargs):
        base = dict(
            mode="at_or_private",
            has_forward=True,
            plain="",
            is_at_or_wake=False,
            is_private=False,
        )
        base.update(kwargs)
        return plugin_main.decide_action(**base)

    def test_auto_parse_off(self):
        self.assertEqual(self.decide(auto_parse=False), ("skip", "auto_parse 已关闭"))

    def test_no_forward(self):
        self.assertEqual(self.decide(has_forward=False)[0], "skip")

    def test_command_message_skipped_first(self):
        self.assertEqual(self.decide(plain="/解析转发")[0], "skip")
        self.assertIn("命令消息", self.decide(plain="/解析转发")[1])

    def test_group_without_at_skipped(self):
        action, reason = self.decide()
        self.assertEqual(action, "skip")
        self.assertIn("trigger_mode=at_or_private", reason)

    def test_group_with_at_reports(self):
        self.assertEqual(self.decide(is_at_or_wake=True)[0], "report")

    def test_private_reports(self):
        self.assertEqual(self.decide(is_private=True)[0], "report")

    def test_mode_all_always_reports(self):
        self.assertEqual(self.decide(mode="all")[0], "report")

    def test_mode_private_only(self):
        self.assertEqual(self.decide(mode="private_only")[0], "skip")
        self.assertIn("private_only", self.decide(mode="private_only")[1])
        self.assertEqual(self.decide(mode="private_only", is_private=True)[0], "report")

    def test_text_with_forward_silent_inject(self):
        action, reason = self.decide(is_private=True, plain="看看这个")
        self.assertEqual(action, "silent_inject")
        self.assertIn("静默注入", reason)

    def test_text_without_injection_skips(self):
        action, _reason = self.decide(is_private=True, plain="看看", enable_injection=False)
        self.assertEqual(action, "skip")
        action, _reason = self.decide(is_private=True, plain="看看", silent_inject=False)
        self.assertEqual(action, "skip")

    def test_mode_normalization(self):
        self.assertEqual(plugin_main.normalize_mode("ALL"), "all")
        self.assertEqual(plugin_main.normalize_mode("nonsense"), "at_or_private")
        self.assertEqual(plugin_main.normalize_mode(None), "at_or_private")


# ---------------------------------------------------------------------------
# 暂存与 TTL
# ---------------------------------------------------------------------------


class StashTests(unittest.TestCase):
    def test_ttl_expiry_with_fake_clock(self):
        clock = plugin_test_support.fake_clock(start=1000.0)
        stash = plugin_main.ForwardStash(ttl_seconds=60, clock=clock)
        stash.stash("qq:1", "内容")
        self.assertEqual(stash.get("qq:1"), "内容")
        clock.advance(59)
        self.assertEqual(stash.get("qq:1"), "内容")
        clock.advance(2)
        self.assertIsNone(stash.get("qq:1"))
        self.assertEqual(stash.evicted, 1)

    def test_stash_ignores_empty(self):
        stash = plugin_main.ForwardStash(ttl_seconds=60, clock=plugin_test_support.fake_clock())
        stash.stash("", "x")
        stash.stash("k", "")
        self.assertEqual(len(stash), 0)

    def test_prune_and_drop(self):
        clock = plugin_test_support.fake_clock(start=1000.0)
        stash = plugin_main.ForwardStash(ttl_seconds=30, clock=clock)
        stash.stash("a", "1")
        stash.stash("b", "2")
        self.assertEqual(stash.keys(), ["a", "b"])
        self.assertTrue(stash.drop("a"))
        self.assertFalse(stash.drop("a"))
        clock.advance(100)
        self.assertEqual(stash.prune(), 1)
        self.assertEqual(len(stash), 0)


# ---------------------------------------------------------------------------
# 钩子
# ---------------------------------------------------------------------------


def _payload(text="", messages=None, ident=None):
    payload = {"text": text}
    if messages is not None:
        payload["messages"] = messages
    if ident is not None:
        payload["ident"] = ident
    return payload


class HookTests(unittest.TestCase):
    def test_no_stash_continue(self):
        shell, _i = make_plugin()
        outcome = run_hook(
            shell,
            "on_llm_request",
            {"messages": [{"role": "system", "content": "底座"}], "ident": {"session_id": "qq:1"}},
        )
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_no_ident_continue(self):
        shell, instance = make_plugin()
        instance.stash.stash("qq:1", "记录块")
        outcome = run_hook(shell, "on_llm_request", {"messages": [{"role": "system", "content": "x"}]})
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_injects_into_system(self):
        shell, instance = make_plugin()
        instance.stash.stash("qq:1", "<system_reminder>R</system_reminder>")
        outcome = run_hook(
            shell,
            "on_llm_request",
            {
                "messages": [{"role": "system", "content": "底座"}, {"role": "user", "content": "问"}],
                "ident": {"session_id": "qq:1"},
            },
        )
        self.assertIsInstance(outcome, plugin_api.Modified)
        messages = outcome.payload["messages"]
        self.assertEqual(messages[0]["role"], "system")
        self.assertTrue(messages[0]["content"].startswith("底座"))
        self.assertIn("<system_reminder>R</system_reminder>", messages[0]["content"])
        self.assertEqual(messages[1], {"role": "user", "content": "问"})
        self.assertEqual(instance.injections, 1)

    def test_injects_new_system_when_absent(self):
        shell, instance = make_plugin()
        instance.stash.stash("qq:1", "记录块")
        outcome = run_hook(
            shell,
            "on_llm_request",
            {"messages": [{"role": "user", "content": "问"}], "ident": {"session_id": "qq:1"}},
        )
        self.assertIsInstance(outcome, plugin_api.Modified)
        self.assertEqual(outcome.payload["messages"][0], {"role": "system", "content": "记录块"})

    def test_falls_back_to_sender_id(self):
        shell, instance = make_plugin()
        instance.stash.stash("42", "记录块")
        outcome = run_hook(
            shell,
            "on_llm_request",
            {"messages": [{"role": "system", "content": "x"}], "ident": {"sender_id": "42"}},
        )
        self.assertIsInstance(outcome, plugin_api.Modified)

    def test_empty_messages_not_rewritten(self):
        shell, instance = make_plugin()
        instance.stash.stash("qq:1", "记录块")
        outcome = run_hook(
            shell, "on_llm_request", {"messages": [], "ident": {"session_id": "qq:1"}}
        )
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_injection_disabled(self):
        shell, instance = make_plugin(enable_context_injection=False)
        instance.stash.stash("qq:1", "记录块")
        outcome = run_hook(
            shell,
            "on_llm_request",
            {"messages": [{"role": "system", "content": "x"}], "ident": {"session_id": "qq:1"}},
        )
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_expired_stash_not_injected(self):
        clock = plugin_test_support.fake_clock(start=1000.0)
        shell, instance = make_plugin(clock=clock, context_ttl_minutes=10)
        instance.stash.stash("qq:1", "记录块")
        clock.advance(601)
        outcome = run_hook(
            shell,
            "on_llm_request",
            {"messages": [{"role": "system", "content": "x"}], "ident": {"session_id": "qq:1"}},
        )
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_session_key_priority(self):
        self.assertEqual(
            plugin_main.ForwardParserPlugin.session_key({"ident": {"session_id": "s", "sender_id": "u"}}),
            "s",
        )
        self.assertEqual(
            plugin_main.ForwardParserPlugin.session_key({"ident": {"sender_id": "u"}}), "u"
        )
        self.assertEqual(plugin_main.ForwardParserPlugin.session_key({"ident": {}}), "")
        self.assertEqual(plugin_main.ForwardParserPlugin.session_key({}), "")


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


class ToolTests(unittest.TestCase):
    def test_tool_names(self):
        shell, _i = make_plugin()
        self.assertEqual(
            shell.tool_names(),
            [
                "forward_archive",
                "forward_collect_status",
                "forward_inject_text",
                "forward_parse",
                "forward_trigger_decide",
            ],
        )

    def test_parse_report(self):
        shell, _i = make_plugin()
        result = call(shell, "forward_parse", {"nodes": NODES, "forwarder_id": "1001"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["total"], 4)
        self.assertEqual(result["initiator"], {"uid": "1001", "nick": "小明"})
        self.assertTrue(result["forwarder_in_record"])
        self.assertEqual([p["uid"] for p in result["participants"]], ["1001", "1002"])
        self.assertFalse(result["truncated"])
        self.assertIn("📋 转发记录摘要" if False else "📋 转发记录解析", result["text"])

    def test_parse_sorts_out_of_order_input(self):
        shell, _i = make_plugin()
        result = call(shell, "forward_parse", {"nodes": list(reversed(NODES))})
        self.assertEqual(result["initiator"]["uid"], "1001")

    def test_parse_stash_roundtrip(self):
        shell, instance = make_plugin()
        result = call(
            shell, "forward_parse", {"nodes": NODES, "session_key": "qq:9"}
        )
        self.assertTrue(result["injection_stashed"])
        self.assertIn("qq:9", instance.stash.keys())
        block = instance.stash.get("qq:9")
        self.assertIn("--- BEGIN FORWARDED RECORD ---", block)

    def test_parse_without_stash(self):
        shell, instance = make_plugin()
        result = call(shell, "forward_parse", {"nodes": NODES, "stash": False})
        self.assertFalse(result["injection_stashed"])
        self.assertEqual(len(instance.stash), 0)

    def test_parse_truncates_to_max_messages(self):
        shell, instance = make_plugin(max_messages=10)
        many = [dict(node, text=f"第{i}条") for i, node in enumerate(NODES * 8)]
        result = call(shell, "forward_parse", {"nodes": many})
        self.assertTrue(result["truncated"])
        self.assertEqual(result["shown"], 10)
        self.assertIn("本次只显示前 10 条", result["text"])

    def test_parse_empty_nodes(self):
        shell, _i = make_plugin()
        result = call(shell, "forward_parse", {"nodes": []})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_kind"], "no_nodes")

    def test_parse_drops_bad_entries(self):
        shell, _i = make_plugin()
        result = call(shell, "forward_parse", {"nodes": [NODES[0], {}, NODES[1]]})
        self.assertTrue(result["ok"])
        self.assertEqual(result["dropped_indices"], [1])

    def test_parse_empty_record_after_clean(self):
        shell, instance = make_plugin()
        result = instance.parse([])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_kind"], "empty_record")

    def test_parse_json_string_nodes(self):
        shell, _i = make_plugin()
        result = call(shell, "forward_parse", {"nodes": json.dumps(NODES)})
        self.assertTrue(result["ok"])
        self.assertEqual(result["total"], 4)

    def test_inject_text_tool(self):
        shell, _i = make_plugin()
        result = call(shell, "forward_inject_text", {"nodes": NODES, "max_messages": 5})
        self.assertTrue(result["ok"])
        self.assertEqual(result["messages_included"], 4)
        self.assertEqual(result["omitted"], 0)
        self.assertEqual(result["chars"], len(result["block"]))

    def test_inject_text_reports_omitted(self):
        shell, _i = make_plugin()
        many = [dict(node, text=f"第{i}条") for i, node in enumerate(NODES * 5)]
        result = call(shell, "forward_inject_text", {"nodes": many, "max_messages": 5})
        self.assertEqual(result["omitted"], 15)

    def test_trigger_decide_tool(self):
        shell, _i = make_plugin()
        result = call(
            shell, "forward_trigger_decide", {"has_forward": True, "is_private": True}
        )
        self.assertEqual(result["action"], "report")
        self.assertEqual(result["mode"], "at_or_private")

    def test_trigger_decide_uses_config_mode(self):
        shell, _i = make_plugin(trigger_mode="private_only")
        result = call(shell, "forward_trigger_decide", {"has_forward": True})
        self.assertEqual(result["action"], "skip")
        self.assertIn("private_only", result["reason"])

    def test_collect_status_is_honest(self):
        shell, _i = make_plugin()
        platform_api.reset_client()
        result = call(shell, "forward_collect_status")
        self.assertTrue(result["ok"])
        self.assertEqual(result["platform_action"], "message.get_forward")
        self.assertFalse(result["catalog_has_action"])
        self.assertFalse(result["collect_available"])
        self.assertIn("message.get_forward", result["note"])
        self.assertEqual(result["trigger_mode"], "at_or_private")
        self.assertEqual(result["ttl_seconds"], 600)

    def test_collect_status_with_fake_platform(self):
        client = plugin_test_support.RecordingClient(
            supported=["session.context"], results={"session.context": {"chat_id": "1"}}
        )
        shell, _i = make_plugin()
        with plugin_test_support.fake_platform(client):
            result = call(shell, "forward_collect_status")
        # session.context 有了，但仍然缺 get_forward → collect 依然不可用
        self.assertTrue(result["session_context_available"])
        self.assertFalse(result["collect_available"])
        self.assertEqual(result["required_missing"], [])

    def test_archive_disabled_by_default(self):
        shell, _i = make_plugin()
        result = call(shell, "forward_archive", {"group_id": "123", "nodes": NODES})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_kind"], "archive_disabled")

    def test_archive_writes_jsonl(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, _i = make_plugin(archive_dir=tmp)
            result = call(shell, "forward_archive", {"group_id": "123456", "nodes": NODES})
            self.assertTrue(result["ok"])
            self.assertEqual(result["written"], 4)
            path = Path(tmp) / "123456.jsonl"
            self.assertTrue(path.is_file())
            lines = [json.loads(line) for line in path.read_text("utf-8").splitlines()]
            self.assertEqual(len(lines), 4)
            self.assertEqual(lines[0]["uid"], "1001")
            self.assertIn("（转发记录）", lines[0]["text"])
            self.assertIn("小明", lines[0]["text"])

    def test_archive_skips_empty_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, _i = make_plugin(archive_dir=tmp)
            nodes = [dict(NODES[0], text=""), NODES[1]]
            result = call(shell, "forward_archive", {"group_id": "1", "nodes": nodes})
            self.assertEqual(result["written"], 1)

    def test_archive_rejects_bad_group_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, _i = make_plugin(archive_dir=tmp)
            for bad in ("", "../etc", "a/b", "x" * 80):
                with self.subTest(bad=bad):
                    result = call(shell, "forward_archive", {"group_id": bad, "nodes": NODES})
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["error_kind"], "bad_group_id")

    def test_archive_empty_nodes(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, _i = make_plugin(archive_dir=tmp)
            result = call(shell, "forward_archive", {"group_id": "1", "nodes": []})
            self.assertEqual(result["error_kind"], "no_nodes")


class ShapeTests(unittest.TestCase):
    def test_manifest(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_bytes().decode("utf-8"))
        self.assertEqual(data["id"], plugin_main.PLUGIN_ID)
        self.assertEqual(data["capabilities"], ["hooks", "tools"])

    def test_missing_action_not_in_catalog(self):
        # 这条测试钉住「缺口是真的」：哪天宿主加了这个动作，它会红，提醒去掉
        # partial 标记。
        self.assertNotIn(plugin_main.MISSING_PLATFORM_ACTION, platform_api.CATALOG)

    def test_hook_registered_with_priority(self):
        shell, _i = make_plugin()
        records = shell.registry.hooks_for("on_llm_request")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].priority, -150)


if __name__ == "__main__":
    unittest.main()
