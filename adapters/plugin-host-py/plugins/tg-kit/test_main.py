"""tg-kit 的单元测试。

覆盖四块：

1. ``clean_desc`` / ``select_menu_commands`` —— 菜单过滤的判定顺序（原插件
   遍历 ``star_handlers_registry`` 反查权限的那套逻辑，在这里是可测纯函数）
2. ``chat_id_of`` / ``message_id_of`` / 各种参数解析 —— TG 的
   ``"<chat_id>#<thread_id>"`` 砍尾与引用优先
3. ``MenuSyncLoop`` —— 「延迟首次 + 周期复查」的调度顺序（不真睡）
4. 工具层 —— 缺能力时抛 ``PlatformCapabilityMissing``；有客户端时真的调了
   哪个动作、参数对不对
"""

from __future__ import annotations

import re
import sys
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

tg = sup.load_plugin_module(HERE, alias="tg_kit")
PLUGIN_ID = tg.PLUGIN_ID


class CleanDescTest(unittest.TestCase):
    """描述清洗：取首行、压空白、截 30、兜底「使用 /name」。"""

    def test_first_line_only(self):
        self.assertEqual(tg.clean_desc("第一行\n第二行\n第三行", "a"), "第一行")

    def test_collapses_whitespace(self):
        self.assertEqual(tg.clean_desc("  很多   空白\t这里  ", "a"), "很多 空白 这里")

    def test_truncates_to_30(self):
        got = tg.clean_desc("x" * 100, "a")
        self.assertEqual(len(got), 30)
        self.assertTrue(got.endswith("…"))
        self.assertEqual(got[:29], "x" * 29)

    def test_exactly_30_not_truncated(self):
        text = "y" * 30
        self.assertEqual(tg.clean_desc(text, "a"), text)

    def test_placeholder_descriptions_fall_back(self):
        """AstrBot 自动生成的 ``Command:`` 占位描述当没有描述处理。"""
        for placeholder in ("Command: xxx", "命令: yyy"):
            with self.subTest(placeholder=placeholder):
                self.assertEqual(tg.clean_desc(placeholder, "hello"), "使用 /hello")

    def test_empty_and_none_fall_back(self):
        for value in ("", "   ", None):
            with self.subTest(value=value):
                self.assertEqual(tg.clean_desc(value, "hi"), "使用 /hi")


class SelectMenuTest(unittest.TestCase):
    """菜单过滤：判定顺序与原插件逐条对齐。"""

    def test_basic_command_kept_with_alias(self):
        commands = [
            {"name": "ping", "aliases": ["p"], "description": "探活"},
        ]
        got = [item["command"] for item in tg.select_menu_commands(commands)]
        self.assertEqual(got, ["p", "ping"])

    def test_non_ascii_alias_dropped(self):
        commands = [{"name": "ping", "aliases": ["叮"], "description": "探活"}]
        names = [item["command"] for item in tg.select_menu_commands(commands)]
        self.assertIn("ping", names)
        self.assertNotIn("叮", names)

    def test_admin_only_hidden(self):
        commands = [{"name": "ban", "description": "禁言", "admin_only": True}]
        self.assertEqual(tg.select_menu_commands(commands), [])

    def test_admin_only_can_be_forced_back(self):
        commands = [{"name": "ban", "description": "禁言", "admin_only": True}]
        got = tg.select_menu_commands(commands, extra_allow=["ban"])
        self.assertEqual([i["command"] for i in got], ["ban"])

    def test_extra_deny_wins_over_everything(self):
        commands = [{"name": "ping", "description": "探活"}]
        self.assertEqual(tg.select_menu_commands(commands, extra_deny=["ping"]), [])

    def test_start_is_always_skipped(self):
        commands = [{"name": "start", "description": "开始"}]
        self.assertEqual(tg.select_menu_commands(commands), [])

    def test_subcommand_dropped(self):
        commands = [
            {"name": "novel", "description": "小说"},
            {"name": "status", "description": "状态", "parent": "novel"},
        ]
        self.assertEqual([i["command"] for i in tg.select_menu_commands(commands)], ["novel"])

    def test_inactive_plugin_dropped(self):
        commands = [
            {"name": "ghost", "description": "x", "plugin_active": False},
            {"name": "live", "description": "y", "plugin_active": True},
        ]
        self.assertEqual([i["command"] for i in tg.select_menu_commands(commands)], ["live"])

    def test_disabled_handler_dropped(self):
        commands = [{"name": "off", "description": "x", "enabled": False}]
        self.assertEqual(tg.select_menu_commands(commands), [])

    def test_long_name_dropped(self):
        commands = [{"name": "a" * 33, "description": "x"}, {"name": "b" * 32, "description": "y"}]
        self.assertEqual([i["command"] for i in tg.select_menu_commands(commands)], ["b" * 32])

    def test_first_description_wins_per_name(self):
        commands = [
            {"name": "dup", "description": "第一条"},
            {"name": "dup", "description": "第二条"},
        ]
        got = tg.select_menu_commands(commands)
        self.assertEqual(got, [{"command": "dup", "description": "第一条"}])

    def test_sorted_by_name(self):
        commands = [
            {"name": "zeta", "description": "z"},
            {"name": "alpha", "description": "a"},
        ]
        self.assertEqual([i["command"] for i in tg.select_menu_commands(commands)], ["alpha", "zeta"])

    def test_non_mapping_ignored(self):
        self.assertEqual(tg.select_menu_commands([None, 1, "x", {}]), [])


class ContextTest(unittest.TestCase):
    """chat_id / message_id 提取。"""

    def test_thread_suffix_stripped(self):
        self.assertEqual(tg.chat_id_of({"chat_id": "-1001234567890#42"}), "-1001234567890")

    def test_group_id_fallback(self):
        self.assertEqual(tg.chat_id_of({"group_id": "-100#7"}), "-100")

    def test_sender_id_for_private_chat(self):
        self.assertEqual(tg.chat_id_of({"sender_id": "555"}), "555")

    def test_empty_context(self):
        for value in (None, {}, {"chat_id": "", "sender_id": ""}):
            with self.subTest(value=value):
                self.assertIsNone(tg.chat_id_of(value))

    def test_reply_message_id_wins(self):
        self.assertEqual(tg.message_id_of({"reply_message_id": 5, "message_id": 9}), 5)

    def test_message_id_fallback(self):
        self.assertEqual(tg.message_id_of({"message_id": "9"}), 9)

    def test_bad_message_id_skipped(self):
        self.assertEqual(tg.message_id_of({"reply_message_id": "x", "message_id": "12"}), 12)

    def test_no_message_id(self):
        self.assertIsNone(tg.message_id_of({}))


class ParseTest(unittest.TestCase):
    """命令参数解析。"""

    def test_poll_ok(self):
        question, options, error = tg.parse_poll_args("投票 晚饭吃啥 | 火锅 | 烧烤 | 面")
        self.assertEqual(question, "晚饭吃啥")
        self.assertEqual(options, ["火锅", "烧烤", "面"])
        self.assertEqual(error, "")

    def test_poll_needs_two_options(self):
        _q, _o, error = tg.parse_poll_args("投票 只有问题 | 一个选项")
        self.assertIn("至少 2 个选项", error)

    def test_poll_caps_at_ten_options(self):
        raw = "投票 问题 " + " ".join(f"| 选项{i}" for i in range(15))
        _q, options, _e = tg.parse_poll_args(raw)
        self.assertEqual(len(options), tg.POLL_MAX_OPTIONS)

    def test_poll_accepts_english_command(self):
        question, _options, _e = tg.parse_poll_args("poll q | a | b")
        self.assertEqual(question, "q")

    def test_url_button_ok(self):
        text, url, error = tg.parse_url_button_args("网页按钮 点我 | https://e.com")
        self.assertEqual((text, url, error), ("点我", "https://e.com", ""))

    def test_url_button_missing_url(self):
        _t, _u, error = tg.parse_url_button_args("网页按钮 只有文字")
        self.assertIn("用法", error)

    def test_topic_name(self):
        self.assertEqual(tg.parse_topic_name("话题 今天天气"), "今天天气")
        self.assertEqual(tg.parse_topic_name("topic  x"), "x")

    def test_react_emoji_empty_means_cancel(self):
        self.assertEqual(tg.parse_react_emoji("react"), "")
        self.assertEqual(tg.parse_react_emoji("react 👍"), "👍")


class MenuSyncLoopTest(unittest.TestCase):
    """调度顺序：先等 delay，覆盖一次，再每 interval 复查。"""

    def _loop(self, **kwargs):
        applied: list[str] = []

        async def apply(reason: str) -> None:
            applied.append(reason)

        slept: list[float] = []

        async def sleep(seconds: float) -> None:
            slept.append(seconds)

        loop = tg.MenuSyncLoop(apply, sleep=sleep, **kwargs)
        return loop, applied, slept

    def test_first_then_periodic(self):
        loop, applied, slept = self._loop(delay=20, interval=240)
        rounds = plugin_api.run_sync(loop.run(max_rounds=3))
        self.assertEqual(rounds, 3)
        self.assertEqual(slept, [20, 240, 240])
        self.assertEqual(applied, ["启动后覆盖", "周期复查", "周期复查"])

    def test_interval_zero_runs_once(self):
        loop, applied, slept = self._loop(delay=5, interval=0)
        rounds = plugin_api.run_sync(loop.run())
        self.assertEqual(rounds, 1)
        self.assertEqual(slept, [5])
        self.assertEqual(applied, ["启动后覆盖"])

    def test_slept_property_records(self):
        loop, _applied, _slept = self._loop(delay=1, interval=2)
        plugin_api.run_sync(loop.run(max_rounds=2))
        self.assertEqual(loop.slept, [1, 2])


class ToolTest(unittest.TestCase):
    """工具层：缺能力抛异常，有客户端真的调动作。"""

    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(tg)

    def tearDown(self) -> None:
        platform_api.reset_client()

    def test_tools_registered(self):
        names = self.shell.tool_names()
        for expected in (
            "tg_kit_capabilities",
            "tg_kit_menu_apply",
            "tg_kit_menu_preview",
            "tg_kit_react",
            "tg_kit_poll",
            "tg_kit_pin",
            "tg_kit_topic",
            "tg_kit_url_button",
        ):
            self.assertIn(expected, names)

    def test_capabilities_reports_missing(self):
        result = self.shell.call("tg_kit_capabilities")
        self.assertEqual(result["status"], "partial")
        self.assertIn("telegram.send_poll", result["missing_actions"])
        self.assertEqual(len(result["required_actions"]), len(tg.REQUIRED_ACTIONS))

    def test_menu_preview_raises_when_commands_unavailable(self):
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            self.shell.call("tg_kit_menu_preview")
        self.assertEqual(ctx.exception.action, "host.list_commands")
        self.assertIn("host.list_commands", str(ctx.exception))

    def test_menu_apply_with_client(self):
        client = sup.RecordingClient(
            supported=tg.REQUIRED_ACTIONS,
            results={
                "host.list_commands": [
                    {"name": "ping", "description": "探活"},
                    {"name": "ban", "description": "禁言", "admin_only": True},
                ],
            },
        )
        with sup.fake_platform(client):
            result = self.shell.call("tg_kit_menu_apply")
        self.assertTrue(result["ok"])
        self.assertEqual(result["kept"], 1)
        self.assertEqual(result["commands"], [{"command": "ping", "description": "探活"}])
        self.assertIn("telegram.delete_my_commands", client.actions())
        self.assertEqual(
            client.params_of("telegram.set_my_commands"),
            [{"commands": [{"command": "ping", "description": "探活"}]}],
        )

    def test_menu_apply_skips_set_when_nothing_allowed(self):
        client = sup.RecordingClient(
            supported=tg.REQUIRED_ACTIONS,
            results={"host.list_commands": [{"name": "ban", "admin_only": True}]},
        )
        with sup.fake_platform(client):
            result = self.shell.call("tg_kit_menu_apply")
        self.assertEqual(result["kept"], 0)
        self.assertEqual(client.count("telegram.set_my_commands"), 0)
        self.assertEqual(client.count("telegram.delete_my_commands"), 1)

    def test_react_uses_reply_message(self):
        client = sup.RecordingClient(
            supported=tg.REQUIRED_ACTIONS,
            results={"session.context": sup.tg_context(reply_message_id=1234)},
        )
        with sup.fake_platform(client):
            result = self.shell.call("tg_kit_react", {"emoji": "react 👍"})
        self.assertTrue(result["ok"])
        self.assertEqual(
            client.params_of("telegram.set_message_reaction"),
            [{"chat_id": "-1001234567890", "message_id": 1234, "emoji": "👍"}],
        )

    def test_react_without_emoji_cancels(self):
        client = sup.RecordingClient(
            supported=tg.REQUIRED_ACTIONS,
            results={"session.context": sup.tg_context()},
        )
        with sup.fake_platform(client):
            result = self.shell.call("tg_kit_react", {})
        self.assertEqual(result["action"], "已取消反应")
        self.assertIsNone(client.params_of("telegram.set_message_reaction")[0]["emoji"])

    def test_react_needs_message_id(self):
        client = sup.RecordingClient(
            supported=tg.REQUIRED_ACTIONS,
            results={"session.context": {"sender_id": ""}},
        )
        with sup.fake_platform(client):
            result = self.shell.call("tg_kit_react", {"emoji": "👍"})
        self.assertFalse(result["ok"])
        self.assertIn("chat_id", result["error"])

    def test_poll_rejects_single_option(self):
        client = sup.RecordingClient(
            supported=tg.REQUIRED_ACTIONS, results={"session.context": sup.tg_context()}
        )
        with sup.fake_platform(client):
            result = self.shell.call(
                "tg_kit_poll", {"question": "q", "options": ["只有一个"]}
            )
        self.assertFalse(result["ok"])
        self.assertEqual(client.count("telegram.send_poll"), 0)

    def test_poll_accepts_comma_string(self):
        client = sup.RecordingClient(
            supported=tg.REQUIRED_ACTIONS, results={"session.context": sup.tg_context()}
        )
        with sup.fake_platform(client):
            result = self.shell.call(
                "tg_kit_poll", {"question": "q", "options": "a,b，c"}
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["options"], ["a", "b", "c"])

    def test_pin_uses_reply_message(self):
        client = sup.RecordingClient(
            supported=tg.REQUIRED_ACTIONS,
            results={"session.context": sup.tg_context(reply_message_id=88)},
        )
        with sup.fake_platform(client):
            result = self.shell.call("tg_kit_pin")
        self.assertTrue(result["ok"])
        self.assertEqual(
            client.params_of("telegram.pin_chat_message"),
            [{"chat_id": "-1001234567890", "message_id": 88}],
        )

    def test_pin_unpin(self):
        client = sup.RecordingClient(
            supported=tg.REQUIRED_ACTIONS, results={"session.context": sup.tg_context()}
        )
        with sup.fake_platform(client):
            result = self.shell.call("tg_kit_pin", {"unpin": True})
        self.assertEqual(result["message"], "已取消置顶")
        self.assertEqual(client.count("telegram.unpin_chat_message"), 1)
        self.assertEqual(client.count("telegram.pin_chat_message"), 0)

    def test_topic_requires_name(self):
        client = sup.RecordingClient(
            supported=tg.REQUIRED_ACTIONS, results={"session.context": sup.tg_context()}
        )
        with sup.fake_platform(client):
            result = self.shell.call("tg_kit_topic", {"name": "  "})
        self.assertFalse(result["ok"])
        self.assertEqual(client.count("telegram.create_forum_topic"), 0)

    def test_topic_sends_name(self):
        client = sup.RecordingClient(
            supported=tg.REQUIRED_ACTIONS, results={"session.context": sup.tg_context()}
        )
        with sup.fake_platform(client):
            result = self.shell.call("tg_kit_topic", {"name": "公告"})
        self.assertTrue(result["ok"])
        self.assertEqual(
            client.params_of("telegram.create_forum_topic"),
            [{"chat_id": "-1001234567890", "name": "公告"}],
        )

    def test_url_button(self):
        client = sup.RecordingClient(
            supported=tg.REQUIRED_ACTIONS, results={"session.context": sup.tg_context()}
        )
        with sup.fake_platform(client):
            result = self.shell.call(
                "tg_kit_url_button", {"text": "官网", "url": "https://e.com"}
            )
        self.assertTrue(result["ok"])
        self.assertEqual(
            client.params_of("telegram.send_url_button"),
            [{"chat_id": "-1001234567890", "text": "官网", "url": "https://e.com"}],
        )

    def test_url_button_missing_arg(self):
        client = sup.RecordingClient(
            supported=tg.REQUIRED_ACTIONS, results={"session.context": sup.tg_context()}
        )
        with sup.fake_platform(client):
            result = self.shell.call("tg_kit_url_button", {"text": "只有文字"})
        self.assertFalse(result["ok"])
        self.assertEqual(client.count("telegram.send_url_button"), 0)


class ManifestTest(unittest.TestCase):
    """清单与代码声称的必需动作必须一致 —— 防止 README 与实现分叉。"""

    def test_manifest_requires_match_code(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(tuple(data["requires_actions"]), tg.REQUIRED_ACTIONS)
        self.assertEqual(data["id"], PLUGIN_ID)
        self.assertEqual(data["status"], "partial")

    def test_all_required_actions_are_in_catalog(self):
        for action in tg.REQUIRED_ACTIONS:
            with self.subTest(action=action):
                platform_api.spec(action)  # 未登记会抛 KeyError


if __name__ == "__main__":
    unittest.main()
