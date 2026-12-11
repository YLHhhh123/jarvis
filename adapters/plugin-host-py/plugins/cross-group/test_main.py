"""cross-group 的单元测试。

四块：

1. 参数解析 —— 群号宽松抠、命令串只切一刀
2. ``match_command`` —— 名字/别名命中、防递归、跳过事件钩子与禁用项
3. ``tier_allows`` —— 分级权限阈值（原插件 ``@require_tier(2)``）
4. 工具层 —— dry_run 不碰缺的能力；真跑时缺 ``command.dispatch_in_group``
   会抛带动作名的异常；全能力时参数传对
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
import plugin_api  # noqa: E402
import plugin_test_support as sup  # noqa: E402

cross = sup.load_plugin_module(HERE, alias="cross_group")


class ParseArgsTest(unittest.TestCase):
    """``/跨群 <群号> <命令串>``。"""

    def test_basic(self):
        gid, cmd, err = cross.parse_cross_group_args("123456 小说 状态")
        self.assertEqual((gid, cmd, err), ("123456", "小说 状态", ""))

    def test_only_splits_once(self):
        gid, cmd, _e = cross.parse_cross_group_args("123456 禁言 @小明 30")
        self.assertEqual(gid, "123456")
        self.assertEqual(cmd, "禁言 @小明 30")

    def test_group_id_extracted_leniently(self):
        """原实现 ``re.search(r"(\\d{5,})")``：允许前后带字母与符号。"""
        gid, _cmd, _e = cross.parse_cross_group_args("（群123456） 禁言")
        self.assertEqual(gid, "123456")

    def test_group_id_too_short(self):
        _g, _c, err = cross.parse_cross_group_args("123 禁言")
        self.assertIn("群号", err)
        self.assertIn("5 位", err)

    def test_missing_command(self):
        _g, _c, err = cross.parse_cross_group_args("123456")
        self.assertIn("用法", err)

    def test_empty(self):
        for value in ("", "   ", None):
            with self.subTest(value=value):
                _g, _c, err = cross.parse_cross_group_args(value)
                self.assertIn("用法", err)

    def test_command_token(self):
        self.assertEqual(cross.command_token("禁言 @小明 30"), "禁言")
        self.assertEqual(cross.command_token("  /禁言 @x"), "/禁言")
        self.assertEqual(cross.command_token(""), "")


class MatchCommandTest(unittest.TestCase):
    """命令匹配：只认命令条目、认别名、跳过禁用与递归。"""

    COMMANDS = [
        {"name": "禁言", "aliases": ["mute"], "description": "禁言某人"},
        {"name": "小说", "description": "小说工具"},
        {"name": "跨群", "aliases": ["xq"], "description": "递归风险"},
        {"name": "坏命令", "description": "已禁用", "enabled": False},
        {"name": "孤儿", "description": "所属插件未激活", "plugin_active": False},
        {"description": "纯事件钩子，没有命令名"},
    ]

    def test_primary_name(self):
        got = cross.match_command(self.COMMANDS, "禁言 @小明 30")
        self.assertIsNotNone(got)
        self.assertEqual(got["name"], "禁言")
        self.assertEqual(got["rest"], "@小明 30")

    def test_alias(self):
        got = cross.match_command(self.COMMANDS, "mute @小明")
        self.assertIsNotNone(got)
        self.assertEqual(got["name"], "禁言")
        self.assertEqual(got["matched"], "mute")

    def test_leading_slash_accepted(self):
        got = cross.match_command(self.COMMANDS, "/禁言 @小明")
        self.assertIsNotNone(got)
        self.assertEqual(got["name"], "禁言")

    def test_self_recursion_blocked(self):
        """``跨群`` / ``xq`` 都不能被跨群执行 —— 否则无限递归。"""
        self.assertIsNone(cross.match_command(self.COMMANDS, "跨群 123456 禁言"))
        self.assertIsNone(cross.match_command(self.COMMANDS, "xq 123456 禁言"))

    def test_disabled_command_skipped(self):
        self.assertIsNone(cross.match_command(self.COMMANDS, "坏命令 x"))

    def test_inactive_plugin_skipped(self):
        self.assertIsNone(cross.match_command(self.COMMANDS, "孤儿 x"))

    def test_unknown_command(self):
        self.assertIsNone(cross.match_command(self.COMMANDS, "不存在的命令"))

    def test_empty_command_text(self):
        self.assertIsNone(cross.match_command(self.COMMANDS, ""))

    def test_no_rest(self):
        got = cross.match_command(self.COMMANDS, "小说")
        self.assertEqual(got["rest"], "")

    def test_custom_blocked_list(self):
        got = cross.match_command(self.COMMANDS, "小说 x", blocked={"小说"})
        self.assertIsNone(got)


class TierTest(unittest.TestCase):
    """分级权限阈值。"""

    def test_threshold(self):
        self.assertFalse(cross.tier_allows(1))
        self.assertTrue(cross.tier_allows(2))
        self.assertTrue(cross.tier_allows(3))

    def test_garbage_is_zero(self):
        for value in (None, "", "abc", [], {}):
            with self.subTest(value=value):
                self.assertFalse(cross.tier_allows(value))

    def test_numeric_string_accepted(self):
        self.assertTrue(cross.tier_allows("2"))

    def test_custom_required(self):
        self.assertFalse(cross.tier_allows(2, required=3))


class RunTest(unittest.TestCase):
    """工具层。"""

    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(cross)

    def tearDown(self) -> None:
        platform_api.reset_client()

    def test_tools_registered(self):
        names = self.shell.tool_names()
        for expected in (
            "cross_group_run",
            "cross_group_parse",
            "cross_group_capabilities",
        ):
            self.assertIn(expected, names)

    def test_capabilities(self):
        result = self.shell.call("cross_group_capabilities")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["required_tier"], 2)
        self.assertIn("command.dispatch_in_group", result["missing_actions"])

    def test_parse_tool_is_platform_free(self):
        """纯解析不需要任何平台能力。"""
        result = self.shell.call("cross_group_parse", {"rest": "123456 禁言 @小明 30"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["group_id"], "123456")
        self.assertEqual(result["command"], "禁言")

    def test_parse_tool_reports_error(self):
        result = self.shell.call("cross_group_parse", {"rest": "123"})
        self.assertFalse(result["ok"])
        self.assertIn("群号", result["error"])

    def test_dry_run_needs_only_command_list(self):
        client = sup.RecordingClient(
            supported=("host.list_commands",),
            results={"host.list_commands": [{"name": "禁言", "aliases": ["mute"]}]},
        )
        with sup.fake_platform(client):
            result = self.shell.call(
                "cross_group_run", {"rest": "123456 禁言 @小明", "dry_run": True}
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["command"], "禁言")
        self.assertEqual(result["args_rest"], "@小明")
        # dry-run 不该碰权限与执行
        self.assertEqual(client.count("auth.resolve_tier"), 0)
        self.assertEqual(client.count("command.dispatch_in_group"), 0)

    def test_run_without_platform_raises_session_context(self):
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            self.shell.call("cross_group_run", {"rest": "123456 禁言"})
        self.assertEqual(ctx.exception.action, "session.context")

    def test_run_raises_when_tier_action_missing(self):
        client = sup.RecordingClient(
            supported=("session.context",),
            results={"session.context": sup.qq_context()},
        )
        with sup.fake_platform(client):
            with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
                self.shell.call("cross_group_run", {"rest": "123456 禁言"})
        self.assertEqual(ctx.exception.action, "auth.resolve_tier")

    def test_run_denies_low_tier(self):
        client = sup.RecordingClient(
            supported=("session.context", "auth.resolve_tier", "host.list_commands"),
            results={
                "session.context": sup.qq_context(),
                "auth.resolve_tier": 1,
                "host.list_commands": [{"name": "禁言"}],
            },
        )
        with sup.fake_platform(client):
            result = self.shell.call("cross_group_run", {"rest": "123456 禁言"})
        self.assertFalse(result["ok"])
        self.assertIn("权限不足", result["error"])
        self.assertEqual(result["tier"], 1)
        self.assertEqual(client.count("command.dispatch_in_group"), 0)

    def test_run_unknown_command(self):
        client = sup.RecordingClient(
            supported=("session.context", "auth.resolve_tier", "host.list_commands"),
            results={
                "session.context": sup.qq_context(),
                "auth.resolve_tier": 3,
                "host.list_commands": [{"name": "别的命令"}],
            },
        )
        with sup.fake_platform(client):
            result = self.shell.call("cross_group_run", {"rest": "123456 禁言"})
        self.assertFalse(result["ok"])
        self.assertIn("未找到命令", result["error"])
        self.assertEqual(client.count("command.dispatch_in_group"), 0)

    def test_run_raises_when_dispatch_missing(self):
        client = sup.RecordingClient(
            supported=("session.context", "auth.resolve_tier", "host.list_commands"),
            results={
                "session.context": sup.qq_context(),
                "auth.resolve_tier": 3,
                "host.list_commands": [{"name": "禁言"}],
            },
        )
        with sup.fake_platform(client):
            with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
                self.shell.call("cross_group_run", {"rest": "123456 禁言 @小明 30"})
        self.assertEqual(ctx.exception.action, "command.dispatch_in_group")
        self.assertIn("group_id", ctx.exception.params)

    def test_run_success_passes_group_and_text(self):
        client = sup.RecordingClient(
            supported=cross.REQUIRED_ACTIONS,
            results={
                "session.context": sup.qq_context(),
                "auth.resolve_tier": 3,
                "host.list_commands": [{"name": "禁言", "aliases": ["mute"]}],
                "command.dispatch_in_group": "已禁言 @小明 30 秒",
            },
        )
        with sup.fake_platform(client):
            result = self.shell.call("cross_group_run", {"rest": "123456 禁言 @小明 30"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["result"], "已禁言 @小明 30 秒")
        self.assertEqual(
            client.params_of("command.dispatch_in_group"),
            [{"group_id": "123456", "command_text": "禁言 @小明 30"}],
        )

    def test_run_uses_default_text_when_dispatch_returns_nothing(self):
        client = sup.RecordingClient(
            supported=cross.REQUIRED_ACTIONS,
            results={
                "session.context": sup.qq_context(),
                "auth.resolve_tier": 2,
                "host.list_commands": [{"name": "禁言"}],
                "command.dispatch_in_group": None,
            },
        )
        with sup.fake_platform(client):
            result = self.shell.call("cross_group_run", {"rest": "123456 禁言"})
        self.assertIn("已在群 123456 执行", result["result"])

    def test_run_accepts_mapping_dispatch_result(self):
        client = sup.RecordingClient(
            supported=cross.REQUIRED_ACTIONS,
            results={
                "session.context": sup.qq_context(),
                "auth.resolve_tier": 2,
                "host.list_commands": [{"name": "禁言"}],
                "command.dispatch_in_group": {"text": "结构化文本"},
            },
        )
        with sup.fake_platform(client):
            result = self.shell.call("cross_group_run", {"rest": "123456 禁言"})
        self.assertEqual(result["result"], "结构化文本")

    def test_sender_id_required(self):
        client = sup.RecordingClient(
            supported=cross.REQUIRED_ACTIONS,
            results={"session.context": {"platform": "aiocqhttp"}},
        )
        with sup.fake_platform(client):
            result = self.shell.call("cross_group_run", {"rest": "123456 禁言"})
        self.assertFalse(result["ok"])
        self.assertIn("发送者", result["error"])


class ManifestTest(unittest.TestCase):
    def test_manifest_matches(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(tuple(data["requires_actions"]), cross.REQUIRED_ACTIONS)
        self.assertEqual(data["status"], "partial")
        self.assertEqual(data["config"]["required_tier"], cross.REQUIRED_TIER)


if __name__ == "__main__":
    unittest.main()
