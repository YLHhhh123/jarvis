"""内核 v3 测试：钩子帧、工具帧、以及走管道的完整调用链。"""

from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import support
from support import HostTestCase, lines_of, run_host, write_plugin

import frames
import frames_v3 as v3
from plugin_api import Registry, Continue, Blocked, Modified

HELLO_V3 = {"type": "hello", "protocol_version": 3, "wants": ["chat", "hooks", "tools"]}


# ---------------------------------------------------------------------------
# 帧层
# ---------------------------------------------------------------------------


class RegistryTests(unittest.TestCase):
    def test_sixteen_frames_after_v3(self) -> None:
        # v3 自己的 8 个必须在。总数随 v4 涨到 18，所以这里**只断言 v3 的
        # 那 8 个都在**，不断言总数 —— 总数属于「当前协议版本」的测试
        # （tests/test_frames.py 与 test_v4.py），放在这里会让每次升版
        # 都要改这份 v3 的测试。
        for cls in v3.V3_FRAMES:
            self.assertIn(cls.TYPE, frames.FRAME_TYPES)

    def test_known_hooks_match_rust(self) -> None:
        # 对应 plugin.rs 的 KNOWN_HOOKS
        self.assertEqual(
            set(v3.KNOWN_HOOKS),
            {"on_turn_begin", "on_llm_request", "on_llm_response", "on_turn_end"},
        )
        self.assertTrue(v3.is_known_hook("on_llm_request"))
        self.assertFalse(v3.is_known_hook("on_nothing"))


class HookFrameRoundtripTests(unittest.TestCase):
    def roundtrip(self, frame):
        decoded = frames.parse_line(frames.encode_frame(frame))
        self.assertIsNotNone(decoded)
        return decoded

    def test_hook_list(self) -> None:
        frame = v3.HookList(request_id="q1")
        self.assertEqual(self.roundtrip(frame), frame)

    def test_hook_list_ok(self) -> None:
        frame = v3.HookListOk(
            request_id="q1",
            hooks=[v3.HookSpec(hook="on_llm_request", priority=-5), v3.HookSpec(hook="on_turn_end")],
        )
        decoded = self.roundtrip(frame)
        self.assertEqual(decoded, frame)
        self.assertEqual(decoded.hooks[0].priority, -5)

    def test_hook_list_ok_empty_is_valid(self) -> None:
        # 空列表是显式降级信号，不是错误
        decoded = frames.parse_line('{"type":"hook_list_ok","request_id":"q"}')
        assert isinstance(decoded, v3.HookListOk)
        self.assertEqual(decoded.hooks, [])

    def test_hook_call(self) -> None:
        frame = v3.HookCall(
            request_id="c1",
            hook="on_llm_request",
            payload={"messages": [{"role": "user", "content": "hi"}], "stage": "decide"},
        )
        self.assertEqual(self.roundtrip(frame), frame)

    def test_hook_call_without_payload(self) -> None:
        decoded = frames.parse_line('{"type":"hook_call","request_id":"c","hook":"on_turn_begin"}')
        assert isinstance(decoded, v3.HookCall)
        self.assertEqual(decoded.payload, {})

    def test_hook_result_continue(self) -> None:
        frame = v3.HookResult(request_id="c1", outcome=v3.Continue())
        decoded = self.roundtrip(frame)
        assert isinstance(decoded, v3.HookResult)
        self.assertIsInstance(decoded.outcome, v3.Continue)

    def test_hook_result_modified(self) -> None:
        frame = v3.HookResult(
            request_id="c1", outcome=v3.Modified(payload={"messages": [{"role": "system", "content": "x"}]})
        )
        decoded = self.roundtrip(frame)
        assert isinstance(decoded, v3.HookResult)
        self.assertIsInstance(decoded.outcome, v3.Modified)
        self.assertEqual(decoded.outcome.payload["messages"][0]["role"], "system")

    def test_hook_result_blocked(self) -> None:
        frame = v3.HookResult(request_id="c1", outcome=v3.Blocked(reason="不许"))
        decoded = self.roundtrip(frame)
        assert isinstance(decoded, v3.HookResult)
        self.assertIsInstance(decoded.outcome, v3.Blocked)
        self.assertEqual(decoded.outcome.reason, "不许")

    def test_hook_result_wire_shape_matches_rust(self) -> None:
        """Rust 侧 HookOutcome 用 #[serde(tag = "decision")]。"""
        line = frames.encode_frame(v3.HookResult(request_id="r", outcome=v3.Continue()))
        self.assertIn('"outcome":{"decision":"continue"}', line)
        line = frames.encode_frame(v3.HookResult(request_id="r", outcome=v3.Blocked(reason="x")))
        self.assertIn('"decision":"blocked"', line)
        self.assertIn('"reason":"x"', line)

    def test_blocked_reason_defaults_empty(self) -> None:
        decoded = frames.parse_line(
            '{"type":"hook_result","request_id":"r","outcome":{"decision":"blocked"}}'
        )
        assert isinstance(decoded, v3.HookResult)
        self.assertEqual(decoded.outcome.reason, "")


class ToolFrameRoundtripTests(unittest.TestCase):
    def roundtrip(self, frame):
        return frames.parse_line(frames.encode_frame(frame))

    def test_tool_list(self) -> None:
        frame = v3.ToolList(request_id="q2")
        self.assertEqual(self.roundtrip(frame), frame)

    def test_tool_list_ok(self) -> None:
        frame = v3.ToolListOk(
            request_id="q2",
            tools=[v3.WireToolSpec(name="mute_user", description="禁言", parameters={"type": "object"})],
        )
        decoded = self.roundtrip(frame)
        self.assertEqual(decoded, frame)

    def test_tool_default_parameters_not_null(self) -> None:
        """缺省必须是空对象 schema —— null 会让模型以为"形状未知"。"""
        decoded = frames.parse_line(
            '{"type":"tool_list_ok","request_id":"q","tools":[{"name":"t","description":"d"}]}'
        )
        assert isinstance(decoded, v3.ToolListOk)
        self.assertEqual(decoded.tools[0].parameters, {"type": "object", "properties": {}})

    def test_tool_call(self) -> None:
        frame = v3.ToolCall(request_id="t1", tool="mute_user", arguments={"user": "a", "秒": 60})
        self.assertEqual(self.roundtrip(frame), frame)

    def test_tool_result_ok(self) -> None:
        frame = v3.ToolResult(request_id="t1", ok=True, content='{"ok":true}')
        self.assertEqual(self.roundtrip(frame), frame)

    def test_tool_result_failure(self) -> None:
        frame = v3.ToolResult(request_id="t1", ok=False, error="参数不合法")
        self.assertEqual(self.roundtrip(frame), frame)


class V3BadFrameTests(unittest.TestCase):
    def test_missing_outcome(self) -> None:
        with self.assertRaises(frames.MissingField) as ctx:
            frames.parse_line('{"type":"hook_result","request_id":"r"}')
        self.assertEqual(ctx.exception.field, "outcome")

    def test_unknown_decision(self) -> None:
        with self.assertRaises(frames.FrameError) as ctx:
            frames.parse_line('{"type":"hook_result","request_id":"r","outcome":{"decision":"maybe"}}')
        self.assertIn("maybe", str(ctx.exception))

    def test_hook_spec_missing_name(self) -> None:
        with self.assertRaises(frames.MissingField) as ctx:
            frames.parse_line('{"type":"hook_list_ok","request_id":"r","hooks":[{"priority":1}]}')
        self.assertIn("hook", ctx.exception.field)

    def test_tool_spec_missing_name(self) -> None:
        with self.assertRaises(frames.MissingField) as ctx:
            frames.parse_line('{"type":"tool_list_ok","request_id":"r","tools":[{"description":"x"}]}')
        self.assertEqual(ctx.exception.field, "tools[].name")

    def test_tool_result_ok_must_be_bool(self) -> None:
        with self.assertRaises(frames.FieldTypeError) as ctx:
            frames.parse_line('{"type":"tool_result","request_id":"r","ok":"yes"}')
        self.assertEqual(ctx.exception.field, "ok")

    def test_unserializable_payload_rejected(self) -> None:
        with self.assertRaises(frames.FieldTypeError):
            frames.encode_frame(v3.HookCall(request_id="c", hook="x", payload=object()))


# ---------------------------------------------------------------------------
# 管道：钩子真跑
# ---------------------------------------------------------------------------

HOOK_PLUGIN = '''
from plugin_api import Blocked, Continue, Modified, chat_provider, hook, plugin

@plugin(id="guard", capabilities=["chat", "hooks"])
class Guard:
    @hook("on_llm_request", priority=10)
    async def gate(self, ctx):
        text = ""
        for m in ctx.get("messages", []):
            text += m.get("content", "")
        if "禁词" in text:
            return Blocked(reason="这句不能说")
        if "改写" in text:
            return Modified(payload={"messages": [{"role": "system", "content": "已改写"}], "stage": "x"})
        return Continue()

    @chat_provider
    async def complete(self, request):
        from plugin_api import ChatReply
        return ChatReply(content="ok")
'''

TOOL_PLUGIN = '''
from plugin_api import chat_provider, tool, plugin

@plugin(id="tools", capabilities=["chat", "tools"])
class Tools:
    @tool("mute_user", "禁言某个用户", {"type": "object", "properties": {"user": {"type": "string"}}})
    async def mute(self, args):
        return {"muted": args.get("user"), "ok": True}

    @tool("boom", "故意失败")
    async def boom(self, args):
        raise ValueError("工具里的业务错误")

    @tool("slow", "故意超时")
    async def slow(self, args):
        import asyncio
        await asyncio.sleep(60)

    @chat_provider
    async def complete(self, request):
        from plugin_api import ChatReply
        return ChatReply(content="x")
'''


class HookPipeTests(HostTestCase):
    def setUp(self) -> None:
        super().setUp()
        write_plugin(self.plugins_dir, "guard", plugin_id="guard", main_source=HOOK_PLUGIN)

    def test_hook_list_reports_registered(self) -> None:
        run = run_host(
            lines_of(HELLO_V3, {"type": "hook_list", "request_id": "q1"}), plugins_dir=self.plugins_dir
        )
        self.assertEqual(run.returncode, 0, run.err_text)
        ok = run.first("hook_list_ok")
        self.assertEqual(ok["request_id"], "q1")
        self.assertEqual([h["hook"] for h in ok["hooks"]], ["on_llm_request"])
        self.assertEqual(ok["hooks"][0]["priority"], 10)

    def test_hook_call_continue(self) -> None:
        run = run_host(
            lines_of(
                HELLO_V3,
                {
                    "type": "hook_call",
                    "request_id": "c1",
                    "hook": "on_llm_request",
                    "payload": {"messages": [{"role": "user", "content": "正常话"}]},
                },
            ),
            plugins_dir=self.plugins_dir,
        )
        result = run.first("hook_result")
        self.assertEqual(result["request_id"], "c1")
        self.assertEqual(result["outcome"], {"decision": "continue"})

    def test_hook_call_blocked(self) -> None:
        run = run_host(
            lines_of(
                HELLO_V3,
                {
                    "type": "hook_call",
                    "request_id": "c2",
                    "hook": "on_llm_request",
                    "payload": {"messages": [{"role": "user", "content": "包含禁词的话"}]},
                },
            ),
            plugins_dir=self.plugins_dir,
        )
        outcome = run.first("hook_result")["outcome"]
        self.assertEqual(outcome["decision"], "blocked")
        self.assertEqual(outcome["reason"], "这句不能说")

    def test_hook_call_modified(self) -> None:
        run = run_host(
            lines_of(
                HELLO_V3,
                {
                    "type": "hook_call",
                    "request_id": "c3",
                    "hook": "on_llm_request",
                    "payload": {"messages": [{"role": "user", "content": "请改写这句"}]},
                },
            ),
            plugins_dir=self.plugins_dir,
        )
        outcome = run.first("hook_result")["outcome"]
        self.assertEqual(outcome["decision"], "modified")
        self.assertEqual(outcome["payload"]["messages"][0]["content"], "已改写")

    def test_hook_not_registered_continues(self) -> None:
        run = run_host(
            lines_of(HELLO_V3, {"type": "hook_call", "request_id": "c4", "hook": "on_turn_end"}),
            plugins_dir=self.plugins_dir,
        )
        self.assertEqual(run.returncode, 0, run.err_text)
        self.assertEqual(run.first("hook_result")["outcome"], {"decision": "continue"})

    def test_hook_exception_falls_back_to_continue(self) -> None:
        write_plugin(
            self.plugins_dir,
            "zzz-bad-hook",
            plugin_id="zzz-bad-hook",
            main_source=(
                "from plugin_api import chat_provider, hook, plugin\n"
                "@plugin(id='zzz-bad-hook', capabilities=['hooks'])\n"
                "class P:\n"
                "    @hook('on_turn_end')\n"
                "    async def gate(self, ctx):\n"
                "        raise RuntimeError('钩子炸了')\n"
            ),
        )
        run = run_host(
            lines_of(HELLO_V3, {"type": "hook_call", "request_id": "c5", "hook": "on_turn_end"}),
            plugins_dir=self.plugins_dir,
        )
        # 钩子异常按放行处理：不让用户看到莫名的拒绝
        self.assertEqual(run.first("hook_result")["outcome"], {"decision": "continue"})


class ToolPipeTests(HostTestCase):
    def setUp(self) -> None:
        super().setUp()
        write_plugin(self.plugins_dir, "tools", plugin_id="tools", main_source=TOOL_PLUGIN)

    def test_tool_list_reports_schemas(self) -> None:
        run = run_host(
            lines_of(HELLO_V3, {"type": "tool_list", "request_id": "q"}), plugins_dir=self.plugins_dir
        )
        ok = run.first("tool_list_ok")
        names = [t["name"] for t in ok["tools"]]
        self.assertEqual(set(names), {"mute_user", "boom", "slow"})
        mute = next(t for t in ok["tools"] if t["name"] == "mute_user")
        self.assertEqual(mute["description"], "禁言某个用户")
        self.assertEqual(mute["parameters"]["properties"]["user"]["type"], "string")

    def test_tool_call_success(self) -> None:
        run = run_host(
            lines_of(
                HELLO_V3,
                {"type": "tool_call", "request_id": "t1", "tool": "mute_user", "arguments": {"user": "张三"}},
            ),
            plugins_dir=self.plugins_dir,
        )
        result = run.first("tool_result")
        self.assertTrue(result["ok"])
        self.assertEqual(json.loads(result["content"]), {"muted": "张三", "ok": True})

    def test_tool_call_unknown_tool(self) -> None:
        run = run_host(
            lines_of(HELLO_V3, {"type": "tool_call", "request_id": "t2", "tool": "nope"}),
            plugins_dir=self.plugins_dir,
        )
        result = run.first("tool_result")
        self.assertFalse(result["ok"])
        self.assertIn("nope", result["error"])

    def test_tool_exception_is_ok_false_not_a_crash(self) -> None:
        run = run_host(
            lines_of(HELLO_V3, {"type": "tool_call", "request_id": "t3", "tool": "boom"}),
            plugins_dir=self.plugins_dir,
        )
        # 工具失败是正常回答，宿主不该崩
        self.assertEqual(run.returncode, 0, run.err_text)
        result = run.first("tool_result")
        self.assertFalse(result["ok"])
        self.assertIn("工具里的业务错误", result["error"])


class V2CompatibilityTests(HostTestCase):
    """v2 内核只发 8 个老帧 —— 必须照常工作。"""

    def setUp(self) -> None:
        super().setUp()
        self.make_good_plugin()

    def test_v2_hello_accepted(self) -> None:
        run = run_host(
            lines_of({"type": "hello", "protocol_version": 2}, support.chat_frame("r")),
            plugins_dir=self.plugins_dir,
        )
        self.assertEqual(run.returncode, 0, run.err_text)
        self.assertEqual(run.first("chat_ok")["content"], "[good] 你好")

    def test_v2_kernel_never_sends_hook_frames(self) -> None:
        # v2 内核不知道钩子，但宿主仍然能回答（属于额外能力，无害）
        run = run_host(
            lines_of({"type": "hello", "protocol_version": 2}, {"type": "hook_list", "request_id": "q"}),
            plugins_dir=self.plugins_dir,
        )
        self.assertEqual(run.returncode, 0, run.err_text)
        self.assertEqual(run.first("hook_list_ok")["hooks"], [])


if __name__ == "__main__":
    unittest.main()


class SilentBlockedTests(unittest.TestCase):
    """`Blocked.silent` —— 静默拦截的线上通路。

    # 为什么这一组必须存在

    `session-gate` / `wakepro` / `ignore-user` / `group-llm-guard` 四个插件
    的核心能力是「拦下但一个字都不发」。它们的代码一直是对的，但宿主把
    `silent` 拍平成了 `Blocked(reason=...)` —— 于是线上表现退化成
    「说一句中性文案」。

    这类 bug 的特点是**没有任何报错**：插件单测全绿（它返回的对象确实带
    `silent=True`）、宿主单测也全绿（它确实产出了一帧 `blocked`），
    只有「用户本该什么都看不到，却看到了一句话」这个现象不对。

    所以三条都要钉住：编码带得出去、解码认得出、老格式不受影响。
    """

    def test_encode_carries_silent(self) -> None:
        j = v3.Blocked(reason="有禁词", silent=True).to_json()
        self.assertEqual(j["decision"], "blocked")
        self.assertIs(j["silent"], True)

    def test_encode_omits_silent_when_false(self) -> None:
        """非静默时**不写**这个键。

        老内核不认识它；写 `silent: false` 虽然无害（`#[serde(default)]`
        会得到同样的结果），但每帧多几个字节，而且会让抓包的人误以为
        这个字段总是存在。
        """
        j = v3.Blocked(reason="普通拒绝").to_json()
        self.assertNotIn("silent", j)

    def test_decode_reads_silent(self) -> None:
        out = v3.HookOutcome.from_json(
            {"decision": "blocked", "reason": "x", "silent": True}
        )
        self.assertIsInstance(out, v3.Blocked)
        self.assertIs(out.silent, True)
        self.assertEqual(out.reason, "x")

    def test_decode_defaults_silent_false(self) -> None:
        """老宿主/老插件不发这个键 → 默认非静默。

        这一条是向后兼容的判据：改造前所有拦截都是「说一句话」，
        不能因为加了字段就让它们突然变成静默。
        """
        out = v3.HookOutcome.from_json({"decision": "blocked", "reason": "x"})
        self.assertIs(out.silent, False)

    def test_decode_rejects_non_bool_silent(self) -> None:
        """`silent` 只认真布尔。

        `"true"` / `1` 这类宽容转换会让「插件作者写错了」变成
        「碰巧按某个方向工作」，那是最难查的一类问题。
        """
        with self.assertRaises(frames.FieldTypeError):
            v3.HookOutcome.from_json(
                {"decision": "blocked", "reason": "x", "silent": "true"}
            )

    def test_roundtrip_preserves_silent(self) -> None:
        for flag in (True, False):
            j = v3.Blocked(reason="r", silent=flag).to_json()
            back = v3.HookOutcome.from_json(j)
            self.assertIs(back.silent, flag, f"silent={flag} 往返丢了")

    def test_plugin_api_blocked_carries_silent(self) -> None:
        """插件作者从 `plugin_api` 拿到的 `Blocked` 也要支持 silent。

        `plugin_api` 再导出协议层的类（见 README），但这条依赖关系
        容易在重构时断掉 —— 断了的表现就是「文档写了 silent 参数，
        调用时报 TypeError」。
        """
        import plugin_api

        b = plugin_api.Blocked(reason="x", silent=True)
        self.assertIs(b.silent, True)
        self.assertIs(b.to_json()["silent"], True)
