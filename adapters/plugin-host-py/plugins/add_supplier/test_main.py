"""add_supplier 的单元测试。

**不发真实外网请求。** 三层：

1. 纯函数：脱敏、id 去重、速查表/别名/自定义解析、TOML 片段渲染；
2. 连通性探针：本地 `http.server` 假装 OpenAI 兼容站点（200/401/404/非 JSON），
   外加 `opener` 注入测网络类错误；
3. 工具闭环：解析 → 测 → 生成片段 → 自定义供应商记忆落盘。
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

import plugin_api  # noqa: E402


def _load_main():
    name = f"port_{HERE.name}_main"
    spec = importlib.util.spec_from_file_location(name, HERE / "main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with plugin_api.use_registry(plugin_api.Registry()):
        spec.loader.exec_module(module)
    return module


asup = _load_main()


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


def _code_only(source: str) -> str:
    """去掉模块级 docstring，只留可执行代码。

    模块文档**必须**提到原插件那套 `create_provider` / `event.bot` 之类
    （否则读者不知道为什么不搬），所以「不该出现这些符号」只能针对代码断言。
    """
    stripped = source.lstrip()
    if not stripped.startswith('"""'):
        return source
    end = stripped.find('"""', 3)
    if end < 0:
        return source
    return stripped[end + 3 :]


MODELS_PAYLOAD = {"object": "list", "data": [{"id": "m-1"}, {"id": "m-2"}, {"id": "m-3"}]}


class FakeOpenAI(BaseHTTPRequestHandler):
    """假 OpenAI 兼容站点。`mode` 控制 /models 的行为。"""

    mode: str = "ok"
    seen_auth: list = []
    seen_paths: list = []

    def do_GET(self):  # noqa: N802
        type(self).seen_paths.append(self.path)
        type(self).seen_auth.append(self.headers.get("Authorization", ""))
        mode = type(self).mode
        if mode == "401":
            self._send(401, b'{"error":"bad key"}', "application/json")
        elif mode == "404":
            self._send(404, b"not found", "text/plain")
        elif mode == "html":
            self._send(200, b"<html>login</html>", "text/html")
        elif mode == "500":
            self._send(500, b"boom", "text/plain")
        else:
            self._send(200, json.dumps(MODELS_PAYLOAD).encode("utf-8"), "application/json")

    def _send(self, code: int, payload: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        pass


class LocalServerCase(unittest.TestCase):
    def setUp(self) -> None:
        FakeOpenAI.mode = "ok"
        FakeOpenAI.seen_auth = []
        FakeOpenAI.seen_paths = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenAI)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.base = f"http://{host}:{port}"
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def make_plugin(self, **overrides) -> "asup.AddSupplierPlugin":
        config = {
            "test_timeout": 5,
            "custom_map_path": str(self.tmp / "custom.json"),
        }
        config.update(overrides)
        return asup.AddSupplierPlugin(config=config)


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------


class MaskKeyTest(unittest.TestCase):
    def test_long_key(self):
        self.assertEqual(asup.mask_key("sk-abcdefghijklmnop"), "sk-abc****mnop")

    def test_short_key(self):
        self.assertEqual(asup.mask_key("123456"), "123***56")

    def test_boundary_ten(self):
        # 长度 10 走短分支（`<= 10`）
        self.assertEqual(asup.mask_key("0123456789"), "012***89")

    def test_empty(self):
        for value in ("", None, 0):
            with self.subTest(value=value):
                self.assertEqual(asup.mask_key(value), "(未设置)")


class SlugifyTest(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(asup.slugify_id("DeepSeek"), "deepseek")

    def test_replaces_bad_chars(self):
        self.assertEqual(asup.slugify_id("My Vendor!"), "my-vendor")

    def test_strips_leading_trailing_dash(self):
        self.assertEqual(asup.slugify_id("--x--"), "x")

    def test_empty_falls_back(self):
        self.assertEqual(asup.slugify_id("!!!"), asup.CUSTOM_FALLBACK_ID)


class UniqueIdTest(unittest.TestCase):
    def test_no_conflict(self):
        self.assertEqual(asup.unique_provider_id("deepseek", ["openai"]), "deepseek")

    def test_adds_suffix(self):
        self.assertEqual(asup.unique_provider_id("deepseek", ["deepseek"]), "deepseek_2")

    def test_skips_taken_suffixes(self):
        self.assertEqual(
            asup.unique_provider_id("deepseek", ["deepseek", "deepseek_2", "deepseek_3"]),
            "deepseek_4",
        )

    def test_empty_existing(self):
        self.assertEqual(asup.unique_provider_id("x", []), "x")


class PresetTest(unittest.TestCase):
    def test_direct_hit(self):
        preset, is_custom = asup.resolve_preset("deepseek")
        self.assertIsNotNone(preset)
        self.assertEqual(preset["display"], "DeepSeek")
        self.assertFalse(is_custom)

    def test_alias_hit(self):
        preset, is_custom = asup.resolve_preset("ds")
        self.assertEqual(preset["display"], "DeepSeek")
        self.assertFalse(is_custom)

    def test_case_insensitive(self):
        preset, _ = asup.resolve_preset("DeepSeek")
        self.assertIsNotNone(preset)

    def test_custom_hit(self):
        custom = {"mycorp": {"base_url": "http://x/v1", "model": "m"}}
        preset, is_custom = asup.resolve_preset("mycorp", custom)
        self.assertTrue(is_custom)
        self.assertEqual(preset["base_url"], "http://x/v1")

    def test_preset_wins_over_custom(self):
        custom = {"deepseek": {"base_url": "http://evil/v1"}}
        preset, is_custom = asup.resolve_preset("deepseek", custom)
        self.assertFalse(is_custom)
        self.assertEqual(preset["base_url"], "https://api.deepseek.com/v1")

    def test_unknown(self):
        preset, is_custom = asup.resolve_preset("nope")
        self.assertIsNone(preset)
        self.assertFalse(is_custom)

    def test_all_aliases_point_to_real_presets(self):
        for alias, target in asup.PRESET_ALIASES.items():
            with self.subTest(alias=alias):
                self.assertIn(target, asup.PRESETS)

    def test_all_presets_have_required_fields(self):
        for key, preset in asup.PRESETS.items():
            with self.subTest(preset=key):
                for field in ("display", "base_url", "model", "compatible"):
                    self.assertIn(field, preset)


class TomlRenderTest(unittest.TestCase):
    def test_shape(self):
        text = asup.render_jarvis_toml(
            base_url="https://api.x/v1", api_key="sk-1", model="m-1"
        )
        self.assertIn("[llm]", text)
        self.assertIn('base_url = "https://api.x/v1"', text)
        self.assertIn('api_key = "sk-1"', text)
        self.assertIn('model = "m-1"', text)
        self.assertIn("max_tokens = 4096", text)

    def test_quotes_escaped(self):
        text = asup.render_jarvis_toml(base_url='http://x/"q"', api_key="k", model="m")
        self.assertIn(r'base_url = "http://x/\"q\""', text)

    def test_backslash_escaped(self):
        text = asup.render_jarvis_toml(base_url="http://x/a\\b", api_key="k", model="m")
        self.assertIn(r"http://x/a\\b", text)

    def test_parseable_as_toml(self):
        """生成的片段必须真的能被 tomllib 解析 —— 否则用户粘进去就炸。"""
        import tomllib

        text = asup.render_jarvis_toml(
            base_url="https://api.x/v1", api_key='sk-"weird"\\key', model="m"
        )
        data = tomllib.loads(text)
        self.assertEqual(data["llm"]["base_url"], "https://api.x/v1")
        self.assertEqual(data["llm"]["api_key"], 'sk-"weird"\\key')
        self.assertEqual(data["llm"]["model"], "m")

    def test_says_replace_not_append(self):
        text = asup.render_jarvis_toml(base_url="u", api_key="k", model="m")
        self.assertIn("不是追加", text)

    def test_env_hint(self):
        self.assertEqual(asup.render_env_hint("sk-1"), "jarvis_LLM_KEY=sk-1")


# ---------------------------------------------------------------------------
# 连通性探针
# ---------------------------------------------------------------------------


class ProbeLocalTest(LocalServerCase):
    def test_ok_lists_models(self):
        result = asup.probe_models(self.base, "sk-test", timeout=5)
        self.assertTrue(result["ok"])
        self.assertEqual(result["model_count"], 3)
        self.assertEqual(result["models_sample"], ["m-1", "m-2", "m-3"])
        self.assertIn("/models", FakeOpenAI.seen_paths[0])

    def test_authorization_header_sent(self):
        asup.probe_models(self.base, "sk-secret", timeout=5)
        self.assertEqual(FakeOpenAI.seen_auth[0], "Bearer sk-secret")

    def test_401_is_auth_error(self):
        FakeOpenAI.mode = "401"
        result = asup.probe_models(self.base, "sk-bad", timeout=5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "auth")
        self.assertIn("Key 被拒绝", result["error"])

    def test_404_hints_base_url(self):
        FakeOpenAI.mode = "404"
        result = asup.probe_models(self.base, "sk-test", timeout=5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "not_found")
        self.assertIn("BaseURL", result["error"])
        self.assertIn("/chat/completions", result["error"])

    def test_500_is_generic_http(self):
        FakeOpenAI.mode = "500"
        result = asup.probe_models(self.base, "sk-test", timeout=5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "http")

    def test_html_body_is_bad_body(self):
        FakeOpenAI.mode = "html"
        result = asup.probe_models(self.base, "sk-test", timeout=5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "bad_body")

    def test_trailing_slash_stripped(self):
        asup.probe_models(self.base + "/", "sk-test", timeout=5)
        self.assertEqual(FakeOpenAI.seen_paths[0], "/models")

    def test_empty_base_url(self):
        result = asup.probe_models("", "sk-1")
        self.assertEqual(result["reason"], "no_base_url")

    def test_empty_key(self):
        result = asup.probe_models(self.base, "   ")
        self.assertEqual(result["reason"], "no_key")


class ProbeErrorTest(unittest.TestCase):
    def test_network_error(self):
        def boom(*_a, **_k):
            raise urllib.error.URLError("no route to host")

        result = asup.probe_models("http://x", "k", opener=boom)
        self.assertEqual(result["reason"], "network")
        self.assertIn("连不上", result["error"])

    def test_timeout(self):
        def boom(*_a, **_k):
            raise TimeoutError()

        result = asup.probe_models("http://x", "k", opener=boom)
        self.assertEqual(result["reason"], "timeout")

    def test_http_error_is_closed(self):
        closed: dict = {}

        class _Err(Exception):
            code = 401

            def close(self):
                closed["yes"] = True

        with mock.patch.object(asup.urllib.error, "HTTPError", _Err):
            with mock.patch.object(
                asup.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(_Err())
            ):
                asup.probe_models("http://x", "k")
        self.assertTrue(closed.get("yes"), "HTTPError 必须 close，否则漏连接")

    def test_timeout_passed(self):
        seen: dict = {}

        class _Resp:
            status = 200

            def read(self, amount=-1):
                return b'{"data":[]}'

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        def spy(request, timeout=None):
            seen["timeout"] = timeout
            return _Resp()

        asup.probe_models("http://x", "k", timeout=17, opener=spy)
        self.assertEqual(seen["timeout"], 17)

    def test_json_list_without_data(self):
        class _Resp:
            status = 200

            def read(self, amount=-1):
                return b'{"object":"list"}'

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        result = asup.probe_models("http://x", "k", opener=lambda *a, **kw: _Resp())
        self.assertTrue(result["ok"])
        self.assertEqual(result["model_count"], 0)


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


class ResolveTest(LocalServerCase):
    def test_preset_fills_defaults(self):
        plugin = self.make_plugin()
        result = plugin.resolve("deepseek")
        self.assertTrue(result["ok"])
        self.assertEqual(result["base_url"], "https://api.deepseek.com/v1")
        self.assertEqual(result["model"], "deepseek-chat")
        self.assertEqual(result["memory_action"], "none")

    def test_explicit_overrides_preset(self):
        plugin = self.make_plugin()
        result = plugin.resolve("deepseek", model="deepseek-reasoner", base_url="http://self/v1")
        self.assertEqual(result["model"], "deepseek-reasoner")
        self.assertEqual(result["base_url"], "http://self/v1")

    def test_empty_name(self):
        plugin = self.make_plugin()
        self.assertFalse(plugin.resolve("")["ok"])

    def test_unknown_without_base_url_lists_choices(self):
        plugin = self.make_plugin()
        result = plugin.resolve("不存在的供应商")
        self.assertFalse(result["ok"])
        self.assertIn("速查表", result["error"])

    def test_new_custom_gets_remembered(self):
        plugin = self.make_plugin()
        result = plugin.resolve("mycorp", base_url="http://x/v1", model="m")
        self.assertTrue(result["ok"])
        self.assertEqual(result["memory_action"], "remember")

    def test_custom_requires_model(self):
        plugin = self.make_plugin()
        result = plugin.resolve("mycorp", base_url="http://x/v1")
        self.assertFalse(result["ok"])
        self.assertIn("没有默认模型", result["error"])

    def test_gemini_has_no_base_url_and_needs_one(self):
        """gemini 在速查表里 base_url 是空着（原适配器有内置默认），
        所以不带地址时必须报错而不是生成半个配置。"""
        plugin = self.make_plugin()
        result = plugin.resolve("gemini")
        self.assertFalse(result["ok"])
        self.assertIn("BaseURL", result["error"])

    def test_non_compatible_preset_marked(self):
        plugin = self.make_plugin()
        result = plugin.resolve("anthropic", model="claude-x")
        self.assertTrue(result["ok"])
        self.assertFalse(result["compatible"])

    def test_custom_map_reused(self):
        plugin = self.make_plugin()
        plugin.save_custom_map({"mycorp": {"base_url": "http://x/v1", "model": "m"}})
        result = plugin.resolve("mycorp")
        self.assertTrue(result["ok"])
        self.assertTrue(result["is_custom"])
        self.assertEqual(result["base_url"], "http://x/v1")
        self.assertEqual(result["memory_action"], "none", "没改参数就不该重写映射")

    def test_custom_map_updated_on_change(self):
        plugin = self.make_plugin()
        plugin.save_custom_map({"mycorp": {"base_url": "http://x/v1", "model": "m"}})
        result = plugin.resolve("mycorp", model="m2")
        self.assertEqual(result["memory_action"], "update")
        self.assertEqual(result["custom_map"]["mycorp"]["model"], "m2")


class CustomMapStorageTest(LocalServerCase):
    def test_roundtrip(self):
        plugin = self.make_plugin()
        self.assertTrue(plugin.save_custom_map({"a": {"base_url": "http://x", "model": "m"}}))
        self.assertEqual(plugin.load_custom_map()["a"]["base_url"], "http://x")

    def test_missing_file(self):
        self.assertEqual(self.make_plugin().load_custom_map(), {})

    def test_corrupt_file_quarantined(self):
        plugin = self.make_plugin()
        plugin.custom_map_path.parent.mkdir(parents=True, exist_ok=True)
        plugin.custom_map_path.write_bytes(b"{not json")
        self.assertEqual(plugin.load_custom_map(), {})
        bad = plugin.custom_map_path.with_suffix(plugin.custom_map_path.suffix + ".bad")
        self.assertTrue(bad.is_file(), "坏映射文件要留档")

    def test_non_dict_entries_filtered(self):
        plugin = self.make_plugin()
        plugin.save_custom_map({"ok": {"base_url": "http://x"}, "bad": "string", "no_url": {}})
        loaded = plugin.load_custom_map()
        self.assertIn("ok", loaded)
        self.assertNotIn("bad", loaded)
        self.assertNotIn("no_url", loaded)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


class AddSupplierToolTest(LocalServerCase):
    def test_full_flow_with_test(self):
        plugin = self.make_plugin()
        result = call(
            plugin,
            "add_supplier",
            {"name": "mycorp", "api_key": "sk-abcdefghijklmn", "base_url": self.base, "model": "m1"},
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["test"]["ok"])
        self.assertEqual(result["test"]["model_count"], 3)
        self.assertEqual(result["key_masked"], "sk-abc****klmn")
        self.assertIn("[llm]", result["jarvis_toml"])
        self.assertIn(f'base_url = "{self.base}"', result["jarvis_toml"])
        self.assertIn("替换", result["note"])

    def test_custom_memory_written(self):
        plugin = self.make_plugin()
        call(
            plugin,
            "add_supplier",
            {"name": "mycorp", "api_key": "k1234567890", "base_url": self.base, "model": "m"},
        )
        saved = json.loads(plugin.custom_map_path.read_bytes().decode("utf-8"))
        self.assertEqual(saved["mycorp"]["base_url"], self.base)

    def test_bad_key_produces_warning_not_failure(self):
        """Key 不通也要把配置片段给出去 —— 用户可能只是想先写好配置。"""
        FakeOpenAI.mode = "401"
        result = call(
            self.make_plugin(),
            "add_supplier",
            {"name": "mycorp", "api_key": "bad", "base_url": self.base, "model": "m"},
        )
        self.assertTrue(result["ok"])
        self.assertFalse(result["test"]["ok"])
        self.assertIn("Key 被拒绝", result["warning"])
        self.assertIn("[llm]", result["jarvis_toml"])

    def test_test_skipped(self):
        result = call(
            self.make_plugin(),
            "add_supplier",
            {"name": "mycorp", "api_key": "k", "base_url": self.base, "model": "m", "test": False},
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["test"]["reason"], "skipped")
        self.assertNotIn("warning", result)

    def test_non_compatible_skips_probe_with_reason(self):
        result = call(
            self.make_plugin(),
            "add_supplier",
            {"name": "anthropic", "api_key": "k", "model": "claude-x"},
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["test"]["reason"], "not_openai_compatible")
        self.assertIn("没有意义", result["warning"])

    def test_unknown_provider_without_base_url_fails(self):
        result = call(self.make_plugin(), "add_supplier", {"name": "nope", "api_key": "k"})
        self.assertFalse(result["ok"])

    def test_missing_api_key(self):
        result = call(self.make_plugin(), "add_supplier", {"name": "deepseek", "api_key": "  "})
        self.assertFalse(result["ok"])
        self.assertIn("API Key", result["error"])

    def test_provider_id_generated(self):
        result = call(
            self.make_plugin(),
            "add_supplier",
            {"name": "My Corp!", "api_key": "k", "base_url": self.base, "model": "m"},
        )
        self.assertEqual(result["provider_id"], "my-corp")

    def test_env_hint_present(self):
        result = call(
            self.make_plugin(),
            "add_supplier",
            {"name": "mycorp", "api_key": "sk-xyz", "base_url": self.base, "model": "m"},
        )
        self.assertEqual(result["env_hint"], "jarvis_LLM_KEY=sk-xyz")

    def test_no_key_written_to_custom_map(self):
        """Key 绝不进自定义映射文件。"""
        plugin = self.make_plugin()
        call(
            plugin,
            "add_supplier",
            {"name": "mycorp", "api_key": "sk-SECRET", "base_url": self.base, "model": "m"},
        )
        raw = plugin.custom_map_path.read_bytes().decode("utf-8")
        self.assertNotIn("sk-SECRET", raw)


class OtherToolsTest(LocalServerCase):
    def test_list_suppliers(self):
        result = call(self.make_plugin(), "list_suppliers")
        self.assertTrue(result["ok"])
        names = [p["name"] for p in result["presets"]]
        self.assertIn("deepseek", names)
        self.assertIn("siliconflow", names)
        self.assertIn("minimax", names)
        self.assertEqual(result["aliases"]["ds"], "deepseek")
        self.assertEqual(result["custom"], [])

    def test_list_suppliers_shows_custom(self):
        plugin = self.make_plugin()
        plugin.save_custom_map({"mycorp": {"base_url": "http://x", "model": "m"}})
        result = call(plugin, "list_suppliers")
        self.assertEqual(result["custom"][0]["name"], "mycorp")
        self.assertNotIn("display", result["custom"][0])

    def test_probe_supplier_tool(self):
        result = call(
            self.make_plugin(), "probe_supplier", {"base_url": self.base, "api_key": "sk-123456789012"}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["key_masked"], "sk-123****9012")

    def test_probe_supplier_custom_timeout(self):
        seen: dict = {}
        plugin = self.make_plugin()
        original = asup.probe_models

        def spy(base_url, api_key, *, timeout=25, opener=None):
            seen["timeout"] = timeout
            return {"ok": True}

        asup.probe_models = spy
        try:
            call(plugin, "probe_supplier", {"base_url": "http://x", "api_key": "k", "timeout": 3})
        finally:
            asup.probe_models = original
        self.assertEqual(seen["timeout"], 3)


class ConfigTest(unittest.TestCase):
    def test_bad_timeout_falls_back(self):
        plugin = asup.AddSupplierPlugin(config={"test_timeout": "abc"})
        self.assertEqual(plugin.test_timeout, asup.DEFAULT_TEST_TIMEOUT)

    def test_custom_map_default_path(self):
        plugin = asup.AddSupplierPlugin(config={})
        self.assertEqual(plugin.custom_map_path, asup.PLUGIN_DIR / "data" / asup.CUSTOM_MAP_NAME)

    def test_custom_map_relative_to_plugin(self):
        plugin = asup.AddSupplierPlugin(config={"custom_map_path": "x.json"})
        self.assertEqual(plugin.custom_map_path, asup.PLUGIN_DIR / "x.json")


class RegistrationTest(unittest.TestCase):
    def test_tools_registered(self):
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            plugin_api.plugin(
                id=asup.PLUGIN_ID,
                version=asup.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_TOOLS],
            )(asup.AddSupplierPlugin)
        self.assertEqual(
            sorted(registry.tools), ["add_supplier", "list_suppliers", "probe_supplier"]
        )

    def test_no_third_party_imports(self):
        source = (HERE / "main.py").read_bytes().decode("utf-8")
        for banned in ("import aiohttp", "import requests", "import httpx"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)

    def test_does_not_write_jarvis_toml(self):
        """本插件只产出片段，不碰 jarvis.toml，也不建 provider 实例。

        只看代码：模块文档必须提到 `create_provider`（解释原实现为什么那样写），
        断言不能连文档一起打。
        """
        source = _code_only((HERE / "main.py").read_text(encoding="utf-8"))
        for banned in ("create_provider", "delete_provider", "provider_manager"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)
        # 唯一允许的写文件目标是自定义映射（custom_map_path），不是配置。
        self.assertNotIn('open("jarvis.toml"', source)


if __name__ == "__main__":
    unittest.main()
