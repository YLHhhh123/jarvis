"""装饰器与注册表测试（不起进程）。"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import support  # noqa: F401

import plugin_api
from plugin_api import (
    Blocked,
    ChatReply,
    Continue,
    Modified,
    Registry,
    chat_provider,
    hook,
    plugin,
    tool,
)


class RegistryIsolationTests(unittest.TestCase):
    """每个用例用独立注册表 —— 全局状态会让测试互相污染。"""

    def setUp(self) -> None:
        self.registry = Registry()

    def test_declare_registers_plugin(self) -> None:
        @plugin(id="demo", version="1.2.3", description="说明", registry=self.registry)
        class Demo:
            pass

        record = self.registry.plugins["demo"]
        self.assertEqual(record.version, "1.2.3")
        self.assertEqual(record.description, "说明")
        self.assertIs(record.cls, Demo)
        # 只声明，不实例化
        self.assertIsNone(record.instance)
        self.assertFalse(record.loaded)

    def test_hook_is_registered(self) -> None:
        @plugin(id="demo", registry=self.registry)
        class Demo:
            @hook("on_llm_request")
            async def gate(self, ctx):
                return Continue()

        records = self.registry.hooks_for("on_llm_request")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].plugin_id, "demo")
        self.assertEqual(records[0].attr_name, "gate")

    def test_tool_is_registered_with_schema(self) -> None:
        schema = {"type": "object", "properties": {"user": {"type": "string"}}}

        @plugin(id="demo", registry=self.registry)
        class Demo:
            @tool("mute_user", "禁言某个用户", schema)
            async def mute(self, args):
                return {"ok": True}

        record = self.registry.get_tool("mute_user")
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record.description, "禁言某个用户")
        self.assertEqual(record.schema, schema)
        self.assertEqual(record.plugin_id, "demo")

    def test_tool_default_schema(self) -> None:
        @plugin(id="demo", registry=self.registry)
        class Demo:
            @tool("noop")
            async def noop(self, args):
                return None

        record = self.registry.get_tool("noop")
        assert record is not None
        self.assertEqual(record.schema, {"type": "object", "properties": {}})

    def test_chat_provider_is_registered(self) -> None:
        @plugin(id="demo", registry=self.registry)
        class Demo:
            @chat_provider
            async def complete(self, request):
                return ChatReply(content="hi")

        self.assertEqual(len(self.registry.providers), 1)
        self.assertEqual(self.registry.providers[0].attr_name, "complete")

    def test_chat_provider_called_without_parens_and_with(self) -> None:
        @plugin(id="demo", registry=self.registry)
        class Demo:
            @chat_provider
            async def a(self, request):
                return ChatReply(content="a")

            @chat_provider(priority=5)
            async def b(self, request):
                return ChatReply(content="b")

        names = [p.attr_name for p in self.registry.providers]
        self.assertIn("a", names)
        self.assertIn("b", names)

    def test_all_three_on_one_class(self) -> None:
        @plugin(id="multi", registry=self.registry)
        class Multi:
            @hook("on_llm_request")
            async def gate(self, ctx):
                return Continue()

            @tool("t1", "工具")
            async def t1(self, args):
                return None

            @chat_provider
            async def complete(self, request):
                return ChatReply(content="x")

        self.assertIn("on_llm_request", self.registry.hooks)
        self.assertIn("t1", self.registry.tools)
        self.assertEqual(len(self.registry.providers), 1)

    def test_duplicate_plugin_id_warns(self) -> None:
        @plugin(id="dup", registry=self.registry)
        class First:
            pass

        @plugin(id="dup", registry=self.registry)
        class Second:
            pass

        self.assertIs(self.registry.plugins["dup"].cls, First)
        self.assertTrue(any("重复" in w for w in self.registry.warnings))

    def test_duplicate_tool_name_warns(self) -> None:
        @plugin(id="p1", registry=self.registry)
        class P1:
            @tool("same")
            async def a(self, args):
                return None

        @plugin(id="p2", registry=self.registry)
        class P2:
            @tool("same")
            async def b(self, args):
                return None

        self.assertEqual(self.registry.tools["same"].plugin_id, "p1")
        self.assertTrue(any("撞名" in w for w in self.registry.warnings))

    def test_inherited_members_are_scanned(self) -> None:
        class Base:
            @hook("base_hook")
            async def base_gate(self, ctx):
                return Continue()

        @plugin(id="child", registry=self.registry)
        class Child(Base):
            pass

        self.assertIn("base_hook", self.registry.hooks)

    def test_invalid_plugin_id_rejected(self) -> None:
        with self.assertRaises(ValueError):
            plugin(id="", registry=self.registry)

    def test_unknown_capability_rejected(self) -> None:
        with self.assertRaises(ValueError):
            plugin(id="x", capabilities=["teleport"], registry=self.registry)

    def test_hook_requires_function(self) -> None:
        with self.assertRaises(TypeError):
            hook("x")(42)

    def test_tool_requires_mapping_schema(self) -> None:
        with self.assertRaises(TypeError):
            tool("x", schema=["not", "a", "dict"])


class BindingTests(unittest.TestCase):
    """``Registry.bind`` 把实例挂到注册项上。"""

    def setUp(self) -> None:
        self.registry = Registry()

        @plugin(id="demo", registry=self.registry)
        class Demo:
            def __init__(self) -> None:
                self.calls: list[str] = []

            @chat_provider
            async def complete(self, request):
                self.calls.append("complete")
                return ChatReply(content="ok")

            @tool("ping")
            async def ping(self, args):
                return {"pong": True}

        self.registry.bind("demo", Demo())

    def test_loaded_ids_after_bind(self) -> None:
        self.assertEqual(self.registry.loaded_ids(), ["demo"])

    def test_bound_method_is_usable(self) -> None:
        provider = self.registry.providers[0]
        result = asyncio.run(plugin_api.invoke(provider.callable(), {"messages": []}))
        self.assertIsInstance(result, ChatReply)
        self.assertEqual(result.content, "ok")
        self.assertEqual(self.registry.plugins["demo"].instance.calls, ["complete"])

    def test_bound_tool_is_usable(self) -> None:
        record = self.registry.get_tool("ping")
        assert record is not None
        self.assertEqual(asyncio.run(plugin_api.invoke(record.callable(), {})), {"pong": True})

    def test_mark_failed_hides_plugin(self) -> None:
        self.registry.mark_failed("demo", "坏了")
        self.assertEqual(self.registry.loaded_ids(), [])
        self.assertEqual(self.registry.failed(), [("demo", "坏了")])
        # 失败后 provider 不该再被选中
        self.assertEqual(self.registry.usable_providers(), [])

    def test_capability_filtering(self) -> None:
        registry = Registry()

        @plugin(id="chat-only", capabilities=["chat"], registry=registry)
        class ChatOnly:
            @chat_provider
            async def complete(self, request):
                return ChatReply(content="x")

        @plugin(id="tool-only", capabilities=["tools"], registry=registry)
        class ToolOnly:
            @tool("t")
            async def t(self, args):
                return None

        registry.bind("chat-only", ChatOnly())
        registry.bind("tool-only", ToolOnly())
        # 只有声明了 chat 能力的插件会进 provider 列表
        self.assertEqual([p.plugin_id for p in registry.usable_providers()], ["chat-only"])


class DescribeForTests(unittest.TestCase):
    def test_empty_wants_means_everything(self) -> None:
        registry = Registry()

        @plugin(id="p", registry=registry)
        class P:
            @chat_provider
            async def complete(self, request):
                return ChatReply(content="x")

            @tool("t")
            async def t(self, args):
                return None

        registry.bind("p", P())
        offered = registry.describe_for([])
        self.assertEqual(offered[plugin_api.CAP_CHAT], ["p"])
        self.assertEqual(offered[plugin_api.CAP_TOOLS], ["p"])

    def test_specific_wants(self) -> None:
        registry = Registry()

        @plugin(id="p", registry=registry)
        class P:
            @chat_provider
            async def complete(self, request):
                return ChatReply(content="x")

        registry.bind("p", P())
        offered = registry.describe_for(["chat"])
        self.assertEqual(list(offered), ["chat"])
        self.assertEqual(offered["chat"], ["p"])


class HookResultTests(unittest.TestCase):
    """钩子返回值是普通数据类，能构造就够 —— 语义由内核解释。"""

    def test_constructors(self) -> None:
        self.assertIsInstance(Continue(), Continue)
        # Modified 只有 payload —— 与 plugin.rs 的 HookOutcome::Modified 一致
        self.assertEqual(Modified(payload={"a": 1}).payload, {"a": 1})
        self.assertEqual(Blocked(reason="不许").reason, "不许")

    def test_outcome_classes_are_shared_with_protocol(self) -> None:
        """plugin_api 与 frames_v3 必须是**同一批类**。

        分开定义会让插件作者写的 Blocked 不被宿主认出来 —— 拦下静默失效。
        """
        import frames_v3

        self.assertIs(Continue, frames_v3.Continue)
        self.assertIs(Modified, frames_v3.Modified)
        self.assertIs(Blocked, frames_v3.Blocked)

    def test_chat_reply_defaults(self) -> None:
        reply = ChatReply(content="x")
        self.assertEqual(reply.model, "")
        self.assertTrue(reply.saw_finish)
        self.assertIsNone(reply.usage)


class InvokeTests(unittest.TestCase):
    """``invoke`` 要能吃同步与异步两种插件方法。"""

    def test_sync_function(self) -> None:
        self.assertEqual(asyncio.run(plugin_api.invoke(lambda: 42)), 42)

    def test_async_function(self) -> None:
        async def coro():
            return "async"

        self.assertEqual(asyncio.run(plugin_api.invoke(coro)), "async")

    def test_sync_returning_awaitable(self) -> None:
        async def inner():
            return "inner"

        self.assertEqual(asyncio.run(plugin_api.invoke(lambda: inner())), "inner")

    def test_exception_propagates(self) -> None:
        def boom():
            raise RuntimeError("炸")

        with self.assertRaises(RuntimeError):
            asyncio.run(plugin_api.invoke(boom))


if __name__ == "__main__":
    unittest.main()
