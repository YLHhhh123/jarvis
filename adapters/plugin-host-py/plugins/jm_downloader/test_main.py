"""jm_downloader 的单元测试。

**不发任何真实外网请求。** 两条路子：

1. 本地 `http.server` 假装 JM 站点（详情 JSON / 分册 JSON / 图片字节 / 搜索页 HTML），
   真跑一遍 urllib → 解析 → 落盘 → 打包的完整链路；
2. `opener` 注入 + 假异常，专测错误分支与降级路径。
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import zipfile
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


jm = _load_main()


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


# ---------------------------------------------------------------------------
# 假站点
# ---------------------------------------------------------------------------

ALBUM = {
    "id": 422866,
    "name": "测试本子",
    "author": "某作者",
    "tags": ["标签A", "标签B"],
    "works": ["作品X"],
    "description": "这是一段简介",
    "page_count": 12,
    "image": "https://img.example/cover.jpg",
    "series": [{"id": 1001}, {"id": 1002}],
}

PHOTO = {"id": 1001, "series": ["001.jpg", "002.jpg"]}

SEARCH_HTML = """
<html><body>
<div class="pagecount">1/7</div>
<div class="video-title"><a href="/album/111/a">第一个 结果</a></div>
<div class="video-title"><a href="/album/222/b">第二个 结果</a></div>
<a href="/album/111/dup">重复的 111</a>
</body></html>
"""

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


class FakeJm(BaseHTTPRequestHandler):
    fail_paths: set = set()
    seen: list = []
    album: dict = ALBUM
    photo: dict = PHOTO
    search_html: str = SEARCH_HTML

    def do_GET(self):  # noqa: N802
        type(self).seen.append(self.path)
        if any(self.path.startswith(p) for p in type(self).fail_paths):
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"boom")
            return
        if self.path.startswith("/api/v1/album/"):
            self._json(type(self).album)
        elif self.path.startswith("/api/v1/photo/"):
            self._json(type(self).photo)
        elif self.path.startswith("/media/photos/"):
            self._bytes(PNG)
        elif self.path.startswith("/search/photos"):
            self._bytes(type(self).search_html.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path.startswith("/cover.jpg"):
            self._bytes(PNG)
        else:
            self.send_response(404)
            self.end_headers()

    def _json(self, payload: dict) -> None:
        self._bytes(json.dumps(payload).encode("utf-8"), "application/json")

    def _bytes(self, payload: bytes, ctype: str = "application/octet-stream") -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        pass


class LocalServerCase(unittest.TestCase):
    def setUp(self) -> None:
        FakeJm.fail_paths = set()
        FakeJm.seen = []
        FakeJm.photo = PHOTO
        FakeJm.search_html = SEARCH_HTML
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeJm)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.base = f"http://{host}:{port}"
        # 封面地址必须指回假站点，否则那条请求会真的跑去外网（拿不到就只记一条 error）。
        FakeJm.album = dict(ALBUM, image=f"{self.base}/cover.jpg")
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def make_client(self, **overrides) -> "jm.JmClient":
        opts = {
            "api_base": self.base,
            "web_base": self.base,
            "img_base": self.base,
            "timeout": 5,
        }
        opts.update(overrides)
        return jm.JmClient(**opts)

    def make_plugin(self, **overrides) -> "jm.JmDownloaderPlugin":
        config = {
            "enabled": True,
            "max_search": 10,
            "clean_after_send": True,
            "work_dir": str(self.tmp / "dl"),
            "timeout": 5,
            "api_base": self.base,
            "web_base": self.base,
            "img_base": self.base,
        }
        config.update(overrides)
        return jm.JmDownloaderPlugin(config=config)


# ---------------------------------------------------------------------------
# 解析（纯函数）
# ---------------------------------------------------------------------------


class ParseAlbumTest(unittest.TestCase):
    def test_full_payload(self):
        detail = jm.parse_album_json(ALBUM, "422866")
        self.assertEqual(detail.title, "测试本子")
        self.assertEqual(detail.author, "某作者")
        self.assertEqual(detail.tags, ["标签A", "标签B"])
        self.assertEqual(detail.works, ["作品X"])
        self.assertEqual(detail.page_count, 12)
        self.assertEqual(detail.photo_ids, ["1001", "1002"])
        self.assertEqual(detail.cover_url, "https://img.example/cover.jpg")

    def test_missing_series_is_error(self):
        with self.assertRaises(jm.JmError) as ctx:
            jm.parse_album_json({"name": "x"}, "1")
        self.assertIn("series", str(ctx.exception))

    def test_non_object_is_error(self):
        with self.assertRaises(jm.JmError):
            jm.parse_album_json([], "1")

    def test_alternate_field_names(self):
        """站点改过版：title/author_name/photo_id 这些也要认。"""
        detail = jm.parse_album_json(
            {
                "title": "别名标题",
                "author_name": "别名作者",
                "series": [{"photo_id": "9"}, "10"],
                "total_page": 5,
            },
            "7",
        )
        self.assertEqual(detail.title, "别名标题")
        self.assertEqual(detail.author, "别名作者")
        self.assertEqual(detail.photo_ids, ["9", "10"])
        self.assertEqual(detail.page_count, 5)

    def test_string_tags_split_on_commas(self):
        detail = jm.parse_album_json(
            {"name": "t", "tags": "a,b，c", "series": [{"id": 1}]}, "1"
        )
        self.assertEqual(detail.tags, ["a", "b", "c"])

    def test_page_count_falls_back_to_photo_count(self):
        detail = jm.parse_album_json({"name": "t", "series": [{"id": 1}, {"id": 2}]}, "1")
        self.assertEqual(detail.page_count, 2)

    def test_image_as_object(self):
        detail = jm.parse_album_json(
            {"name": "t", "series": [{"id": 1}], "image": {"url": "http://c/1.jpg"}}, "1"
        )
        self.assertEqual(detail.cover_url, "http://c/1.jpg")

    def test_detail_text_shape(self):
        text = jm.parse_album_json(ALBUM, "422866").as_text()
        self.assertIn("📖 测试本子", text)
        self.assertIn("👤 作者：某作者", text)
        self.assertIn("🏷 标签：标签A、标签B", text)
        self.assertIn("📎 本子ID：422866", text)


class ParseSearchTest(unittest.TestCase):
    def test_title_blocks_win(self):
        hits, page_count = jm.parse_search_html(SEARCH_HTML, limit=10)
        self.assertEqual([h.album_id for h in hits], ["111", "222"])
        self.assertEqual(hits[0].title, "第一个 结果")
        self.assertEqual(page_count, 7)

    def test_duplicate_ids_collapsed(self):
        hits, _ = jm.parse_search_html(SEARCH_HTML, limit=10)
        self.assertEqual(len({h.album_id for h in hits}), len(hits))

    def test_limit_applied(self):
        hits, _ = jm.parse_search_html(SEARCH_HTML, limit=1)
        self.assertEqual(len(hits), 1)

    def test_fallback_to_bare_album_links(self):
        """标题块结构变了时，退到裸 /album/ 链接，别一条都出不来。"""
        html = '<a href="/album/555/x">裸链接 标题</a>'
        hits, _ = jm.parse_search_html(html, limit=10)
        self.assertEqual([h.album_id for h in hits], ["555"])

    def test_empty_html(self):
        self.assertEqual(jm.parse_search_html("", limit=10), ([], 0))

    def test_no_results(self):
        hits, _ = jm.parse_search_html("<html><body>没有</body></html>", limit=10)
        self.assertEqual(hits, [])


class ParsePhotoTest(unittest.TestCase):
    def test_strings(self):
        self.assertEqual(jm.parse_photo_json({"series": ["a.jpg", "b.jpg"]}), ["a.jpg", "b.jpg"])

    def test_objects(self):
        self.assertEqual(
            jm.parse_photo_json({"series": [{"name": "a.jpg"}, {"file": "b.jpg"}]}),
            ["a.jpg", "b.jpg"],
        )

    def test_missing_series_is_error(self):
        with self.assertRaises(jm.JmError):
            jm.parse_photo_json({})

    def test_non_object_is_error(self):
        with self.assertRaises(jm.JmError):
            jm.parse_photo_json("nope")


class HelperTest(unittest.TestCase):
    def test_find_image_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sub").mkdir()
            (root / "sub" / "a.jpg").write_bytes(b"x")
            self.assertEqual(jm.find_image_dir(root), root / "sub")

    def test_find_image_dir_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(jm.find_image_dir(Path(tmp)))
        self.assertIsNone(jm.find_image_dir(Path("C:/definitely/not/here/jm-test")))

    def test_make_zip_is_plaintext_and_reports_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "imgs"
            src.mkdir()
            (src / "1.jpg").write_bytes(b"aaaa")
            (src / "2.jpg").write_bytes(b"bbbb")
            zip_path = root / "out.zip"
            count, warning = jm.make_zip(src, zip_path)
            self.assertEqual(count, 2)
            self.assertIn("未加密", warning)
            with zipfile.ZipFile(zip_path) as archive:
                self.assertEqual(sorted(archive.namelist()), ["1.jpg", "2.jpg"])
                # 明文包：不该有任何加密标志位
                for info in archive.infolist():
                    self.assertEqual(info.flag_bits & 0x1, 0)

    def test_suffix_of(self):
        self.assertEqual(jm._suffix_of("http://x/y/a.PNG"), ".png")
        self.assertEqual(jm._suffix_of("http://x/y/a"), ".jpg")
        self.assertEqual(jm._suffix_of("http://x/y/a.exe"), ".jpg")


# ---------------------------------------------------------------------------
# 真链路（本地假站点）
# ---------------------------------------------------------------------------


class ClientAgainstFakeSiteTest(LocalServerCase):
    def test_album_detail_over_http(self):
        detail = self.make_client().album_detail("422866")
        self.assertEqual(detail.title, "测试本子")
        self.assertEqual(detail.photo_ids, ["1001", "1002"])

    def test_album_id_must_be_digits(self):
        with self.assertRaises(jm.JmError) as ctx:
            self.make_client().album_detail("abc")
        self.assertIn("纯数字", str(ctx.exception))

    def test_search_over_http(self):
        result = self.make_client().search("测试", 1, limit=10)
        self.assertEqual([h["album_id"] for h in result["hits"]], ["111", "222"])
        self.assertEqual(result["page_count"], 7)
        self.assertIn("search_query=", result["url"])

    def test_search_keyword_required(self):
        with self.assertRaises(jm.JmError):
            self.make_client().search("  ")

    def test_photo_images_builds_absolute_urls(self):
        urls = self.make_client().photo_images("1001")
        self.assertEqual(len(urls), 2)
        self.assertTrue(urls[0].startswith(self.base + "/media/photos/1001/"))
        self.assertTrue(urls[0].endswith("001.jpg"))

    def test_download_album_writes_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            result = self.make_client().download_album("422866", dest)
            self.assertEqual(result.images, 4, "两个分册各 2 张")
            self.assertEqual(result.title, "测试本子")
            files = sorted(p.name for p in Path(result.image_dir).iterdir())
            self.assertEqual(len(files), 4)
            self.assertTrue(any(name.startswith("001_") for name in files))
            self.assertTrue(Path(result.cover_path).is_file())

    def test_download_respects_max_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.make_client().download_album("422866", Path(tmp), max_images=2)
            self.assertEqual(result.images, 2)

    def test_download_survives_one_photo_failure(self):
        """一个分册 500 不该让整本失败 —— 用户宁可少一章。"""
        FakeJm.fail_paths = {"/api/v1/photo/1002"}
        with tempfile.TemporaryDirectory() as tmp:
            result = self.make_client().download_album("422866", Path(tmp))
            self.assertEqual(result.images, 2)
            self.assertTrue(result.errors)
            self.assertIn("分册", result.errors[0])


class PluginToolTest(LocalServerCase):
    def test_detail_tool(self):
        result = call(self.make_plugin(), "jm_detail", {"album_id": "422866"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["album_id"], "422866")
        self.assertEqual(result["photo_count"], 2)
        self.assertIn("📖 测试本子", result["text"])

    def test_detail_tool_rejects_bad_id(self):
        result = call(self.make_plugin(), "jm_detail", {"album_id": "abc"})
        self.assertFalse(result["ok"])
        self.assertIn("纯数字", result["error"])

    def test_detail_tool_reports_http_error(self):
        FakeJm.fail_paths = {"/api/v1/album/"}
        result = call(self.make_plugin(), "jm_detail", {"album_id": "422866"})
        self.assertFalse(result["ok"])
        self.assertIn("HTTP 500", result["error"])

    def test_search_tool(self):
        result = call(self.make_plugin(), "jm_search", {"keyword": "测试"})
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["hits"]), 2)

    def test_search_tool_respects_max_search(self):
        result = call(self.make_plugin(max_search=1), "jm_search", {"keyword": "测试"})
        self.assertEqual(len(result["hits"]), 1)

    def test_search_tool_empty_result_has_note(self):
        FakeJm.search_html = "<html></html>"
        result = call(self.make_plugin(), "jm_search", {"keyword": "没有"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["hits"], [])
        self.assertIn("没有解析到结果", result["note"])

    def test_search_tool_rejects_empty_keyword(self):
        self.assertFalse(call(self.make_plugin(), "jm_search", {"keyword": " "})["ok"])

    def test_download_tool_end_to_end(self):
        plugin = self.make_plugin()
        result = call(plugin, "jm_download", {"album_id": "422866"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["images"], 4)
        self.assertTrue(Path(result["zip_path"]).is_file())
        self.assertEqual(result["zip_entries"], 4)
        self.assertTrue(Path(result["image_dir"]).is_dir())
        # partial 的两处缺口必须在结果里显式说明
        self.assertEqual(result["delivery"], "unsupported")
        self.assertIn("未加密", result["zip_warning"])
        self.assertIn("不能把文件发给用户", result["note"])

    def test_download_tool_max_images(self):
        result = call(self.make_plugin(), "jm_download", {"album_id": "422866", "max_images": 2})
        self.assertTrue(result["ok"])
        self.assertEqual(result["images"], 2)

    def test_download_tool_cleans_previous_run(self):
        plugin = self.make_plugin()
        first = call(plugin, "jm_download", {"album_id": "422866"})
        stale = Path(first["image_dir"]) / "stale.jpg"
        stale.write_bytes(b"old")
        call(plugin, "jm_download", {"album_id": "422866"})
        self.assertFalse(stale.exists(), "重下一次同一本要先清空旧目录")

    def test_download_tool_all_failed(self):
        FakeJm.fail_paths = {"/api/v1/photo/"}
        result = call(self.make_plugin(), "jm_download", {"album_id": "422866"})
        self.assertFalse(result["ok"])
        self.assertIn("一张图都没下下来", result["error"])

    def test_download_tool_rejects_bad_id(self):
        self.assertFalse(call(self.make_plugin(), "jm_download", {"album_id": "x"})["ok"])

    def test_disabled_blocks_every_tool(self):
        plugin = self.make_plugin(enabled=False)
        for name, args in (
            ("jm_detail", {"album_id": "1"}),
            ("jm_search", {"keyword": "k"}),
            ("jm_download", {"album_id": "1"}),
        ):
            with self.subTest(tool=name):
                result = call(plugin, name, args)
                self.assertFalse(result["ok"])
                self.assertIn("已停用", result["error"])

    def test_status_tool(self):
        result = call(self.make_plugin(), "jm_status")
        self.assertTrue(result["ok"])
        self.assertEqual(result["delivery"], "unsupported")
        self.assertEqual(result["zip_encryption"], "unsupported")
        self.assertTrue(result["enabled"])


# ---------------------------------------------------------------------------
# 错误分支（注入 opener）
# ---------------------------------------------------------------------------


class _Resp:
    def __init__(self, payload: bytes) -> None:
        self._buf = BytesIO(payload)

    def read(self, amount: int = -1) -> bytes:
        return self._buf.read(amount)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class FetchErrorTest(unittest.TestCase):
    def make(self, opener) -> "jm.JmClient":
        return jm.JmClient(api_base="http://x", web_base="http://x", img_base="http://x", opener=opener)

    def test_http_error(self):
        class _Err(Exception):
            code = 403

            def close(self):
                pass

        with mock.patch.object(jm.urllib.error, "HTTPError", _Err):
            client = self.make(lambda *a, **k: (_ for _ in ()).throw(_Err()))
            with self.assertRaises(jm.JmError) as ctx:
                client.fetch("http://x/y")
        self.assertIn("HTTP 403", str(ctx.exception))

    def test_url_error(self):
        def boom(*_a, **_k):
            raise urllib.error.URLError("no route")

        client = self.make(boom)
        with self.assertRaises(jm.JmError) as ctx:
            client.fetch("http://x/y")
        self.assertIn("连不上", str(ctx.exception))

    def test_timeout(self):
        def boom(*_a, **_k):
            raise TimeoutError()

        client = self.make(boom)
        with self.assertRaises(jm.JmError) as ctx:
            client.fetch("http://x/y")
        self.assertIn("超时", str(ctx.exception))

    def test_bad_json(self):
        client = self.make(lambda *a, **k: _Resp(b"<html>"))
        with self.assertRaises(jm.JmError) as ctx:
            client.fetch_json("http://x/y")
        self.assertIn("不是合法 JSON", str(ctx.exception))

    def test_opener_gets_timeout(self):
        seen: dict = {}

        def spy(request, timeout=None):
            seen["timeout"] = timeout
            return _Resp(b"{}")

        self.make(spy).fetch("http://x/y")
        self.assertEqual(seen["timeout"], jm.DEFAULT_TIMEOUT)

    def test_user_agent_sent(self):
        seen: dict = {}

        def spy(request, timeout=None):
            seen["headers"] = dict(request.header_items())
            return _Resp(b"{}")

        self.make(spy).fetch("http://x/y")
        self.assertIn("User-agent", seen["headers"])

    def test_image_read_is_capped(self):
        """32 MiB 上限要真的传给 read()，否则一个坏响应能吃掉内存。"""
        captured: dict = {}

        class _Big:
            def read(self, amount=-1):
                captured["amount"] = amount
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        self.make(lambda *a, **k: _Big()).fetch("http://x/y", limit=jm.MAX_IMAGE_BYTES)
        self.assertEqual(captured["amount"], jm.MAX_IMAGE_BYTES)


class ProxyTest(unittest.TestCase):
    def test_proxy_builds_handler(self):
        client = jm.JmClient(proxy="http://127.0.0.1:7890")
        self.assertNotEqual(client._urlopen, jm.urllib.request.urlopen)

    def test_no_proxy_uses_default(self):
        client = jm.JmClient(proxy="")
        self.assertEqual(client._urlopen, jm.urllib.request.urlopen)


class ConfigTest(unittest.TestCase):
    def test_work_dir_default_under_plugin(self):
        plugin = jm.JmDownloaderPlugin(config={"work_dir": "", "api_base": "http://x"})
        self.assertEqual(plugin.work_dir, jm.PLUGIN_DIR / "data" / "downloads")

    def test_work_dir_relative_to_plugin(self):
        plugin = jm.JmDownloaderPlugin(config={"work_dir": "dl", "api_base": "http://x"})
        self.assertEqual(plugin.work_dir, jm.PLUGIN_DIR / "dl")

    def test_bad_max_search_falls_back(self):
        plugin = jm.JmDownloaderPlugin(config={"max_search": 0, "api_base": "http://x"})
        self.assertEqual(plugin.max_search, jm.DEFAULT_MAX_SEARCH)

    def test_bool_parsing(self):
        plugin = jm.JmDownloaderPlugin(config={"enabled": "false", "api_base": "http://x"})
        self.assertFalse(plugin.enabled)

    def test_base_urls_stripped(self):
        plugin = jm.JmDownloaderPlugin(config={"api_base": "http://x/", "img_base": "http://y//"})
        self.assertEqual(plugin.client.api_base, "http://x")
        self.assertEqual(plugin.client.img_base, "http://y")


def _code_only(source: str) -> str:
    """去掉模块级 docstring，只留可执行代码。

    模块文档**必须**提到原插件那套合并转发/媒体段（否则读者不知道为什么不搬），
    所以「不该出现这些符号」的断言只能针对代码。
    """
    stripped = source.lstrip()
    if not stripped.startswith('"""'):
        return source
    end = stripped.find('"""', 3)
    if end < 0:
        return source
    return stripped[end + 3 :]


class RegistrationTest(unittest.TestCase):
    def test_tools_registered(self):
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            plugin_api.plugin(
                id=jm.PLUGIN_ID,
                version=jm.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_TOOLS],
            )(jm.JmDownloaderPlugin)
        self.assertEqual(
            sorted(registry.tools), ["jm_detail", "jm_download", "jm_search", "jm_status"]
        )

    def test_no_third_party_imports(self):
        source = (HERE / "main.py").read_bytes().decode("utf-8")
        for banned in ("import jmcomic", "import pyzipper", "import requests", "import aiohttp"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)

    def test_no_platform_forward_code(self):
        """合并转发 / Node / 媒体段那套平台适配在 Jarvis 里没有对应物，不该照搬。

        只看**代码**，跳过模块文档 —— 文档里必须提到那些机制（说明为什么不搬）。
        """
        source = _code_only((HERE / "main.py").read_text(encoding="utf-8"))
        for banned in ("Nodes(", "MessageChain", "call_action"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)


if __name__ == "__main__":
    unittest.main()
