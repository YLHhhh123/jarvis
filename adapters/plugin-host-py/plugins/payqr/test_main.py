"""payqr 的单元测试。

覆盖三件事：路径解析的候选顺序、无配置时的两种「没得发」、工具返回形状。
不发任何外部请求 —— 本插件不联网。

    为什么每个插件的测试自己加载 main.py
    ------------------------------------
    `unittest discover -s plugins` 会把每个插件目录当成独立包，模块名是
    `<plugin>.test_main`。但它们里面的 `main` 会撞名 —— 同一个进程里
    `import main` 只会成功一次，第二个插件拿到第一个的模块。
    所以这里用 spec_from_file_location 起唯一名字，和宿主的 loader 同路子。
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

import plugin_api  # noqa: E402


def _load_main():
    """按文件路径加载本插件的 main.py，模块名唯一，注册进一次性注册表。"""
    name = f"port_{HERE.name}_main"
    spec = importlib.util.spec_from_file_location(name, HERE / "main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with plugin_api.use_registry(plugin_api.Registry()):
        spec.loader.exec_module(module)
    return module


payqr = _load_main()


def call(instance, method: str, args: dict | None = None):
    """调插件方法并跑完协程（sync/async 两种写法都吃）。"""
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


class ResolvePathTest(unittest.TestCase):
    """路径解析：原插件的多候选顺序，换成 Jarvis 的根目录。"""

    def test_absolute_path_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "qr.png"
            target.write_bytes(b"\x89PNG\r\n")
            self.assertEqual(payqr.resolve_qr_path(str(target)), str(target.resolve()))

    def test_relative_to_plugin_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "qr.png").write_bytes(b"x")
            got = payqr.resolve_qr_path("qr.png", plugin_dir=root)
            self.assertEqual(got, str((root / "qr.png").resolve()))

    def test_plugin_data_subdir(self):
        """原实现的 `<plugin>/data/<raw>` 这一层要保留。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data").mkdir()
            (root / "data" / "qr.png").write_bytes(b"x")
            got = payqr.resolve_qr_path("qr.png", plugin_dir=root)
            self.assertEqual(got, str((root / "data" / "qr.png").resolve()))

    def test_jarvis_data_dir_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "plug"
            root.mkdir()
            data = Path(tmp) / "jdata"
            data.mkdir()
            (data / "qr.png").write_bytes(b"x")
            with mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": str(data)}):
                got = payqr.resolve_qr_path("qr.png", plugin_dir=root)
            self.assertEqual(got, str((data / "qr.png").resolve()))

    def test_extra_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "plug"
            root.mkdir()
            other = Path(tmp) / "extra"
            other.mkdir()
            (other / "qr.png").write_bytes(b"x")
            got = payqr.resolve_qr_path("qr.png", plugin_dir=root, extra_roots=(other,))
            self.assertEqual(got, str((other / "qr.png").resolve()))

    def test_missing_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(payqr.resolve_qr_path("nope.png", plugin_dir=Path(tmp)))

    def test_empty_input_returns_none(self):
        for value in ("", "   ", None):
            with self.subTest(value=value):
                self.assertIsNone(payqr.resolve_qr_path(value))  # type: ignore[arg-type]

    def test_directory_is_not_a_hit(self):
        """`os.path.exists` 会把目录也判成命中，原实现有这个隐患，这里用 isfile 收住。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "qr.png").mkdir()
            self.assertIsNone(payqr.resolve_qr_path("qr.png", plugin_dir=root))


class ConfiguredValueTest(unittest.TestCase):
    """`payment_qr` 原文是数组（取第一张），字符串也要接受。"""

    def test_string(self):
        self.assertEqual(payqr._first_configured("a.png"), "a.png")

    def test_list_takes_first_non_empty(self):
        self.assertEqual(payqr._first_configured(["", "b.png", "c.png"]), "b.png")

    def test_empty_containers(self):
        for value in ([], (), "", None, 0):
            with self.subTest(value=value):
                self.assertEqual(payqr._first_configured(value), "")


class ToolTest(unittest.TestCase):
    """工具返回形状：没有图时 ok=False 且带人话原因；有图时带路径与说明。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_no_config_reports_not_configured(self):
        inst = payqr.PayqrPlugin(config={"image_path": ""})
        result = call(inst, "send_payment_qr")
        self.assertFalse(result["ok"])
        self.assertIn("还没有配置", result["error"])

    def test_configured_but_missing_is_distinguished(self):
        inst = payqr.PayqrPlugin(config={"image_path": str(self.tmp / "ghost.png")})
        result = call(inst, "send_payment_qr")
        self.assertFalse(result["ok"])
        self.assertIn("文件不存在", result["error"])

    def test_configured_reports_path_and_never_claims_sent(self):
        img = self.tmp / "qr.png"
        img.write_bytes(b"\x89PNG\r\n")
        inst = payqr.PayqrPlugin(config={"image_path": str(img), "caption": "扫码给钱"})
        result = call(inst, "send_payment_qr")
        self.assertTrue(result["ok"])
        self.assertEqual(result["image_path"], str(img.resolve()))
        self.assertEqual(result["caption"], "扫码给钱")
        self.assertEqual(result["delivery"], "unsupported")
        # partial 的关键：必须显式告诉模型「发不出去」，否则它会哄用户说已发送。
        self.assertIn("不要声称已发送", result["note"])

    def test_status_tool_shape(self):
        img = self.tmp / "qr.png"
        img.write_bytes(b"x")
        inst = payqr.PayqrPlugin(config={"image_path": str(img)})
        result = call(inst, "payqr_status")
        self.assertTrue(result["ok"])
        self.assertTrue(result["configured"])
        self.assertFalse(result["configured_but_missing"])

    def test_default_caption_matches_original(self):
        inst = payqr.PayqrPlugin(config={"image_path": ""})
        self.assertEqual(inst.caption, "给我打钱！👇")


class RegistrationTest(unittest.TestCase):
    """装饰器注册结果：两个工具都在，能力位只有 tools。"""

    def test_tools_registered(self):
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            plugin_api.plugin(
                id=payqr.PLUGIN_ID,
                version=payqr.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_TOOLS],
            )(payqr.PayqrPlugin)
        self.assertEqual(sorted(registry.tools), ["payqr_status", "send_payment_qr"])
        record = registry.plugins[payqr.PLUGIN_ID]
        self.assertEqual(record.capabilities, frozenset({plugin_api.CAP_TOOLS}))

    def test_no_network_imports(self):
        """插件不该引入网络库 —— 它一个请求都不发。"""
        source = (HERE / "main.py").read_bytes().decode("utf-8")
        for banned in ("urllib.request", "http.client", "aiohttp", "requests"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)

    def test_manifest_matches_module(self):
        """清单 id 必须与 @plugin(id=...) 一致，否则 loader 找不到记录。"""
        raw = (HERE / "plugin.toml").read_bytes().decode("utf-8")
        self.assertIn(f'id = "{payqr.PLUGIN_ID}"', raw)


if __name__ == "__main__":
    unittest.main()
