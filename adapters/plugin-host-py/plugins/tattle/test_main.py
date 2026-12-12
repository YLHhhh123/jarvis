"""tattle 的单元测试。

六块：

1. 小时格式化 —— ``12.0 -> "12"``、``11.5 -> "11.5"``、极小正数不渲染成 0
2. 模板渲染 —— 七个占位符、未知占位符原样保留、证据追加规则
3. 证据 —— 段压平、@ 段、占位标签、截断、时间戳、顺序归一
4. 封禁表 —— 窗口累计、触发阈值、滑动过期、解禁、列表、JSON/落盘往返
5. 钩子 —— 被封禁时 `Blocked`、管理员豁免、无 ident 时放行
6. 工具 —— 缺能力抛异常、逐接收人容错、只渲染不发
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
import plugin_api  # noqa: E402
import plugin_test_support as sup  # noqa: E402

tt = sup.load_plugin_module(HERE, alias="tattle")


class HookCtx:
    """最小钩子上下文（与 host.py 的 `_HookContext` 同形）。"""

    def __init__(self, hook_name: str, payload: dict) -> None:
        self.hook = hook_name
        self.payload = payload


def entry(user_id: str = "1", text: str = "hi", *, ts: int = 1787104800, card: str = "") -> dict:
    return {
        "message_id": f"m-{user_id}-{ts}",
        "time": ts,
        "sender": {"user_id": user_id, "card": card, "nickname": user_id},
        "message": [{"type": "text", "data": {"text": text}}] if text else [],
    }


class FormatHoursTest(unittest.TestCase):
    def test_whole_hours(self):
        self.assertEqual(tt.format_hours(12.0), "12")
        self.assertEqual(tt.format_hours(1), "1")

    def test_fraction(self):
        self.assertEqual(tt.format_hours(11.5), "11.5")
        self.assertEqual(tt.format_hours(0.25), "0.2")

    def test_tiny_positive_not_zero(self):
        """极小正数必须是 0.1，不能是 0 —— 那会看着像「没封」。"""
        self.assertEqual(tt.format_hours(0.01), "0.1")
        self.assertEqual(tt.format_hours(0.04), "0.1")

    def test_zero_and_negative(self):
        self.assertEqual(tt.format_hours(0), "0")
        self.assertEqual(tt.format_hours(-5), "0")

    def test_bad_input(self):
        for value in (None, "x", float("nan"), float("inf")):
            with self.subTest(value=value):
                self.assertEqual(tt.format_hours(value), "0")


class TemplateTest(unittest.TestCase):
    def test_all_placeholders(self):
        text = tt.render_template(
            "{accused}|{reason}|{content}|{sender_id}|{sender_name}|{session_id}|{evidence}",
            {
                "accused": "A",
                "reason": "R",
                "content": "C",
                "sender_id": "1",
                "sender_name": "N",
                "session_id": "S",
                "evidence": "E",
            },
        )
        self.assertEqual(text, "A|R|C|1|N|S|E")

    def test_spaces_in_placeholder(self):
        self.assertEqual(tt.render_template("{ accused }", {"accused": "A"}), "A")

    def test_unknown_placeholder_preserved(self):
        """写错字段名时要能看见 ``{typo}``，不能静默变空串。"""
        self.assertEqual(tt.render_template("x{typo}y", {"accused": "A"}), "x{typo}y")

    def test_template_uses(self):
        self.assertTrue(tt.template_uses("{evidence}", "evidence"))
        self.assertFalse(tt.template_uses("{accused}", "evidence"))
        self.assertFalse(tt.template_uses("", "evidence"))

    def test_render_complaint_default(self):
        text = tt.render_complaint(
            content="内容", accused="甲", reason="理由", sender_id="42", sender_name="小明", session_id="qq:1"
        )
        self.assertIn("【LLM 告状】", text)
        self.assertIn("被告状对象：甲", text)
        self.assertIn("来源：小明(42)", text)

    def test_evidence_appended_when_template_lacks_it(self):
        text = tt.render_complaint(
            content="c", accused="a", reason="r", evidence="——最近 1 条消息——\n[x] y：z"
        )
        self.assertIn("——最近 1 条消息——", text)
        self.assertTrue(text.endswith("z"))

    def test_evidence_used_in_place_when_template_has_it(self):
        text = tt.render_complaint(
            content="c", accused="a", reason="r", evidence="EV", template="正文\n证据：{evidence}\n尾"
        )
        self.assertIn("证据：EV", text)
        self.assertNotIn("EV\nEV", text)

    def test_empty_template_falls_back(self):
        text = tt.render_complaint(content="c", accused="a", reason="r", template="")
        self.assertIn("【LLM 告状】", text)

    def test_ban_message(self):
        self.assertEqual(
            tt.render_ban_message("封 {banned_time} 小时", 3.0), "封 3 小时"
        )
        self.assertIn("12", tt.render_ban_message("", 12.0))


class CleanTextTest(unittest.TestCase):
    def test_values(self):
        self.assertEqual(tt.clean_text(None), "")
        self.assertEqual(tt.clean_text("  x  "), "x")
        self.assertEqual(tt.clean_text(42), "42")


class ReceiverTest(unittest.TestCase):
    def test_list(self):
        self.assertEqual(tt.parse_receiver_uids(["1", " 2 ", ""]), ["1", "2"])

    def test_string_mixed_separators(self):
        self.assertEqual(
            tt.parse_receiver_uids("1,2，3;4；5 6"), ["1", "2", "3", "4", "5", "6"]
        )

    def test_dedupe(self):
        self.assertEqual(tt.parse_receiver_uids("1 1 2"), ["1", "2"])

    def test_bad_inputs(self):
        for value in (None, 42, {}, ()):
            with self.subTest(value=value):
                self.assertEqual(tt.parse_receiver_uids(value), [])

    def test_private_session_id(self):
        self.assertEqual(tt.private_session_id("qq", "42"), "qq:FriendMessage:42")


class FlattenTest(unittest.TestCase):
    def test_text_only(self):
        self.assertEqual(
            tt.flatten_segments([{"type": "text", "data": {"text": "你好"}}]), "你好"
        )

    def test_at_segment(self):
        self.assertEqual(tt.flatten_segments([{"type": "at", "data": {"qq": "42"}}]), "@42")
        self.assertEqual(
            tt.flatten_segments([{"type": "at", "data": {"qq": "all"}}]), "@全体成员"
        )

    def test_at_without_target(self):
        self.assertEqual(tt.flatten_segments([{"type": "at", "data": {}}]), "@?")

    def test_known_labels(self):
        text = tt.flatten_segments(
            [
                {"type": "image", "data": {}},
                {"type": "face", "data": {}},
                {"type": "record", "data": {}},
                {"type": "poke", "data": {}},
            ]
        )
        self.assertEqual(text, "[图片][表情][语音][戳一戳]")

    def test_unknown_label(self):
        self.assertEqual(
            tt.flatten_segments([{"type": "weird", "data": {}}]), "[weird]"
        )

    def test_plain_string(self):
        self.assertEqual(tt.flatten_segments("  原文  "), "原文")

    def test_truncation(self):
        long_text = "字" * 400
        got = tt.flatten_segments([{"type": "text", "data": {"text": long_text}}])
        self.assertIn("已截断", got)
        self.assertEqual(len(got), 300 + len("…（已截断）"))

    def test_custom_limit(self):
        got = tt.flatten_segments([{"type": "text", "data": {"text": "abcdef"}}], limit=3)
        self.assertTrue(got.startswith("abc"))
        self.assertIn("已截断", got)

    def test_zero_limit_no_truncate(self):
        got = tt.flatten_segments([{"type": "text", "data": {"text": "x" * 500}}], limit=0)
        self.assertEqual(len(got), 500)

    def test_bad_inputs(self):
        self.assertEqual(tt.flatten_segments(None), "")
        self.assertEqual(tt.flatten_segments(42), "")
        self.assertEqual(tt.flatten_segments([None, "x"]), "")


class EvidenceTest(unittest.TestCase):
    def test_sender_both(self):
        self.assertEqual(
            tt.evidence_sender({"sender": {"card": "卡片", "user_id": "42"}}), ("卡片", "42")
        )

    def test_sender_nickname_fallback(self):
        self.assertEqual(
            tt.evidence_sender({"sender": {"nickname": "昵称", "user_id": "42"}}),
            ("昵称", "42"),
        )

    def test_sender_missing(self):
        self.assertEqual(tt.evidence_sender({}), ("", ""))

    def test_entry_format(self):
        line = tt.format_evidence_entry(entry("42", "你好", card="小明"))
        self.assertIn("小明(42)", line)
        self.assertIn("你好", line)
        self.assertIn("[", line)

    def test_entry_without_name(self):
        line = tt.format_evidence_entry({"sender": {"user_id": "42"}, "message": "x"})
        self.assertIn("42", line)

    def test_entry_no_sender(self):
        line = tt.format_evidence_entry({"message": "x"})
        self.assertIn("未知用户", line)

    def test_entry_bad_time(self):
        line = tt.format_evidence_entry({"time": "abc", "message": "x"})
        self.assertIn("--", line)

    def test_entry_huge_time(self):
        line = tt.format_evidence_entry({"time": 10 ** 18, "message": "x"})
        self.assertIn("--", line)

    def test_entry_falls_back_to_raw_message(self):
        line = tt.format_evidence_entry({"raw_message": "原始文本"})
        self.assertIn("原始文本", line)

    def test_entry_empty_message(self):
        line = tt.format_evidence_entry({})
        self.assertIn("[空消息]", line)

    def test_format_block(self):
        block = tt.format_evidence([entry("1", "a"), entry("2", "b")])
        self.assertIn("最近 2 条消息", block)
        self.assertEqual(len(block.splitlines()), 3)

    def test_format_empty(self):
        self.assertEqual(tt.format_evidence([]), "")

    def test_is_newest_first(self):
        self.assertTrue(
            tt.is_newest_first([{"time": 300}, {"time": 100}])
        )
        self.assertFalse(tt.is_newest_first([{"time": 100}, {"time": 300}]))

    def test_is_newest_first_undecidable(self):
        self.assertFalse(tt.is_newest_first([{"time": 100}]))
        self.assertFalse(tt.is_newest_first([{}, {}]))
        self.assertFalse(tt.is_newest_first([]))

    def test_normalize_reverses_when_needed(self):
        newest_first = [entry("1", "c", ts=300), entry("1", "b", ts=200), entry("1", "a", ts=100)]
        normalized = tt.normalize_history(newest_first, 3)
        self.assertEqual([e["time"] for e in normalized], [100, 200, 300])

    def test_normalize_keeps_tail(self):
        entries = [entry("1", str(i), ts=100 + i) for i in range(5)]
        self.assertEqual(len(tt.normalize_history(entries, 2)), 2)

    def test_normalize_bad(self):
        self.assertEqual(tt.normalize_history("x", 3), [])
        self.assertEqual(tt.normalize_history([None, "x"], 3), [])

    def test_normalize_zero_count(self):
        self.assertEqual(tt.normalize_history([entry()], 0), [])


class BanTableTest(unittest.TestCase):
    def setUp(self) -> None:
        self.now = {"t": 1000.0}
        self.table = tt.BanTable(
            window_hours=1.0,
            max_violations=3,
            duration_hours=12.0,
            clock=lambda: self.now["t"],
        )

    def test_first_violation_no_ban(self):
        self.assertIsNone(self.table.record_violation("qq:1"))
        self.assertFalse(self.table.is_banned("qq:1"))
        self.assertEqual(len(self.table.violations["qq:1"]), 1)

    def test_threshold_triggers_ban(self):
        self.assertIsNone(self.table.record_violation("qq:1"))
        self.assertIsNone(self.table.record_violation("qq:1"))
        duration = self.table.record_violation("qq:1")
        self.assertEqual(duration, 12.0)
        self.assertTrue(self.table.is_banned("qq:1"))
        # 触发时清掉违规记录（原实现的行为）
        self.assertNotIn("qq:1", self.table.violations)

    def test_remaining_hours(self):
        for _ in range(3):
            self.table.record_violation("qq:1")
        self.assertAlmostEqual(self.table.remaining_hours("qq:1"), 12.0)

    def test_ban_expires(self):
        for _ in range(3):
            self.table.record_violation("qq:1")
        self.now["t"] += 12 * 3600 + 1
        self.assertIsNone(self.table.remaining_hours("qq:1"))
        self.assertNotIn("qq:1", self.table.bans)  # 过期时顺手清掉

    def test_no_accumulation_while_banned(self):
        for _ in range(3):
            self.table.record_violation("qq:1")
        self.assertIsNone(self.table.record_violation("qq:1"))

    def test_window_slides(self):
        self.table.record_violation("qq:1")
        self.table.record_violation("qq:1")
        self.now["t"] += 3700  # 超过 1 小时
        self.assertIsNone(self.table.record_violation("qq:1"))
        # 旧的两条被剔掉，只剩这次
        self.assertEqual(len(self.table.violations["qq:1"]), 1)

    def test_disabled_settings(self):
        table = tt.BanTable(max_violations=0, clock=lambda: 1000.0)
        self.assertIsNone(table.record_violation("qq:1"))
        table2 = tt.BanTable(duration_hours=0, clock=lambda: 1000.0)
        for _ in range(5):
            self.assertIsNone(table2.record_violation("qq:1"))

    def test_empty_key(self):
        self.assertIsNone(self.table.record_violation(""))

    def test_lift_by_full_key(self):
        for _ in range(3):
            self.table.record_violation("qq:1")
        self.assertEqual(self.table.lift("qq:1"), ["qq:1"])
        self.assertFalse(self.table.is_banned("qq:1"))

    def test_lift_by_bare_uid(self):
        for _ in range(3):
            self.table.record_violation("qq:1")
        self.assertEqual(self.table.lift("1"), ["qq:1"])

    def test_lift_clears_violations_too(self):
        self.table.record_violation("qq:1")
        self.assertEqual(self.table.lift("1"), ["qq:1"])
        self.assertEqual(self.table.violations, {})

    def test_lift_unknown(self):
        self.assertEqual(self.table.lift("nope"), [])
        self.assertEqual(self.table.lift(""), [])

    def test_list_active_sorted(self):
        for key in ("qq:2", "qq:1"):
            for _ in range(3):
                self.table.record_violation(key)
        self.assertEqual([k for k, _ in self.table.list_active()], ["qq:1", "qq:2"])

    def test_list_active_empty(self):
        self.assertEqual(self.table.list_active(), [])

    def test_list_skips_expired(self):
        for _ in range(3):
            self.table.record_violation("qq:1")
        self.now["t"] += 13 * 3600
        self.assertEqual(self.table.list_active(), [])

    def test_json_roundtrip(self):
        for _ in range(3):
            self.table.record_violation("qq:1")
        restored = tt.BanTable.from_dict(
            self.table.to_dict(),
            window_hours=1.0,
            max_violations=3,
            duration_hours=12.0,
            clock=lambda: 1000.0,
        )
        self.assertTrue(restored.is_banned("qq:1"))

    def test_from_dict_drops_expired(self):
        # now=10000；ban 到 500 已过期；violation 在 100（9000 秒前）超出 1 小时窗口
        data = {"bans": {"qq:1": 500.0}, "violations": {"qq:2": [100.0]}}
        restored = tt.BanTable.from_dict(
            data,
            window_hours=1.0,
            max_violations=3,
            duration_hours=12.0,
            clock=lambda: 10000.0,
        )
        self.assertEqual(restored.bans, {})
        self.assertEqual(restored.violations, {})

    def test_from_dict_keeps_fresh(self):
        data = {"bans": {"qq:1": 2000.0}, "violations": {"qq:2": [950.0]}}
        restored = tt.BanTable.from_dict(
            data,
            window_hours=1.0,
            max_violations=3,
            duration_hours=12.0,
            clock=lambda: 1000.0,
        )
        self.assertIn("qq:1", restored.bans)
        self.assertIn("qq:2", restored.violations)

    def test_from_dict_garbage(self):
        for value in (None, [], "x", {"bans": "bad", "violations": []}):
            with self.subTest(value=value):
                restored = tt.BanTable.from_dict(value, clock=lambda: 1000.0)
                self.assertEqual(restored.bans, {})
                self.assertEqual(restored.violations, {})

    def test_from_dict_bad_stamps(self):
        restored = tt.BanTable.from_dict(
            {"violations": {"qq:1": ["x", None, 999.0]}, "bans": {"qq:2": "x"}},
            window_hours=1.0,
            clock=lambda: 1000.0,
        )
        self.assertEqual(len(restored.violations["qq:1"]), 1)
        self.assertEqual(restored.bans, {})

    def test_file_roundtrip(self):
        for _ in range(3):
            self.table.record_violation("qq:1")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "ban_state.json"
            self.assertTrue(self.table.save(path))
            loaded = tt.BanTable(clock=lambda: 1000.0)
            self.assertTrue(loaded.load(path))
            self.assertTrue(loaded.is_banned("qq:1"))

    def test_load_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(self.table.load(Path(tmp) / "nope.json"))

    def test_load_bad_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ban.json"
            path.write_bytes(b"not json")
            self.assertFalse(self.table.load(path))


class SenderKeyTest(unittest.TestCase):
    def test_normal(self):
        self.assertEqual(tt.sender_key("qq", "42"), "qq:42")

    def test_missing_platform(self):
        self.assertEqual(tt.sender_key("", "42"), "unknown:42")

    def test_missing_uid(self):
        self.assertEqual(tt.sender_key("qq", ""), "")

    def test_strips(self):
        self.assertEqual(tt.sender_key(" qq ", " 42 "), "qq:42")


class BanListRenderTest(unittest.TestCase):
    def test_empty(self):
        self.assertIn("没有被封禁", tt.render_ban_list([]))

    def test_entries(self):
        text = tt.render_ban_list([("qq:1", 12.0)])
        self.assertIn("qq:1", text)
        self.assertIn("12 小时", text)


class HookTest(unittest.TestCase):
    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(tt)
        self.plugin = self.shell.instance
        self.plugin.ban = tt.BanTable(clock=lambda: 1000.0)

    def tearDown(self) -> None:
        platform_api.reset_client()

    def _call(self, payload: dict):
        coro = plugin_api.invoke(
            self.plugin.enforce_ban, HookCtx("on_turn_begin", payload)
        )
        return plugin_api.run_sync(coro)

    def _ban(self, key: str = "qq:42") -> None:
        for _ in range(3):
            self.plugin.ban.record_violation(key)

    def test_not_banned_continues(self):
        outcome = self._call({"user_text": "hi", "ident": {"platform": "qq", "sender_id": "42"}})
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_banned_blocks_with_reason(self):
        self._ban()
        outcome = self._call({"user_text": "hi", "ident": {"platform": "qq", "sender_id": "42"}})
        self.assertIsInstance(outcome, plugin_api.Blocked)
        self.assertIn("12", outcome.reason)
        self.assertIn("封禁", outcome.reason)

    def test_banned_reason_is_not_silent(self):
        """用户有权知道自己在被封禁 —— 不能用 silent。

        宿主的 `Blocked` 在协议 v4 起有 `silent` 字段；本插件必须显式按到
        `False`，这样缺省值怎么变都不会静默。
        """
        self._ban()
        outcome = self._call({"ident": {"platform": "qq", "sender_id": "42"}})
        self.assertFalse(getattr(outcome, "silent", False))
        self.assertEqual(outcome.to_json().get("silent", False), False)

    def test_blocked_helper_returns_reason(self):
        outcome = tt.blocked_with_reason("被封了")
        self.assertEqual(outcome.reason, "被封了")
        self.assertFalse(getattr(outcome, "silent", False))

    def test_admin_exempt(self):
        self._ban()
        self.plugin.ban_exempt_admins = True
        outcome = self._call(
            {"ident": {"platform": "qq", "sender_id": "42"}, "is_admin": True}
        )
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_admin_not_exempt_when_disabled(self):
        self._ban()
        self.plugin.ban_exempt_admins = False
        outcome = self._call(
            {"ident": {"platform": "qq", "sender_id": "42"}, "is_admin": True}
        )
        self.assertIsInstance(outcome, plugin_api.Blocked)

    def test_missing_ident_continues(self):
        self._ban()
        self.assertIsInstance(self._call({"user_text": "hi"}), plugin_api.Continue)

    def test_missing_sender_continues(self):
        self._ban()
        outcome = self._call({"ident": {"platform": "qq"}})
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_other_user_not_affected(self):
        self._ban("qq:1")
        outcome = self._call({"ident": {"platform": "qq", "sender_id": "2"}})
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_hook_registered_with_high_priority(self):
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            record = plugin_api.PluginRecord(
                plugin_id=tt.PLUGIN_ID,
                capabilities=frozenset({plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS}),
                cls=tt.TattlePlugin,
            )
            registry.declare(record)
            plugin_api._scan_members(registry, record, tt.TattlePlugin)
        hooks = registry.hooks_for("on_turn_begin")
        self.assertEqual(len(hooks), 1)
        self.assertEqual(hooks[0].priority, 10000)


class PluginTest(unittest.TestCase):
    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(tt)
        self.plugin = self.shell.instance
        self.plugin.ban = tt.BanTable(clock=lambda: 1000.0)
        self.plugin.template = tt.DEFAULT_TEMPLATE
        self.plugin.receivers = ["900", "901"]
        self.plugin.evidence_enabled = True
        self.plugin.evidence_count = 5
        self.client = sup.RecordingClient(
            supported=("session.context", "message.send_text"),
            results={
                "session.context": sup.qq_context(sender_id="42"),
                "message.send_text": {"message_id": "m1"},
            },
        )
        self._platform = sup.fake_platform(self.client)
        self._platform.__enter__()

    def tearDown(self) -> None:
        self._platform.__exit__(None, None, None)
        platform_api.reset_client()

    def test_tools_registered(self):
        for expected in (
            "complain_to_receivers",
            "tattle_bans",
            "tattle_unban",
            "tattle_ban_status",
            "tattle_render",
            "tattle_capabilities",
        ):
            self.assertIn(expected, self.shell.tool_names())

    def test_complain_sends_to_all_receivers(self):
        result = self.shell.call("complain_to_receivers", {"content": "他骂人"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["sent"], ["900", "901"])
        self.assertEqual(self.client.count("message.send_text"), 2)
        params = self.client.params_of("message.send_text")[0]
        self.assertEqual(params["chat_id"], "aiocqhttp:FriendMessage:900")
        self.assertIn("他骂人", params["text"])

    def test_complain_requires_content(self):
        result = self.shell.call("complain_to_receivers", {"content": "  "})
        self.assertFalse(result["ok"])
        self.assertIn("content", result["error"])

    def test_complain_without_receivers(self):
        self.plugin.receivers = []
        result = self.shell.call("complain_to_receivers", {"content": "x"})
        self.assertFalse(result["ok"])
        self.assertIn("receiver_uids", result["error"])

    def test_complain_overrides_receivers(self):
        result = self.shell.call(
            "complain_to_receivers", {"content": "x", "receiver_uids": ["777"]}
        )
        self.assertEqual(result["sent"], ["777"])

    def test_complain_includes_evidence(self):
        result = self.shell.call(
            "complain_to_receivers",
            {
                "content": "x",
                "evidence": [entry("1", "第一条"), entry("2", "第二条")],
            },
        )
        self.assertEqual(result["evidence_count"], 2)
        self.assertIn("最近 2 条消息", result["text"])
        self.assertIn("qq.send_forward_card", result["missing"])

    def test_complain_notes_missing_history(self):
        result = self.shell.call("complain_to_receivers", {"content": "x"})
        self.assertIn("qq.get_group_msg_history", result["missing"])
        self.assertEqual(result["evidence_count"], 0)

    def test_complain_evidence_disabled(self):
        self.plugin.evidence_enabled = False
        result = self.shell.call(
            "complain_to_receivers", {"content": "x", "evidence": [entry("1", "a")]}
        )
        self.assertEqual(result["evidence_count"], 0)
        self.assertNotIn("qq.get_group_msg_history", result["missing"])

    def test_complain_triggers_ban_after_threshold(self):
        for _ in range(3):
            result = self.shell.call("complain_to_receivers", {"content": "x"})
        self.assertEqual(result["banned_hours"], 12.0)
        self.assertIn("封禁", result["ban_note"])

    def test_complain_partial_failure(self):
        clients = sup.RecordingClient(
            supported=("session.context", "message.send_text"),
            results={"session.context": sup.qq_context()},
        )

        call_count = {"n": 0}

        def flaky(**params):
            call_count["n"] += 1
            if call_count["n"] == 2:
                raise RuntimeError("第二个接收人挂了")
            return {"message_id": "ok"}

        clients.results["message.send_text"] = flaky
        with sup.fake_platform(clients):
            result = self.shell.call("complain_to_receivers", {"content": "x"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["sent"], ["900"])
        self.assertEqual(len(result["failed"]), 1)
        self.assertIn("1 个失败", result["summary"])

    def test_complain_raises_without_platform(self):
        platform_api.reset_client()
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            self.shell.call("complain_to_receivers", {"content": "x"})
        self.assertEqual(ctx.exception.action, "message.send_text")

    def test_bans_list_empty(self):
        result = self.shell.call("tattle_bans", {})
        self.assertEqual(result["count"], 0)
        self.assertIn("没有被封禁", result["text"])

    def test_bans_list_after_ban(self):
        for _ in range(3):
            self.plugin.ban.record_violation("qq:42")
        result = self.shell.call("tattle_bans", {})
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["entries"][0]["key"], "qq:42")

    def test_unban(self):
        for _ in range(3):
            self.plugin.ban.record_violation("qq:42")
        result = self.shell.call("tattle_unban", {"uid": "42"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["removed"], ["qq:42"])
        self.assertFalse(self.plugin.ban.is_banned("qq:42"))

    def test_unban_missing(self):
        result = self.shell.call("tattle_unban", {"uid": "999"})
        self.assertFalse(result["ok"])

    def test_unban_requires_uid(self):
        result = self.shell.call("tattle_unban", {})
        self.assertFalse(result["ok"])

    def test_ban_status(self):
        self.plugin.ban.record_violation("qq:42")
        result = self.shell.call("tattle_ban_status", {"uid": "42", "platform": "qq"})
        self.assertTrue(result["ok"])
        self.assertFalse(result["banned"])
        self.assertEqual(result["violations"], 1)
        self.assertEqual(result["threshold"], 3)

    def test_ban_status_banned(self):
        for _ in range(3):
            self.plugin.ban.record_violation("qq:42")
        result = self.shell.call("tattle_ban_status", {"uid": "42", "platform": "qq"})
        self.assertTrue(result["banned"])
        self.assertEqual(result["remaining_hours"], 12.0)

    def test_render_only(self):
        result = self.shell.call(
            "tattle_render",
            {"content": "骂人", "accused": "甲", "evidence": [entry("1", "原话")]},
        )
        self.assertTrue(result["ok"])
        self.assertIn("被告状对象：甲", result["text"])
        self.assertIn("原话", result["text"])
        self.assertEqual(result["evidence_count"], 1)
        # 只渲染：不该发任何消息
        self.assertEqual(self.client.count("message.send_text"), 0)

    def test_render_requires_content(self):
        result = self.shell.call("tattle_render", {"content": ""})
        self.assertFalse(result["ok"])

    def test_capabilities(self):
        result = self.shell.call("tattle_capabilities", {})
        self.assertIn("message.send_text", result["required"])
        self.assertIn("qq.send_forward_card", result["unimplemented_actions"])
        self.assertEqual(result["receivers"], 2)


class ManifestTest(unittest.TestCase):
    def test_manifest_matches_code(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(tuple(data["requires_actions"]), tt.REQUIRED_ACTIONS)
        self.assertEqual(data["status"], "partial")

    def test_capabilities_declared(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertIn("hooks", data["capabilities"])
        self.assertIn("tools", data["capabilities"])

    def test_actions_in_catalog(self):
        for action in tt.REQUIRED_ACTIONS:
            with self.subTest(action=action):
                platform_api.spec(action)

    def test_missing_actions_absent_from_catalog(self):
        for action in tt.MISSING_ACTIONS:
            with self.subTest(action=action):
                self.assertNotIn(action, platform_api.CATALOG)


if __name__ == "__main__":
    unittest.main()
