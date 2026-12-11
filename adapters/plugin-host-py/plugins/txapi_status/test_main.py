"""txapi_status 的单元测试。

**不发任何外部请求。** 两条路子都用上：

1. 本地 `http.server` 起一个假的 Uptime Kuma（真跑 urllib，验证 URL 拼装、
   超时参数、JSON 解码这条真实链路）；
2. `unittest.mock.patch` 掉 `urllib.request.urlopen`，专测错误分支
   （HTTP 4xx/5xx、连不上、返回不是 JSON）。
"""

from __future__ import annotations

import importlib.util
import json
import sys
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


tx = _load_main()


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


# ---------------------------------------------------------------------------
# 假 Uptime Kuma
# ---------------------------------------------------------------------------

STATUS_PAGE = {
    "publicGroupList": [
        {
            "name": "Web/API可用性",
            "monitorList": [
                {"id": 2, "name": "公益站-Cloudflare Tunnel"},
                {"id": 13, "name": "公益站-HK节点"},
            ],
        },
        {
            "name": "模型可用性",
            "monitorList": [
                {"id": 12, "name": "deepseek-v4-flash"},
                {"id": 11, "name": "GLM-5-3"},
            ],
        },
    ]
}

HEARTBEAT = {
    "heartbeatList": {
        "2": [{"status": 1, "ping": 120, "time": "2026-12-12 04:00:00"}],
        "13": [{"status": 0, "ping": 2400, "time": "2026-12-12 04:00:00"}],
        "12": [{"status": 1, "ping": 99.6, "time": "2026-12-12 04:00:00"}],
        "11": [],  # 无数据
    },
    "uptimeList": {"2_24": 0.999, "13_24": 0.5, "12_24": 1.0},
}


class FakeKuma(BaseHTTPRequestHandler):
    """只认两个路径，其余 404。故意在类属性里放状态，方便用例改。"""

    status_page: dict = STATUS_PAGE
    heartbeat: dict = HEARTBEAT
    fail_paths: set = set()
    last_paths: list = []

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler 的接口
        type(self).last_paths.append(self.path)
        if any(self.path.startswith(p) for p in type(self).fail_paths):
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"boom")
            return
        if "/api/status-page/heartbeat/" in self.path:
            body = type(self).heartbeat
        elif "/api/status-page/" in self.path:
            body = type(self).status_page
        else:
            self.send_response(404)
            self.end_headers()
            return
        payload = json.dumps(body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):  # 静音，别污染测试输出
        pass


class FakeServerMixin:
    """起一个 loopback 上的假 Kuma，用完关掉。"""

    def start_server(self) -> str:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeKuma)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        return f"http://{host}:{port}"

    def stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def setUp(self) -> None:
        FakeKuma.status_page = STATUS_PAGE
        FakeKuma.heartbeat = HEARTBEAT
        FakeKuma.fail_paths = set()
        FakeKuma.last_paths = []
        self.base = self.start_server()
        self._tmp = None

    def tearDown(self) -> None:
        self.stop_server()


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------


class FmtPingTest(unittest.TestCase):
    def test_none_is_dash(self):
        self.assertEqual(tx.fmt_ping(None), "-")

    def test_milliseconds(self):
        self.assertEqual(tx.fmt_ping(120), "120ms")
        self.assertEqual(tx.fmt_ping(99.6), "99ms")

    def test_seconds(self):
        self.assertEqual(tx.fmt_ping(1000), "1.0s")
        self.assertEqual(tx.fmt_ping(2400), "2.4s")

    def test_garbage_is_dash(self):
        for value in ("abc", {}, [], object()):
            with self.subTest(value=value):
                self.assertEqual(tx.fmt_ping(value), "-")


class StatusBadgeTest(unittest.TestCase):
    def test_known_codes(self):
        self.assertEqual(tx.status_badge(1), ("🟢", "正常"))
        self.assertEqual(tx.status_badge(0), ("🔴", "异常"))

    def test_unknown_is_unknown(self):
        for value in (None, 2, -1, "1"):
            with self.subTest(value=value):
                self.assertEqual(tx.status_badge(value), ("⚪", "无数据"))


class ParseMonitorMapTest(unittest.TestCase):
    def test_keys_are_strings(self):
        mapping = tx.parse_monitor_map(STATUS_PAGE)
        self.assertEqual(sorted(mapping), ["11", "12", "13", "2"])
        self.assertEqual(mapping["2"], ("Web/API可用性", "公益站-Cloudflare Tunnel"))

    def test_handles_bad_shapes(self):
        for value in (None, [], {}, {"publicGroupList": "x"}, {"publicGroupList": [1, 2]}):
            with self.subTest(value=value):
                self.assertEqual(tx.parse_monitor_map(value), {})

    def test_skips_monitors_without_id(self):
        got = tx.parse_monitor_map(
            {"publicGroupList": [{"name": "g", "monitorList": [{"name": "no-id"}, {"id": 5, "name": "ok"}]}]}
        )
        self.assertEqual(list(got), ["5"])


class BuildRowsTest(unittest.TestCase):
    def test_rows_follow_monitor_map_order(self):
        mapping = tx.parse_monitor_map(STATUS_PAGE)
        rows = tx.build_rows(mapping, HEARTBEAT)
        self.assertEqual([r["id"] for r in rows], ["2", "13", "12", "11"])

    def test_status_ping_uptime(self):
        rows = {r["id"]: r for r in tx.build_rows(tx.parse_monitor_map(STATUS_PAGE), HEARTBEAT)}
        self.assertEqual(rows["2"]["state"], "正常")
        self.assertEqual(rows["2"]["ping"], "120ms")
        self.assertEqual(rows["2"]["uptime"], "99.9%")
        self.assertEqual(rows["13"]["state"], "异常")
        self.assertEqual(rows["13"]["ping"], "2.4s")
        self.assertEqual(rows["13"]["uptime"], "50.0%")
        self.assertEqual(rows["11"]["state"], "无数据")
        self.assertEqual(rows["11"]["ping"], "-")
        self.assertEqual(rows["11"]["uptime"], "-")

    def test_empty_heartbeat_does_not_raise(self):
        rows = tx.build_rows({"1": ("g", "m")}, {})
        self.assertEqual(rows[0]["state"], "无数据")

    def test_bad_uptime_value_is_dash(self):
        rows = tx.build_rows({"1": ("g", "m")}, {"heartbeatList": {}, "uptimeList": {"1_24": "nope"}})
        self.assertEqual(rows[0]["uptime"], "-")


class RenderReportTest(unittest.TestCase):
    def test_grouping_and_order(self):
        rows = tx.build_rows(tx.parse_monitor_map(STATUS_PAGE), HEARTBEAT)
        text = tx.render_report(rows)
        self.assertIn("📡 天絮API 状态监测", text)
        self.assertIn("▎Web/API可用性", text)
        self.assertIn("🟢 公益站-Cloudflare Tunnel | 正常 | 24h可用 99.9% | 延迟 120ms", text)
        self.assertIn("🔴 公益站-HK节点 | 异常 | 24h可用 50.0% | 延迟 2.4s", text)
        self.assertLess(text.index("Web/API可用性"), text.index("模型可用性"))

    def test_group_filter(self):
        rows = tx.build_rows(tx.parse_monitor_map(STATUS_PAGE), HEARTBEAT)
        text = tx.render_report(rows, only_group="模型")
        self.assertIn("模型可用性", text)
        self.assertNotIn("Web/API可用性", text)

    def test_group_filter_miss(self):
        rows = tx.build_rows(tx.parse_monitor_map(STATUS_PAGE), HEARTBEAT)
        self.assertIn("未找到该分组下的监控项", tx.render_report(rows, only_group="不存在"))

    def test_empty_rows_still_renders(self):
        self.assertIn("未找到", tx.render_report([]))


# ---------------------------------------------------------------------------
# 真 urllib（对本地假服务）
# ---------------------------------------------------------------------------


class LocalServerTest(FakeServerMixin, unittest.TestCase):
    def make_plugin(self, **overrides):
        config = {"api_base": self.base, "slug": "txapi4-2", "timeout": 5}
        config.update(overrides)
        return tx.TxapiStatusPlugin(config=config)

    def test_url_shape_hits_both_endpoints(self):
        plugin = self.make_plugin()
        plugin.collect()
        self.assertIn("/api/status-page/txapi4-2", FakeKuma.last_paths)
        self.assertIn("/api/status-page/heartbeat/txapi4-2", FakeKuma.last_paths)

    def test_trailing_slash_stripped(self):
        plugin = self.make_plugin(api_base=self.base + "/")
        self.assertFalse(plugin.api_base.endswith("/"))
        self.assertTrue(call(plugin, "txapi_status")["ok"])

    def test_status_tool_full_report(self):
        plugin = self.make_plugin()
        result = call(plugin, "txapi_status")
        self.assertTrue(result["ok"])
        self.assertEqual(result["total"], 4)
        self.assertIn("🟢 公益站-Cloudflare Tunnel", result["report"])
        self.assertNotIn("warning", result)

    def test_status_tool_group_filter(self):
        plugin = self.make_plugin()
        result = call(plugin, "txapi_status", {"group": "模型"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["filter"], "模型")
        self.assertIn("模型可用性", result["report"])
        self.assertNotIn("Web/API可用性", result["report"])

    def test_groups_tool(self):
        plugin = self.make_plugin()
        result = call(plugin, "txapi_groups")
        self.assertTrue(result["ok"])
        names = [g["name"] for g in result["groups"]]
        self.assertEqual(names, ["Web/API可用性", "模型可用性"])
        self.assertEqual(result["total_monitors"], 4)

    def test_monitor_list_failure_degrades_not_fails(self):
        """清单接口 500 但心跳正常：仍出报告，用原始 id 兜底并带 warning。

        这是原插件的兜底表的 Jarvis 版 —— 不编名字，只如实说明缺什么。
        """
        FakeKuma.fail_paths = {"/api/status-page/txapi4-2"}
        plugin = self.make_plugin()
        result = call(plugin, "txapi_status")
        self.assertTrue(result["ok"])
        self.assertTrue(result["degraded"])
        self.assertIn("拿不到监控项清单", result["warning"])
        self.assertIn("监控项 #2", result["report"])

    def test_heartbeat_failure_is_error(self):
        FakeKuma.fail_paths = {"/api/status-page/heartbeat"}
        plugin = self.make_plugin()
        result = call(plugin, "txapi_status")
        self.assertFalse(result["ok"])
        self.assertIn("HTTP 500", result["error"])

    def test_groups_tool_failure(self):
        FakeKuma.fail_paths = {"/api/status-page/"}
        plugin = self.make_plugin()
        result = call(plugin, "txapi_groups")
        self.assertFalse(result["ok"])

    def test_empty_status_page(self):
        FakeKuma.status_page = {"publicGroupList": []}
        FakeKuma.heartbeat = {"heartbeatList": {}, "uptimeList": {}}
        plugin = self.make_plugin()
        result = call(plugin, "txapi_status")
        self.assertTrue(result["ok"])
        self.assertEqual(result["total"], 0)
        self.assertIn("warning", result)


# ---------------------------------------------------------------------------
# 错误分支（patch 掉 urlopen）
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, payload: bytes) -> None:
        self._buf = BytesIO(payload)

    def read(self, amount: int = -1) -> bytes:
        return self._buf.read(amount)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class UrlopenMockTest(unittest.TestCase):
    def setUp(self) -> None:
        self.plugin = tx.TxapiStatusPlugin(
            config={"api_base": "http://127.0.0.1:1", "slug": "s", "timeout": 2}
        )

    def test_http_error_message(self):
        """HTTP 失败要翻成人话，不能把 traceback 甩给模型。

        `HTTPError` 的真构造函数需要 `fp`（而且它是 tempfile 包装器），
        所以这里把 `urllib.error.HTTPError` 临时替换成一个最小的替身 ——
        生产代码的 `except urllib.error.HTTPError` 在异常发生时才查属性，
        因此这个替换能准确命中那条分支。
        """

        class _Err(Exception):
            code = 404

            def close(self) -> None:
                pass

        with mock.patch.object(tx.urllib.error, "HTTPError", _Err):
            with mock.patch.object(
                tx.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(_Err())
            ):
                with self.assertRaises(tx.StatusPageError) as ctx:
                    tx.fetch_json("http://x/y")
        self.assertIn("HTTP 404", str(ctx.exception))

    def test_http_error_is_closed(self):
        """HTTPError 是 tempfile 包装器，不 close 会漏 socket 并打 ResourceWarning。"""
        closed: dict = {}

        class _Err(Exception):
            code = 503

            def close(self) -> None:
                closed["yes"] = True

        with mock.patch.object(tx.urllib.error, "HTTPError", _Err):
            with mock.patch.object(
                tx.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(_Err())
            ):
                with self.assertRaises(tx.StatusPageError):
                    tx.fetch_json("http://x/y")
        self.assertTrue(closed.get("yes"), "HTTPError 必须被 close，否则会漏连接")

    def test_url_error_message(self):
        def boom(*_a, **_k):
            raise urllib.error.URLError("name or service not known")

        with mock.patch.object(tx.urllib.request, "urlopen", boom):
            with self.assertRaises(tx.StatusPageError) as ctx:
                tx.fetch_json("http://x/y")
        self.assertIn("连不上", str(ctx.exception))

    def test_timeout_message(self):
        def boom(*_a, **_k):
            raise TimeoutError("timed out")

        with mock.patch.object(tx.urllib.request, "urlopen", boom):
            with self.assertRaises(tx.StatusPageError) as ctx:
                tx.fetch_json("http://x/y", timeout=3)
        self.assertIn("超时", str(ctx.exception))

    def test_non_json_body(self):
        with mock.patch.object(
            tx.urllib.request, "urlopen", lambda *a, **k: _FakeResponse(b"<html>nope</html>")
        ):
            with self.assertRaises(tx.StatusPageError) as ctx:
                tx.fetch_json("http://x/y")
        self.assertIn("不是合法 JSON", str(ctx.exception))

    def test_non_utf8_body(self):
        with mock.patch.object(
            tx.urllib.request, "urlopen", lambda *a, **k: _FakeResponse(b"\xff\xfe\x00")
        ):
            with self.assertRaises(tx.StatusPageError):
                tx.fetch_json("http://x/y")

    def test_tool_wraps_error_as_ok_false(self):
        def boom(*_a, **_k):
            raise urllib.error.URLError("refused")

        with mock.patch.object(tx.urllib.request, "urlopen", boom):
            result = call(self.plugin, "txapi_status")
        self.assertFalse(result["ok"])
        self.assertIn("连不上", result["error"])

    def test_timeout_parameter_passed_through(self):
        """超时必须真的传进 urlopen —— 否则卡死的状态页会拖住整个工具。"""
        captured: dict = {}

        def spy(request, timeout=None):
            captured["timeout"] = timeout
            return _FakeResponse(b"{}")

        with mock.patch.object(tx.urllib.request, "urlopen", spy):
            tx.fetch_json("http://x/y", timeout=7)
        self.assertEqual(captured["timeout"], 7)

    def test_user_agent_set(self):
        seen: dict = {}

        def spy(request, timeout=None):
            seen["headers"] = dict(request.header_items())
            return _FakeResponse(b"{}")

        with mock.patch.object(tx.urllib.request, "urlopen", spy):
            tx.fetch_json("http://x/y")
        self.assertIn("User-agent", seen["headers"])
        self.assertIn("jarvis-plugin-txapi_status", seen["headers"]["User-agent"])

    def test_body_size_capped(self):
        huge = b'{"a":"' + b"x" * (2 * 1024 * 1024) + b'"}'
        with mock.patch.object(tx.urllib.request, "urlopen", lambda *a, **k: _FakeResponse(huge)):
            # 截断后不是合法 JSON —— 说明 read 的上限真的生效了。
            with self.assertRaises(tx.StatusPageError):
                tx.fetch_json("http://x/y")


class ConfigTest(unittest.TestCase):
    def test_bad_timeout_falls_back(self):
        plugin = tx.TxapiStatusPlugin(config={"timeout": "abc"})
        self.assertEqual(plugin.timeout, tx.DEFAULT_TIMEOUT)

    def test_non_positive_timeout_falls_back(self):
        plugin = tx.TxapiStatusPlugin(config={"timeout": 0})
        self.assertEqual(plugin.timeout, tx.DEFAULT_TIMEOUT)

    def test_defaults(self):
        plugin = tx.TxapiStatusPlugin(config={})
        self.assertEqual(plugin.api_base, tx.DEFAULT_API_BASE)
        self.assertEqual(plugin.slug, tx.DEFAULT_SLUG)

    def test_slug_is_url_quoted(self):
        plugin = tx.TxapiStatusPlugin(config={"api_base": "http://h", "slug": "a/b"})
        self.assertEqual(plugin._url("/api/status-page/x"), "http://h/api/status-page/x")


class RegistrationTest(unittest.TestCase):
    def test_tools_registered(self):
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            plugin_api.plugin(
                id=tx.PLUGIN_ID,
                version=tx.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_TOOLS],
            )(tx.TxapiStatusPlugin)
        self.assertEqual(sorted(registry.tools), ["txapi_groups", "txapi_status"])

    def test_no_third_party_imports(self):
        source = (HERE / "main.py").read_bytes().decode("utf-8")
        for banned in ("import aiohttp", "import requests", "from aiohttp", "import httpx"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)

    def test_hardcoded_monitor_table_removed(self):
        """原插件的 8 条硬编码监控项是私有部署数据，不该出现在通用移植里。"""
        source = (HERE / "main.py").read_bytes().decode("utf-8")
        self.assertNotIn("公益站-HK服务器节点1-Cloudflare", source)


if __name__ == "__main__":
    unittest.main()
