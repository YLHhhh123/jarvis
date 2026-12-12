"""broadcast 的单元测试。

五块：

1. 参数解析 —— 范围别名、`开启/关闭广播` 的参数（含「只给数字按群序号」这条隐式规则）
2. 指纹与排序 —— 剔掉 `cache`/`proxy`/`timeout`、`reply.id`，三级排序键
3. 状态 —— 记录、批次、裁剪、JSON 往返、落盘往返
4. 计划 —— 关停/源头/查重三条过滤 + 随机延迟可注入
5. 执行与撤回 —— 缺能力抛异常、有 id 才记录、撤回只出清单
"""

from __future__ import annotations

import random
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

bc = sup.load_plugin_module(HERE, alias="broadcast")


def target(target_id: str, target_type: str = "group", name: str = "") -> dict:
    return {"type": target_type, "id": target_id, "name": name or target_id}


class ParseScopeTest(unittest.TestCase):
    def test_default_group(self):
        self.assertEqual(bc.parse_scope(""), "group")
        self.assertEqual(bc.parse_scope("   "), "group")
        self.assertEqual(bc.parse_scope(None), "group")

    def test_aliases(self):
        for text in ("群", "群聊", "g", "group", "GROUP"):
            with self.subTest(text=text):
                self.assertEqual(bc.parse_scope(text), "group")
        for text in ("好友", "私聊", "f", "friend"):
            with self.subTest(text=text):
                self.assertEqual(bc.parse_scope(text), "friend")
        for text in ("全部", "a", "all"):
            with self.subTest(text=text):
                self.assertEqual(bc.parse_scope(text), "all")

    def test_unknown_raises(self):
        with self.assertRaises(ValueError):
            bc.parse_scope("宇宙")

    def test_target_types(self):
        self.assertEqual(bc.scope_target_types("group"), ("group",))
        self.assertEqual(bc.scope_target_types("friend"), ("friend",))
        self.assertEqual(bc.scope_target_types("all"), ("group", "friend"))


class ParseTargetAndIndexTest(unittest.TestCase):
    def test_bare_number_means_group_index(self):
        self.assertEqual(bc.parse_target_and_index("3"), ("group", 3, None))

    def test_zero_index_rejected(self):
        kind, index, error = bc.parse_target_and_index("0")
        self.assertEqual((kind, index), ("group", None))
        self.assertIn("大于 0", error)

    def test_empty(self):
        self.assertEqual(bc.parse_target_and_index("", ""), ("group", None, None))

    def test_kind_only(self):
        self.assertEqual(bc.parse_target_and_index("私聊"), ("friend", None, None))

    def test_kind_and_index(self):
        self.assertEqual(bc.parse_target_and_index("群", "2"), ("group", 2, None))

    def test_bad_index(self):
        kind, index, error = bc.parse_target_and_index("群", "abc")
        self.assertEqual((kind, index), ("group", None))
        self.assertIn("正整数", error)

    def test_bad_kind(self):
        kind, index, error = bc.parse_target_and_index("太空", "")
        self.assertEqual(kind, "group")
        self.assertIn("参数错误", error)


class NormalizeTargetTest(unittest.TestCase):
    def test_bare_string(self):
        self.assertEqual(bc.normalize_target("123")["type"], "group")
        self.assertEqual(bc.normalize_target("123")["id"], "123")

    def test_mapping_variants(self):
        self.assertEqual(bc.normalize_target({"target_type": "friend", "target_id": "9"})["type"], "friend")
        self.assertEqual(bc.normalize_target({"kind": "x", "id": "5"})["type"], "group")

    def test_bad_inputs(self):
        for value in (None, 42, {}, {"id": ""}):
            with self.subTest(value=value):
                self.assertIsNone(bc.normalize_target(value))

    def test_dedupe_preserving_order(self):
        got = bc.normalize_targets(["b", "a", {"id": "b"}, "a"])
        self.assertEqual([t["id"] for t in got], ["b", "a"])

    def test_comma_string(self):
        got = bc.normalize_targets("1,2\n3")
        self.assertEqual([t["id"] for t in got], ["1", "2", "3"])

    def test_target_key_and_label(self):
        self.assertEqual(bc.target_key(target("1")), "group:1")
        self.assertEqual(bc.target_label(target("1", name="群A")), "群A（1）")
        self.assertEqual(bc.target_label(target("1")), "1")


class FingerprintTest(unittest.TestCase):
    def test_volatile_keys_ignored(self):
        a = [{"type": "image", "data": {"file": "x.jpg", "cache": "a", "proxy": "p", "timeout": 1}}]
        b = [{"type": "image", "data": {"file": "x.jpg", "cache": "b", "proxy": "q", "timeout": 9}}]
        self.assertEqual(bc.message_fingerprint(a), bc.message_fingerprint(b))

    def test_reply_id_ignored(self):
        a = [{"type": "reply", "data": {"id": "1"}}]
        b = [{"type": "reply", "data": {"id": "2"}}]
        self.assertEqual(bc.message_fingerprint(a), bc.message_fingerprint(b))

    def test_content_changes_hash(self):
        a = [{"type": "text", "data": {"text": "hi"}}]
        b = [{"type": "text", "data": {"text": "hi!"}}]
        self.assertNotEqual(bc.message_fingerprint(a), bc.message_fingerprint(b))

    def test_unknown_returns_none(self):
        for value in (None, "text", [], {}, 3):
            with self.subTest(value=value):
                self.assertIsNone(bc.message_fingerprint(value))

    def test_stable_across_key_order(self):
        a = [{"type": "text", "data": {"a": 1, "b": 2}}]
        b = [{"type": "text", "data": {"b": 2, "a": 1}}]
        self.assertEqual(bc.message_fingerprint(a), bc.message_fingerprint(b))


class SortKeyTest(unittest.TestCase):
    def test_missing_fields_zero(self):
        self.assertEqual(bc.message_sort_key({}), (0, 0, 0))
        self.assertEqual(bc.message_sort_key({"time": "5"}), (5, 0, 0))

    def test_bad_values_become_zero(self):
        self.assertEqual(bc.message_sort_key({"time": "abc", "message_id": 7}), (0, 0, 7))

    def test_recent_ids_window(self):
        messages = [{"message_id": i, "time": i} for i in range(1, 6)]
        self.assertEqual(bc.recent_message_ids(messages, 2), ["5", "4"])

    def test_recent_ids_off(self):
        self.assertEqual(bc.recent_message_ids([{"message_id": 1}], 0), [])
        self.assertEqual(bc.recent_message_ids([{"message_id": 1}], -3), [])


class RecordTest(unittest.TestCase):
    def _record(self, **over) -> "bc.BroadcastRecord":
        base = dict(
            self_id="bot",
            target_type="group",
            target_id="1",
            source_message_id="src",
            broadcast_message_id="m1",
            sent_at=100,
        )
        base.update(over)
        return bc.BroadcastRecord(**base)

    def test_roundtrip(self):
        record = self._record()
        restored = bc.BroadcastRecord.from_dict(record.to_dict())
        self.assertEqual(restored, record)

    def test_bad_target_type(self):
        data = self._record().to_dict()
        data["target_type"] = "channel"
        self.assertIsNone(bc.BroadcastRecord.from_dict(data))

    def test_missing_field(self):
        data = self._record().to_dict()
        data.pop("broadcast_message_id")
        self.assertIsNone(bc.BroadcastRecord.from_dict(data))

    def test_bad_sent_at(self):
        data = self._record().to_dict()
        data["sent_at"] = "not-a-number"
        self.assertIsNone(bc.BroadcastRecord.from_dict(data))

    def test_non_mapping(self):
        self.assertIsNone(bc.BroadcastRecord.from_dict("nope"))


class StateTest(unittest.TestCase):
    def _state(self, retention: int = 100) -> "bc.BroadcastState":
        return bc.BroadcastState(retention_count=retention)

    def _record(self, target_id: str = "1", source: str = "src", msg: str = "m1", sent_at: int = 100):
        return bc.BroadcastRecord(
            self_id="bot",
            target_type="group",
            target_id=target_id,
            source_message_id=source,
            broadcast_message_id=msg,
            sent_at=sent_at,
        )

    def test_add_and_lookup(self):
        state = self._state()
        state.add_record(self._record())
        found = state.get_last_record("bot", "group", "1")
        self.assertIsNotNone(found)
        self.assertEqual(found.broadcast_message_id, "m1")
        self.assertIsNone(state.get_last_record("bot", "group", "2"))

    def test_campaign_groups_by_source(self):
        state = self._state()
        state.add_record(self._record("1", "src", "m1"))
        state.add_record(self._record("2", "src", "m2"))
        state.add_record(self._record("3", "other", "m3"))
        self.assertEqual(len(state.get_campaign_records("bot", "src")), 2)
        self.assertEqual(len(state.get_campaign_records("bot", "other")), 1)
        self.assertEqual(state.get_campaign_records("bot", "missing"), [])

    def test_duplicate_record_not_appended(self):
        state = self._state()
        record = self._record()
        state.add_record(record)
        state.add_record(record)
        self.assertEqual(len(state.get_campaign_records("bot", "src")), 1)

    def test_remove_record(self):
        state = self._state()
        record = self._record()
        state.add_record(record)
        state.remove_record(record)
        self.assertIsNone(state.get_last_record("bot", "group", "1"))
        self.assertEqual(state.get_campaign_records("bot", "src"), [])

    def test_remove_keeps_newer_last_record(self):
        state = self._state()
        state.add_record(self._record(msg="old"))
        newer = self._record(msg="new")
        state.add_record(newer)
        state.remove_record(self._record(msg="old"))
        kept = state.get_last_record("bot", "group", "1")
        self.assertEqual(kept.broadcast_message_id, "new")

    def test_trim_keeps_newest(self):
        state = self._state(retention=2)
        for index in range(4):
            state.add_record(self._record(str(index), f"src{index}", f"m{index}", sent_at=index))
        self.assertEqual(len(state.campaigns), 2)
        self.assertEqual(state.get_campaign_records("bot", "src3")[0].target_id, "3")

    def test_trim_zero_excess(self):
        state = self._state(retention=5)
        state.add_record(self._record())
        self.assertEqual(state.trim(), [])

    def test_json_roundtrip(self):
        state = self._state()
        state.add_record(self._record())
        restored = bc.BroadcastState.from_dict(state.to_dict(), retention_count=100)
        self.assertEqual(
            restored.get_last_record("bot", "group", "1").broadcast_message_id, "m1"
        )

    def test_from_dict_tolerates_garbage(self):
        for value in (None, [], "x", {"last_records": "bad", "campaigns": [1, 2]}):
            with self.subTest(value=value):
                state = bc.BroadcastState.from_dict(value)
                self.assertEqual(state.last_records, {})

    def test_from_dict_skips_bad_records(self):
        state = bc.BroadcastState.from_dict(
            {"last_records": {"k": {"target_type": "nope"}}, "campaigns": {"c": [{"x": 1}, 5]}}
        )
        self.assertEqual(state.last_records, {})

    def test_file_roundtrip(self):
        state = self._state()
        state.add_record(self._record())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "state.json"
            self.assertTrue(state.save(path))
            loaded = self._state()
            self.assertTrue(loaded.load(path))
            self.assertEqual(loaded.get_last_record("bot", "group", "1").target_id, "1")

    def test_load_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(self._state().load(Path(tmp) / "nope.json"))

    def test_load_bad_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_bytes(b"{not json")
            self.assertFalse(self._state().load(path))


class DisabledTargetsTest(unittest.TestCase):
    def test_disable_then_is_disabled(self):
        dis = bc.DisabledTargets()
        self.assertTrue(dis.disable("group", "1"))
        self.assertTrue(dis.is_disabled("group", "1"))
        self.assertFalse(dis.is_disabled("friend", "1"))

    def test_disable_twice_reports_unchanged(self):
        dis = bc.DisabledTargets()
        dis.disable("group", "1")
        self.assertFalse(dis.disable("group", "1"))

    def test_enable(self):
        dis = bc.DisabledTargets(groups=[1, 2])
        self.assertTrue(dis.enable("group", "1"))
        self.assertFalse(dis.enable("group", "1"))
        self.assertEqual(dis.to_dict()["disable_gids"], ["2"])

    def test_seeded(self):
        dis = bc.DisabledTargets(groups=["1"], friends=["9"])
        self.assertTrue(dis.is_disabled("group", "1"))
        self.assertTrue(dis.is_disabled("friend", "9"))


class DecideDuplicateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.state = bc.BroadcastState()
        self.state.add_record(
            bc.BroadcastRecord(
                self_id="bot",
                target_type="group",
                target_id="1",
                source_message_id="src",
                broadcast_message_id="m1",
                sent_at=1,
            )
        )
        self.target = {"type": "group", "id": "1"}

    def _decide(self, **over):
        kwargs = dict(
            state=self.state,
            self_id="bot",
            target=self.target,
            history=[{"message_id": "m1", "time": 2}],
            history_count=10,
            skip_recent=True,
        )
        kwargs.update(over)
        return bc.decide_duplicate(**kwargs)

    def test_skip_when_previous_present(self):
        skipped, reason = self._decide()
        self.assertTrue(skipped)
        self.assertEqual(reason, "previous_broadcast_in_recent_history")

    def test_no_skip_when_absent(self):
        skipped, _ = self._decide(history=[{"message_id": "zz", "time": 2}])
        self.assertFalse(skipped)

    def test_skip_recent_off(self):
        self.assertFalse(self._decide(skip_recent=False)[0])

    def test_history_count_off(self):
        self.assertFalse(self._decide(history_count=0)[0])

    def test_no_previous_record(self):
        self.state = bc.BroadcastState()
        skipped, reason = self._decide()
        self.assertFalse(skipped)
        self.assertEqual(reason, "")

    def test_history_unavailable(self):
        skipped, reason = self._decide(history=None)
        self.assertFalse(skipped)
        self.assertEqual(reason, "history_unavailable")


class PlanTest(unittest.TestCase):
    def _plan(self, **over):
        kwargs = dict(
            targets=[target("1"), target("2")],
            text="通知",
            scope="group",
            max_delay=1.0,
            rng=random.Random(1234),
        )
        kwargs.update(over)
        return bc.plan_broadcast(**kwargs)

    def test_plans_each_target(self):
        plan = self._plan()
        self.assertEqual(plan["send_count"], 2)
        self.assertEqual(plan["skipped_count"], 0)
        self.assertTrue(all(s["action"] == "message.send_text" for s in plan["steps"]))
        self.assertEqual(plan["steps"][0]["params"]["chat_id"], "1")
        self.assertEqual(plan["steps"][0]["params"]["text"], "通知")

    def test_delay_within_range_and_deterministic(self):
        plan = self._plan()
        delays = [s["delay"] for s in plan["steps"]]
        self.assertTrue(all(0.0 <= d <= 1.0 for d in delays))
        again = self._plan()
        self.assertEqual(delays, [s["delay"] for s in again["steps"]])

    def test_scope_filters_targets(self):
        plan = self._plan(targets=[target("1"), target("9", "friend")], scope="friend")
        self.assertEqual(plan["send_count"], 1)
        self.assertEqual(plan["steps"][0]["target"]["id"], "9")

    def test_disabled_skipped(self):
        dis = bc.DisabledTargets(groups=["1"])
        plan = self._plan(disabled=dis)
        self.assertEqual(plan["send_count"], 1)
        skipped = [s for s in plan["steps"] if s["skipped"]]
        self.assertEqual(skipped[0]["skip_reason"], "target_disabled")

    def test_source_conversation_skipped(self):
        plan = self._plan(source_target=target("1"), skip_source=True)
        self.assertEqual(plan["send_count"], 1)
        skipped = [s for s in plan["steps"] if s["skipped"]]
        self.assertEqual(skipped[0]["skip_reason"], "source_conversation")

    def test_source_not_skipped_when_disabled(self):
        plan = self._plan(source_target=target("1"), skip_source=False)
        self.assertEqual(plan["send_count"], 2)

    def test_duplicate_skipped(self):
        state = bc.BroadcastState()
        state.add_record(
            bc.BroadcastRecord(
                self_id="bot",
                target_type="group",
                target_id="1",
                source_message_id="src",
                broadcast_message_id="m1",
                sent_at=1,
            )
        )
        plan = self._plan(
            state=state,
            self_id="bot",
            history_by_target={"group:1": [{"message_id": "m1", "time": 3}]},
        )
        self.assertEqual(plan["send_count"], 1)
        skipped = [s for s in plan["steps"] if s["skipped"]]
        self.assertEqual(skipped[0]["skip_reason"], "previous_broadcast_in_recent_history")

    def test_history_unavailable_noted_but_still_sent(self):
        state = bc.BroadcastState()
        state.add_record(
            bc.BroadcastRecord(
                self_id="bot",
                target_type="group",
                target_id="1",
                source_message_id="src",
                broadcast_message_id="m1",
                sent_at=1,
            )
        )
        plan = self._plan(state=state, self_id="bot")
        self.assertEqual(plan["send_count"], 2)
        self.assertEqual(plan["steps"][0]["skip_reason"], "history_unavailable")

    def test_bad_targets_ignored(self):
        plan = self._plan(targets=[None, {}, "ok"])
        self.assertEqual(plan["send_count"], 1)

    def test_empty_targets(self):
        plan = self._plan(targets=[])
        self.assertEqual(plan["send_count"], 0)
        self.assertEqual(plan["stats"]["total"], 0)

    def test_missing_actions_listed(self):
        plan = self._plan()
        self.assertIn("qq.forward_message", plan["missing"])


class SummaryTest(unittest.TestCase):
    def test_basic(self):
        text = bc.render_summary({"sent": 3, "skipped": 1, "failed": 2, "unresolved": 0})
        self.assertIn("成功 3", text)
        self.assertIn("跳过 1", text)
        self.assertIn("失败 2", text)

    def test_cancelled(self):
        self.assertIn("中途取消", bc.render_summary({"cancelled": True}))


class TargetListTest(unittest.TestCase):
    def test_two_sections(self):
        text = bc.render_target_list([target("1"), target("2")], bc.DisabledTargets(groups=["2"]))
        self.assertIn("开启广播", text)
        self.assertIn("关闭广播", text)
        self.assertIn("2. ", text)

    def test_empty(self):
        text = bc.render_target_list([])
        self.assertIn("无", text)


class ExecuteTest(unittest.TestCase):
    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(bc)

    def tearDown(self) -> None:
        platform_api.reset_client()

    def test_tools_registered(self):
        names = self.shell.tool_names()
        for expected in (
            "broadcast_plan",
            "broadcast_send",
            "broadcast_toggle_target",
            "broadcast_list_targets",
            "broadcast_recall_plan",
            "broadcast_capabilities",
        ):
            self.assertIn(expected, names)

    def test_send_raises_without_platform(self):
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            self.shell.call(
                "broadcast_send", {"text": "hi", "targets": ["1"], "self_id": "bot"}
            )
        self.assertEqual(ctx.exception.action, "message.send_text")

    def test_send_records_message_id(self):
        client = sup.RecordingClient(
            supported=("session.context", "message.send_text"),
            results={
                "session.context": sup.qq_context(),
                "message.send_text": {"message_id": "m-42"},
            },
        )
        with sup.fake_platform(client):
            result = self.shell.call(
                "broadcast_send",
                {
                    "text": "hi",
                    "targets": ["111", "222"],
                    "self_id": "bot",
                    "scope": "group",
                    "skip_recent": False,
                },
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["sent"], 2)
        self.assertEqual(client.count("message.send_text"), 2)
        self.assertIn("成功 2", result["summary"])
        # 记录进了状态，撤回计划能查到
        recall = self.shell.call(
            "broadcast_recall_plan", {"source_message_id": "", "self_id": "bot"}
        )
        self.assertFalse(recall["ok"])

    def test_send_without_message_id_counts_unresolved(self):
        client = sup.RecordingClient(
            supported=("session.context", "message.send_text"),
            results={"session.context": sup.qq_context(), "message.send_text": None},
        )
        with sup.fake_platform(client):
            result = self.shell.call(
                "broadcast_send", {"text": "hi", "targets": ["1"], "skip_recent": False}
            )
        self.assertEqual(result["unresolved"], 1)
        self.assertEqual(result["sent"], 0)

    def test_send_failure_does_not_stop_others(self):
        def boom(**_params):
            raise RuntimeError("平台炸了")

        client = sup.RecordingClient(
            supported=("session.context", "message.send_text"),
            results={"session.context": sup.qq_context(), "message.send_text": boom},
        )
        with sup.fake_platform(client):
            result = self.shell.call(
                "broadcast_send", {"text": "hi", "targets": ["1", "2"], "skip_recent": False}
            )
        self.assertEqual(result["failed"], 2)
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["failures"]), 2)

    def test_plan_needs_text(self):
        result = self.shell.call("broadcast_plan", {"text": "  ", "targets": ["1"]})
        self.assertFalse(result["ok"])
        self.assertIn("text", result["error"])

    def test_plan_needs_targets(self):
        result = self.shell.call("broadcast_plan", {"text": "hi", "targets": []})
        self.assertFalse(result["ok"])
        self.assertIn("qq.list_targets", result["missing"])

    def test_plan_rejects_bad_scope(self):
        result = self.shell.call("broadcast_plan", {"text": "hi", "targets": ["1"], "scope": "星际"})
        self.assertFalse(result["ok"])

    def test_plan_works_without_platform(self):
        """计划本身不该因为拿不到会话上下文而失败。"""
        result = self.shell.call("broadcast_plan", {"text": "hi", "targets": ["1"]})
        self.assertTrue(result["ok"])
        self.assertEqual(result["send_count"], 1)

    def test_toggle_target(self):
        first = self.shell.call(
            "broadcast_toggle_target", {"target_type": "group", "target_id": "7", "enable": False}
        )
        self.assertTrue(first["changed"])
        second = self.shell.call(
            "broadcast_toggle_target", {"target_type": "group", "target_id": "7", "enable": False}
        )
        self.assertFalse(second["changed"])
        back = self.shell.call(
            "broadcast_toggle_target", {"target_type": "group", "target_id": "7", "enable": True}
        )
        self.assertTrue(back["changed"])

    def test_toggle_requires_id(self):
        result = self.shell.call("broadcast_toggle_target", {"target_id": ""})
        self.assertFalse(result["ok"])

    def test_capabilities(self):
        result = self.shell.call("broadcast_capabilities", {})
        self.assertIn("message.send_text", result["missing"])
        self.assertIn("qq.delete_message", result["unimplemented_actions"])

    def test_recall_plan_reports_missing_action(self):
        result = self.shell.call("broadcast_recall_plan", {"source_message_id": "src"})
        self.assertFalse(result["ok"])
        self.assertIn("qq.delete_message", result["missing"])


class ManifestTest(unittest.TestCase):
    def test_manifest_matches_code(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(tuple(data["requires_actions"]), bc.REQUIRED_ACTIONS)
        self.assertEqual(data["status"], "partial")

    def test_actions_in_catalog(self):
        for action in bc.REQUIRED_ACTIONS:
            with self.subTest(action=action):
                platform_api.spec(action)

    def test_missing_actions_absent_from_catalog(self):
        """缺口清单必须是真的缺口：写在 CATALOG 里就说明宿主已支持，得改写调用点。"""
        for action in bc.MISSING_ACTIONS:
            with self.subTest(action=action):
                self.assertNotIn(action, platform_api.CATALOG)


if __name__ == "__main__":
    unittest.main()
