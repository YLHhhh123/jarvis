"""`anysearch` 的单元测试。

**不发任何外部请求。** 三条路子都用上：

1. 本地 `http.server` 起一个假的 Anysearch MCP 端点，真跑 `urllib` —— 验证
   JSON-RPC 信封（`method=tools/call`、`params.name`）、`result.content[].text`
   提取、`Authorization` 头。
2. `mock.patch("urllib.request.urlopen")` 造 HTTP 4xx / 连不上 / 非 JSON。
3. 纯函数（`is_safe_http_url` / `split_plain_text` / `cap_chunks` /
   `clamp_max_results`）直接断言。
"""

from __future__ import annotations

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

import plugin_test_support  # noqa: E402

plugin_main = plugin_test_support.load_plugin_module(HERE)


def make_plugin(**config):
    """造一个隔离现场，并把 ``config`` 合进插件配置（走 ``reconfigure``）。

    派生字段（endpoint / timeout / chunk_size）在 reconfigure 里算，
    直接改 ``instance.cfg`` 不会生效 —— 也不能那么写：那样 endpoint 仍是
    plugin.toml 里的公网地址，测试会真的打到外网去。
    """
    shell = plugin_test_support.activate(plugin_main)
    instance = shell.instance
    if config:
        instance.reconfigure(config)
    return shell, instance


def call(shell, tool_name, args=None):
    return shell.call(tool_name, args or {})


# ---------------------------------------------------------------------------
# 假 Anysearch MCP 端点
# ---------------------------------------------------------------------------


class _FakeHandler(BaseHTTPRequestHandler):
    server_version = "FakeAnysearch/1"

    def log_message(self, fmt, *args):  # noqa: A003 - 静音
        return

    def _send(self, status: int, payload) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        self.server.calls.append(  # type: ignore[attr-defined]
            {"body": body, "headers": dict(self.headers)}
        )

        force_status = getattr(self.server, "force_status", 0)  # type: ignore[attr-defined]
        if force_status:
            self._send(force_status, {"error": "upstream exploded"})
            return

        force_text = getattr(self.server, "force_text", "")  # type: ignore[attr-defined]
        if force_text:
            raw = force_text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        error = getattr(self.server, "jsonrpc_error", None)  # type: ignore[attr-defined]
        if error:
            self._send(200, {"jsonrpc": "2.0", "id": 1, "error": error})
            return

        name = ((body.get("params") or {}).get("name")) or ""
        self._send(
            200,
            {
                "jsonrpc": "2.0",
                "id": body.get("id", 1),
                "result": {
                    "content": [
                        {"type": "text", "text": f"{name} 结果：共 3 条"},
                        {"type": "image", "data": "ignored"},
                    ]
                },
            },
        )


class FakeAnysearch:
    """``with FakeAnysearch() as srv:`` —— 起在回环随机端口，退出时关掉。"""

    def __init__(self) -> None:
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeHandler)
        self._server.calls = []  # type: ignore[attr-defined]
        self._server.force_status = 0  # type: ignore[attr-defined]
        self._server.force_text = ""  # type: ignore[attr-defined]
        self._server.jsonrpc_error = None  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        host, port = self._server.server_address[:2]
        self.url = f"http://{host}:{port}/mcp"

    @property
    def calls(self):
        return self._server.calls  # type: ignore[attr-defined]

    def last_envelope(self) -> dict:
        return dict(self.calls[-1]["body"])

    def __enter__(self) -> "FakeAnysearch":
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


# ---------------------------------------------------------------------------
# URL 安全判定
# ---------------------------------------------------------------------------


class UrlSafetyTests(unittest.TestCase):
    def test_public_urls_pass(self):
        for url in (
            "https://example.com/page",
            "http://example.com",
            "https://8.8.8.8/x",
            "https://news.ycombinator.com/item?id=1",
        ):
            with self.subTest(url=url):
                self.assertTrue(plugin_main.is_safe_http_url(url))

    def test_private_and_loopback_rejected(self):
        for url in (
            "http://127.0.0.1:8787/v1/kb/stats",
            "http://localhost/admin",
            "http://192.168.1.1/",
            "http://10.0.0.5/",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/",
            "http://0.0.0.0/",
            "ftp://example.com/x",
            "file:///etc/passwd",
            "",
            "not a url",
        ):
            with self.subTest(url=url):
                self.assertFalse(plugin_main.is_safe_http_url(url))


# ---------------------------------------------------------------------------
# 参数归一化
# ---------------------------------------------------------------------------


class NormalizeTests(unittest.TestCase):
    def test_clamp_max_results(self):
        self.assertEqual(plugin_main.clamp_max_results(0), 1)
        self.assertEqual(plugin_main.clamp_max_results(-5), 1)
        self.assertEqual(plugin_main.clamp_max_results(500), 100)
        self.assertEqual(plugin_main.clamp_max_results("7"), 7)
        self.assertEqual(plugin_main.clamp_max_results("abc", 4), 4)
        self.assertEqual(plugin_main.clamp_max_results(True, 9), 9)

    def test_normalize_content_types(self):
        self.assertEqual(
            plugin_main.normalize_content_types("web, news, bogus"),
            ["web", "news"],
        )
        self.assertEqual(plugin_main.normalize_content_types("['doc']"), [])
        self.assertEqual(plugin_main.normalize_content_types(["code", "nope"]), ["code"])
        self.assertEqual(plugin_main.normalize_content_types(None), [])

    def test_normalize_freshness(self):
        self.assertEqual(plugin_main.normalize_freshness("WEEK"), "week")
        self.assertEqual(plugin_main.normalize_freshness("hour"), "")
        self.assertEqual(plugin_main.normalize_freshness(None), "")


# ---------------------------------------------------------------------------
# 分段
# ---------------------------------------------------------------------------


class SplitTests(unittest.TestCase):
    def test_short_text_not_split(self):
        self.assertEqual(plugin_main.split_plain_text("短文本", 1200), ["短文本"])

    def test_zero_chunk_size_means_no_split(self):
        text = "x" * 5000
        self.assertEqual(plugin_main.split_plain_text(text, 0), [text])

    def test_paragraphs_packed_and_numbered(self):
        para = "段" * 400
        text = "\n\n".join([para] * 5)
        chunks = plugin_main.split_plain_text(text, 600)
        self.assertGreater(len(chunks), 1)
        for index, chunk in enumerate(chunks, 1):
            self.assertTrue(chunk.startswith(f"[{index}/{len(chunks)}]"))
            # 扣掉 `[i/n]\n` 前缀后不应超过 chunk_size
            body = chunk.split("\n", 1)[1]
            self.assertLessEqual(len(body), 600)

    def test_long_line_hard_cut_loses_nothing(self):
        text = "a" * 1000
        chunks = plugin_main.split_plain_text(text, 300)
        bodies = [c.split("\n", 1)[1] for c in chunks]
        self.assertEqual("".join(bodies), text)

    def test_cap_chunks_merges_tail(self):
        chunks = ["1", "2", "3", "4", "5", "6"]
        capped = plugin_main.cap_chunks(chunks, 5)
        self.assertEqual(len(capped), 5)
        self.assertEqual(capped[:4], ["1", "2", "3", "4"])
        self.assertIn("5", capped[4])
        self.assertIn("6", capped[4])
        self.assertIn("5 条上限", capped[4])

    def test_cap_chunks_noop(self):
        self.assertEqual(plugin_main.cap_chunks(["a", "b"], 5), ["a", "b"])
        self.assertEqual(plugin_main.cap_chunks(["a"], 0), ["a"])


# ---------------------------------------------------------------------------
# JSON-RPC 客户端（mock urlopen）
# ---------------------------------------------------------------------------


class ClientEnvelopeTests(unittest.TestCase):
    def _client(self, **kwargs):
        return plugin_main.AnySearchClient(
            "https://api.example.invalid/mcp", timeout=3, **kwargs
        )

    def test_envelope_and_text_extraction(self):
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {"content": [{"type": "text", "text": "命中 2 条"}]},
            }
        ).encode("utf-8")
        response = mock.MagicMock()
        response.read.return_value = body
        response.__enter__ = lambda self: self
        response.__exit__ = lambda *a: False

        with mock.patch("urllib.request.urlopen", return_value=response) as patched:
            text = self._client(api_key="sk-test").search("猫粮", max_results=3, freshness="week")

        self.assertEqual(text, "命中 2 条")
        request = patched.call_args.args[0]
        envelope = json.loads(request.data.decode("utf-8"))
        self.assertEqual(envelope["method"], "tools/call")
        self.assertEqual(envelope["params"]["name"], "search")
        self.assertEqual(
            envelope["params"]["arguments"],
            {"query": "猫粮", "max_results": 3, "freshness": "week"},
        )
        self.assertEqual(request.get_header("Authorization"), "Bearer sk-test")
        self.assertEqual(patched.call_args.kwargs["timeout"], 3)

    def test_no_api_key_no_authorization_header(self):
        body = json.dumps({"result": {"content": [{"type": "text", "text": "ok"}]}}).encode()
        response = mock.MagicMock()
        response.read.return_value = body
        response.__enter__ = lambda self: self
        response.__exit__ = lambda *a: False
        with mock.patch("urllib.request.urlopen", return_value=response) as patched:
            self._client().extract("https://example.com/a")
        self.assertIsNone(patched.call_args.args[0].get_header("Authorization"))

    def test_result_without_text_content_is_json_dumped(self):
        payload = {"result": {"structured": {"hits": 1}}}
        body = json.dumps(payload).encode()
        response = mock.MagicMock()
        response.read.return_value = body
        response.__enter__ = lambda self: self
        response.__exit__ = lambda *a: False
        with mock.patch("urllib.request.urlopen", return_value=response):
            text = self._client().search("x")
        self.assertIn('"hits": 1', text)

    def test_jsonrpc_error_raises(self):
        body = json.dumps({"error": {"message": "quota exceeded"}}).encode()
        response = mock.MagicMock()
        response.read.return_value = body
        response.__enter__ = lambda self: self
        response.__exit__ = lambda *a: False
        with mock.patch("urllib.request.urlopen", return_value=response):
            with self.assertRaises(plugin_main.AnySearchError) as ctx:
                self._client().search("x")
        self.assertIn("quota exceeded", str(ctx.exception))

    def test_http_error_raises_with_body(self):
        error = urllib.error.HTTPError(
            "https://x", 429, "Too Many Requests", {}, BytesIO(b'{"error":"slow down"}')
        )
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(plugin_main.AnySearchError) as ctx:
                self._client().search("x")
        self.assertIn("429", str(ctx.exception))
        self.assertIn("slow down", str(ctx.exception))

    def test_transport_error_raises(self):
        with mock.patch(
            "urllib.request.urlopen", side_effect=urllib.error.URLError("dns fail")
        ):
            with self.assertRaises(plugin_main.AnySearchError) as ctx:
                self._client().search("x")
        self.assertIn("连接失败", str(ctx.exception))

    def test_non_json_body_raises(self):
        response = mock.MagicMock()
        response.read.return_value = b"<html>502</html>"
        response.__enter__ = lambda self: self
        response.__exit__ = lambda *a: False
        with mock.patch("urllib.request.urlopen", return_value=response):
            with self.assertRaises(plugin_main.AnySearchError) as ctx:
                self._client().search("x")
        self.assertIn("不是 JSON", str(ctx.exception))


# ---------------------------------------------------------------------------
# 工具层：真跑本地假服务
# ---------------------------------------------------------------------------


class ToolTests(unittest.TestCase):
    def test_tool_names(self):
        shell, _instance = make_plugin()
        self.assertEqual(
            shell.tool_names(),
            [
                "anysearch_batch_search",
                "anysearch_domains",
                "anysearch_extract",
                "anysearch_search",
                "anysearch_split_result",
                "anysearch_status",
                "anysearch_vertical_search",
            ],
        )

    def test_search_hits_local_server(self):
        with FakeAnysearch() as srv:
            shell, instance = make_plugin(endpoint=srv.url, api_key="sk-x")
            result = call(shell, "anysearch_search", {
                "query": "猫粮", "max_results": "2", "freshness": "MONTH",
                "content_types": "web,bogus",
            })
            self.assertTrue(result["ok"])
            self.assertEqual(result["result"], "search 结果：共 3 条")
            envelope = srv.last_envelope()
            self.assertEqual(envelope["params"]["arguments"]["freshness"], "month")
            self.assertEqual(envelope["params"]["arguments"]["content_types"], ["web"])
            self.assertEqual(envelope["params"]["arguments"]["max_results"], 2)
            self.assertEqual(srv.calls[-1]["headers"].get("Authorization"), "Bearer sk-x")

    def test_extract_rejects_private_url_without_network(self):
        with FakeAnysearch() as srv:
            shell, instance = make_plugin(endpoint=srv.url)
            result = call(shell, "anysearch_extract", {"url": "http://127.0.0.1:8787/v1/kb/stats"})
            self.assertFalse(result["ok"])
            self.assertIn("公开", result["error"])
            self.assertEqual(srv.calls, [])

    def test_extract_ok(self):
        with FakeAnysearch() as srv:
            shell, instance = make_plugin(endpoint=srv.url)
            result = call(shell, "anysearch_extract", {"url": "https://example.com/a"})
            self.assertTrue(result["ok"])
            self.assertEqual(result["result"], "extract 结果：共 3 条")
            self.assertEqual(srv.last_envelope()["params"]["name"], "extract")

    def test_empty_inputs_rejected(self):
        with FakeAnysearch() as srv:
            shell, _i = make_plugin(endpoint=srv.url)
            self.assertFalse(call(shell, "anysearch_search", {"query": "  "})["ok"])
            self.assertFalse(call(shell, "anysearch_extract", {"url": ""})["ok"])
            self.assertFalse(call(shell, "anysearch_batch_search", {"queries": ""})["ok"])
            self.assertFalse(call(shell, "anysearch_split_result", {"text": " "})["ok"])
            self.assertFalse(
                call(shell, "anysearch_vertical_search", {"query": "q", "domain": "", "sub_domain": ""})["ok"]
            )
            self.assertEqual(srv.calls, [])

    def test_batch_search_json_queries(self):
        with FakeAnysearch() as srv:
            shell, _i = make_plugin(endpoint=srv.url)
            result = call(
                shell,
                "anysearch_batch_search",
                {"queries": '["猫粮","狗粮"]', "max_results": 3},
            )
            self.assertTrue(result["ok"])
            self.assertEqual(result["count"], 2)
            sent = srv.last_envelope()["params"]["arguments"]["queries"]
            self.assertEqual([q["query"] for q in sent], ["猫粮", "狗粮"])
            self.assertEqual([q["max_results"] for q in sent], [3, 3])

    def test_batch_search_csv_queries(self):
        with FakeAnysearch() as srv:
            shell, _i = make_plugin(endpoint=srv.url)
            result = call(shell, "anysearch_batch_search", {"queries": "甲,乙,丙"})
            self.assertTrue(result["ok"])
            self.assertEqual(result["count"], 3)

    def test_batch_search_caps_at_five(self):
        with FakeAnysearch() as srv:
            shell, _i = make_plugin(endpoint=srv.url)
            result = call(
                shell, "anysearch_batch_search", {"queries": ",".join(f"q{i}" for i in range(9))}
            )
            self.assertEqual(result["count"], 5)

    def test_batch_search_list_input_skips_empty(self):
        with FakeAnysearch() as srv:
            shell, _i = make_plugin(endpoint=srv.url)
            result = call(shell, "anysearch_batch_search", {"queries": [{"query": "a"}, {"query": " "}]})
            self.assertTrue(result["ok"])
            self.assertEqual(result["count"], 1)

    def test_vertical_search(self):
        with FakeAnysearch() as srv:
            shell, _i = make_plugin(endpoint=srv.url)
            result = call(
                shell,
                "anysearch_vertical_search",
                {"query": "茅台", "domain": "finance", "sub_domain": "stock", "zone": "cn"},
            )
            self.assertTrue(result["ok"])
            args = srv.last_envelope()["params"]["arguments"]
            self.assertEqual(args["domain"], "finance")
            self.assertEqual(args["sub_domain"], "stock")
            self.assertEqual(args["zone"], "cn")

    def test_domains(self):
        with FakeAnysearch() as srv:
            shell, _i = make_plugin(endpoint=srv.url)
            result = call(shell, "anysearch_domains", {"domains": ["finance", "academic"]})
            self.assertTrue(result["ok"])
            self.assertEqual(
                srv.last_envelope()["params"]["arguments"], {"domains": ["finance", "academic"]}
            )

    def test_split_result_respects_platform_limit(self):
        shell, instance = make_plugin(command_result_chunk_size=300)
        long_text = "\n\n".join(["段" * 200] * 8)
        result = call(shell, "anysearch_split_result", {"text": long_text, "platform_limit": 5})
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 5)
        self.assertIn("需要由适配器逐条发送", result["note"])

    def test_split_result_uses_config_default(self):
        shell, _i = make_plugin(command_result_chunk_size=0)
        result = call(shell, "anysearch_split_result", {"text": "x" * 5000})
        self.assertEqual(result["count"], 1)

    def test_status_reports_config(self):
        shell, _i = make_plugin(api_key="sk-abc", timeout=7)
        result = call(shell, "anysearch_status")
        self.assertTrue(result["ok"])
        self.assertTrue(result["api_key_configured"])
        self.assertEqual(result["timeout_seconds"], 7)
        self.assertEqual(len(result["notes"]), 2)

    def test_http_error_surfaces_as_ok_false(self):
        with FakeAnysearch() as srv:
            srv._server.force_status = 500  # type: ignore[attr-defined]
            shell, _i = make_plugin(endpoint=srv.url)
            result = call(shell, "anysearch_search", {"query": "x"})
            self.assertFalse(result["ok"])
            self.assertIn("500", result["error"])

    def test_jsonrpc_error_surfaces_as_ok_false(self):
        with FakeAnysearch() as srv:
            srv._server.jsonrpc_error = {"code": -32000, "message": "bad key"}  # type: ignore[attr-defined]
            shell, _i = make_plugin(endpoint=srv.url)
            result = call(shell, "anysearch_search", {"query": "x"})
            self.assertFalse(result["ok"])
            self.assertIn("bad key", result["error"])

    def test_non_json_response_surfaces_as_ok_false(self):
        with FakeAnysearch() as srv:
            srv._server.force_text = "<html>oops</html>"  # type: ignore[attr-defined]
            shell, _i = make_plugin(endpoint=srv.url)
            result = call(shell, "anysearch_search", {"query": "x"})
            self.assertFalse(result["ok"])
            self.assertIn("不是 JSON", result["error"])


class ConfigTests(unittest.TestCase):
    def test_chunk_size_clamped(self):
        _shell, instance = make_plugin(command_result_chunk_size=50)
        self.assertEqual(instance.chunk_size, 300)
        _shell, instance = make_plugin(command_result_chunk_size=99999)
        self.assertEqual(instance.chunk_size, 1400)
        _shell, instance = make_plugin(command_result_chunk_size=-1)
        self.assertEqual(instance.chunk_size, 0)

    def test_manifest_matches_plugin_id(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_bytes().decode("utf-8"))
        self.assertEqual(data["id"], plugin_main.PLUGIN_ID)
        self.assertEqual(data["version"], plugin_main.VERSION)


if __name__ == "__main__":
    unittest.main()
