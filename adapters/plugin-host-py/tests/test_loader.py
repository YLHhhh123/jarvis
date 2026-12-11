"""插件加载测试：清单解析、坏插件隔离、装饰器注册可见。"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import support
from support import HostTestCase, make_good_plugin, write_plugin

import loader
from plugin_api import Registry


class ManifestTests(HostTestCase):
    def test_read_toml_manifest(self) -> None:
        path = self.make_good_plugin() / "plugin.toml"
        manifest = loader.read_manifest(path)
        self.assertEqual(manifest.plugin_id, "good")
        self.assertEqual(manifest.main, "main.py")
        self.assertTrue(manifest.enabled)

    def test_read_json_manifest(self) -> None:
        write_plugin(
            self.plugins_dir,
            "jplug",
            plugin_id="jplug",
            main_source="from plugin_api import plugin\n",
            manifest_name="plugin.json",
        )
        manifest = loader.read_manifest(self.plugins_dir / "jplug" / "plugin.json")
        self.assertEqual(manifest.plugin_id, "jplug")

    def test_toml_wins_over_json(self) -> None:
        plugin_dir = make_good_plugin(self.plugins_dir, "both", plugin_id="both")
        (plugin_dir / "plugin.json").write_bytes(b'{"id": "wrong"}')
        manifest = loader.read_manifest(loader.find_manifest(plugin_dir))
        self.assertEqual(manifest.plugin_id, "both")

    def test_nested_plugin_table(self) -> None:
        plugin_dir = self.plugins_dir / "nested"
        plugin_dir.mkdir()
        (plugin_dir / "plugin.toml").write_bytes(
            b'[plugin]\nid = "nested"\nmain = "main.py"\nversion = "9.9.9"\n'
        )
        (plugin_dir / "main.py").write_bytes(b"")
        manifest = loader.read_manifest(plugin_dir / "plugin.toml")
        self.assertEqual(manifest.plugin_id, "nested")
        self.assertEqual(manifest.version, "9.9.9")

    def test_missing_id_rejected(self) -> None:
        plugin_dir = self.plugins_dir / "noid"
        plugin_dir.mkdir()
        (plugin_dir / "plugin.toml").write_bytes(b'main = "main.py"\n')
        with self.assertRaises(loader.LoaderError) as ctx:
            loader.read_manifest(plugin_dir / "plugin.toml")
        self.assertIn("id", str(ctx.exception))

    def test_broken_toml_rejected(self) -> None:
        plugin_dir = self.plugins_dir / "badtoml"
        plugin_dir.mkdir()
        (plugin_dir / "plugin.toml").write_bytes(b'id = "x"\n[[[\n')
        with self.assertRaises(loader.LoaderError):
            loader.read_manifest(plugin_dir / "plugin.toml")

    def test_unknown_capability_rejected(self) -> None:
        plugin_dir = self.plugins_dir / "badcap"
        plugin_dir.mkdir()
        (plugin_dir / "plugin.toml").write_bytes(
            b'id = "badcap"\ncapabilities = ["teleport"]\n'
        )
        with self.assertRaises(loader.LoaderError) as ctx:
            loader.read_manifest(plugin_dir / "plugin.toml")
        self.assertIn("teleport", str(ctx.exception))

    def test_disabled_plugin_skipped(self) -> None:
        plugin_dir = make_good_plugin(self.plugins_dir, "off", plugin_id="off")
        (plugin_dir / "plugin.toml").write_bytes(
            b'id = "off"\nenabled = false\nmain = "main.py"\n'
        )
        result = loader.load_plugins(self.plugins_dir, registry=Registry())
        self.assertEqual(len(result.results), 1)
        self.assertFalse(result.results[0].ok)
        self.assertIn("enabled=false", result.results[0].error)


class LoadingTests(HostTestCase):
    def test_good_plugin_loads(self) -> None:
        self.make_good_plugin()
        registry = Registry()
        result = loader.load_plugins(self.plugins_dir, registry=registry)
        self.assertEqual(len(result.results), 1)
        self.assertTrue(result.results[0].ok, result.results[0].error)
        self.assertEqual(registry.loaded_ids(), ["good"])
        self.assertEqual(len(registry.usable_providers()), 1)

    def test_decorator_lands_in_loader_registry(self) -> None:
        """这条是那个真 bug 的回归测试。

        插件装饰器不传 registry，loader 用活动注册表上下文切进去。
        之前两者不一致，症状是"import 成功但查不到插件"。
        """
        self.make_good_plugin()
        registry = Registry()
        loader.load_plugins(self.plugins_dir, registry=registry)
        self.assertIn("good", registry.plugins)
        self.assertIsNotNone(registry.plugins["good"].instance)

    def test_broken_plugin_does_not_break_others(self) -> None:
        self.make_good_plugin("aaa-good", plugin_id="aaa-good", prefix="[a] ")
        write_plugin(
            self.plugins_dir,
            "bbb-broken",
            plugin_id="bbb-broken",
            main_source=support.BROKEN_PLUGIN_MAIN,
        )
        self.make_good_plugin("ccc-good", plugin_id="ccc-good", prefix="[c] ")

        registry = Registry()
        result = loader.load_plugins(self.plugins_dir, registry=registry)

        self.assertEqual(len(result.results), 3)
        loaded, notes = result.summary()
        # 两个好的都在，坏的那个被跳过
        self.assertEqual(set(loaded), {"aaa-good", "ccc-good"})
        self.assertEqual(len(result.failed), 1)
        self.assertEqual(result.failed[0].plugin_id, "bbb-broken")
        self.assertTrue(any("bbb-broken" in n for n in notes))
        self.assertTrue(any("RuntimeError" in n for n in notes), notes)

    def test_broken_manifest_does_not_break_others(self) -> None:
        self.make_good_plugin("good", plugin_id="good")
        bad_dir = self.plugins_dir / "bad-manifest"
        bad_dir.mkdir()
        (bad_dir / "plugin.toml").write_bytes(b"not toml at all [[[")
        (bad_dir / "main.py").write_bytes(b"")

        result = loader.load_plugins(self.plugins_dir, registry=Registry())
        self.assertEqual(len(result.results), 2)
        self.assertEqual([r.ok for r in result.results], [False, True])

    def test_missing_main_file_is_isolated(self) -> None:
        plugin_dir = self.plugins_dir / "nomain"
        plugin_dir.mkdir()
        (plugin_dir / "plugin.toml").write_bytes(b'id = "nomain"\nmain = "main.py"\n')
        result = loader.load_plugins(self.plugins_dir, registry=Registry())
        self.assertFalse(result.results[0].ok)
        self.assertIn("入口文件不存在", result.results[0].error)

    def test_plugin_without_declaration_rejected(self) -> None:
        write_plugin(
            self.plugins_dir,
            "undeclared",
            plugin_id="undeclared",
            main_source=support.NO_DECLARATION_MAIN,
        )
        result = loader.load_plugins(self.plugins_dir, registry=Registry())
        self.assertFalse(result.results[0].ok)
        self.assertIn("@plugin", result.results[0].error)

    def test_directory_without_manifest_skipped(self) -> None:
        empty = self.plugins_dir / "no-manifest"
        empty.mkdir()
        self.make_good_plugin()
        result = loader.load_plugins(self.plugins_dir, registry=Registry())
        self.assertEqual(len(result.results), 1)
        self.assertTrue(result.results[0].ok)

    def test_underscore_directory_ignored(self) -> None:
        hidden = self.plugins_dir / "_private"
        hidden.mkdir()
        (hidden / "plugin.toml").write_bytes(b'id = "private"\n')
        self.assertEqual(loader.PluginLoader(self.plugins_dir).discover(), [])

    def test_missing_plugins_dir_is_empty_not_fatal(self) -> None:
        result = loader.load_plugins(self.plugins_dir / "does-not-exist", registry=Registry())
        self.assertEqual(result.results, [])

    def test_load_order_is_deterministic(self) -> None:
        for name in ("c", "a", "b"):
            self.make_good_plugin(name, plugin_id=name)
        result = loader.load_plugins(self.plugins_dir, registry=Registry())
        self.assertEqual([r.plugin_id for r in result.results], ["a", "b", "c"])

    def test_plugin_can_import_sibling_module(self) -> None:
        plugin_dir = self.plugins_dir / "sibling"
        plugin_dir.mkdir()
        (plugin_dir / "plugin.toml").write_bytes(b'id = "sibling"\nmain = "main.py"\n')
        (plugin_dir / "helper.py").write_bytes(b'VALUE = "[sibling] "\n')
        (plugin_dir / "main.py").write_bytes(
            b"from helper import VALUE\n"
            b"from plugin_api import ChatReply, chat_provider, plugin\n"
            b"@plugin(id='sibling')\n"
            b"class P:\n"
            b"    @chat_provider\n"
            b"    async def complete(self, request):\n"
            b"        return ChatReply(content=VALUE)\n"
        )
        registry = Registry()
        result = loader.load_plugins(self.plugins_dir, registry=registry)
        self.assertTrue(result.results[0].ok, result.results[0].error)
        self.assertEqual(registry.loaded_ids(), ["sibling"])

    def test_two_plugins_can_use_same_module_name(self) -> None:
        """``import_module`` 会让同名模块互相覆盖 —— 这里证明我们避开了。"""
        template = (
            "import shared\n"
            "from plugin_api import ChatReply, chat_provider, plugin\n"
            "@plugin(id='{plugin_id}')\n"
            "class P:\n"
            "    @chat_provider\n"
            "    async def complete(self, request):\n"
            "        return ChatReply(content=shared.MARK)\n"
        )
        for name in ("one", "two"):
            plugin_dir = self.plugins_dir / name
            plugin_dir.mkdir()
            (plugin_dir / "plugin.toml").write_bytes(
                f'id = "{name}"\nmain = "main.py"\n'.encode("utf-8")
            )
            # 两个插件都有个叫 shared 的兄弟模块，内容不同
            (plugin_dir / "shared.py").write_bytes(f'MARK = "{name}"\n'.encode("utf-8"))
            (plugin_dir / "main.py").write_bytes(
                template.format(plugin_id=name).encode("utf-8")
            )
        registry = Registry()
        result = loader.load_plugins(self.plugins_dir, registry=registry)
        self.assertEqual([r.ok for r in result.results], [True, True], result.summary())
        self.assertEqual(set(registry.loaded_ids()), {"one", "two"})


class SummaryTests(HostTestCase):
    def test_summary_reports_failures(self) -> None:
        write_plugin(
            self.plugins_dir,
            "bad",
            plugin_id="bad",
            main_source="raise ValueError('故意的')\n",
        )
        result = loader.load_plugins(self.plugins_dir, registry=Registry())
        loaded, notes = result.summary()
        self.assertEqual(loaded, [])
        self.assertTrue(any("bad" in n and "ValueError" in n for n in notes), notes)


if __name__ == "__main__":
    unittest.main()
