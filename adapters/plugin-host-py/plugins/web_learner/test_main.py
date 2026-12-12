"""`web_learner` 的单元测试。

**不发任何外部请求。** 两个本地假服务，都跑在 127.0.0.1 的随机端口：

1. `FakeSite` —— 假网页站：正常文章 / GBK 编码 / PDF / RSS / 404 / 纯 JS 空页 / 超大页；
2. `_shared/testing.FakeKbServer` —— 假 Jarvis 知识库（`/v1/kb/*` 七个端点，
   行为与 `kb_api.rs` 对齐，含 503 `kb_disabled` 与 sha256 判重）。

正文提取、类型分类、解码降级等纯函数直接断言。
"""

from __future__ import annotations

import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
_SHARED = HERE.parent / "_shared"
for _p in (str(HOST_DIR), str(_SHARED)):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import plugin_test_support  # noqa: E402

plugin_main = plugin_test_support.load_plugin_module(HERE)
import kb_client  # noqa: E402
import testing  # noqa: E402


# ---------------------------------------------------------------------------
# 假网页站
# ---------------------------------------------------------------------------

ARTICLE_HTML = """<!doctype html>
<html><head>
  <title>  零依赖抓网页　的几个坑 </title>
  <meta charset="utf-8">
  <script>var __NUXT__ = {"big": "blob"};</script>
  <style>.a { color: red }</style>
</head><body>
  <nav><a href="/">首页</a> | <a href="/about">关于</a></nav>
  <article>
    <h1>零依赖抓网页的几个坑</h1>
    <p>第一个坑：<b>charset</b>。中文站点常常把编码写在 meta 里而不是响应头。</p>
    <p>第二个坑：script 与 style 里的内容会被当成正文，必须先整块删掉。</p>
    <ul><li>块级标签要转换行</li><li>实体要反转义 &amp; 折叠空白</li></ul>
  </article>
  <footer>© 2026</footer>
</body></html>
"""

OG_HTML = """<html><head>
<meta property="og:title" content="OG 标题优先">
<title>普通标题</title>
</head><body><p>正文</p></body></html>"""

EMPTY_HTML = """<html><head><title>纯 JS 页</title></head>
<body><div id="app"></div><script>document.write("x")</script></body></html>"""

RSS_XML = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>feed</title><item><title>a</title></item></channel></rss>"""

PDF_BYTES = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<<>>\nendobj\n"

GBK_HTML = """<html><head><title>国标编码页</title></head>
<body><p>这是一段用 GBK 写的中文正文，用来验证解码降级。</p></body></html>"""


class _SiteHandler(BaseHTTPRequestHandler):
    server_version = "FakeSite/1"

    def log_message(self, fmt, *args):  # noqa: A003 - 静音
        return

    def _send(self, status: int, raw: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802
        path = unquote(self.path.split("?", 1)[0])
        self.server.hits.append(path)  # type: ignore[attr-defined]
        if path == "/article":
            self._send(200, ARTICLE_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/og":
            self._send(200, OG_HTML.encode("utf-8"), "text/html")
        elif path == "/empty":
            self._send(200, EMPTY_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/gbk":
            self._send(200, GBK_HTML.encode("gb18030"), "text/html; charset=gb18030")
        elif path == "/no-charset":
            # 响应头不带 charset，编码只写在 body 的 meta 里
            self._send(
                200,
                GBK_HTML.replace('charset="utf-8"', "").replace('<meta charset="utf-8">', "").encode("gb18030"),
                "text/html",
            )
        elif path == "/doc.md":
            self._send(200, "# 纯文本\n\nmarkdown 正文。".encode("utf-8"), "text/markdown; charset=utf-8")
        elif path == "/feed.xml":
            self._send(200, RSS_XML.encode("utf-8"), "application/rss+xml")
        elif path == "/paper.pdf":
            self._send(200, PDF_BYTES, "application/pdf")
        elif path == "/huge":
            self._send(200, ("字" * 40000).encode("utf-8"), "text/plain; charset=utf-8")
        elif path == "/404":
            self._send(404, b"<html>nope</html>", "text/html")
        elif path == "/loop":
            self.send_response(302)
            self.send_header("Location", "/article")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._send(404, b"not found", "text/plain")


class FakeSite:
    """``with FakeSite() as site: site.url("/article")``"""

    def __init__(self) -> None:
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _SiteHandler)
        self._server.hits = []  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        host, port = self._server.server_address[:2]
        self.base = f"http://{host}:{port}"

    @property
    def hits(self):
        return self._server.hits  # type: ignore[attr-defined]

    def url(self, path: str) -> str:
        return self.base + path

    def __enter__(self) -> "FakeSite":
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


def make_plugin(kb=None, **config):
    """造隔离现场。``kb`` 是 `_shared.testing.FakeKbServer`，会被包成 KbClient。"""
    shell = plugin_test_support.activate(plugin_main)
    instance = shell.instance
    merged = dict(config)
    if kb is not None:
        merged["kb_base_url"] = kb.base_url
        instance.kb_client_override = kb_client.KbClient(kb.base_url)
    # private_hosts 默认 false，测试连的是 127.0.0.1，必须显式打开
    merged.setdefault("allow_private_hosts", True)
    instance.reconfigure(merged)
    return shell, instance


def call(shell, tool_name, args=None):
    return shell.call(tool_name, args or {})


# ---------------------------------------------------------------------------
# 类型分类
# ---------------------------------------------------------------------------


class ClassifyTests(unittest.TestCase):
    def test_kinds(self):
        cases = {
            "https://example.com/post/1": "article",
            "https://example.com/a.md": "doc",
            "https://example.com/a.txt": "doc",
            "https://example.com/feed.xml": "feed",
            "https://example.com/blog/rss": "feed",
            "https://example.com/paper.pdf": "binary",
            "https://example.com/a.docx": "binary",
            "https://www.bilibili.com/video/BV1xx411c7mD": "video",
            "https://b23.tv/abc": "video",
            "https://v.douyin.com/xyz/": "video",
            "https://youtu.be/xyz": "video",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(plugin_main.classify(url), expected)

    def test_video_host_matches_subdomain(self):
        self.assertEqual(plugin_main.classify("https://m.youtube.com/watch?v=1"), "video")

    def test_content_kind_beats_url_guess(self):
        # URL 看起来是文章，但响应头说是 PDF
        self.assertEqual(plugin_main.content_kind("application/pdf", "https://x/a"), "binary")
        self.assertEqual(plugin_main.content_kind("text/markdown", "https://x/a"), "doc")
        self.assertEqual(plugin_main.content_kind("application/rss+xml", "https://x/a"), "feed")
        self.assertEqual(plugin_main.content_kind("text/html; charset=utf-8", "https://x/a"), "article")
        # 没有 content-type 就退回 URL 猜
        self.assertEqual(plugin_main.content_kind("", "https://x/a.pdf"), "binary")


class UrlGuardTests(unittest.TestCase):
    def test_http_only(self):
        self.assertTrue(plugin_main.is_http_url("https://example.com/a"))
        self.assertFalse(plugin_main.is_http_url("ftp://example.com/a"))
        self.assertFalse(plugin_main.is_http_url(""))

    def test_private_hosts(self):
        for url in ("http://127.0.0.1/x", "http://localhost/x", "http://10.1.2.3/x", "http://[::1]/x"):
            with self.subTest(url=url):
                self.assertTrue(plugin_main.is_private_host(url))
        self.assertFalse(plugin_main.is_private_host("https://example.com/x"))

    def test_private_host_refused_by_default(self):
        with FakeSite() as site:
            shell, instance = make_plugin()
            instance.reconfigure({"allow_private_hosts": False})
            result = call(shell, "web_learn", {"url": site.url("/article")})
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_kind"], "private_host")
            self.assertEqual(site.hits, [])


# ---------------------------------------------------------------------------
# 正文提取
# ---------------------------------------------------------------------------


class ExtractTests(unittest.TestCase):
    def test_article_title_and_body(self):
        title, body = plugin_main.extract_readable(ARTICLE_HTML)
        self.assertEqual(title, "零依赖抓网页　的几个坑")
        self.assertIn("第一个坑", body)
        self.assertIn("块级标签要转换行", body)
        # script / style 的内容不能混进正文
        self.assertNotIn("__NUXT__", body)
        self.assertNotIn("color: red", body)
        # 实体反转义
        self.assertIn("&", body)
        self.assertNotIn("&amp;", body)

    def test_og_title_wins(self):
        self.assertEqual(plugin_main.extract_readable(OG_HTML)[0], "OG 标题优先")

    def test_h1_fallback_when_no_title(self):
        html = "<html><body><h1>只有 H1</h1><p>正文</p></body></html>"
        self.assertEqual(plugin_main.extract_readable(html)[0], "只有 H1")

    def test_js_only_page_yields_empty_body(self):
        _title, body = plugin_main.extract_readable(EMPTY_HTML)
        self.assertEqual(body, "")

    def test_normalize_collapses_blank_lines(self):
        raw = "a\n\n\n\nb  \t c\n\n"
        self.assertEqual(plugin_main.normalize_text(raw), "a\n\nb c")

    def test_block_tags_become_newlines(self):
        # 块级标签各产生一个换行，于是两段之间是**空行**（正文里段落就该空行分隔）。
        self.assertEqual(plugin_main.html_to_text("<p>一</p><p>二</p>"), "一\n\n二")
        self.assertEqual(plugin_main.html_to_text("a<br>b"), "a\nb")

    def test_decode_falls_back_to_gb18030(self):
        raw = "中文".encode("gb18030")
        # 响应头骗人说 utf-8，实际上不是：要降级到 gb18030
        self.assertEqual(plugin_main.decode_body(raw, "text/html; charset=utf-8"), "中文")
        self.assertEqual(plugin_main.decode_body(raw, "text/html"), "中文")


# ---------------------------------------------------------------------------
# 抓取失败分支（真跑本地服务）
# ---------------------------------------------------------------------------


class FetchTests(unittest.TestCase):
    def test_http_error(self):
        with FakeSite() as site:
            with self.assertRaises(plugin_main.LearnError) as ctx:
                plugin_main.fetch_page(site.url("/404"), timeout=5)
            self.assertEqual(ctx.exception.kind, "http_error")
            self.assertIn("404", str(ctx.exception))

    def test_transport_error(self):
        # 127.0.0.1:1 几乎一定拒绝连接
        with self.assertRaises(plugin_main.LearnError) as ctx:
            plugin_main.fetch_page("http://127.0.0.1:1/x", timeout=2)
        self.assertEqual(ctx.exception.kind, "transport_error")

    def test_bad_scheme(self):
        with self.assertRaises(plugin_main.LearnError) as ctx:
            plugin_main.fetch_page("file:///etc/passwd")
        self.assertEqual(ctx.exception.kind, "bad_url")

    def test_redirect_followed(self):
        with FakeSite() as site:
            page = plugin_main.fetch_page(site.url("/loop"), timeout=5)
            self.assertEqual(page.status, 200)
            self.assertTrue(page.final_url.endswith("/article"))

    def test_max_bytes_truncates(self):
        with FakeSite() as site:
            page = plugin_main.fetch_page(site.url("/huge"), timeout=5, max_bytes=4096)
            self.assertTrue(page.truncated)
            self.assertLessEqual(page.raw_bytes, 4096)

    def test_charset_from_header(self):
        with FakeSite() as site:
            page = plugin_main.fetch_page(site.url("/gbk"), timeout=5)
            self.assertIn("GBK 写的中文正文", page.text)

    def test_charset_from_meta_when_header_silent(self):
        with FakeSite() as site:
            page = plugin_main.fetch_page(site.url("/no-charset"), timeout=5)
            self.assertIn("GBK 写的中文正文", page.text)


# ---------------------------------------------------------------------------
# 入库（假 KB）
# ---------------------------------------------------------------------------


class ImportTests(unittest.TestCase):
    def test_learn_and_import(self):
        with FakeSite() as site, testing.FakeKbServer() as kb:
            shell, _i = make_plugin(kb)
            result = call(shell, "web_learn", {"url": site.url("/article")})
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["kind"], "article")
            self.assertFalse(result["deduped"])
            self.assertEqual(result["doc_title"], "零依赖抓网页　的几个坑.md")
            self.assertIn("已入库", result["message"])
            self.assertEqual(kb.titles(), ["零依赖抓网页　的几个坑.md"])
            self.assertIn("第一个坑", kb.content_of("零依赖抓网页　的几个坑.md"))
            self.assertEqual(len(kb.calls("POST", "/v1/kb/documents")), 1)

    def test_upload_payload_shape(self):
        with FakeSite() as site, testing.FakeKbServer() as kb:
            shell, _i = make_plugin(kb)
            call(shell, "web_learn", {"url": site.url("/article")})
            body = kb.calls("POST", "/v1/kb/documents")[0]["body"]
            self.assertEqual(body["format"], "md")
            self.assertTrue(body["title"].endswith(".md"))
            self.assertIn("第一个坑", body["content"])

    def test_custom_title_and_prefix(self):
        with FakeSite() as site, testing.FakeKbServer() as kb:
            shell, _i = make_plugin(kb, doc_prefix="网页:")
            result = call(shell, "web_learn", {"url": site.url("/article"), "title": "自定标题"})
            self.assertTrue(result["ok"])
            self.assertEqual(result["doc_title"], "网页:自定标题.md")
            self.assertEqual(kb.titles(), ["网页:自定标题.md"])

    def test_dedup_returns_existing(self):
        with FakeSite() as site, testing.FakeKbServer() as kb:
            shell, _i = make_plugin(kb)
            first = call(shell, "web_learn", {"url": site.url("/article")})
            second = call(shell, "web_learn", {"url": site.url("/article")})
            self.assertTrue(first["ok"])
            self.assertTrue(second["ok"])
            self.assertTrue(second["deduped"])
            self.assertEqual(kb.count_of(first["doc_title"]), 1)
            self.assertIn("未重复写入", second["message"])

    def test_force_deletes_then_reuploads(self):
        with FakeSite() as site, testing.FakeKbServer() as kb:
            shell, _i = make_plugin(kb)
            call(shell, "web_learn", {"url": site.url("/article")})
            forced = call(shell, "web_learn", {"url": site.url("/article"), "force": True})
            self.assertTrue(forced["ok"])
            self.assertEqual(forced["deleted_before"], 1)
            self.assertFalse(forced["deduped"])
            self.assertEqual(kb.count_of(forced["doc_title"]), 1)

    def test_kb_disabled_is_reported(self):
        with FakeSite() as site, testing.FakeKbServer(enabled=False) as kb:
            shell, _i = make_plugin(kb)
            result = call(shell, "web_learn", {"url": site.url("/article")})
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_kind"], "kb_disabled")
            self.assertIn("知识库未启用", result["error"])

    def test_kb_embed_error_surfaced(self):
        with FakeSite() as site, testing.FakeKbServer(embedder=False) as kb:
            shell, _i = make_plugin(kb)
            result = call(shell, "web_learn", {"url": site.url("/article")})
            self.assertTrue(result["ok"])
            self.assertIn("embed_error", result)
            self.assertIn("warning", result)

    def test_plain_doc_import(self):
        with FakeSite() as site, testing.FakeKbServer() as kb:
            shell, _i = make_plugin(kb)
            result = call(shell, "web_learn", {"url": site.url("/doc.md")})
            self.assertTrue(result["ok"])
            self.assertEqual(result["kind"], "doc")
            self.assertIn("markdown 正文", kb.content_of(result["doc_title"]))

    def test_empty_content_not_imported(self):
        with FakeSite() as site, testing.FakeKbServer() as kb:
            shell, _i = make_plugin(kb)
            result = call(shell, "web_learn", {"url": site.url("/empty")})
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_kind"], "empty_content")
            self.assertEqual(kb.titles(), [])

    def test_truncated_body_flagged(self):
        with FakeSite() as site, testing.FakeKbServer() as kb:
            shell, instance = make_plugin(kb)
            instance.reconfigure({"max_doc_chars": 100})
            result = call(shell, "web_learn", {"url": site.url("/huge")})
            self.assertTrue(result["ok"])
            self.assertTrue(result["doc_truncated"])
            self.assertEqual(result["chars"], 100)

    def test_fetch_error_passthrough(self):
        with FakeSite() as site, testing.FakeKbServer() as kb:
            shell, _i = make_plugin(kb)
            result = call(shell, "web_learn", {"url": site.url("/404")})
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_kind"], "http_error")
            self.assertEqual(kb.titles(), [])


# ---------------------------------------------------------------------------
# 明确不支持的格式
# ---------------------------------------------------------------------------


class UnsupportedTests(unittest.TestCase):
    def test_video_needs_no_network(self):
        with testing.FakeKbServer() as kb:
            shell, _i = make_plugin(kb)
            result = call(shell, "web_learn", {"url": "https://www.bilibili.com/video/BV1xx411c7mD"})
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_kind"], "unsupported_format")
            self.assertEqual(result["unsupported"], "video")
            self.assertTrue(result["workflow_service_required"])
            self.assertEqual(kb.titles(), [])

    def test_pdf_by_extension(self):
        with testing.FakeKbServer() as kb:
            shell, _i = make_plugin(kb)
            result = call(shell, "web_learn", {"url": "https://example.com/paper.pdf"})
            self.assertEqual(result["unsupported"], "binary")

    def test_pdf_by_content_type(self):
        with FakeSite() as site, testing.FakeKbServer() as kb:
            shell, _i = make_plugin(kb)
            # URL 不带 .pdf，只有响应头能看出来
            result = call(shell, "web_learn", {"url": site.url("/paper.pdf")})
            self.assertEqual(result["error_kind"], "unsupported_format")
            self.assertEqual(result["unsupported"], "binary")

    def test_feed_by_content_type(self):
        with FakeSite() as site, testing.FakeKbServer() as kb:
            shell, _i = make_plugin(kb)
            result = call(shell, "web_learn", {"url": site.url("/feed.xml")})
            self.assertEqual(result["unsupported"], "feed")

    def test_probe_reports_unsupported_kind_too(self):
        with FakeSite() as site, testing.FakeKbServer() as kb:
            shell, _i = make_plugin(kb)
            result = call(shell, "web_learn_probe", {"url": site.url("/paper.pdf")})
            self.assertEqual(result["guessed_kind"], "binary")


# ---------------------------------------------------------------------------
# probe / status / recent
# ---------------------------------------------------------------------------


class ProbeStatusTests(unittest.TestCase):
    def test_probe_does_not_upload(self):
        with FakeSite() as site, testing.FakeKbServer() as kb:
            shell, _i = make_plugin(kb)
            result = call(shell, "web_learn_probe", {"url": site.url("/article")})
            self.assertTrue(result["ok"])
            self.assertIn("preview", result)
            self.assertEqual(kb.titles(), [])
            self.assertEqual(kb.calls("POST", "/v1/kb/documents"), [])

    def test_learn_without_upload_previews(self):
        with FakeSite() as site, testing.FakeKbServer() as kb:
            shell, instance = make_plugin(kb)
            result = instance.learn_one(site.url("/article"), upload=False)
            self.assertTrue(result["ok"])
            self.assertLessEqual(len(result["preview"]), 600)

    def test_status_with_kb(self):
        with testing.FakeKbServer() as kb:
            kb.kb.seed("既有文档.md", "内容")
            shell, _i = make_plugin(kb)
            result = call(shell, "web_learn_status")
            self.assertTrue(result["ok"])
            self.assertEqual(result["kb_stats"]["documents"], 1)
            self.assertIn("unsupported", result)
            self.assertEqual(len(result["unsupported"]), 4)

    def test_status_kb_disabled(self):
        with testing.FakeKbServer(enabled=False) as kb:
            shell, _i = make_plugin(kb)
            result = call(shell, "web_learn_status")
            self.assertTrue(result["ok"])
            self.assertIn("kb_stats_error", result)
            self.assertIn("未启用", result["kb_stats_error"])

    def test_recent_records_and_cap(self):
        with FakeSite() as site, testing.FakeKbServer() as kb:
            shell, instance = make_plugin(kb)
            for index in range(25):
                instance._remember({"url": f"https://e/{index}", "ok": True, "chars": index})
            self.assertEqual(len(instance._recent), plugin_main.MAX_HISTORY)
            result = call(shell, "web_learn_recent", {"limit": 3})
            self.assertEqual(result["count"], 3)
            self.assertEqual(result["items"][0]["url"], "https://e/24")
            self.assertFalse(result["persistent"])

    def test_recent_after_learn(self):
        with FakeSite() as site, testing.FakeKbServer() as kb:
            shell, _i = make_plugin(kb)
            call(shell, "web_learn", {"url": site.url("/article")})
            result = call(shell, "web_learn_recent")
            self.assertEqual(result["count"], 1)
            self.assertTrue(result["items"][0]["ok"])

    def test_empty_url_rejected(self):
        with testing.FakeKbServer() as kb:
            shell, _i = make_plugin(kb)
            self.assertFalse(call(shell, "web_learn", {"url": " "})["ok"])
            self.assertFalse(call(shell, "web_learn_probe", {"url": ""})["ok"])


class PluginShapeTests(unittest.TestCase):
    def test_tool_names(self):
        shell, _i = make_plugin()
        self.assertEqual(
            shell.tool_names(),
            [
                "web_learn",
                "web_learn_probe",
                "web_learn_recent",
                "web_learn_status",
            ],
        )

    def test_manifest(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_bytes().decode("utf-8"))
        self.assertEqual(data["id"], plugin_main.PLUGIN_ID)
        self.assertEqual(data["capabilities"], ["tools"])


if __name__ == "__main__":
    unittest.main()
