"""mm-router 的单元测试。

六块：

1. 图片识别 —— Mapping / 对象两种形态、`collect_image_urls` 三字段顺序
2. provider 能力 —— id 白名单、modalities、十来个标志字段、嵌套字典、未知
3. 路由决策 —— 四道闸
4. 确认窗口 —— 开关、消费递减、跨会话、关闭
5. 图片描述 —— prompt 结构、包装成 system 消息、要不要写的四个条件
6. 钩子与工具 —— `Modified{model}` / `Modified{system_append}`、缺口上报

本插件没有平台动作（`requires_actions = []`），全部用例在默认客户端下跑通。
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

import plugin_api  # noqa: E402
import plugin_test_support as sup  # noqa: E402

mm = sup.load_plugin_module(HERE, alias="mm_router")


class HookCtx:
    def __init__(self, hook_name: str, payload: dict) -> None:
        self.hook = hook_name
        self.payload = payload


class ImageDetectTest(unittest.TestCase):
    def test_mapping_segment(self):
        self.assertTrue(mm.is_image_segment({"type": "image", "data": {}}))

    def test_case_variant(self):
        self.assertTrue(mm.is_image_segment({"type": "Image"}))

    def test_non_image(self):
        self.assertFalse(mm.is_image_segment({"type": "text", "data": {"text": "x"}}))

    def test_bad_input(self):
        self.assertFalse(mm.is_image_segment(None))
        self.assertFalse(mm.is_image_segment(42))

    def test_message_has_image(self):
        self.assertTrue(mm.message_has_image([{"type": "image"}]))
        self.assertFalse(mm.message_has_image([{"type": "text"}]))
        self.assertFalse(mm.message_has_image([]))
        self.assertFalse(mm.message_has_image(None))

    def test_collect_url(self):
        urls = mm.collect_image_urls([{"type": "image", "data": {"url": "http://x/a.png"}}])
        self.assertEqual(urls, ["http://x/a.png"])

    def test_collect_falls_back_to_file(self):
        urls = mm.collect_image_urls([{"type": "image", "data": {"file": "a.png"}}])
        self.assertEqual(urls, ["a.png"])

    def test_collect_falls_back_to_path(self):
        urls = mm.collect_image_urls([{"type": "image", "data": {"path": "/tmp/a.png"}}])
        self.assertEqual(urls, ["/tmp/a.png"])

    def test_collect_prefers_url_over_file(self):
        urls = mm.collect_image_urls(
            [{"type": "image", "data": {"url": "http://x/a.png", "file": "b.png"}}]
        )
        self.assertEqual(urls, ["http://x/a.png"])

    def test_collect_skips_non_image(self):
        urls = mm.collect_image_urls([{"type": "text", "data": {"url": "http://x"}}])
        self.assertEqual(urls, [])

    def test_collect_dedupes(self):
        urls = mm.collect_image_urls(
            [
                {"type": "image", "data": {"url": "a"}},
                {"type": "image", "data": {"url": "a"}},
            ]
        )
        self.assertEqual(urls, ["a"])

    def test_collect_empty(self):
        self.assertEqual(mm.collect_image_urls(None), [])
        self.assertEqual(mm.collect_image_urls([]), [])

    def test_object_segment(self):
        class Seg:
            type = "image"
            url = "http://x/a.png"
            file = None
            path = None

        self.assertTrue(mm.is_image_segment(Seg()))
        self.assertEqual(mm.collect_image_urls([Seg()]), ["http://x/a.png"])


class VisionSupportTest(unittest.TestCase):
    def test_empty_descriptor(self):
        self.assertFalse(mm.provider_supports_vision(None))
        self.assertFalse(mm.provider_supports_vision({}))

    def test_vision_id_whitelist(self):
        self.assertTrue(
            mm.provider_supports_vision({"id": "gpt-4o"}, vision_ids=["gpt-4o"])
        )
        self.assertFalse(
            mm.provider_supports_vision({"id": "other"}, vision_ids=["gpt-4o"])
        )

    def test_modalities_image(self):
        self.assertTrue(mm.provider_supports_vision({"modalities": ["text", "image"]}))
        self.assertFalse(mm.provider_supports_vision({"modalities": ["text"]}))

    def test_flag_true(self):
        for key in mm.VISION_FLAG_KEYS:
            with self.subTest(key=key):
                self.assertTrue(mm.provider_supports_vision({key: True}))

    def test_flag_false_string(self):
        self.assertFalse(mm.provider_supports_vision({"supports_vision": "false"}))
        self.assertFalse(mm.provider_supports_vision({"supports_vision": "no"}))

    def test_flag_truthy_string(self):
        self.assertTrue(mm.provider_supports_vision({"supports_vision": "yes"}))

    def test_flag_list(self):
        self.assertTrue(mm.provider_supports_vision({"capabilities": ["vision", "tools"]}))

    def test_flag_dict(self):
        self.assertTrue(
            mm.provider_supports_vision({"capabilities": {"vision": True}})
        )

    def test_nested_dict_bool(self):
        self.assertTrue(
            mm.provider_supports_vision({"provider_config": {"supports_multimodal": True}})
        )

    def test_metadata_text(self):
        self.assertTrue(mm.provider_supports_vision({"metadata": "multimodal model"}))

    def test_unknown(self):
        self.assertFalse(mm.provider_supports_vision({"id": "text-only", "modalities": ["text"]}))

    def test_describe(self):
        info = mm.describe_provider(
            {"id": "a", "name": "A", "modalities": ["image"]}, vision_ids=[]
        )
        self.assertTrue(info["supports_vision"])
        self.assertEqual(info["id"], "a")
        self.assertEqual(info["modalities"], ["image"])

    def test_describe_garbage(self):
        info = mm.describe_provider(None)
        self.assertEqual(info["id"], "")
        self.assertFalse(info["supports_vision"])


class DecideRouteTest(unittest.TestCase):
    def test_no_image(self):
        decision = mm.decide_route(has_image=False, target_id="mm")
        self.assertFalse(decision["route"])
        self.assertEqual(decision["reason"], "no_image")

    def test_no_target(self):
        decision = mm.decide_route(has_image=True, target_id="")
        self.assertFalse(decision["route"])
        self.assertEqual(decision["reason"], "no_target")

    def test_already_target(self):
        decision = mm.decide_route(has_image=True, current_id="mm", target_id="mm")
        self.assertFalse(decision["route"])
        self.assertEqual(decision["reason"], "already_target")

    def test_already_vision(self):
        decision = mm.decide_route(
            has_image=True, current_id="gpt-4o", target_id="mm", current_supports_vision=True
        )
        self.assertFalse(decision["route"])
        self.assertEqual(decision["reason"], "already_vision")

    def test_routed(self):
        decision = mm.decide_route(has_image=True, current_id="small", target_id="mm")
        self.assertTrue(decision["route"])
        self.assertEqual(decision["target"], "mm")
        self.assertEqual(decision["reason"], "routed")

    def test_routed_without_current(self):
        decision = mm.decide_route(has_image=True, target_id="mm")
        self.assertTrue(decision["route"])


class ConfirmWindowTest(unittest.TestCase):
    def test_open_and_consume(self):
        window = mm.ConfirmWindow(turns=3)
        self.assertEqual(window.open("s"), 3)
        self.assertTrue(window.consume("s"))
        self.assertTrue(window.consume("s"))
        self.assertTrue(window.consume("s"))
        self.assertFalse(window.consume("s"))

    def test_consume_without_open(self):
        self.assertFalse(mm.ConfirmWindow(turns=3).consume("s"))

    def test_left_counts_down(self):
        window = mm.ConfirmWindow(turns=2)
        window.open("s")
        self.assertEqual(window.left("s"), 2)
        window.consume("s")
        self.assertEqual(window.left("s"), 1)
        window.consume("s")
        self.assertEqual(window.left("s"), 0)

    def test_sessions_independent(self):
        window = mm.ConfirmWindow(turns=2)
        window.open("a")
        window.open("b")
        window.consume("a")
        self.assertEqual(window.left("a"), 1)
        self.assertEqual(window.left("b"), 2)

    def test_min_turns(self):
        window = mm.ConfirmWindow(turns=0)
        self.assertEqual(window.open("s"), 1)

    def test_close(self):
        window = mm.ConfirmWindow(turns=3)
        window.open("s")
        self.assertTrue(window.close("s"))
        self.assertFalse(window.close("s"))

    def test_clear(self):
        window = mm.ConfirmWindow(turns=3)
        window.open("a")
        window.open("b")
        window.clear()
        self.assertEqual(window.remaining, {})


class DescribeTest(unittest.TestCase):
    def test_build_prompt(self):
        prompt = mm.build_describe_prompt(
            user_text="这是什么", image_urls=["http://x/a.png"], contexts=[{"role": "user"}]
        )
        self.assertEqual(prompt["system"], mm.IMAGE_DESCRIPTION_SYSTEM_PROMPT)
        self.assertIn("这是什么", prompt["user"])
        self.assertIn("120-300 字", prompt["user"])
        self.assertEqual(prompt["image_urls"], ["http://x/a.png"])
        self.assertEqual(prompt["frame"], "as_system_message")

    def test_build_prompt_empty_text(self):
        prompt = mm.build_describe_prompt(image_urls=["x"])
        self.assertIn("[图片]", prompt["user"])

    def test_build_prompt_filters_urls(self):
        prompt = mm.build_describe_prompt(image_urls=["x", "", "  "])
        self.assertEqual(prompt["image_urls"], ["x"])

    def test_merge(self):
        message = mm.merge_description("一只猫")
        self.assertEqual(message["role"], "system")
        self.assertIn(mm.DESCRIPTION_PREFIX, message["content"])
        self.assertIn("一只猫", message["content"])

    def test_merge_truncates(self):
        message = mm.merge_description("字" * 5000)
        self.assertLessEqual(len(message["content"]), mm.MAX_DESCRIPTION_CHARS + len(mm.DESCRIPTION_PREFIX) + 1)

    def test_merge_empty(self):
        self.assertIsNone(mm.merge_description(""))
        self.assertIsNone(mm.merge_description("   "))

    def test_should_describe_all_true(self):
        self.assertTrue(
            mm.should_describe(routed=True, described=False, has_image=True, role="assistant")
        )

    def test_should_describe_any_false(self):
        cases = [
            {"routed": False, "described": False, "has_image": True, "role": "assistant"},
            {"routed": True, "described": True, "has_image": True, "role": "assistant"},
            {"routed": True, "described": False, "has_image": False, "role": "assistant"},
            {"routed": True, "described": False, "has_image": True, "role": "user"},
        ]
        for case in cases:
            with self.subTest(case=case):
                self.assertFalse(mm.should_describe(**case))


class PluginTest(unittest.TestCase):
    def setUp(self) -> None:
        self.shell = sup.activate(mm)
        self.plugin = self.shell.instance
        self.plugin.enabled = True
        self.plugin.target_id = "gpt-4o"
        self.plugin.vision_ids = {"vision-a"}
        self.plugin.confirm = mm.ConfirmWindow(turns=2)

    def _call(self, method: str, payload: dict):
        coro = plugin_api.invoke(getattr(self.plugin, method), HookCtx("on_llm_request", payload))
        return plugin_api.run_sync(coro)

    def test_tools_registered(self):
        for expected in (
            "mm_decide",
            "mm_extract_images",
            "mm_describe_prompt",
            "mm_merge_description",
            "mm_provider_support",
            "mm_confirm_state",
            "mm_capabilities",
        ):
            self.assertIn(expected, self.shell.tool_names())

    def test_hooks_registered(self):
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            record = plugin_api.PluginRecord(
                plugin_id=mm.PLUGIN_ID,
                capabilities=frozenset({plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS}),
                cls=mm.MultimodalRouterPlugin,
            )
            registry.declare(record)
            plugin_api._scan_members(registry, record, mm.MultimodalRouterPlugin)
        hooks = registry.hooks_for("on_llm_request")
        self.assertEqual(len(hooks), 2)
        self.assertEqual([h.priority for h in hooks], [20, 21])

    def test_route_hook_returns_model(self):
        outcome = self._call("route_model", {"has_image": True, "ident": {"session_id": "s1"}})
        self.assertIsInstance(outcome, plugin_api.Modified)
        self.assertEqual(outcome.payload["model"], "gpt-4o")

    def test_route_hook_no_image(self):
        outcome = self._call("route_model", {"has_image": False, "ident": {"session_id": "s1"}})
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_route_hook_uses_image_urls(self):
        outcome = self._call(
            "route_model", {"image_urls": ["x"], "ident": {"session_id": "s1"}}
        )
        self.assertIsInstance(outcome, plugin_api.Modified)

    def test_route_hook_skips_when_already_vision(self):
        outcome = self._call(
            "route_model",
            {
                "has_image": True,
                "current_provider": {"id": "vision-a"},
                "ident": {"session_id": "s1"},
            },
        )
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_route_hook_skips_when_disabled(self):
        self.plugin.enabled = False
        outcome = self._call("route_model", {"has_image": True})
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_route_hook_no_target(self):
        self.plugin.target_id = ""
        outcome = self._call("route_model", {"has_image": True})
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_route_hook_opens_confirm_window(self):
        self._call("route_model", {"has_image": True, "ident": {"session_id": "s1"}})
        self.assertEqual(self.plugin.confirm.left("s1"), 2)

    def test_confirm_hook_appends(self):
        self._call("route_model", {"has_image": True, "ident": {"session_id": "s1"}})
        outcome = self._call("append_confirm_hint", {"ident": {"session_id": "s1"}})
        self.assertIsInstance(outcome, plugin_api.Modified)
        self.assertIn("多模态", outcome.payload["system_append"])
        self.assertEqual(self.plugin.confirm.left("s1"), 1)

    def test_confirm_hook_expires(self):
        self._call("route_model", {"has_image": True, "ident": {"session_id": "s1"}})
        self._call("append_confirm_hint", {"ident": {"session_id": "s1"}})
        self._call("append_confirm_hint", {"ident": {"session_id": "s1"}})
        third = self._call("append_confirm_hint", {"ident": {"session_id": "s1"}})
        self.assertIsInstance(third, plugin_api.Continue)

    def test_confirm_hook_without_route(self):
        outcome = self._call("append_confirm_hint", {"ident": {"session_id": "s1"}})
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_decide_tool(self):
        result = self.shell.call("mm_decide", {"has_image": True, "current_id": "small"})
        self.assertTrue(result["route"])
        self.assertEqual(result["target"], "gpt-4o")

    def test_decide_tool_vision(self):
        result = self.shell.call(
            "mm_decide",
            {"has_image": True, "current_provider": {"id": "a", "modalities": ["image"]}},
        )
        self.assertFalse(result["route"])
        self.assertTrue(result["current_supports_vision"])
        self.assertEqual(result["reason"], "already_vision")

    def test_extract_images_tool(self):
        result = self.shell.call(
            "mm_extract_images",
            {"segments": [{"type": "image", "data": {"url": "http://x/a.png"}}]},
        )
        self.assertTrue(result["has_image"])
        self.assertEqual(result["image_urls"], ["http://x/a.png"])

    def test_extract_images_requires_list(self):
        self.assertFalse(self.shell.call("mm_extract_images", {"segments": "x"})["ok"])

    def test_describe_prompt_tool(self):
        result = self.shell.call("mm_describe_prompt", {"image_urls": ["x"], "user_text": "hi"})
        self.assertTrue(result["ok"])
        self.assertIn("llm.generate", result["missing"])
        self.assertEqual(result["prompt"]["image_urls"], ["x"])

    def test_describe_prompt_requires_url(self):
        self.assertFalse(self.shell.call("mm_describe_prompt", {"image_urls": []})["ok"])

    def test_merge_description_tool(self):
        result = self.shell.call("mm_merge_description", {"description": "一只猫"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["message"]["role"], "system")

    def test_merge_description_tool_empty(self):
        self.assertFalse(self.shell.call("mm_merge_description", {"description": ""})["ok"])

    def test_provider_support_tool(self):
        result = self.shell.call("mm_provider_support", {"provider": {"id": "vision-a"}})
        self.assertTrue(result["supports_vision"])
        self.assertEqual(result["id"], "vision-a")

    def test_provider_support_requires_object(self):
        self.assertFalse(self.shell.call("mm_provider_support", {"provider": "x"})["ok"])

    def test_confirm_state_tool(self):
        result = self.shell.call("mm_confirm_state", {"session_id": "s1", "open": True})
        self.assertEqual(result["opened"], 2)
        again = self.shell.call("mm_confirm_state", {"session_id": "s1"})
        self.assertEqual(again["left"], 2)

    def test_confirm_state_requires_session(self):
        self.assertFalse(self.shell.call("mm_confirm_state", {"session_id": ""})["ok"])

    def test_capabilities(self):
        result = self.shell.call("mm_capabilities", {})
        self.assertEqual(result["required_actions"], [])
        self.assertIn("llm.generate", result["unimplemented_actions"])
        self.assertIn("host.list_providers", result["unimplemented_actions"])
        self.assertIn("只影响这一轮", result["note"])


class ManifestTest(unittest.TestCase):
    def test_manifest(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(tuple(data["requires_actions"]), mm.REQUIRED_ACTIONS)
        self.assertEqual(data["status"], "partial")
        self.assertIn("hooks", data["capabilities"])


if __name__ == "__main__":
    unittest.main()
