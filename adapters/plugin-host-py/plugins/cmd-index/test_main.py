"""`cmd-index` 的单元测试。

**不联网**（只用回环上的假平台客户端，而且 `RecordingClient` 根本不发请求）。五块：

1. `expand_host_commands`：name / aliases / parent 三类名字的展开，以及
   `enabled=false` / `plugin_active=false` 的跳过；
2. `CommandIndex.match`：单词 O(1)、多词长优先、边界（`cmd+空格` 才算命中）；
3. 索引构建：三个来源的合并与统计、脏标记、时间兜底、`host.list_commands` 真调；
4. 钩子：`on_turn_begin` / `on_llm_request` 命中即 `Blocked`，白名单放行，
   `enabled=false`、空文本、`require_wake_signal` 四条不拦；
5. 工具 3 个 + 与 `cmd-guard` 的分工自述。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

import plugin_test_support  # noqa: E402

plugin_main = plugin_test_support.load_plugin_module(HERE)

import plugin_api  # noqa: E402
import platform_api  # noqa: E402


def make_plugin(**config):
    """造隔离现场。

    `log_blocked` 默认关掉：本插件的拦截日志走 stderr（协议流是 stdout，stderr 才是
    日志），但那会让整个 discover 的输出被刷满。真行为由
    `test_block_logging_goes_to_stderr` 单独验。
    """
    shell = plugin_test_support.activate(
        plugin_main, capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS]
    )
    instance = shell.instance
    merged = {"log_blocked": False}
    merged.update(config)
    instance.reconfigure(merged)
    return shell, instance


def call(shell, tool_name, args=None):
    return shell.call(tool_name, args or {})


def run_hook(shell, hook_name, payload):
    records = shell.registry.hooks_for(hook_name)
    assert records, f"插件没挂 {hook_name}"
    ctx = type("Ctx", (), {"hook": hook_name, "payload": payload})()
    return plugin_api.run_sync(plugin_api.invoke(records[0].callable(), ctx))


# ---------------------------------------------------------------------------
# 命令表展开
# ---------------------------------------------------------------------------


class ExpandTests(unittest.TestCase):
    def test_name_only(self):
        self.assertEqual(plugin_main.expand_host_commands([{"name": "抽卡"}]), ["抽卡"])

    def test_aliases(self):
        self.assertEqual(
            plugin_main.expand_host_commands([{"name": "点歌", "aliases": ["点播", " music "]}]),
            ["点歌", "点播", "music"],
        )

    def test_parent_prefix(self):
        self.assertEqual(
            plugin_main.expand_host_commands([{"name": "禁言", "parent": "群管"}]), ["群管 禁言"]
        )

    def test_parent_with_aliases(self):
        self.assertEqual(
            plugin_main.expand_host_commands(
                [{"name": "禁言", "parent": "群管", "aliases": ["闭嘴"]}]
            ),
            ["群管 禁言", "群管 闭嘴"],
        )

    def test_disabled_skipped(self):
        entries = [
            {"name": "抽卡"},
            {"name": "下架了", "enabled": False},
            {"name": "插件没启用", "plugin_active": False},
        ]
        self.assertEqual(plugin_main.expand_host_commands(entries), ["抽卡"])

    def test_blank_and_non_mapping_skipped(self):
        entries: list[Any] = [{"name": "  "}, "字符串", None, {"name": "有效"}]
        self.assertEqual(plugin_main.expand_host_commands(entries), ["有效"])

    def test_dedup_preserves_order(self):
        entries = [{"name": "抽卡"}, {"name": "抽卡", "aliases": ["抽卡"]}]
        self.assertEqual(plugin_main.expand_host_commands(entries), ["抽卡"])

    def test_whitespace_normalized(self):
        self.assertEqual(
            plugin_main.expand_host_commands([{"name": "  群   管  "}]), ["群 管"]
        )


# ---------------------------------------------------------------------------
# 索引匹配
# ---------------------------------------------------------------------------


class IndexTests(unittest.TestCase):
    def build(self, *names):
        index = plugin_main.CommandIndex()
        index.rebuild(names)
        return index

    def test_single_word(self):
        index = self.build("抽卡", "签到")
        self.assertEqual(index.match("抽卡"), "抽卡")
        self.assertEqual(index.match("抽卡 10连"), "抽卡")
        self.assertIsNone(index.match("抽卡10连"))  # 没有空格 → 不是同一条命令
        self.assertIsNone(index.match("随便说说"))

    def test_multi_word(self):
        index = self.build("群管 禁言", "群管 解禁")
        self.assertEqual(index.match("群管 禁言"), "群管 禁言")
        self.assertEqual(index.match("群管 禁言 100"), "群管 禁言")
        self.assertIsNone(index.match("群管"))

    def test_longest_first(self):
        index = self.build("群管", "群管 禁言")
        self.assertEqual(index.match("群管 禁言 100"), "群管 禁言")
        self.assertEqual(index.match("群管 其他"), "群管")
        # multi 按长度倒序
        self.assertEqual(index.multi[0], "群管 禁言")

    def test_empty_text(self):
        self.assertIsNone(self.build("抽卡").match(""))

    def test_counts(self):
        index = self.build("抽卡", "群管 禁言")
        self.assertEqual(len(index.exact), 1)
        self.assertEqual(len(index.multi), 1)
        self.assertEqual(index.total(), 2)

    def test_sample(self):
        index = self.build("b", "a", "c")
        self.assertEqual(index.sample(2), ["a", "b"])

    def test_rebuild_replaces_not_merges(self):
        index = self.build("抽卡")
        index.rebuild(["签到"])
        self.assertIsNone(index.match("抽卡"))
        self.assertEqual(index.match("签到"), "签到")

    def test_builds_counter(self):
        index = self.build("a")
        index.rebuild(["b"])
        self.assertEqual(index.builds, 2)


# ---------------------------------------------------------------------------
# 索引构建的三个来源
# ---------------------------------------------------------------------------


class BuildTests(unittest.TestCase):
    def test_config_only(self):
        shell, instance = make_plugin(commands="抽卡,签到、点歌\n群管 禁言")
        instance.reconfigure({"commands": "抽卡,签到、点歌\n群管 禁言"})
        total = instance.rebuild_index(reason="test")
        self.assertEqual(total, 4)
        self.assertEqual(instance.index.sources["config"], 4)
        self.assertEqual(instance.index.sources["host"], 0)

    def test_parse_list_separators(self):
        self.assertEqual(
            plugin_main.parse_list("a,b、c；d;e\nf"), ["a", "b", "c", "d", "e", "f"]
        )
        self.assertEqual(plugin_main.parse_list(["a", " a ", "b"]), ["a", "b"])

    def test_set_host_commands(self):
        shell, instance = make_plugin(commands="抽卡")
        instance.reconfigure({"commands": "抽卡"})
        instance.set_host_commands(["签到", "群管 禁言"])
        self.assertEqual(instance.index.match("签到"), "签到")
        self.assertEqual(instance.index.match("群管 禁言 x"), "群管 禁言")
        self.assertEqual(instance.index.sources["host"], 2)

    def test_override_wins(self):
        shell, instance = make_plugin(commands="抽卡")
        instance.reconfigure({"commands": "抽卡"})
        instance.rebuild_index(reason="t", extra=["临时命令"])
        self.assertEqual(instance.index.match("临时命令"), "临时命令")
        self.assertEqual(instance.index.sources["override"], 1)

    def test_dirty_triggers_rebuild(self):
        shell, instance = make_plugin(commands="抽卡,签到")
        instance.reconfigure({"commands": "抽卡,签到"})
        instance.rebuild_index()
        builds = instance.index.builds
        instance.mark_dirty("测试")
        instance.ensure_fresh()
        self.assertEqual(instance.index.builds, builds + 1)

    def test_interval_triggers_rebuild(self):
        shell, instance = make_plugin(commands="抽卡", rebuild_interval_sec=0.01)
        instance.reconfigure({"commands": "抽卡", "rebuild_interval_sec": 0.01})
        instance.rebuild_index()
        builds = instance.index.builds
        instance.index.built_at -= 10  # 假装很久以前构建的
        instance.ensure_fresh()
        self.assertEqual(instance.index.builds, builds + 1)

    def test_no_interval_no_rebuild(self):
        shell, instance = make_plugin(commands="抽卡", rebuild_interval_sec=0)
        instance.reconfigure({"commands": "抽卡", "rebuild_interval_sec": 0})
        instance.rebuild_index()
        builds = instance.index.builds
        instance.index.built_at -= 10_000
        instance.ensure_fresh()
        self.assertEqual(instance.index.builds, builds)


class HostCommandTests(unittest.TestCase):
    def test_unsupported_client(self):
        shell, instance = make_plugin()
        platform_api.reset_client()
        report = plugin_api.run_sync(instance.refresh_host_commands())
        self.assertFalse(report["ok"])
        self.assertIn("不支持", report["error"])
        self.assertEqual(report["host_names"], 0)

    def test_recording_client_with_commands(self):
        client = plugin_test_support.RecordingClient(
            supported=[plugin_main.COMMAND_LIST_ACTION],
            results={
                plugin_main.COMMAND_LIST_ACTION: {
                    "commands": [
                        {"name": "抽卡", "aliases": ["gacha"]},
                        {"name": "禁言", "parent": "群管", "aliases": ["闭嘴"]},
                        {"name": "下架", "enabled": False},
                    ]
                }
            },
        )
        shell, instance = make_plugin()
        instance.reconfigure({"commands": "", "use_host_command_list": True})
        with plugin_test_support.fake_platform(client):
            report = plugin_api.run_sync(instance.refresh_host_commands())
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["host_names"], 4)
        self.assertEqual(instance.index.match("gacha"), "gacha")
        self.assertEqual(instance.index.match("群管 闭嘴 x"), "群管 闭嘴")
        self.assertIsNone(instance.index.match("下架"))
        self.assertEqual(client.count(plugin_main.COMMAND_LIST_ACTION), 1)

    def test_client_raising_is_reported(self):
        client = plugin_test_support.RecordingClient(
            supported=[plugin_main.COMMAND_LIST_ACTION],
            results={plugin_main.COMMAND_LIST_ACTION: lambda **_: (_ for _ in ()).throw(RuntimeError("boom"))},
        )
        shell, instance = make_plugin()
        with plugin_test_support.fake_platform(client):
            report = plugin_api.run_sync(instance.refresh_host_commands())
        self.assertFalse(report["ok"])
        self.assertIn("boom", report["error"])

    def test_payload_not_a_list(self):
        client = plugin_test_support.RecordingClient(
            supported=[plugin_main.COMMAND_LIST_ACTION],
            results={plugin_main.COMMAND_LIST_ACTION: {"commands": "不是数组"}},
        )
        shell, instance = make_plugin()
        with plugin_test_support.fake_platform(client):
            report = plugin_api.run_sync(instance.refresh_host_commands())
        self.assertFalse(report["ok"])
        self.assertIn("不是数组", report["error"])

    def test_bare_list_payload(self):
        client = plugin_test_support.RecordingClient(
            supported=[plugin_main.COMMAND_LIST_ACTION],
            results={plugin_main.COMMAND_LIST_ACTION: [{"name": "抽卡"}]},
        )
        shell, instance = make_plugin()
        with plugin_test_support.fake_platform(client):
            report = plugin_api.run_sync(instance.refresh_host_commands())
        self.assertTrue(report["ok"])
        self.assertEqual(instance.index.match("抽卡"), "抽卡")

    def test_disabled_switch_skips_call(self):
        client = plugin_test_support.RecordingClient(
            supported=[plugin_main.COMMAND_LIST_ACTION],
            results={plugin_main.COMMAND_LIST_ACTION: [{"name": "抽卡"}]},
        )
        shell, instance = make_plugin(use_host_command_list=False)
        with plugin_test_support.fake_platform(client):
            report = plugin_api.run_sync(instance.refresh_host_commands())
        self.assertFalse(report["ok"])
        self.assertIn("use_host_command_list=false", report["error"])
        self.assertEqual(client.count(plugin_main.COMMAND_LIST_ACTION), 0)

    def test_hook_refreshes_host_table(self):
        client = plugin_test_support.RecordingClient(
            supported=[plugin_main.COMMAND_LIST_ACTION],
            results={plugin_main.COMMAND_LIST_ACTION: [{"name": "抽卡"}]},
        )
        shell, instance = make_plugin()
        instance.reconfigure({"commands": "", "rebuild_interval_sec": 0.01})
        with plugin_test_support.fake_platform(client):
            # 第一次钩子调用会拉表
            outcome = run_hook(shell, "on_turn_begin", {"user_text": "抽卡 10连"})
        self.assertIsInstance(outcome, plugin_api.Blocked)
        self.assertEqual(client.count(plugin_main.COMMAND_LIST_ACTION), 1)


# ---------------------------------------------------------------------------
# 判定与钩子
# ---------------------------------------------------------------------------


class JudgeTests(unittest.TestCase):
    def test_hit(self):
        shell, instance = make_plugin(commands="抽卡")
        instance.reconfigure({"commands": "抽卡", "use_host_command_list": False})
        verdict = instance.judge({"user_text": "抽卡 10连"})
        self.assertEqual(verdict["matched"], "抽卡")
        self.assertTrue(verdict["would_block"])

    def test_miss(self):
        shell, instance = make_plugin(commands="抽卡")
        instance.reconfigure({"commands": "抽卡", "use_host_command_list": False})
        verdict = instance.judge({"user_text": "今天天气"})
        self.assertIsNone(verdict["matched"])
        self.assertIn("未命中", verdict["reason"])

    def test_whitelist_passes(self):
        shell, instance = make_plugin(commands="抽卡,签到", whitelist_commands="签到")
        instance.reconfigure(
            {"commands": "抽卡,签到", "whitelist_commands": "签到", "use_host_command_list": False}
        )
        verdict = instance.judge({"user_text": "签到"})
        self.assertFalse(verdict["would_block"])
        self.assertIn("白名单", verdict["reason"])

    def test_disabled(self):
        shell, instance = make_plugin(enabled=False)
        verdict = instance.judge({"user_text": "抽卡"})
        self.assertFalse(verdict["would_block"])
        self.assertIn("enabled=false", verdict["reason"])

    def test_empty_text(self):
        shell, instance = make_plugin(commands="抽卡")
        verdict = instance.judge({})
        self.assertFalse(verdict["would_block"])
        self.assertIn("没有可用的用户文本", verdict["reason"])

    def test_text_from_messages(self):
        shell, instance = make_plugin(commands="抽卡")
        instance.reconfigure({"commands": "抽卡", "use_host_command_list": False})
        verdict = instance.judge(
            {"messages": [{"role": "user", "content": "旧"}, {"role": "user", "content": "抽卡"}]}
        )
        self.assertEqual(verdict["matched"], "抽卡")
        self.assertEqual(verdict["text_source"], "messages")

    def test_whitespace_normalized(self):
        shell, instance = make_plugin(commands="群管 禁言")
        instance.reconfigure({"commands": "群管 禁言", "use_host_command_list": False})
        verdict = instance.judge({"user_text": "  群管   禁言   100  "})
        self.assertEqual(verdict["matched"], "群管 禁言")

    def test_require_wake_blocks_nothing(self):
        shell, instance = make_plugin(commands="抽卡", require_wake_signal=True)
        instance.reconfigure(
            {"commands": "抽卡", "require_wake_signal": True, "use_host_command_list": False}
        )
        verdict = instance.judge({"user_text": "抽卡"})
        self.assertFalse(verdict["would_block"])
        self.assertIn(plugin_main.MISSING_SIGNAL, verdict["reason"])

    def test_require_wake_with_signal(self):
        shell, instance = make_plugin(commands="抽卡", require_wake_signal=True)
        instance.reconfigure(
            {"commands": "抽卡", "require_wake_signal": True, "use_host_command_list": False}
        )
        verdict = instance.judge({"user_text": "抽卡", "ident": {"is_at_or_wake": True}})
        self.assertTrue(verdict["would_block"])
        self.assertTrue(verdict["wake_signal"])

    def test_wake_signal_locations(self):
        shell, instance = make_plugin()
        self.assertIsNone(instance.wake_signal({}))
        self.assertTrue(instance.wake_signal({"ident": {"is_at_or_wake": True}}))
        self.assertTrue(instance.wake_signal({"ident": {"awakened": True}}))
        self.assertTrue(instance.wake_signal({"is_at_or_wake_command": True}))
        self.assertFalse(instance.wake_signal({"ident": {"is_at_or_wake": False}}))

    def test_strip_prefix(self):
        shell, instance = make_plugin(commands="抽卡", strip_wake_prefix=True, wake_prefixes="/")
        instance.reconfigure(
            {
                "commands": "抽卡",
                "use_host_command_list": False,
                "strip_wake_prefix": True,
                "wake_prefixes": "/",
            }
        )
        # 不剥前缀时 /抽卡 不在索引（索引里是「抽卡」）
        verdict = instance.judge({"user_text": "/抽卡"})
        self.assertTrue(verdict["would_block"])
        self.assertEqual(verdict["stripped_prefix"], "/")

    def test_strip_prefix_off_by_default(self):
        shell, instance = make_plugin(commands="抽卡")
        instance.reconfigure({"commands": "抽卡", "use_host_command_list": False})
        verdict = instance.judge({"user_text": "/抽卡"})
        self.assertFalse(verdict["would_block"])


class HookTests(unittest.TestCase):
    def test_turn_begin_blocks(self):
        shell, instance = make_plugin(commands="抽卡")
        instance.reconfigure({"commands": "抽卡", "use_host_command_list": False})
        outcome = run_hook(shell, "on_turn_begin", {"user_text": "抽卡"})
        self.assertIsInstance(outcome, plugin_api.Blocked)
        self.assertEqual(outcome.reason, instance.blocked_reply)
        self.assertEqual(instance.hits, 1)
        self.assertEqual(instance.last["phase"], "turn_begin")

    def test_turn_begin_passes(self):
        shell, instance = make_plugin(commands="抽卡")
        instance.reconfigure({"commands": "抽卡", "use_host_command_list": False})
        self.assertIsInstance(run_hook(shell, "on_turn_begin", {"user_text": "闲聊"}), plugin_api.Continue)

    def test_llm_request_blocks(self):
        shell, instance = make_plugin(commands="抽卡")
        instance.reconfigure({"commands": "抽卡", "use_host_command_list": False})
        outcome = run_hook(
            shell, "on_llm_request", {"messages": [{"role": "user", "content": "抽卡"}]}
        )
        self.assertIsInstance(outcome, plugin_api.Blocked)
        self.assertEqual(instance.last["phase"], "llm_request")

    def test_custom_blocked_reply(self):
        shell, instance = make_plugin(commands="抽卡", blocked_reply="命令就别问我了")
        instance.reconfigure(
            {"commands": "抽卡", "use_host_command_list": False, "blocked_reply": "命令就别问我了"}
        )
        outcome = run_hook(shell, "on_turn_begin", {"user_text": "抽卡"})
        self.assertEqual(outcome.reason, "命令就别问我了")

    def test_hook_priority(self):
        shell, _i = make_plugin()
        for name in ("on_turn_begin", "on_llm_request"):
            records = shell.registry.hooks_for(name)
            self.assertEqual(records[0].priority, plugin_main.HOOK_PRIORITY)

    def test_block_logging_goes_to_stderr(self):
        """拦截日志必须走 stderr：stdout 是协议流，混一行日志就是坏帧。"""
        import contextlib
        import io

        shell, instance = make_plugin(commands="抽卡", log_blocked=True)
        instance.reconfigure(
            {"commands": "抽卡", "use_host_command_list": False, "log_blocked": True}
        )
        stderr = io.StringIO()
        stdout = io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
            run_hook(shell, "on_turn_begin", {"user_text": "抽卡"})
        self.assertIn("命中命令", stderr.getvalue())
        self.assertEqual(stdout.getvalue(), "")


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


class ToolTests(unittest.TestCase):
    def test_tool_names(self):
        shell, _i = make_plugin()
        self.assertEqual(
            shell.tool_names(),
            ["cmd_index_match", "cmd_index_rebuild", "cmd_index_status"],
        )

    def test_match_tool_with_temp_commands(self):
        shell, _i = make_plugin()
        result = call(
            shell, "cmd_index_match", {"text": "群管 禁言 100", "commands": ["群管 禁言"]}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["matched"], "群管 禁言")
        self.assertTrue(result["would_block"])
        self.assertEqual(result["sources"]["override"], 1)

    def test_match_tool_temp_does_not_pollute(self):
        shell, instance = make_plugin(commands="抽卡")
        instance.reconfigure({"commands": "抽卡", "use_host_command_list": False})
        call(shell, "cmd_index_match", {"text": "临时", "commands": ["临时"]})
        verdict = instance.judge({"user_text": "临时"})
        self.assertIsNone(verdict["matched"])

    def test_match_tool_persistent(self):
        shell, instance = make_plugin(commands="抽卡")
        instance.reconfigure({"commands": "抽卡", "use_host_command_list": False})
        result = call(shell, "cmd_index_match", {"text": "抽卡"})
        self.assertEqual(result["matched"], "抽卡")
        self.assertTrue(result["ok"])

    def test_match_tool_empty(self):
        shell, _i = make_plugin()
        self.assertFalse(call(shell, "cmd_index_match", {"text": " "})["ok"])

    def test_rebuild_tool(self):
        shell, instance = make_plugin(commands="抽卡")
        result = call(shell, "cmd_index_rebuild", {"commands": ["签到"], "refresh_host": False})
        self.assertTrue(result["ok"])
        self.assertEqual(result["sources"]["override"], 1)
        self.assertEqual(instance.index.match("签到"), "签到")
        self.assertEqual(result["host_refresh"], {})

    def test_rebuild_tool_refreshes_host(self):
        client = plugin_test_support.RecordingClient(
            supported=[plugin_main.COMMAND_LIST_ACTION],
            results={plugin_main.COMMAND_LIST_ACTION: [{"name": "抽卡"}]},
        )
        shell, instance = make_plugin()
        instance.reconfigure({"commands": "", "use_host_command_list": True})
        with plugin_test_support.fake_platform(client):
            result = call(shell, "cmd_index_rebuild", {})
        self.assertTrue(result["ok"])
        self.assertTrue(result["host_refresh"]["ok"])
        self.assertEqual(result["host_refresh"]["host_names"], 1)

    def test_status_tool(self):
        shell, instance = make_plugin(commands="抽卡,群管 禁言")
        instance.reconfigure({"commands": "抽卡,群管 禁言", "use_host_command_list": False})
        result = call(shell, "cmd_index_status")
        self.assertTrue(result["ok"])
        self.assertEqual(result["index"]["exact"], 1)
        self.assertEqual(result["index"]["multi"], 1)
        self.assertEqual(result["host_command_action"]["action"], plugin_main.COMMAND_LIST_ACTION)
        self.assertTrue(result["host_command_action"]["in_catalog"])
        gap = result["capability_gap"]
        self.assertFalse(gap["wake_signal"])
        self.assertEqual(gap["missing"], plugin_main.MISSING_SIGNAL)
        self.assertIn("cmd-guard", gap["difference_from_cmd_guard"])

    def test_status_reflects_client_support(self):
        client = plugin_test_support.RecordingClient(supported=[plugin_main.COMMAND_LIST_ACTION])
        shell, _i = make_plugin()
        with plugin_test_support.fake_platform(client):
            result = call(shell, "cmd_index_status")
        self.assertTrue(result["host_command_action"]["client_supports"])


class ShapeTests(unittest.TestCase):
    def test_manifest(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_bytes().decode("utf-8"))
        self.assertEqual(data["id"], plugin_main.PLUGIN_ID)
        self.assertEqual(data["capabilities"], ["hooks", "tools"])

    def test_command_action_really_in_catalog(self):
        # 这条钉住「宿主命令表是真的能拉」这个事实：动作有确定归属。
        #
        # 用 `known_any` 而不是 `in CATALOG`：`host.list_commands` 是**宿主能力**，
        # 拆分后搬到了 `host_api.CATALOG`（`platform_api.CATALOG` 只留需要
        # 适配器的平台动作）。断言「这个动作名有归属」才是本条的本意。
        self.assertTrue(platform_api.known_any(plugin_main.COMMAND_LIST_ACTION))

    def test_mode_normalization(self):
        _shell, instance = make_plugin(mode="weird")
        self.assertEqual(instance.mode, "index")
        _shell, instance = make_plugin(mode="either")
        self.assertEqual(instance.mode, "either")


if __name__ == "__main__":
    unittest.main()
