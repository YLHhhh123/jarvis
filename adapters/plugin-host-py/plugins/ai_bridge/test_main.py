"""`ai_bridge` 的单元测试。

**不联网。** 五块：

1. 纯逻辑：`top_name`、`index_commands`、`is_allowed`（黑名单/白名单/两种模式）、
   `extract_text`（三种返回形状）；
2. 命令表：`host.list_commands` 真调（`RecordingClient`）、失败分支、
   `include_aliases` 的归并；
3. 分发：未知命令 / 不允许 / 缺 group_id / 缺动作 / 超时 / 客户端抛异常 /
   成功（含「无文本输出」与 `run_as_bot` 警告）；
4. 四条缺口：`list_plugin_tools`、`invoke_plugin_tool`、`ai_bridge_status` 的
   `capability_gap`；
5. 工具 5 个 + 清单 + 危险命令表抽样。
"""

from __future__ import annotations

import asyncio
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

COMMANDS: list[dict[str, Any]] = [
    {"name": "抽卡", "description": "十连"},
    {"name": "点歌", "aliases": ["点播"], "description": "放一首"},
    {"name": "禁言", "parent": "群管", "aliases": ["闭嘴"], "admin_only": True},
    {"name": "下架", "enabled": False},
]


def make_plugin(commands: list[dict[str, Any]] | None = None, **config):
    shell = plugin_test_support.activate(plugin_main, capabilities=[plugin_api.CAP_TOOLS])
    instance = shell.instance
    instance.reconfigure(config)
    if commands is not None:
        instance.set_commands(commands)
    return shell, instance


def call(shell, tool_name, args=None):
    return shell.call(tool_name, args or {})


def client_with(commands: Any, *, error: Any = None) -> plugin_test_support.RecordingClient:
    handler = commands
    if error is not None:
        handler = error
    return plugin_test_support.RecordingClient(
        supported=[plugin_main.COMMAND_LIST_ACTION],
        results={plugin_main.COMMAND_LIST_ACTION: handler},
    )


# ---------------------------------------------------------------------------
# 纯逻辑
# ---------------------------------------------------------------------------


class TopNameTests(unittest.TestCase):
    def test_single(self):
        self.assertEqual(plugin_main.top_name("抽卡"), "抽卡")

    def test_multi_word(self):
        self.assertEqual(plugin_main.top_name("群管 禁言 100"), "群管")

    def test_blank(self):
        self.assertEqual(plugin_main.top_name(""), "")
        self.assertEqual(plugin_main.top_name("   "), "")


class IndexCommandsTests(unittest.TestCase):
    def test_basic(self):
        index = plugin_main.index_commands(COMMANDS)
        self.assertEqual(set(index), {"抽卡", "点歌", "群管", "点播"})
        self.assertIn("点播", index)  # 别名也进索引

    def test_disabled_skipped(self):
        index = plugin_main.index_commands([{"name": "下架", "enabled": False}])
        self.assertEqual(index, {})

    def test_plugin_inactive_skipped(self):
        index = plugin_main.index_commands([{"name": "x", "plugin_active": False}])
        self.assertEqual(index, {})

    def test_parent_group_folds_to_top(self):
        index = plugin_main.index_commands([{"name": "禁言", "parent": "群管"}])
        self.assertEqual(list(index), ["群管"])
        self.assertEqual(index["群管"][0]["parent"], "群管")

    def test_non_mapping_skipped(self):
        index = plugin_main.index_commands([{"name": "a"}, "字符串", None])  # type: ignore[list-item]
        self.assertEqual(list(index), ["a"])

    def test_blank_name_skipped(self):
        index = plugin_main.index_commands([{"name": "   "}, {"name": "b"}])
        self.assertEqual(list(index), ["b"])


class IsAllowedTests(unittest.TestCase):
    def test_plain_command_allowed(self):
        self.assertTrue(plugin_main.is_allowed("抽卡", mode="blocklist")[0])

    def test_dangerous_blocked(self):
        allowed, reason = plugin_main.is_allowed("禁言", mode="blocklist")
        self.assertFalse(allowed)
        self.assertIn("危险", reason)

    def test_dangerous_whitelisted(self):
        allowed, reason = plugin_main.is_allowed(
            "禁言", mode="blocklist", allowed=["禁言"]
        )
        self.assertTrue(allowed)
        self.assertIn("显式放行", reason)

    def test_blocked_list(self):
        self.assertFalse(plugin_main.is_allowed("抽卡", mode="blocklist", blocked=["抽卡"])[0])

    def test_blocked_but_allowed_wins(self):
        # 原文：blocked / dangerous 分支里，allowed 是唯一出口
        self.assertTrue(
            plugin_main.is_allowed("抽卡", mode="blocklist", blocked=["抽卡"], allowed=["抽卡"])[0]
        )

    def test_allowlist_mode(self):
        self.assertFalse(plugin_main.is_allowed("抽卡", mode="allowlist")[0])
        self.assertTrue(plugin_main.is_allowed("抽卡", mode="allowlist", allowed=["抽卡"])[0])

    def test_allowlist_full_name_match(self):
        self.assertTrue(
            plugin_main.is_allowed("群管 禁言", mode="allowlist", allowed=["群管 禁言"])[0]
        )

    def test_dangerous_sample(self):
        # 抽样几条原文黑名单，确认一字未改
        for name in ("重启", "踢", "拉黑", "plugin", "重启容器", "退群通知", "自迭代测试"):
            with self.subTest(name=name):
                self.assertIn(name, plugin_main.DANGEROUS_COMMANDS)

    def test_dangerous_set_size(self):
        # 52 条，与原文 `DANGEROUS_COMMANDS` 逐条对齐（改一个数字就该红）
        self.assertEqual(len(plugin_main.DANGEROUS_COMMANDS), 52)


class ExtractTextTests(unittest.TestCase):
    def test_none(self):
        self.assertIsNone(plugin_main.extract_text(None))

    def test_string(self):
        self.assertEqual(plugin_main.extract_text(" 你好 "), "你好")
        self.assertIsNone(plugin_main.extract_text("   "))

    def test_onebot_segments(self):
        segments = [
            {"type": "text", "data": {"text": "结果"}},
            {"type": "image", "data": {"file": "a.jpg"}},
            {"type": "text", "data": {"text": "完成"}},
        ]
        self.assertEqual(plugin_main.extract_text(segments), "结果 完成")

    def test_component_objects(self):
        self.assertEqual(plugin_main.extract_text([{"text": "甲"}, {"text": "乙"}]), "甲 乙")

    def test_plain_strings_in_list(self):
        self.assertEqual(plugin_main.extract_text(["甲", "乙"]), "甲 乙")

    def test_empty_list(self):
        self.assertIsNone(plugin_main.extract_text([]))

    def test_unknown_shape(self):
        self.assertIsNone(plugin_main.extract_text(123))


# ---------------------------------------------------------------------------
# 命令表
# ---------------------------------------------------------------------------


class IndexFetchTests(unittest.TestCase):
    def test_unsupported_client(self):
        shell, instance = make_plugin()
        platform_api.reset_client()
        report = plugin_api.run_sync(instance.refresh_index())
        self.assertFalse(report["ok"])
        self.assertIn("不支持", report["error"])

    def test_recording_client(self):
        shell, instance = make_plugin()
        client = client_with({"commands": COMMANDS})
        with plugin_test_support.fake_platform(client):
            report = plugin_api.run_sync(instance.refresh_index())
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["entries"], 4)
        self.assertIn("抽卡", instance.available_commands())

    def test_bare_list_payload(self):
        shell, instance = make_plugin()
        client = client_with(COMMANDS)
        with plugin_test_support.fake_platform(client):
            plugin_api.run_sync(instance.refresh_index())
        self.assertIn("抽卡", instance.available_commands())

    def test_client_raises(self):
        def boom(**_kwargs):
            raise RuntimeError("boom")

        shell, instance = make_plugin()
        with plugin_test_support.fake_platform(client_with(boom)):
            report = plugin_api.run_sync(instance.refresh_index())
        self.assertFalse(report["ok"])
        self.assertIn("boom", report["error"])

    def test_non_list_payload(self):
        shell, instance = make_plugin()
        with plugin_test_support.fake_platform(client_with({"commands": "不是数组"})):
            report = plugin_api.run_sync(instance.refresh_index())
        self.assertFalse(report["ok"])
        self.assertIn("不是数组", report["error"])

    def test_available_filters_dangerous(self):
        shell, instance = make_plugin(COMMANDS)
        available = instance.available_commands()
        self.assertIn("抽卡", available)
        self.assertIn("群管", available)  # 群管本身不在危险表里
        self.assertEqual(instance.blocked_summary(), [])

    def test_blocked_summary_reports_reason(self):
        shell, instance = make_plugin([{"name": "重启"}])
        available = instance.available_commands()
        self.assertNotIn("重启", available)
        blocked = instance.blocked_summary()
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["command"], "重启")
        self.assertIn("危险", blocked[0]["reason"])

    def test_allowlist_mode(self):
        shell, instance = make_plugin(COMMANDS, mode="allowlist", allowed_commands="抽卡")
        self.assertEqual(instance.available_commands(), ["抽卡"])

    def test_ensure_index_ttl(self):
        shell, instance = make_plugin()
        instance.reconfigure({"index_ttl_sec": 0})
        client = client_with({"commands": COMMANDS})
        with plugin_test_support.fake_platform(client):
            plugin_api.run_sync(instance.ensure_index())
        self.assertEqual(client.count(plugin_main.COMMAND_LIST_ACTION), 1)
        # ttl=0 → 每次都刷
        with plugin_test_support.fake_platform(client):
            plugin_api.run_sync(instance.ensure_index())
        self.assertEqual(client.count(plugin_main.COMMAND_LIST_ACTION), 2)

    def test_ensure_index_not_expired(self):
        shell, instance = make_plugin(COMMANDS)
        instance.reconfigure({"index_ttl_sec": 3600})
        client = client_with({"commands": COMMANDS})
        with plugin_test_support.fake_platform(client):
            plugin_api.run_sync(instance.ensure_index())
        self.assertEqual(client.count(plugin_main.COMMAND_LIST_ACTION), 0)


# ---------------------------------------------------------------------------
# 分发
# ---------------------------------------------------------------------------


class DispatchTests(unittest.TestCase):
    def test_unknown_command(self):
        shell, instance = make_plugin(COMMANDS)
        result = plugin_api.run_sync(instance.dispatch_command("不存在", "", group_id="1"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_kind"], "unknown_command")

    def test_not_allowed(self):
        shell, instance = make_plugin([{"name": "重启"}])
        result = plugin_api.run_sync(instance.dispatch_command("重启", "", group_id="1"))
        self.assertEqual(result["error_kind"], "command_not_allowed")

    def test_missing_group_id(self):
        shell, instance = make_plugin(COMMANDS)
        result = plugin_api.run_sync(instance.dispatch_command("抽卡", "", group_id=""))
        self.assertEqual(result["error_kind"], "group_id_required")
        self.assertIn("私聊", result["error"])

    def test_missing_action(self):
        shell, instance = make_plugin(COMMANDS)
        platform_api.reset_client()
        result = plugin_api.run_sync(instance.dispatch_command("抽卡", "", group_id="1"))
        self.assertEqual(result["error_kind"], "platform_capability_missing")
        self.assertEqual(result["action"], plugin_main.DISPATCH_ACTION)
        self.assertTrue(result["in_catalog"])
        self.assertEqual(result["required_params"], ["group_id", "command_text"])
        # # `in_catalog` 的语义在拆分后变成了「有确定归属」
        #
        # 它原来问的是「在不在 platform_api.CATALOG 里」。拆分之后
        # `command.dispatch_in_group` 迁到了 `host_api.UNSUPPORTED` ——
        # 名字有归属（内核明确不支持它），但不是平台动作。
        #
        # 插件里那个字段现在用 `known_any` 算，所以这里断言 True。
        # 「它存在但没人实现」这个事实由 `error_kind` 表达。
        self.assertTrue(result["in_catalog"], "dispatch 名字有归属（host_api.UNSUPPORTED）")

    def test_success_with_text(self):
        shell, instance = make_plugin(COMMANDS)
        client = plugin_test_support.RecordingClient(
            supported=[plugin_main.DISPATCH_ACTION],
            results={plugin_main.DISPATCH_ACTION: "十连出了 SSR"},
        )
        with plugin_test_support.fake_platform(client):
            result = plugin_api.run_sync(instance.dispatch_command("抽卡", "10", group_id="42"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["content"], "十连出了 SSR")
        self.assertEqual(result["group_id"], "42")
        self.assertEqual(instance.dispatches, 1)
        params = client.params_of(plugin_main.DISPATCH_ACTION)[0]
        self.assertEqual(params["group_id"], "42")
        self.assertEqual(params["command_text"], "抽卡 10")

    def test_success_without_text(self):
        shell, instance = make_plugin(COMMANDS)
        client = plugin_test_support.RecordingClient(
            supported=[plugin_main.DISPATCH_ACTION],
            results={plugin_main.DISPATCH_ACTION: None},
        )
        with plugin_test_support.fake_platform(client):
            result = plugin_api.run_sync(instance.dispatch_command("抽卡", "", group_id="42"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["content"], "")
        self.assertIn("没有产生文本输出", result["note"])

    def test_success_with_segments(self):
        shell, instance = make_plugin(COMMANDS)
        client = plugin_test_support.RecordingClient(
            supported=[plugin_main.DISPATCH_ACTION],
            results={
                plugin_main.DISPATCH_ACTION: [
                    {"type": "text", "data": {"text": "甲"}},
                    {"type": "text", "data": {"text": "乙"}},
                ]
            },
        )
        with plugin_test_support.fake_platform(client):
            result = plugin_api.run_sync(instance.dispatch_command("抽卡", "", group_id="1"))
        self.assertEqual(result["content"], "甲 乙")

    def test_run_as_bot_warning(self):
        shell, instance = make_plugin(COMMANDS, run_as_bot=True)
        client = plugin_test_support.RecordingClient(
            supported=[plugin_main.DISPATCH_ACTION],
            results={plugin_main.DISPATCH_ACTION: "ok"},
        )
        with plugin_test_support.fake_platform(client):
            result = plugin_api.run_sync(instance.dispatch_command("抽卡", "", group_id="1"))
        self.assertIn("身份诉求", result["warning"])

    def test_no_warning_when_not_run_as_bot(self):
        shell, instance = make_plugin(COMMANDS, run_as_bot=False)
        client = plugin_test_support.RecordingClient(
            supported=[plugin_main.DISPATCH_ACTION],
            results={plugin_main.DISPATCH_ACTION: "ok"},
        )
        with plugin_test_support.fake_platform(client):
            result = plugin_api.run_sync(instance.dispatch_command("抽卡", "", group_id="1"))
        self.assertNotIn("warning", result)

    def test_timeout(self):
        shell, instance = make_plugin(COMMANDS)
        instance.reconfigure({"max_exec_time": 5})

        async def slow(**_kwargs):
            await asyncio.sleep(10)
            return "never"

        client = plugin_test_support.RecordingClient(
            supported=[plugin_main.DISPATCH_ACTION],
            results={plugin_main.DISPATCH_ACTION: slow},
        )

        async def run():
            with plugin_test_support.fake_platform(client):
                original = asyncio.wait_for

                async def fake_wait_for(coro, timeout):
                    coro.close()
                    raise asyncio.TimeoutError()

                asyncio.wait_for = fake_wait_for  # type: ignore[assignment]
                try:
                    return await instance.dispatch_command("抽卡", "", group_id="1")
                finally:
                    asyncio.wait_for = original  # type: ignore[assignment]

        result = plugin_api.run_sync(run())
        self.assertEqual(result["error_kind"], "timeout")
        self.assertIn("超时", result["error"])

    def test_client_raises(self):
        shell, instance = make_plugin(COMMANDS)

        def boom(**_kwargs):
            raise RuntimeError("平台炸了")

        client = plugin_test_support.RecordingClient(
            supported=[plugin_main.DISPATCH_ACTION],
            results={plugin_main.DISPATCH_ACTION: boom},
        )
        with plugin_test_support.fake_platform(client):
            result = plugin_api.run_sync(instance.dispatch_command("抽卡", "", group_id="1"))
        # # 为什么这里仍是 dispatch_failed
        #
        # 这条测试的 client **明确声明支持**那个动作，然后在执行时抛
        # `RuntimeError`。那是**执行失败**，不是能力缺失 —— 插件把它归到
        # `dispatch_failed` 是对的。
        #
        # 「能力缺失」由下一条 `test_capability_missing_mid_call` 覆盖，
        # 那条用的是 `supports=True` 但 `call` 抛 `PlatformCapabilityMissing`
        # 的半成品客户端。
        self.assertEqual(result["error_kind"], "dispatch_failed")
        self.assertIn("平台炸了", result["error"])

    def test_capability_missing_mid_call(self):
        """`supports()` 说支持，`call()` 却抛 `PlatformCapabilityMissing`（适配器半成品）。"""

        class HalfClient:
            def supports(self, action):
                return True

            async def call(self, action, /, **params):
                raise platform_api.PlatformCapabilityMissing(action, detail="适配器还没实现")

        shell, instance = make_plugin(COMMANDS)
        with plugin_test_support.fake_platform(HalfClient()):
            result = plugin_api.run_sync(instance.dispatch_command("抽卡", "", group_id="1"))
        self.assertEqual(result["error_kind"], "platform_capability_missing")
        self.assertEqual(result["action"], plugin_main.DISPATCH_ACTION)


# ---------------------------------------------------------------------------
# 缺口自述
# ---------------------------------------------------------------------------


class GapTests(unittest.TestCase):
    def test_list_tools_reports_gap(self):
        shell, _i = make_plugin(COMMANDS)
        result = call(shell, "list_plugin_tools")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_kind"], "no_tool_catalog_action")
        self.assertFalse(result["in_catalog"])
        self.assertIn("同一个工具表", result["workaround"])

    def test_invoke_tool_reports_gap(self):
        shell, _i = make_plugin(COMMANDS)
        result = call(shell, "invoke_plugin_tool", {"tool_name": "txapi_status"})
        self.assertEqual(result["error_kind"], "no_tool_dispatch_action")
        self.assertEqual(result["requested"]["tool"], "txapi_status")

    def test_invoke_tool_validates_args(self):
        shell, _i = make_plugin(COMMANDS)
        self.assertEqual(
            call(shell, "invoke_plugin_tool", {"tool_name": "t", "args": "{bad"})["error_kind"],
            "bad_args_json",
        )
        self.assertEqual(
            call(shell, "invoke_plugin_tool", {"tool_name": "t", "args": "[1,2]"})["error_kind"],
            "bad_args_type",
        )
        self.assertEqual(
            call(shell, "invoke_plugin_tool", {"tool_name": ""})["error_kind"], "missing_tool_name"
        )

    def test_invoke_tool_parses_args(self):
        shell, _i = make_plugin(COMMANDS)
        result = call(
            shell, "invoke_plugin_tool", {"tool_name": "t", "args": '{"channel":"x"}'}
        )
        self.assertEqual(result["requested"]["args"], {"channel": "x"})

    def test_status_declares_all_gaps(self):
        shell, instance = make_plugin(COMMANDS)
        platform_api.reset_client()
        result = call(shell, "ai_bridge_status")
        self.assertTrue(result["ok"])
        gap = result["capability_gap"]
        self.assertTrue(gap["command_dispatcher"])
        self.assertTrue(gap["tool_dispatch"])
        self.assertIn("身份诉求", gap["permission_bypass"])
        self.assertIn("group_id", gap["private_chat"])
        self.assertEqual(result["commands"]["available"], len(instance.available_commands()))
        self.assertFalse(result["actions"]["dispatch"]["client_supports"])

    def test_status_with_dispatch_client(self):
        shell, instance = make_plugin(COMMANDS)
        client = plugin_test_support.RecordingClient(supported=[plugin_main.DISPATCH_ACTION])
        with plugin_test_support.fake_platform(client):
            result = call(shell, "ai_bridge_status")
        self.assertFalse(result["capability_gap"]["command_dispatcher"])
        self.assertTrue(result["actions"]["dispatch"]["client_supports"])

    def test_status_actions_in_catalog(self):
        shell, _i = make_plugin(COMMANDS)
        result = call(shell, "ai_bridge_status")
        # list_commands 是宿主能力 —— 不在平台目录，但有归属
        self.assertTrue(platform_api.known_any(plugin_main.COMMAND_LIST_ACTION))
        # dispatch 在 host_api.UNSUPPORTED 里 —— 有归属，明确不支持
        self.assertTrue(platform_api.known_any(plugin_main.DISPATCH_ACTION))
        # 工具互调动作既不是平台动作也不是宿主能力 —— 纯粹不存在
        self.assertFalse(platform_api.known_any(plugin_main.MISSING_TOOL_ACTION))


# ---------------------------------------------------------------------------
# 工具层
# ---------------------------------------------------------------------------


class ToolTests(unittest.TestCase):
    def test_tool_names(self):
        shell, _i = make_plugin()
        self.assertEqual(
            shell.tool_names(),
            [
                "ai_bridge_status",
                "invoke_plugin_command",
                "invoke_plugin_tool",
                "list_plugin_commands",
                "list_plugin_tools",
            ],
        )

    def test_list_commands(self):
        shell, _i = make_plugin(COMMANDS)
        result = call(shell, "list_plugin_commands")
        self.assertTrue(result["ok"])
        self.assertIn("抽卡", result["commands"])
        self.assertEqual(result["mode"], "blocklist")
        self.assertIn("index_error", result)

    def test_list_commands_empty(self):
        shell, _i = make_plugin([])
        result = call(shell, "list_plugin_commands")
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["commands"], [])

    def test_invoke_missing_command(self):
        shell, _i = make_plugin(COMMANDS)
        self.assertEqual(
            call(shell, "invoke_plugin_command", {"command": "", "args": "", "group_id": "1"})[
                "error_kind"
            ],
            "missing_command",
        )

    def test_invoke_disabled(self):
        shell, instance = make_plugin(COMMANDS, enabled=False)
        result = call(
            shell, "invoke_plugin_command", {"command": "抽卡", "args": "", "group_id": "1"}
        )
        self.assertEqual(result["error_kind"], "disabled")

    def test_invoke_success(self):
        shell, instance = make_plugin(COMMANDS)
        client = plugin_test_support.RecordingClient(
            supported=[plugin_main.DISPATCH_ACTION],
            results={plugin_main.DISPATCH_ACTION: "结果"},
        )
        with plugin_test_support.fake_platform(client):
            result = call(
                shell,
                "invoke_plugin_command",
                {"command": "抽卡", "args": "10连", "group_id": "42"},
            )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["content"], "结果")

    def test_invoke_calls_ensure_index(self):
        shell, instance = make_plugin()
        instance.reconfigure({"index_ttl_sec": 0})
        client = plugin_test_support.RecordingClient(
            supported=[plugin_main.COMMAND_LIST_ACTION, plugin_main.DISPATCH_ACTION],
            results={
                plugin_main.COMMAND_LIST_ACTION: {"commands": COMMANDS},
                plugin_main.DISPATCH_ACTION: "ok",
            },
        )
        with plugin_test_support.fake_platform(client):
            result = call(
                shell, "invoke_plugin_command", {"command": "抽卡", "args": "", "group_id": "1"}
            )
        self.assertTrue(result["ok"], result)
        self.assertEqual(client.count(plugin_main.COMMAND_LIST_ACTION), 1)
        self.assertEqual(client.count(plugin_main.DISPATCH_ACTION), 1)


class ConfigTests(unittest.TestCase):
    def test_mode_fallback(self):
        _shell, instance = make_plugin(mode="weird")
        self.assertEqual(instance.mode, "blocklist")

    def test_max_exec_clamped(self):
        _shell, instance = make_plugin(max_exec_time=1)
        self.assertEqual(instance.max_exec_time, 5)
        _shell, instance = make_plugin(max_exec_time=9999)
        self.assertEqual(instance.max_exec_time, 300)

    def test_parse_list(self):
        self.assertEqual(plugin_main.parse_list("a,b、c；d\ne"), ["a", "b", "c", "d", "e"])
        self.assertEqual(plugin_main.parse_list(["a", " a "]), ["a"])

    def test_manifest(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_bytes().decode("utf-8"))
        self.assertEqual(data["id"], plugin_main.PLUGIN_ID)
        self.assertEqual(data["capabilities"], ["tools"])

    def test_dispatch_action_is_owned_by_host_api(self):
        """`command.dispatch_in_group` 拆到 `host_api` 之后**仍然是「不支持」**。

        # 这条为什么必须改

        原来断言「它在 `platform_api.CATALOG` 里」。目录拆分后 `CATALOG`
        只装平台动作，这个动作搬进了 `host_api.UNSUPPORTED` —— 语义没变
        （Jarvis 仍然没有命令分发器），但**位置变了**，旧断言必红。

        现在断言的是真正要守的不变量：**它在某一侧有明确归属，且归属是
        「不支持」**。哪天真的支持了，`UNSUPPORTED` 里就不会有它，这条会红，
        提醒把 `ai_bridge` 的 `partial` 标记去掉。
        """
        import host_api

        self.assertNotIn(
            plugin_main.DISPATCH_ACTION, platform_api.CATALOG,
            "平台目录里不该有宿主能力（拆分后只装平台动作）",
        )
        self.assertIn(
            plugin_main.DISPATCH_ACTION, getattr(host_api, "UNSUPPORTED", {}),
            "该动作必须被明确标成「不支持」—— 否则它的缺失会变成运行期的谜",
        )

    def test_tool_action_really_missing(self):
        # 这条钉住缺口：哪天宿主加了工具互调动作，它会红，提醒改 partial 标记。
        self.assertNotIn(plugin_main.MISSING_TOOL_ACTION, platform_api.CATALOG)


if __name__ == "__main__":
    unittest.main()
