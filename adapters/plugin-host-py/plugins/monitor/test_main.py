"""``monitor`` 的测试。

重点：判定逻辑与状态持久化是真的（可测），平台动作是明确的缺口（也可测）。

跑法（在 ``adapters/plugin-host-py`` 下）::

    python -m unittest discover -s plugins -p "test_*.py" -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
import plugin_api  # noqa: E402


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------


class ExtractGroupIdsTests(unittest.TestCase):
    def test_single(self) -> None:
        self.assertEqual(plugin_main.extract_group_ids("监听 123456"), [123456])

    def test_multiple(self) -> None:
        self.assertEqual(
            plugin_main.extract_group_ids("123456 和 789012"), [123456, 789012]
        )

    def test_too_short_ignored(self) -> None:
        """5 位数字不是群号。"""
        self.assertEqual(plugin_main.extract_group_ids("12345"), [])

    def test_long_run_takes_first_ten_digits(self) -> None:
        """已知行为（原实现同样如此）：``\\d{6,10}`` 会从更长的数字串里截前 10 位。

        用 ``\\b`` 包起来能避免，但那会改变原插件的行为 —— 而原插件正是靠这个
        宽松匹配从「群 123456 的消息」这类文本里抠号。如实保留。
        """
        self.assertEqual(plugin_main.extract_group_ids("12345678901"), [1234567890])

    def test_empty(self) -> None:
        self.assertEqual(plugin_main.extract_group_ids(""), [])
        self.assertEqual(plugin_main.extract_group_ids(None), [])  # type: ignore[arg-type]

    def test_ten_digits_accepted(self) -> None:
        self.assertEqual(plugin_main.extract_group_ids("1234567890"), [1234567890])


class QuoteTests(unittest.TestCase):
    def test_reply_segment(self) -> None:
        self.assertTrue(plugin_main.has_quote([{"type": "reply", "id": "1"}]))

    def test_quote_alias(self) -> None:
        """有些适配器把引用段叫 quote。"""
        self.assertTrue(plugin_main.has_quote([{"type": "quote"}]))

    def test_text_only(self) -> None:
        self.assertFalse(plugin_main.has_quote([{"type": "text", "data": {"text": "hi"}}]))

    def test_empty(self) -> None:
        self.assertFalse(plugin_main.has_quote([]))
        self.assertFalse(plugin_main.has_quote(None))

    def test_non_mapping_items_ignored(self) -> None:
        self.assertFalse(plugin_main.has_quote(["junk", 42]))


class ShouldForwardTests(unittest.TestCase):
    def test_normal_message_in_group(self) -> None:
        verdict = plugin_main.should_forward(text="你好", group_id="123456")
        self.assertTrue(verdict["forward"])

    def test_empty_text_rejected(self) -> None:
        self.assertEqual(
            plugin_main.should_forward(text="   ", group_id="123456")["reason"], "empty_text"
        )

    def test_private_chat_rejected(self) -> None:
        self.assertEqual(
            plugin_main.should_forward(text="hi", group_id="")["reason"], "not_in_group"
        )

    def test_quoted_message_rejected(self) -> None:
        """防循环：两个群互相监听时，带引用的转发会被对端再转回来。"""
        verdict = plugin_main.should_forward(
            text="hi", group_id="1", segments=[{"type": "reply"}]
        )
        self.assertFalse(verdict["forward"])
        self.assertEqual(verdict["reason"], "quoted")

    def test_quoted_allowed_when_not_skipping(self) -> None:
        verdict = plugin_main.should_forward(
            text="hi", group_id="1", segments=[{"type": "reply"}], skip_quoted=False
        )
        self.assertTrue(verdict["forward"])

    def test_rejection_order_text_before_group(self) -> None:
        """空文本 + 没群号 → 报 empty_text（与原实现的早退顺序一致）。"""
        self.assertEqual(
            plugin_main.should_forward(text="", group_id="")["reason"], "empty_text"
        )


class ForwardTextTests(unittest.TestCase):
    def test_format_matches_original(self) -> None:
        self.assertEqual(
            plugin_main.build_forward_text("123456", "老王", "你好"),
            "[来自群123456的老王]\n你好",
        )

    def test_empty_sender_uses_placeholder(self) -> None:
        self.assertIn("未知", plugin_main.build_forward_text("1", "", "x"))

    def test_truncate_bytes_respects_limit(self) -> None:
        text = plugin_main.truncate_bytes("中" * 1000, 300, "…")
        self.assertLessEqual(len(text.encode("utf-8")), 300)
        self.assertNotIn("\ufffd", text)


class ListenerTests(unittest.TestCase):
    def test_lists_sorted(self) -> None:
        monitors = {"200": "100", "300": "100", "400": "999"}
        self.assertEqual(plugin_main.listeners_for(monitors, "100"), ["200", "300"])

    def test_no_listener(self) -> None:
        self.assertEqual(plugin_main.listeners_for({"200": "100"}, "555"), [])

    def test_empty_target(self) -> None:
        self.assertEqual(plugin_main.listeners_for({"200": "100"}, ""), [])


class ForwardNodeTests(unittest.TestCase):
    def test_builds_onebot_shape(self) -> None:
        messages = [
            {
                "sender": {"user_id": 1, "nickname": "老王"},
                "message": [{"type": "text", "data": {"text": "hi"}}],
            }
        ]
        nodes = plugin_main.build_forward_nodes(messages)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0]["type"], "node")
        self.assertEqual(nodes[0]["data"]["uin"], "1")
        self.assertEqual(nodes[0]["data"]["name"], "老王")
        self.assertIsInstance(nodes[0]["data"]["content"], list)

    def test_filter_by_user(self) -> None:
        messages = [
            {"sender": {"user_id": 1, "nickname": "a"}, "message": []},
            {"sender": {"user_id": 2, "nickname": "b"}, "message": []},
        ]
        nodes = plugin_main.build_forward_nodes(messages, user_id=1)
        self.assertEqual(len(nodes), 1)

    def test_plain_text_content_fallback(self) -> None:
        messages = [{"sender": {"user_id": 1}, "message_str": "纯文本历史"}]
        nodes = plugin_main.build_forward_nodes(messages)
        self.assertEqual(nodes[0]["data"]["content"], "纯文本历史")

    def test_missing_sender_does_not_crash(self) -> None:
        nodes = plugin_main.build_forward_nodes([{"message": []}])
        self.assertEqual(nodes[0]["data"]["name"], "")

    def test_non_mapping_skipped(self) -> None:
        self.assertEqual(plugin_main.build_forward_nodes(["junk"]), [])


class GroupResolutionTests(unittest.TestCase):
    def test_quoted_text_wins(self) -> None:
        """引用了一条含群号的消息时，命令文本里可能没有群号 —— 必须优先用引用文本。"""
        self.assertEqual(
            plugin_main.groups_from_event_text("群 123456 的消息", "回复 你好"),
            [123456],
        )

    def test_command_text_fallback(self) -> None:
        self.assertEqual(
            plugin_main.groups_from_event_text("", "回复 789012 你好"), [789012]
        )

    def test_both_empty(self) -> None:
        self.assertEqual(plugin_main.groups_from_event_text("", ""), [])


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="monitor-")
        self.path = Path(self._tmp.name) / "monitors.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_set_and_reload(self) -> None:
        store = plugin_main.MonitorStore(self.path)
        store.set("111", "222")
        store.save()
        again = plugin_main.MonitorStore(self.path).load()
        self.assertEqual(again.monitors, {"111": "222"})

    def test_set_returns_replaced_target(self) -> None:
        store = plugin_main.MonitorStore(self.path)
        self.assertEqual(store.set("1", "2"), "")
        self.assertEqual(store.set("1", "3"), "2")

    def test_set_same_target_returns_empty(self) -> None:
        store = plugin_main.MonitorStore(self.path)
        store.set("1", "2")
        self.assertEqual(store.set("1", "2"), "")

    def test_remove(self) -> None:
        store = plugin_main.MonitorStore(self.path)
        store.set("1", "2")
        self.assertEqual(store.remove("1"), "2")
        self.assertEqual(store.remove("1"), "")

    def test_corrupt_degrades(self) -> None:
        self.path.write_bytes(b"{bad")
        store = plugin_main.MonitorStore(self.path).load()
        self.assertEqual(store.monitors, {})
        self.assertIn("读不出来", store.load_error)


# ---------------------------------------------------------------------------
# 插件入口
# ---------------------------------------------------------------------------


class PluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="monitor-plugin-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def make_plugin(self, **overrides) -> "plugin_main.MonitorPlugin":
        # ``MonitorPlugin.__init__`` 会 ``mkdir`` 出 ``<插件目录>/var``，
        # 构造完再改 ``var_dir`` 已经晚了一步 —— 仓库里已经多出一个空目录。
        # 所以构造前把 ``state_dir`` 通过环境变量指到临时目录
        # （``plugin_config.load_config`` 的 env 覆盖优先级最高）。
        with mock.patch.dict(
            os.environ, {"JARVIS_PLUGIN_MONITOR_STATE_DIR": str(self.root)}
        ):
            plugin = plugin_main.MonitorPlugin()
        plugin.var_dir = self.root
        plugin.store = plugin_main.MonitorStore(self.root / "monitors.json")
        plugin.cfg.update(overrides)
        return plugin

    def test_follow_and_list(self) -> None:
        plugin = self.make_plugin()
        result = plugin.tool_follow({"from_group": "111", "to_group": "222"})
        self.assertTrue(result["ok"])
        self.assertIn("开始监听", result["message"])

        listing = plugin.tool_list({})
        self.assertEqual(listing["count"], 1)
        self.assertEqual(listing["monitors"][0]["to_group"], "222")

    def test_follow_persists(self) -> None:
        plugin = self.make_plugin()
        plugin.tool_follow({"from_group": "111", "to_group": "222"})
        reloaded = plugin_main.MonitorStore(self.root / "monitors.json").load()
        self.assertEqual(reloaded.monitors, {"111": "222"})

    def test_follow_rejects_self_monitor(self) -> None:
        """自己监听自己会无限转发自己。"""
        result = self.make_plugin().tool_follow({"from_group": "111", "to_group": "111"})
        self.assertFalse(result["ok"])
        self.assertIn("自己", result["error"])

    def test_follow_rejects_missing_args(self) -> None:
        plugin = self.make_plugin()
        self.assertFalse(plugin.tool_follow({"from_group": "111"})["ok"])
        self.assertFalse(plugin.tool_follow({})["ok"])

    def test_follow_replaces_target(self) -> None:
        plugin = self.make_plugin()
        plugin.tool_follow({"from_group": "111", "to_group": "222"})
        result = plugin.tool_follow({"from_group": "111", "to_group": "333"})
        self.assertEqual(result["replaced"], "222")
        self.assertIn("改成", result["message"])

    def test_unfollow(self) -> None:
        plugin = self.make_plugin()
        plugin.tool_follow({"from_group": "111", "to_group": "222"})
        result = plugin.tool_unfollow({"from_group": "111"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["to_group"], "222")
        self.assertEqual(plugin.tool_list({})["count"], 0)

    def test_unfollow_when_not_monitoring(self) -> None:
        result = self.make_plugin().tool_unfollow({"from_group": "999"})
        self.assertFalse(result["ok"])
        self.assertIn("没有监听", result["error"])

    def test_decide_forwards_to_listeners(self) -> None:
        plugin = self.make_plugin()
        plugin.tool_follow({"from_group": "111", "to_group": "222"})
        result = plugin.tool_decide(
            {"text": "群里有人说话", "group_id": "222", "sender_name": "老王"}
        )
        self.assertTrue(result["forward"])
        self.assertEqual(result["targets"], ["111"])
        self.assertIn("[来自群222的老王]", result["texts"][0]["text"])
        self.assertIn("还没发", result["note"])

    def test_decide_no_listener(self) -> None:
        plugin = self.make_plugin()
        result = plugin.tool_decide({"text": "x", "group_id": "999"})
        self.assertFalse(result["forward"])
        self.assertEqual(result["reason"], "no_listener")

    def test_decide_rejects_quoted(self) -> None:
        plugin = self.make_plugin()
        plugin.tool_follow({"from_group": "111", "to_group": "222"})
        result = plugin.tool_decide(
            {"text": "x", "group_id": "222", "has_quote": True}
        )
        self.assertFalse(result["forward"])
        self.assertEqual(result["reason"], "quoted")

    def test_decide_truncates_long_text(self) -> None:
        plugin = self.make_plugin(max_text_bytes=300)
        plugin.tool_follow({"from_group": "111", "to_group": "222"})
        result = plugin.tool_decide({"text": "中" * 1000, "group_id": "222"})
        self.assertLessEqual(len(result["texts"][0]["text"].encode("utf-8")), 300)
        self.assertIn("截断", result["texts"][0]["text"])

    def test_extract_history_reports_gap(self) -> None:
        """没有平台能力时明说缺，不回空列表。"""
        result = self.make_plugin().tool_extract_history({"group_id": "123456"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "platform_unavailable")
        self.assertIn("get_group_msg_history", result["error"])

    def test_extract_history_needs_group_id(self) -> None:
        result = self.make_plugin().tool_extract_history({})
        self.assertFalse(result["ok"])
        self.assertIn("群号", result["error"])

    def test_platform_channel_send_raises(self) -> None:
        channel = plugin_main.PlatformChannel()
        self.assertFalse(channel.available)
        with self.assertRaises(plugin_main.PlatformUnavailable) as ctx:
            channel.send_group_text("123456", "hi")
        self.assertIn("发不出", str(ctx.exception))

    def test_platform_channel_forward_raises(self) -> None:
        channel = plugin_main.PlatformChannel()
        with self.assertRaises(plugin_main.PlatformUnavailable):
            channel.send_forward("123456", [{"type": "node"}])

    def test_capability_report_is_honest(self) -> None:
        report = self.make_plugin().tool_capability({})
        self.assertEqual(report["status"], "partial")
        self.assertFalse(report["channel_available"])
        joined = " ".join(report["missing"])
        for gap in ("发消息", "群历史", "合并转发", "stop_event", "权限"):
            self.assertIn(gap, joined)

    def test_hook_decides_but_always_continues(self) -> None:
        plugin = self.make_plugin()
        plugin.tool_follow({"from_group": "111", "to_group": "222"})

        class Ctx:
            payload = {"user_text": "消息", "group_id": "222", "sender_name": "老王"}

        outcome = plugin.on_turn_begin(Ctx())
        self.assertIsInstance(outcome, plugin_api.Continue)
        decision = plugin.tool_last_decision({})
        self.assertTrue(decision["decision"]["forward"])

    def test_hook_without_group_skips(self) -> None:
        plugin = self.make_plugin()

        class Ctx:
            payload = {"user_text": "消息"}

        self.assertIsInstance(plugin.on_turn_begin(Ctx()), plugin_api.Continue)
        self.assertIsNone(plugin.tool_last_decision({})["decision"])

    def test_hook_survives_failure(self) -> None:
        plugin = self.make_plugin()

        def boom(*_a, **_k):
            raise RuntimeError("炸")

        plugin.forward_decision = boom  # type: ignore[assignment]

        class Ctx:
            payload = {"user_text": "x", "group_id": "1"}

        self.assertIsInstance(plugin.on_turn_begin(Ctx()), plugin_api.Continue)


class DeclarationTests(unittest.TestCase):
    def test_tools_and_hook_registered(self) -> None:
        registry = plugin_api.default_registry()
        self.assertIn("monitor", registry.plugins)
        for name in (
            "monitor_follow",
            "monitor_unfollow",
            "monitor_list",
            "monitor_decide",
            "monitor_extract_history",
            "monitor_capability",
            "monitor_last_decision",
        ):
            self.assertIn(name, registry.tools)
        # 已有 promise-keeper 也挂 on_turn_begin，所以只断言这个插件在列表里
        records = registry.hooks_for("on_turn_begin")
        self.assertIn("monitor", {r.plugin_id for r in records})


if __name__ == "__main__":
    unittest.main()
