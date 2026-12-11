"""feature-toggle 的单元测试。

覆盖：功能名推导（extract_feature 原插件语义）、中文别名匹配（match_feature 四种
路径与歧义）、功能清单收集（扫目录 + 显式清单）、状态存储（原子写 / 热加载 /
坏文件沿用内存 / 两级检查链）、群配置解析、整轮网关、工具、注册结果。
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

import plugin_api  # noqa: E402


def _load_main():
    name = f"port_{HERE.name.replace('-', '_')}_main"
    spec = importlib.util.spec_from_file_location(name, HERE / "main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with plugin_api.use_registry(plugin_api.Registry()):
        spec.loader.exec_module(module)
    return module


ft = _load_main()


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


class HookCtx:
    def __init__(self, hook: str, payload: dict) -> None:
        self.hook = hook
        self.payload = payload

    def get(self, key, default=None):
        return self.payload.get(key, default)


class ExtractFeatureTest(unittest.TestCase):
    """`extract_feature` 是原插件的逐字保留 —— 语义不能漂。"""

    def test_plugin_main(self):
        self.assertEqual(ft.extract_feature("data.plugins.astrbot_plugin_wbank.main"), "astrbot_plugin_wbank")

    def test_submodule(self):
        self.assertEqual(
            ft.extract_feature("data.plugins.astrbot_plugin_entertainment.core.pokepro"),
            "astrbot_plugin_entertainment/pokepro",
        )

    def test_deep_submodule(self):
        self.assertEqual(
            ft.extract_feature("data.plugins.astrbot_plugin_x.core.sub.mod.extra"),
            "astrbot_plugin_x/sub",
        )

    def test_non_plugin_path(self):
        for path in ("", "astrbot.api.event", "data.plugins", "data"):
            with self.subTest(path=path):
                self.assertIsNone(ft.extract_feature(path))

    def test_three_part_path_yields_plugin(self):
        """`data.plugins.x` 只有三段时原插件直接取 `parts[2]` —— 语义照抄。"""
        self.assertEqual(ft.extract_feature("data.plugins.x"), "x")


class MatchFeatureTest(unittest.TestCase):
    POOL = [
        "astrbot_plugin_entertainment/pokepro",
        "astrbot_plugin_entertainment/tattle",
        "astrbot_plugin_msg_enhance/wbank",
        "astrbot_plugin_wbank",
    ]

    def test_exact(self):
        self.assertEqual(ft.match_feature("astrbot_plugin_wbank", self.POOL), "astrbot_plugin_wbank")

    def test_chinese_alias(self):
        self.assertEqual(
            ft.match_feature("戳一戳", self.POOL), "astrbot_plugin_entertainment/pokepro"
        )

    def test_alias_with_different_pool(self):
        """别名在池里没有对应项时不能硬匹配。"""
        self.assertIsNone(ft.match_feature("戳一戳", ["其他插件"]))

    def test_unique_submodule_suffix(self):
        self.assertEqual(
            ft.match_feature("wbank", self.POOL), "astrbot_plugin_msg_enhance/wbank"
        )

    def test_ambiguous_suffix_returns_none(self):
        """两个插件都叫 x —— 歧义时必须返回 None，让用户补全。"""
        pool = ["a/x", "b/x"]
        self.assertIsNone(ft.match_feature("x", pool))

    def test_prefix_match(self):
        pool = ["ent/pokepro", "ent/tattle"]
        self.assertIsNone(ft.match_feature("ent", pool))  # 两个候选，歧义
        self.assertEqual(ft.match_feature("ent/pokepro", pool), "ent/pokepro")

    def test_empty(self):
        for query in ("", "   ", None):
            with self.subTest(query=query):
                self.assertIsNone(ft.match_feature(query, self.POOL))  # type: ignore[arg-type]


class CollectFeaturesTest(unittest.TestCase):
    def test_scans_plugin_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("alpha", "beta"):
                (root / name).mkdir()
                (root / name / "plugin.toml").write_bytes(b'id = "x"\n')
            (root / "no-manifest").mkdir()
            (root / "_private").mkdir()
            (root / "_private" / "plugin.toml").write_bytes(b'id = "x"\n')
            found = ft.collect_features(root)
            self.assertEqual(found, ["alpha", "beta"])

    def test_json_manifest_also_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "gamma").mkdir()
            (root / "gamma" / "plugin.json").write_bytes(b'{"id":"gamma"}')
            self.assertEqual(ft.collect_features(root), ["gamma"])

    def test_extra_names_are_merged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "alpha").mkdir()
            (root / "alpha" / "plugin.toml").write_bytes(b'id = "x"\n')
            found = ft.collect_features(root, extra=["alpha/子模块", "llm"])
            self.assertEqual(found, ["alpha", "alpha/子模块", "llm"])

    def test_missing_dir_is_empty(self):
        self.assertEqual(ft.collect_features("/definitely/not/here"), [])


class ParseGroupDisabledTest(unittest.TestCase):
    def test_dict_form(self):
        self.assertEqual(
            ft.parse_group_disabled({"123": ["a", "b"], "456": "c,d"}),
            {"123": ["a", "b"], "456": ["c", "d"]},
        )

    def test_text_form(self):
        self.assertEqual(
            ft.parse_group_disabled(["123:a,b", "456:c"]), {"123": ["a", "b"], "456": ["c"]}
        )

    def test_empty(self):
        for value in ([], {}, "", None):
            with self.subTest(value=value):
                self.assertEqual(ft.parse_group_disabled(value), {})


class FeatureStateTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "state.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_missing_file_uses_config_defaults(self):
        state = ft.FeatureState(
            self.path, global_disabled=["a"], group_disabled={"1": ["b"]}
        )
        self.assertFalse(state.is_enabled("a"))
        self.assertFalse(state.is_enabled("b", "1"))
        self.assertTrue(state.is_enabled("c"))

    def test_set_global_persists(self):
        state = ft.FeatureState(self.path)
        self.assertTrue(state.set_global("x", False))
        data = json.loads(self.path.read_bytes().decode("utf-8"))
        self.assertEqual(data["global_disabled"], ["x"])

    def test_set_global_enable_removes(self):
        state = ft.FeatureState(self.path, global_disabled=["x"])
        state.set_global("x", True)
        self.assertTrue(state.is_enabled("x"))

    def test_set_group(self):
        state = ft.FeatureState(self.path)
        self.assertTrue(state.set_group("123", "x", False))
        self.assertFalse(state.is_enabled("x", "123"))
        self.assertTrue(state.is_enabled("x", "456"))
        self.assertTrue(state.is_enabled("x"))

    def test_group_check_precedes_global(self):
        """检查链：群禁用 → 全局禁用。全局开着但本群关着，仍然禁用。"""
        state = ft.FeatureState(self.path)
        state.set_group("1", "x", False)
        self.assertTrue(state.is_enabled("x"))
        self.assertFalse(state.is_enabled("x", "1"))

    def test_empty_group_is_dropped(self):
        state = ft.FeatureState(self.path)
        state.set_group("1", "x", False)
        state.set_group("1", "x", True)
        self.assertEqual(state.group_disabled, {})

    def test_hot_reload_on_external_edit(self):
        """外部直接改 JSON 必须即时生效 —— 这是被锁死时的自救通道。"""
        state = ft.FeatureState(self.path)
        self.assertTrue(state.is_enabled("x"))
        self.path.write_bytes(json.dumps({"global_disabled": ["x"]}).encode("utf-8"))
        state.refresh()
        self.assertFalse(state.is_enabled("x"))

    def test_bom_tolerated(self):
        """Windows 记事本写 BOM 时也必须能读 —— 否则手工改动静默失效。"""
        self.path.write_bytes(
            b"\xef\xbb\xbf" + json.dumps({"global_disabled": ["x"]}).encode("utf-8")
        )
        state = ft.FeatureState(self.path)
        self.assertFalse(state.is_enabled("x"))

    def test_bad_json_keeps_memory_state(self):
        state = ft.FeatureState(self.path, global_disabled=["x"])
        self.path.write_bytes(b"{ not json")
        state.refresh()
        self.assertFalse(state.is_enabled("x"))  # 沿用内存
        self.assertTrue(state.load_error)

    def test_non_object_json_is_rejected(self):
        self.path.write_bytes(b'["a"]')
        state = ft.FeatureState(self.path)
        self.assertTrue(state.load_error)

    def test_snapshot_shape(self):
        state = ft.FeatureState(self.path, global_disabled=["a"])
        state.set_group("1", "b", False)
        snap = state.snapshot()
        self.assertEqual(snap["global_disabled"], ["a"])
        self.assertEqual(snap["group_disabled"], {"1": ["b"]})

    def test_atomic_write_leaves_no_tmp(self):
        state = ft.FeatureState(self.path)
        state.set_global("x", False)
        self.assertFalse(self.path.with_suffix(".json.tmp").exists())

    def test_empty_feature_rejected(self):
        state = ft.FeatureState(self.path)
        self.assertFalse(state.set_global("  ", False))
        self.assertFalse(state.set_group("", "x", False))
        self.assertFalse(state.set_group("1", "  ", False))


class PickGroupIdTest(unittest.TestCase):
    def test_reads_known_keys(self):
        for key in ft.GROUP_KEYS:
            with self.subTest(key=key):
                self.assertEqual(ft.pick_group_id({key: "123"}), "123")

    def test_empty_payload(self):
        for payload in ({}, None, [], {"user_text": "hi"}):
            with self.subTest(payload=payload):
                self.assertEqual(ft.pick_group_id(payload), "")

    def test_blank_values_skipped(self):
        self.assertEqual(ft.pick_group_id({"group_id": "  "}), "")


class GateHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.plugin = ft.FeatureTogglePlugin(
            config={
                "state_path": str(Path(self._tmp.name) / "state.json"),
                "log_decision": False,
                "gate_feature": "llm",
            }
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _turn(self, payload=None):
        return plugin_api.run_sync(
            plugin_api.invoke(self.plugin.gate_turn, HookCtx("on_turn_begin", payload or {"user_text": "hi"}))
        )

    def test_enabled_continues(self):
        self.assertIsInstance(self._turn(), plugin_api.Continue)

    def test_disabled_gate_blocks(self):
        self.plugin.state.set_global("llm", False)
        outcome = self._turn()
        self.assertIsInstance(outcome, plugin_api.Blocked)
        self.assertTrue(outcome.reason)

    def test_blocks_counter(self):
        self.plugin.state.set_global("llm", False)
        self._turn()
        self._turn()
        self.assertEqual(self.plugin._blocks, 2)

    def test_group_payload_engages_group_scope(self):
        """payload 带上群号时按群维度判定 —— 宿主补上群标识后立刻生效。"""
        self.plugin.state.set_group("123", "llm", False)
        outcome = self._turn({"user_text": "hi", "group_id": "123"})
        self.assertIsInstance(outcome, plugin_api.Blocked)
        self.assertTrue(self.plugin._group_scope_seen)

    def test_other_group_not_affected(self):
        self.plugin.state.set_group("123", "llm", False)
        self.assertIsInstance(self._turn({"user_text": "hi", "group_id": "456"}), plugin_api.Continue)

    def test_gate_request_hook_inactive_by_default(self):
        """默认 gate_hook=turn_begin，llm_request 那份不该做主拦截。"""
        self.plugin.state.set_global("llm", False)
        outcome = plugin_api.run_sync(
            plugin_api.invoke(
                self.plugin.gate_request,
                HookCtx("on_llm_request", {"messages": [{"role": "user", "content": "hi"}], "stage": "decide"}),
            )
        )
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_gate_hook_llm_request_mode(self):
        plugin = ft.FeatureTogglePlugin(
            config={
                "state_path": str(Path(self._tmp.name) / "s2.json"),
                "log_decision": False,
                "gate_hook": "llm_request",
                "gate_feature": "llm",
            }
        )
        plugin.state.set_global("llm", False)
        # turn_begin 位置不再拦
        self.assertIsInstance(
            plugin_api.run_sync(plugin_api.invoke(plugin.gate_turn, HookCtx("on_turn_begin", {}))),
            plugin_api.Continue,
        )
        # llm_request 位置拦
        self.assertIsInstance(
            plugin_api.run_sync(
                plugin_api.invoke(plugin.gate_request, HookCtx("on_llm_request", {"messages": []}))
            ),
            plugin_api.Blocked,
        )

    def test_disabled_plugin_continues(self):
        plugin = ft.FeatureTogglePlugin(
            config={"state_path": str(Path(self._tmp.name) / "s3.json"), "enabled": False}
        )
        plugin.state.set_global("llm", False)
        self.assertIsInstance(
            plugin_api.run_sync(plugin_api.invoke(plugin.gate_turn, HookCtx("on_turn_begin", {}))),
            plugin_api.Continue,
        )

    def test_public_is_enabled_for_cooperation(self):
        """协作入口：别的插件可以直接调它检查自己的开关。"""
        self.assertTrue(self.plugin.is_enabled("wbank"))
        self.plugin.state.set_global("wbank", False)
        self.assertFalse(self.plugin.is_enabled("wbank"))


class ResolveTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.plugin = ft.FeatureTogglePlugin(
            config={"state_path": str(Path(self._tmp.name) / "state.json"), "log_decision": False}
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_known_feature_normalized(self):
        self.assertEqual(self.plugin.resolve("戳一戳"), "astrbot_plugin_entertainment/pokepro")

    def test_unknown_feature_accepted(self):
        """配置里可能提前写好还没装的功能 —— 照存，不报错。"""
        self.assertEqual(self.plugin.resolve("还没写的功能"), "还没写的功能")

    def test_empty(self):
        self.assertIsNone(self.plugin.resolve("  "))


class ToolTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.registry = plugin_api.Registry()
        with plugin_api.use_registry(self.registry):
            plugin_api.plugin(
                id=ft.PLUGIN_ID,
                version=ft.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
            )(ft.FeatureTogglePlugin)
        self.plugin = ft.FeatureTogglePlugin(
            config={"state_path": str(Path(self._tmp.name) / "state.json"), "log_decision": False}
        )
        self.registry.bind(ft.PLUGIN_ID, self.plugin)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _tool(self, name: str, args: dict | None = None):
        record = self.registry.get_tool(name)
        self.assertIsNotNone(record, f"工具 {name} 没注册")
        return plugin_api.run_sync(plugin_api.invoke(record.callable(), args or {}))

    def test_list_includes_gate_feature(self):
        result = self._tool("feature_toggle_list")
        self.assertTrue(result["ok"])
        self.assertIn("llm", [item["feature"] for item in result["features"]])

    def test_set_global_then_list(self):
        set_result = self._tool("feature_toggle_set", {"feature": "llm", "enable": False})
        self.assertTrue(set_result["ok"])
        listed = self._tool("feature_toggle_list")
        row = next(item for item in listed["features"] if item["feature"] == "llm")
        self.assertFalse(row["global_enabled"])

    def test_set_group_scope(self):
        result = self._tool(
            "feature_toggle_set",
            {"feature": "llm", "enable": False, "scope": "group", "group_id": "123"},
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"]["group_disabled"], {"123": ["llm"]})

    def test_set_group_requires_group_id(self):
        result = self._tool("feature_toggle_set", {"feature": "llm", "enable": False, "scope": "group"})
        self.assertFalse(result["ok"])
        self.assertIn("group_id", result["error"])

    def test_set_rejects_bad_args(self):
        self.assertFalse(self._tool("feature_toggle_set", {"feature": "", "enable": False})["ok"])
        self.assertFalse(self._tool("feature_toggle_set", {"feature": "x", "enable": "yes"})["ok"])
        bad_scope = self._tool("feature_toggle_set", {"feature": "x", "enable": False, "scope": "world"})
        self.assertFalse(bad_scope["ok"])

    def test_set_accepts_chinese_alias(self):
        result = self._tool("feature_toggle_set", {"feature": "戳一戳", "enable": False})
        self.assertTrue(result["ok"])
        self.assertEqual(result["feature"], "astrbot_plugin_entertainment/pokepro")

    def test_status_declares_missing(self):
        result = self._tool("feature_toggle_status")
        self.assertTrue(result["ok"])
        self.assertFalse(result["group_scoped"])
        self.assertTrue(any("group_id" in item for item in result["missing"]))
        self.assertTrue(any("整轮" in item for item in result["missing"]))
        self.assertTrue(any("权限" in item for item in result["missing"]))

    def test_persistence_across_instances(self):
        self._tool("feature_toggle_set", {"feature": "llm", "enable": False})
        fresh = ft.FeatureTogglePlugin(
            config={"state_path": str(Path(self._tmp.name) / "state.json"), "log_decision": False}
        )
        self.assertFalse(fresh.is_enabled("llm"))


class RegistrationTest(unittest.TestCase):
    def test_hooks_and_tools(self):
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            plugin_api.plugin(
                id=ft.PLUGIN_ID,
                version=ft.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
            )(ft.FeatureTogglePlugin)
        self.assertEqual(sorted(registry.hooks), ["on_llm_request", "on_turn_begin"])
        self.assertEqual(
            sorted(registry.tools),
            ["feature_toggle_list", "feature_toggle_set", "feature_toggle_status"],
        )

    def test_alias_table_preserved(self):
        """别名表是原插件的资产，迁移时不能丢。"""
        self.assertEqual(ft.display_name("astrbot_plugin_msg_enhance/wbank"), "词库回复")
        self.assertEqual(ft.display_name("unknown_feature"), "unknown_feature")
        self.assertGreater(len(ft.FEATURE_ALIASES), 40)

    def test_manifest_id_matches(self):
        raw = (HERE / "plugin.toml").read_bytes().decode("utf-8")
        self.assertIn(f'id = "{ft.PLUGIN_ID}"', raw)

    def test_no_network_imports(self):
        source = (HERE / "main.py").read_bytes().decode("utf-8")
        for banned in ("urllib.request", "http.client", "aiohttp", "requests", "socket"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)


if __name__ == "__main__":
    unittest.main()
