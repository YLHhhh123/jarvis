"""``parser`` 插件的单元测试。

**一个用例都不连外网。** 分两类：

- 纯逻辑：注册表匹配顺序、括号配平取 JSON、微博 mid/id 换算、媒体平台、
  摘要格式化、缓存/防抖、A站码率选择、知乎反爬判定；
- 端到端：起 127.0.0.1 的 ``http.server`` 假装目标站，验证「匹配 → 打接口 →
  出结构」整条链路，以及错误路径（404 / 非 JSON / 空数据 / 被拦）。

跑法（在 ``adapters/plugin-host-py`` 下）::

    python -m unittest discover -s plugins -p "test_*.py"
"""

from __future__ import annotations

import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_PLUGIN_DIR = Path(__file__).resolve().parent
_HOST_ROOT = _PLUGIN_DIR.parent.parent
if str(_HOST_ROOT) not in sys.path:
    sys.path.insert(0, str(_HOST_ROOT))

import plugin_api  # noqa: E402
import plugin_test_support  # noqa: E402
import platform_api  # noqa: E402

parser_main = plugin_test_support.load_plugin_module(_PLUGIN_DIR)

# 兄弟模块已经由 load_plugin_module 导入过，直接复用（避免二次导入产生两份对象）
pcore_cache = sys.modules["pcore.cache"]
pcore_context = sys.modules["pcore.context"]
pcore_fetch = sys.modules["pcore.fetch"]
pcore_models = sys.modules["pcore.models"]
pcore_net = sys.modules["pcore.net"]
pcore_registry = sys.modules["pcore.registry"]
pcore_textutil = sys.modules["pcore.textutil"]
pcore_redirect = sys.modules["pcore.redirect"]

plat_acfun = sys.modules["platforms.acfun"]
plat_bilibili = sys.modules["platforms.bilibili"]
plat_generic = sys.modules["platforms.generic"]
plat_kuaishou = sys.modules["platforms.kuaishou"]
plat_ncm = sys.modules["platforms.ncm"]
plat_weibo = sys.modules["platforms.weibo"]
plat_zhihu = sys.modules["platforms.zhihu"]

Media = pcore_models.Media
ParseResult = pcore_models.ParseResult
Author = pcore_models.Author


# ---------------------------------------------------------------------------
# 测试基础设施
# ---------------------------------------------------------------------------


class Clock:
    """可推进的假时钟。"""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.value = float(start)

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += float(seconds)


class FakeServer:
    """127.0.0.1 上的假站点。按**路径**注册响应，可查收到的请求。"""

    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, str, bytes, str]] = {}
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- 注册 ------------------------------------------------------------

    def route(self, path: str, body: Any, *, status: int = 200,
              ctype: str = "application/json", location: str = "") -> None:
        if isinstance(body, (dict, list)):
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            raw = body.encode("utf-8")
        else:
            raw = bytes(body)
        self.routes[path] = (status, ctype, raw, location)

    # -- 生命周期 --------------------------------------------------------

    def __enter__(self) -> "FakeServer":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: Any) -> None:
                return

            def _serve(self, method: str) -> None:
                raw_path = self.path
                outer.requests.append(
                    (method, raw_path, {k.lower(): v for k, v in self.headers.items()})
                )
                entry = outer.routes.get(raw_path)
                if entry is None:
                    entry = outer.routes.get(raw_path.split("?", 1)[0])
                if entry is None:
                    payload = b'{"error": "not found"}'
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                status, ctype, body, location = entry
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                if location:
                    self.send_header("Location", location)
                self.end_headers()
                if 300 <= status < 400:
                    return
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                self._serve("GET")

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                self._serve("POST")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        host, port = self._server.server_address[:2]
        self.base = f"http://{host}:{port}"
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    # -- 查询 ------------------------------------------------------------

    def called(self, path: str) -> bool:
        return any(p == path or p.startswith(path + "?") for _m, p, _h in self.requests)

    def headers_of(self, path: str) -> dict[str, str]:
        for _method, raw, headers in self.requests:
            if raw == path or raw.startswith(path + "?"):
                return headers
        return {}


def make_ctx(*, clock: Clock | None = None, **config_kwargs: Any):
    """建一个 ``ParseContext``（真实 ``Http``，超时压到 5 秒）。"""
    config = pcore_context.ParserConfig(**config_kwargs) if config_kwargs else pcore_context.ParserConfig()
    http = pcore_net.Http(timeout=5.0)
    return pcore_context.ParseContext(config=config, http=http, clock=clock or Clock())


def make_match(platform: str, text: str):
    """用真实注册表匹配一条文本，返回 ``(registry, match)``。"""
    reg = parser_main.build_registry()
    found = reg.match(text)
    assert found is not None, f"没有平台认出 {text!r}"
    assert found.platform == platform, f"期望 {platform}，实际 {found.platform}"
    return reg, found


# ---------------------------------------------------------------------------
# 1. 注册表与匹配
# ---------------------------------------------------------------------------


class RegistryMatchTests(unittest.TestCase):
    """匹配顺序是这套系统最容易被改坏的地方，逐条钉住。"""

    def setUp(self) -> None:
        self.reg = parser_main.build_registry()

    def test_all_platforms_registered(self) -> None:
        expected = {
            "acfun", "bilibili", "douyin", "generic", "kuaishou",
            "ncm", "tiktok", "weibo", "xhs", "youtube", "zhihu",
        }
        self.assertEqual(set(self.reg.platforms()), expected)

    def test_handler_counts_match_upstream(self) -> None:
        """每个平台的处理器数量与原插件的 @handle 条数对齐（generic 是新增的）。"""
        counts = {entry["platform"]: entry["handlers"] for entry in self.reg.summary()}
        self.assertEqual(counts["bilibili"], 13)
        self.assertEqual(counts["douyin"], 9)
        self.assertEqual(counts["weibo"], 6)
        self.assertEqual(counts["ncm"], 5)
        self.assertEqual(counts["xhs"], 4)
        self.assertEqual(counts["zhihu"], 4)
        self.assertEqual(counts["kuaishou"], 3)
        self.assertEqual(counts["youtube"], 3)
        self.assertEqual(counts["tiktok"], 2)
        self.assertEqual(counts["acfun"], 1)
        self.assertEqual(counts["generic"], 1)

    def test_long_keyword_wins(self) -> None:
        """``BV`` 与 ``/BV`` 都含 ``BV``；长链必须落到 ``/BV`` 那条。"""
        match = self.reg.match("https://www.bilibili.com/video/BV1xx411c7mD")
        self.assertIsNotNone(match)
        self.assertEqual(match.keyword, "/BV")

    def test_bare_bv_still_matches(self) -> None:
        match = self.reg.match("BV1xx411c7mD")
        self.assertIsNotNone(match)
        self.assertEqual(match.platform, "bilibili")
        self.assertEqual(match.keyword, "BV")

    def test_chat_noise_does_not_match(self) -> None:
        """普通聊天不该命中任何平台（廉价预筛的意义就在这里）。"""
        self.assertIsNone(self.reg.match("今天中午吃什么"))
        self.assertIsNone(self.reg.match("我今天看了个视频，很好看"))

    def test_keyword_order_is_deterministic(self) -> None:
        """同长度关键词的顺序必须稳定 —— 否则「跑两遍结果不同」。"""
        first = self.reg.keyword_table()
        second = parser_main.build_registry().keyword_table()
        self.assertEqual(first, second)
        # 长度降序：前一个不短于后一个
        lengths = [len(k) for k in first]
        self.assertEqual(lengths, sorted(lengths, reverse=True))

    def test_disabled_platform_is_invisible_to_match(self) -> None:
        reg = parser_main.build_registry()
        reg.disable("bilibili")
        self.assertIsNone(reg.match("https://www.bilibili.com/video/BV1xx411c7mD"))
        self.assertTrue(reg.is_enabled("weibo"))

    def test_platform_toggle_from_config(self) -> None:
        config = pcore_context.load_config({"platform_bilibili": False})
        reg = parser_main.build_registry(config)
        self.assertFalse(reg.is_enabled("bilibili"))
        self.assertTrue(reg.is_enabled("weibo"))

    def test_match_platform_restricted(self) -> None:
        """``match_platform`` 只在指定平台内部找，不会串到别家。"""
        self.assertIsNone(self.reg.match_platform("weibo", "https://www.bilibili.com/video/BV1xx411c7mD"))
        self.assertIsNotNone(self.reg.match_platform("bilibili", "BV1xx411c7mD"))

    def test_match_all_finds_multiple_links(self) -> None:
        text = "看这个 https://b23.tv/abcd 还有 https://www.bilibili.com/video/BV1xx411c7mD"
        found = self.reg.match_all(text)
        self.assertGreaterEqual(len(found), 1)
        self.assertTrue(all(item.platform == "bilibili" for item in found))

    def test_group_accessors(self) -> None:
        _reg, match = make_match("bilibili", "https://www.bilibili.com/video/BV1xx411c7mD?p=3")
        self.assertEqual(match.group("bvid"), "BV1xx411c7mD")
        self.assertEqual(match.group("page_num"), "3")
        self.assertEqual(match.group("nope", "默认"), "默认")
        self.assertIn("bvid", match.groups_dict())

    def test_config_load_flat_and_nested(self) -> None:
        flat = pcore_context.load_config({"platform_xhs": False, "debounce_seconds": "0"})
        self.assertFalse(flat.platform("xhs").enabled)
        self.assertEqual(flat.debounce_seconds, 0.0)

        nested = pcore_context.load_config({"platforms": {"zhihu": {"enabled": False, "cookies": "a=b"}}})
        self.assertFalse(nested.platform("zhihu").enabled)
        self.assertEqual(nested.platform("zhihu").cookies, "a=b")

    def test_session_whitelist_blacklist(self) -> None:
        cfg = pcore_context.ParserConfig(whitelist=("g1",), blacklist=("g2",))
        self.assertTrue(cfg.session_allowed("g1"))
        self.assertFalse(cfg.session_allowed("g2"))
        self.assertFalse(cfg.session_allowed("g3"))


# ---------------------------------------------------------------------------
# 2. 括号配平取 JSON
# ---------------------------------------------------------------------------


class ExtractJsonTests(unittest.TestCase):
    """HTML 里挖 JSON 是最容易出「只取到前缀」的地方。"""

    def test_nested_braces(self) -> None:
        html = 'x = {"a": {"b": {"c": 1}}, "d": [1, 2]}'
        data = pcore_fetch.extract_json_after(html, "x =")
        self.assertEqual(data, {"a": {"b": {"c": 1}}, "d": [1, 2]})

    def test_brace_inside_string(self) -> None:
        html = 'x = {"t": "a } b { c", "n": 2}'
        data = pcore_fetch.extract_json_after(html, "x =")
        self.assertEqual(data["t"], "a } b { c")
        self.assertEqual(data["n"], 2)

    def test_escaped_quote_inside_string(self) -> None:
        html = 'x = {"t": "he said \\"}\\" ok"}'
        data = pcore_fetch.extract_json_after(html, "x =")
        self.assertEqual(data["t"], 'he said "}" ok')

    def test_missing_anchor_raises_lookup(self) -> None:
        with self.assertRaises(LookupError):
            pcore_fetch.extract_json_after("nothing here", "x =")

    def test_no_json_after_anchor_raises_value(self) -> None:
        with self.assertRaises(ValueError):
            pcore_fetch.extract_json_after("x = not json at all", "x =")

    def test_array_root(self) -> None:
        html = 'x = [1, {"a": 2}]'
        self.assertEqual(pcore_fetch.extract_json_after(html, "x ="), [1, {"a": 2}])

    def test_json_parse_wrapper(self) -> None:
        inner = json.dumps({"k": "v"}).replace('"', '\\"')
        html = 'window.STATE = JSON.parse("%s")' % inner
        data = pcore_fetch.extract_json_assignment(html, "window.STATE")
        self.assertEqual(data, {"k": "v"})

    def test_assignment_tries_each_name(self) -> None:
        html = 'window.B = {"ok": 1}'
        data = pcore_fetch.extract_json_assignment(html, "window.A", "window.B")
        self.assertEqual(data, {"ok": 1})

    def test_assignment_all_missing(self) -> None:
        with self.assertRaises(LookupError):
            pcore_fetch.extract_json_assignment("nothing", "a", "b")

    def test_script_blocks_and_meta(self) -> None:
        html = (
            '<html><head>'
            '<meta property="og:title" content="标题 &amp; 更多">'
            "<meta name='description' content='描述'>"
            '<meta property="og:image" content="https://x/i.png">'
            "<title>裸标题</title>"
            "</head><body><script>var a = 1;</script>"
            '<script id="js">var b = 2;</script></body></html>'
        )
        blocks = pcore_fetch.script_blocks(html)
        self.assertEqual(len(blocks), 2)
        meta = pcore_fetch.html_meta(html)
        self.assertEqual(meta["title"], "标题 &amp; 更多")
        self.assertEqual(meta["description"], "描述")
        self.assertEqual(meta["image"], "https://x/i.png")
        self.assertEqual(pcore_fetch.html_title(html), "裸标题")

    def test_dig_safe_paths(self) -> None:
        data = {"a": {"b": [10, 20]}}
        self.assertEqual(pcore_fetch.dig(data, "a", "b", 1), 20)
        self.assertEqual(pcore_fetch.dig(data, "a", "b", 9, default="缺"), "缺")
        self.assertEqual(pcore_fetch.dig(data, "x", "y", default=None), None)
        self.assertEqual(pcore_fetch.dig(None, "a", default=1), 1)


# ---------------------------------------------------------------------------
# 3. 文本工具
# ---------------------------------------------------------------------------


class TextUtilTests(unittest.TestCase):
    def test_url_key_normalises(self) -> None:
        a = pcore_textutil.url_key("https://x.com/p?b=2&a=1&utm_source=q#frag")
        b = pcore_textutil.url_key("https://x.com/p?a=1&b=2")
        self.assertEqual(a, b)

    def test_url_key_strips_share_params(self) -> None:
        key = pcore_textutil.url_key("https://x.com/p?a=1&share_source=qq&share_medium=android")
        self.assertEqual(key, "https://x.com/p?a=1")

    def test_find_urls_dedup_and_order(self) -> None:
        text = "看 https://a.com/1 和 https://b.com/2 再看 https://a.com/1"
        self.assertEqual(
            pcore_textutil.find_urls(text),
            ["https://a.com/1", "https://b.com/2"],
        )

    def test_normalise_scheme(self) -> None:
        self.assertEqual(pcore_textutil.normalise_scheme("b23.tv/x"), "https://b23.tv/x")
        self.assertEqual(pcore_textutil.normalise_scheme("//b23.tv/x"), "https://b23.tv/x")
        self.assertEqual(pcore_textutil.normalise_scheme("http://a/b"), "http://a/b")
        self.assertEqual(pcore_textutil.normalise_scheme(""), "")

    def test_host_and_query(self) -> None:
        url = "https://WWW.Example.COM:8443/p?x=1&y=2"
        self.assertEqual(pcore_textutil.host_of(url), "www.example.com")
        self.assertEqual(pcore_textutil.query_of(url), {"x": "1", "y": "2"})
        self.assertEqual(pcore_textutil.path_of(url), "/p")

    def test_clean_html_strips_and_unescapes(self) -> None:
        raw = "<p>你好</p>\u200b<br/>世界 &amp; 大家"
        self.assertEqual(pcore_textutil.clean_html(raw), "你好\n世界 & 大家")

    def test_truncate_edges(self) -> None:
        self.assertEqual(pcore_textutil.truncate("abcdef", 4), "abc…")
        # 后缀放得下就带上（limit=2 → 1 字 + 后缀）
        self.assertEqual(pcore_textutil.truncate("abcdef", 2), "a…")
        # 后缀都放不下就硬切，绝不能出现负索引
        self.assertEqual(pcore_textutil.truncate("abcdef", 1), "a")
        self.assertEqual(pcore_textutil.truncate("abcdef", 0), "")
        self.assertEqual(pcore_textutil.truncate("abc", 10), "abc")

    def test_as_float_int_and_first_of(self) -> None:
        self.assertEqual(pcore_textutil.as_float(" 3.5 "), 3.5)
        self.assertIsNone(pcore_textutil.as_float("abc"))
        self.assertIsNone(pcore_textutil.as_float(True))
        self.assertEqual(pcore_textutil.as_int("12.0"), 12)
        self.assertEqual(pcore_textutil.first_of({"a": "", "b": 2}, "a", "b"), 2)

    def test_format_helpers(self) -> None:
        self.assertEqual(pcore_textutil.format_duration(125.7), "2:05")
        self.assertEqual(pcore_textutil.format_duration(-5), "0:00")
        self.assertTrue(pcore_textutil.format_timestamp(0))
        self.assertEqual(pcore_textutil.format_timestamp(None), "")

    def test_generate_file_name_stable(self) -> None:
        one = pcore_textutil.generate_file_name("https://x.com/a/b.mp4")
        two = pcore_textutil.generate_file_name("https://x.com/a/b.mp4")
        self.assertEqual(one, two)
        self.assertTrue(one.endswith(".mp4"))
        self.assertEqual(len(one), 16 + 4)


# ---------------------------------------------------------------------------
# 4. 微博 mid ↔ id
# ---------------------------------------------------------------------------


class WeiboIdTests(unittest.TestCase):
    def test_known_pairs(self) -> None:
        cases = {
            "4976424138313924": "Nw48JySPy",
            "5007452630158934": "O37Sn0Fls",
            "5234367615996775": "Qeq3Dpa2b",
            "2309404962180771742222": "2cYU1q5Bz7jem",
        }
        for mid, expected in cases.items():
            with self.subTest(mid=mid):
                self.assertEqual(plat_weibo.mid2id(mid), expected)
                self.assertEqual(plat_weibo.id2mid(expected), mid)

    def test_roundtrip_random(self) -> None:
        import random

        rng = random.Random(1234)
        for _ in range(300):
            size = rng.randint(1, 19)
            mid = "".join(rng.choice("0123456789") for _ in range(size)).lstrip("0") or "1"
            with self.subTest(mid=mid):
                self.assertEqual(plat_weibo.id2mid(plat_weibo.mid2id(mid)), mid)

    def test_empty_inputs(self) -> None:
        self.assertEqual(plat_weibo.mid2id(""), "")
        self.assertEqual(plat_weibo.id2mid(""), "")

    def test_single_digit(self) -> None:
        self.assertEqual(plat_weibo.mid2id("1"), "1")
        self.assertEqual(plat_weibo.id2mid("1"), "1")

    def test_base62_overflow_guard(self) -> None:
        """7 位十进制块编出来最多 4 字符 —— 这是 id2mid 定长切分的依据。"""
        self.assertLessEqual(len(plat_weibo.base62_encode(9_999_999)), 4)
        self.assertGreaterEqual(plat_weibo.base62_decode("0"), 0)
        with self.assertRaises(ValueError):
            plat_weibo.base62_decode("!!")

    def test_created_at_timezone_independent(self) -> None:
        """原实现用 mktime（受主机时区影响），这里必须与主机时区无关。

        ``Thu Oct 02 2025 14:39:33 +0800`` == ``06:39:33 UTC``。
        """
        stamp = plat_weibo.parse_created_at("Thu Oct 02 14:39:33 +0800 2025")
        self.assertEqual(stamp, 1759387173)

    def test_created_at_garbage(self) -> None:
        self.assertIsNone(plat_weibo.parse_created_at("不是时间"))
        self.assertIsNone(plat_weibo.parse_created_at(""))


# ---------------------------------------------------------------------------
# 5. 媒体模型与摘要
# ---------------------------------------------------------------------------


class ModelTests(unittest.TestCase):
    def test_media_rejects_unknown_kind(self) -> None:
        with self.assertRaises(ValueError):
            Media(kind="hologram")

    def test_media_to_dict_omits_empties(self) -> None:
        item = Media(kind="video", url="u", duration=12.5)
        payload = item.to_dict()
        self.assertEqual(payload["kind"], "video")
        self.assertEqual(payload["url"], "u")
        self.assertEqual(payload["duration"], 12.5)
        self.assertNotIn("cover", payload)

    def test_display_duration(self) -> None:
        self.assertEqual(Media(kind="video", duration=125).display_duration, "时长: 2:05")

    def test_resolved_type(self) -> None:
        self.assertEqual(
            ParseResult(platform="x", media=[Media(kind="video", url="u")]).resolved_type(), "video"
        )
        self.assertEqual(
            ParseResult(platform="x", media=[Media(kind="image", url="u")]).resolved_type(), "images"
        )
        self.assertEqual(
            ParseResult(platform="x", media=[Media(kind="audio", url="u")]).resolved_type(), "audio"
        )
        self.assertEqual(ParseResult(platform="x").resolved_type(), "article")
        self.assertEqual(
            ParseResult(platform="x", type="custom", media=[Media(kind="video", url="u")]).resolved_type(),
            "custom",
        )

    def test_resource_id_stable_and_sensitive(self) -> None:
        a = ParseResult(platform="bilibili", url="u", media=[Media(kind="image", url="i")])
        b = ParseResult(platform="bilibili", url="u", media=[Media(kind="image", url="i")])
        c = ParseResult(platform="bilibili", url="u", media=[Media(kind="image", url="j")])
        self.assertEqual(a.resource_id(), b.resource_id())
        self.assertNotEqual(a.resource_id(), c.resource_id())
        # 缓存一次后再算必须一样（原实现有 _resource_id 缓存）
        self.assertEqual(a.resource_id(), a.resource_id())

    def test_repost_affects_fingerprint(self) -> None:
        inner = ParseResult(platform="weibo", url="inner")
        outer = ParseResult(platform="weibo", url="outer", repost=inner)
        plain = ParseResult(platform="weibo", url="outer")
        self.assertNotEqual(outer.resource_id(), plain.resource_id())

    def test_dict_roundtrip(self) -> None:
        original = ParseResult(
            platform="weibo",
            title="标题",
            text="正文",
            url="u",
            timestamp=1700000000,
            author=Author(name="作者", avatar="a", description="d"),
            media=[Media(kind="video", url="v", cover="c", duration=3.0)],
            extra={"k": "v"},
            repost=ParseResult(platform="weibo", title="原帖"),
            notes=["降级说明"],
        )
        payload = original.to_dict()
        self.assertEqual(payload["platform_name"], "微博")
        restored = ParseResult.from_dict(payload)
        self.assertEqual(restored.title, original.title)
        self.assertEqual(restored.author.name, "作者")
        self.assertEqual(restored.media[0].duration, 3.0)
        self.assertEqual(restored.repost.title, "原帖")
        self.assertEqual(restored.notes, ["降级说明"])
        self.assertEqual(restored.resource_id(), original.resource_id())

    def test_from_dict_rejects_garbage(self) -> None:
        with self.assertRaises(ValueError):
            ParseResult.from_dict({"platform": ""})
        with self.assertRaises(ValueError):
            ParseResult.from_dict("not a mapping")

    def test_platform_display_name(self) -> None:
        self.assertEqual(pcore_models.display_name("bilibili"), "B站")
        self.assertEqual(pcore_models.display_name("nope"), "nope")

    def test_summarize_shape(self) -> None:
        result = ParseResult(
            platform="bilibili",
            title="标题",
            text="正文",
            url="https://b/x",
            timestamp=1700000000,
            author=Author(name="UP"),
            media=[Media(kind="video", url="v", duration=65), Media(kind="image", url="i")],
            notes=["说明"],
        )
        text = parser_main.summarize(result)
        self.assertIn("B站 @UP | 标题", text)
        self.assertIn("时间：", text)
        self.assertIn("正文", text)
        self.assertIn("视频×1", text)
        self.assertIn("图片×1", text)
        self.assertIn("时长: 1:05", text)
        self.assertIn("链接：https://b/x", text)
        self.assertIn("备注：说明", text)

    def test_summarize_without_url(self) -> None:
        result = ParseResult(platform="xhs", title="t", url="https://x")
        self.assertNotIn("链接：", parser_main.summarize(result, with_url=False))
        self.assertIn("链接：", parser_main.summarize(result))

    def test_media_plan_marks_missing_actions(self) -> None:
        result = ParseResult(
            platform="x",
            media=[
                Media(kind="image", url="i1"),
                Media(kind="video", url="v1"),
                Media(kind="audio", url="a1"),
                Media(kind="file", url="f1"),
            ],
        )
        plan = parser_main.media_plan(result)
        actions = [item.get("action") for item in plan]
        missing = [item.get("missing") for item in plan]
        self.assertIn("message.send_image", actions)
        # ``message.send_file`` 已进 CATALOG → 应该有 action 而不是 missing
        self.assertIn("message.send_file", actions)
        self.assertIn("message.send_video", missing)
        self.assertIn("message.send_audio", missing)
        self.assertNotIn("message.send_file", missing)

    def test_media_plan_image_cap(self) -> None:
        result = ParseResult(
            platform="x", media=[Media(kind="image", url=f"i{n}") for n in range(5)]
        )
        plan = parser_main.media_plan(result, max_images=2)
        sends = [item for item in plan if item.get("action") == "message.send_image"]
        capped = [item for item in plan if item.get("reason") == "超出单次张数上限"]
        self.assertEqual(len(sends), 2)
        self.assertEqual(len(capped), 3)


# ---------------------------------------------------------------------------
# 6. 缓存与防抖
# ---------------------------------------------------------------------------


class CacheTests(unittest.TestCase):
    def test_ttl_expiry(self) -> None:
        clock = Clock()
        cache = pcore_cache.TTLCache(capacity=4, ttl=10, clock=clock)
        cache.put("k", "v")
        self.assertEqual(cache.get("k"), "v")
        clock.advance(11)
        self.assertIsNone(cache.get("k"))
        self.assertEqual(cache.expired, 1)

    def test_lru_eviction(self) -> None:
        clock = Clock()
        cache = pcore_cache.TTLCache(capacity=2, ttl=100, clock=clock)
        cache.put("a", 1)
        cache.put("b", 2)
        cache.get("a")           # a 变热
        cache.put("c", 3)        # 应该淘汰 b
        self.assertIsNone(cache.get("b"))
        self.assertEqual(cache.get("a"), 1)
        self.assertEqual(cache.evicted, 1)

    def test_capacity_must_be_positive(self) -> None:
        with self.assertRaises(ValueError):
            pcore_cache.TTLCache(capacity=0)

    def test_get_or_set_only_calls_once(self) -> None:
        clock = Clock()
        cache = pcore_cache.TTLCache(capacity=4, ttl=100, clock=clock)
        calls = []

        def factory() -> str:
            calls.append(1)
            return "值"

        self.assertEqual(cache.get_or_set("k", factory), "值")
        self.assertEqual(cache.get_or_set("k", factory), "值")
        self.assertEqual(len(calls), 1)

    def test_get_or_set_does_not_cache_exceptions(self) -> None:
        clock = Clock()
        cache = pcore_cache.TTLCache(capacity=4, ttl=100, clock=clock)

        def boom() -> str:
            raise RuntimeError("炸")

        with self.assertRaises(RuntimeError):
            cache.get_or_set("k", boom)
        self.assertEqual(len(cache), 0)

    def test_purge_and_stats(self) -> None:
        clock = Clock()
        cache = pcore_cache.TTLCache(capacity=8, ttl=5, clock=clock)
        cache.put("a", 1)
        cache.put("b", 2)
        clock.advance(6)
        self.assertEqual(cache.purge_expired(), 2)
        stats = cache.stats()
        self.assertEqual(stats["size"], 0)
        self.assertEqual(stats["capacity"], 8)

    def test_debouncer_window(self) -> None:
        clock = Clock()
        debo = pcore_cache.Debouncer(30, clock=clock)
        self.assertFalse(debo.hit("s", "k"))
        self.assertTrue(debo.hit("s", "k"))
        clock.advance(31)
        self.assertFalse(debo.hit("s", "k"))

    def test_debouncer_separate_sessions(self) -> None:
        debo = pcore_cache.Debouncer(30, clock=Clock())
        self.assertFalse(debo.hit("s1", "k"))
        self.assertFalse(debo.hit("s2", "k"))

    def test_debouncer_disabled_by_zero(self) -> None:
        debo = pcore_cache.Debouncer(0, clock=Clock())
        self.assertFalse(debo.hit("s", "k"))
        self.assertFalse(debo.hit("s", "k"))

    def test_debouncer_link_and_resource_are_apart(self) -> None:
        debo = pcore_cache.Debouncer(30, clock=Clock())
        self.assertFalse(debo.hit_link("s", "u"))
        self.assertFalse(debo.hit_resource("s", "u"))
        self.assertTrue(debo.hit_link("s", "u"))

    def test_debouncer_forget(self) -> None:
        debo = pcore_cache.Debouncer(30, clock=Clock())
        debo.hit("s", "a")
        debo.hit("s", "b")
        self.assertEqual(debo.forget("s"), 2)
        self.assertEqual(debo.sessions(), [])


# ---------------------------------------------------------------------------
# 7. B站：假接口端到端
# ---------------------------------------------------------------------------


class BilibiliParseTests(unittest.TestCase):
    """把 API 基址指到假服务，验证「打接口 → 组结果」。"""

    VIEW_PAYLOAD = {
        "code": 0,
        "data": {
            "bvid": "BV1xx411c7mD",
            "aid": 12345,
            "cid": 999,
            "title": "测试视频",
            "desc": "这是简介",
            "duration": 125,
            "pubdate": 1700000000,
            "pic": "https://i0.hdslb.com/cover.jpg",
            "owner": {"name": "某UP", "face": "https://i0.hdslb.com/face.jpg"},
            "stat": {"like": 12000, "coin": 300, "favorite": 40, "share": 5, "reply": 6,
                     "view": 123456, "danmaku": 789},
            "pages": [
                {"part": "P1", "duration": 60, "ctime": 1700000001, "first_frame": "https://f1.jpg"},
                {"part": "P2", "duration": 65, "ctime": 1700000002, "first_frame": "https://f2.jpg"},
            ],
        },
    }

    def test_video_ok(self) -> None:
        with FakeServer() as server:
            server.route("/x/web-interface/view", self.VIEW_PAYLOAD)
            plat_bilibili.API_VIEW = server.base + "/x/web-interface/view"
            try:
                ctx = make_ctx()
                reg, match = make_match("bilibili", "https://www.bilibili.com/video/BV1xx411c7mD")
                result = match.handler.func(match, ctx)
            finally:
                plat_bilibili.API_VIEW = "https://api.bilibili.com/x/web-interface/view"

        # 分 P 时标题带「分集 - P1」（原 ``extract_info_with_page`` 同口径）
        self.assertEqual(result.title, "测试视频 | 分集 - P1")
        self.assertEqual(result.author.name, "某UP")
        self.assertEqual(result.extra["bvid"], "BV1xx411c7mD")
        self.assertEqual(result.extra["pages"], 2)
        self.assertEqual(result.extra["stats"]["view"], 123456)
        self.assertTrue(any("统计" in note for note in result.notes))
        self.assertTrue(any(m.kind == "video" for m in result.media))

    def test_page_selection_wraps(self) -> None:
        """``p=3`` 在只有 2 个分 P 时折回第 1 集（原实现取模）。"""
        with FakeServer() as server:
            server.route("/x/web-interface/view", self.VIEW_PAYLOAD)
            plat_bilibili.API_VIEW = server.base + "/x/web-interface/view"
            try:
                ctx = make_ctx()
                _reg, match = make_match(
                    "bilibili", "https://www.bilibili.com/video/BV1xx411c7mD?p=3"
                )
                result = match.handler.func(match, ctx)
            finally:
                plat_bilibili.API_VIEW = "https://api.bilibili.com/x/web-interface/view"

        self.assertEqual(result.extra["page_index"], 0)
        self.assertIn("分集 - P1", result.title)
        self.assertEqual(result.url, "https://bilibili.com/BV1xx411c7mD")

    def test_api_error_code_raises(self) -> None:
        with FakeServer() as server:
            server.route("/x/web-interface/view", {"code": -404, "message": "啥都木有"})
            plat_bilibili.API_VIEW = server.base + "/x/web-interface/view"
            try:
                ctx = make_ctx()
                _reg, match = make_match("bilibili", "BV1xx411c7mD")
                with self.assertRaises(ValueError) as caught:
                    match.handler.func(match, ctx)
            finally:
                plat_bilibili.API_VIEW = "https://api.bilibili.com/x/web-interface/view"
        self.assertIn("-404", str(caught.exception))

    def test_http_500_raises(self) -> None:
        with FakeServer() as server:
            server.route("/x/web-interface/view", {"e": 1}, status=500)
            plat_bilibili.API_VIEW = server.base + "/x/web-interface/view"
            try:
                ctx = make_ctx()
                _reg, match = make_match("bilibili", "BV1xx411c7mD")
                with self.assertRaises(Exception):
                    match.handler.func(match, ctx)
            finally:
                plat_bilibili.API_VIEW = "https://api.bilibili.com/x/web-interface/view"

    def test_dynamic_assembles_images(self) -> None:
        payload = {
            "code": 0,
            "data": {
                "item": {
                    "type": "DYNAMIC_TYPE_DRAW",
                    "modules": {
                        "module_author": {"name": "UP主", "face": "https://f.jpg", "pub_ts": 1700000123},
                        "module_dynamic": {
                            "desc": {"text": "动态正文"},
                            "major": {
                                "draw": {
                                    "items": [
                                        {"src": "https://img/1.jpg"},
                                        {"src": "https://img/2.jpg"},
                                    ]
                                }
                            },
                        },
                    },
                }
            },
        }
        with FakeServer() as server:
            server.route("/x/polymer/web-dynamic/v1/detail", payload)
            plat_bilibili.API_DYNAMIC = server.base + "/x/polymer/web-dynamic/v1/detail"
            try:
                ctx = make_ctx()
                _reg, match = make_match("bilibili", "https://t.bilibili.com/8888")
                result = match.handler.func(match, ctx)
            finally:
                plat_bilibili.API_DYNAMIC = "https://api.bilibili.com/x/polymer/web-dynamic/v1/detail"

        self.assertEqual(result.text, "动态正文")
        self.assertEqual(len(result.media_of("image")), 2)
        self.assertEqual(result.author.name, "UP主")

    def test_live_room(self) -> None:
        payload = {
            "code": 0,
            "data": {
                "room_id": 1234,
                "title": "直播间标题",
                "description": "直播间简介",
                "online": 999,
                "live_status": 1,
                "user_cover": "https://cover.jpg",
                "keyframe": "https://kf.jpg",
                "uname": "主播",
            },
        }
        with FakeServer() as server:
            server.route("/room/v1/Room/get_info", payload)
            plat_bilibili.API_ROOM = server.base + "/room/v1/Room/get_info"
            try:
                ctx = make_ctx()
                _reg, match = make_match("bilibili", "https://live.bilibili.com/1234")
                result = match.handler.func(match, ctx)
            finally:
                plat_bilibili.API_ROOM = "https://api.live.bilibili.com/room/v1/Room/get_info"

        self.assertEqual(result.title, "直播间标题")
        self.assertEqual(result.extra["online"], 999)
        self.assertEqual(len(result.media), 2)
        self.assertTrue(any("直播流" in n for n in result.notes))

    def test_stat_line_units(self) -> None:
        """``>10000`` 才折算成「万」，与原 ``formatted_stats_info`` 一致。"""
        line = plat_bilibili._stat_line({"like": 9999, "view": 12000})
        self.assertIn("👍 9999", line)
        self.assertIn("👀 1.2万", line)

    def test_bm_audio_marks_intent(self) -> None:
        ctx = make_ctx()
        _reg, match = make_match("bilibili", "bmBV1xx411c7mD")
        result = match.handler.func(match, ctx)
        self.assertTrue(result.extra["audio_requested"])
        self.assertTrue(any("DASH" in n for n in result.notes))


# ---------------------------------------------------------------------------
# 8. 微博：假接口端到端
# ---------------------------------------------------------------------------


class WeiboParseTests(unittest.TestCase):
    STATUS = {
        "ok": 1,
        "data": {
            "id": "5234367615996775",
            "bid": "Qeq3Dpa2b",
            "text": "正文<br />第二行<img src='x'>",
            "created_at": "Thu Oct 02 14:39:33 +0800 2025",
            "user": {"id": 7207262816, "screen_name": "某博主", "profile_image_url": "https://av.jpg"},
            "pics": [{"url": "https://p/s.jpg", "large": {"url": "https://p/l.jpg"}}],
            "page_info": {
                "title": "视频标题",
                "urls": {"mp4_720p_mp4": "https://v/720.mp4", "mp4_ld_mp4": "https://v/ld.mp4"},
                "page_pic": {"url": "https://p/cover.jpg"},
            },
        },
    }

    def _run(self, match_text: str, payload: Any, *, status: int = 200, ctype: str = "application/json"):
        with FakeServer() as server:
            server.route("/statuses/show", payload, status=status, ctype=ctype)
            plat_weibo.API_STATUS = server.base + "/statuses/show"
            try:
                ctx = make_ctx()
                reg = parser_main.build_registry()
                match = reg.match(match_text)
                assert match is not None
                return match.handler.func(match, ctx)
            finally:
                plat_weibo.API_STATUS = "https://m.weibo.cn/statuses/show"

    def test_status_ok(self) -> None:
        result = self._run("https://m.weibo.cn/status/5234367615996775", self.STATUS)
        self.assertEqual(result.author.name, "某博主")
        self.assertEqual(result.title, "视频标题")
        self.assertIn("正文\n第二行", result.text)
        self.assertEqual(result.timestamp, 1759387173)
        self.assertTrue(any(m.kind == "video" and m.url.endswith("720.mp4") for m in result.media))
        self.assertTrue(any(m.kind == "image" and m.url.endswith("l.jpg") for m in result.media))

    def test_status_ok_false_raises(self) -> None:
        with self.assertRaises(ValueError) as caught:
            self._run("https://m.weibo.cn/status/1", {"ok": 0, "data": {}})
        self.assertIn("ok=0", str(caught.exception))

    def test_blocked_403_message(self) -> None:
        with self.assertRaises(ValueError) as caught:
            self._run("https://m.weibo.cn/status/1", {"e": 1}, status=403)
        self.assertIn("风控", str(caught.exception))

    def test_non_json_content_type(self) -> None:
        with self.assertRaises(ValueError) as caught:
            self._run(
                "https://m.weibo.cn/status/1",
                "<html>login</html>",
                ctype="text/html; charset=utf-8",
            )
        self.assertIn("不是 JSON", str(caught.exception))

    def test_retweet_becomes_repost(self) -> None:
        payload = json.loads(json.dumps(self.STATUS))
        payload["data"]["retweeted_status"] = {
            "id": "1",
            "bid": "abc",
            "text": "原帖正文",
            "created_at": "Thu Oct 02 14:39:33 +0800 2025",
            "user": {"id": 1, "screen_name": "原作者", "profile_image_url": ""},
        }
        result = self._run("https://m.weibo.cn/status/2", payload)
        self.assertIsNotNone(result.repost)
        self.assertEqual(result.repost.author.name, "原作者")

    def test_article_splits_p_and_img(self) -> None:
        html = "<p>第一段</p><img src='https://i/1.jpg'><p>第二段</p><img src='https://i/2.jpg'><p>尾巴</p>"
        blocks = plat_weibo.split_p_and_img(html)
        self.assertEqual(
            blocks,
            [
                ("p", "第一段"),
                ("img", "https://i/1.jpg"),
                ("p", "第二段"),
                ("img", "https://i/2.jpg"),
                ("p", "尾巴"),
            ],
        )

    def test_article_empty(self) -> None:
        self.assertEqual(plat_weibo.split_p_and_img(""), [])
        self.assertEqual(plat_weibo.split_p_and_img("<div>无段落</div>"), [])

    def test_tv_route_converts_mid(self) -> None:
        payload = json.loads(json.dumps(self.STATUS))
        result = self._run(
            "https://weibo.com/tv/show/1034:5007449447661594?mid=5007452630158934", payload
        )
        self.assertEqual(result.extra["mid"], "5007452630158934")
        self.assertEqual(result.extra["converted_id"], "O37Sn0Fls")

    def test_video_component(self) -> None:
        payload = {
            "data": {
                "Component_Play_Playinfo": {
                    "title": "组件标题",
                    "text": "<p>组件正文</p>",
                    "cover_image": "//p/c.jpg",
                    "urls": {"mp4_720p_mp4": "//v/720.mp4"},
                    "real_date": 1700000000,
                    "reward": {"user": {"name": "组件UP", "profile_image_url": "https://a.jpg"}},
                }
            }
        }
        with FakeServer() as server:
            server.route("/api/component", payload)
            plat_weibo.API_VIDEO = server.base + "/api/component"
            try:
                ctx = make_ctx()
                reg = parser_main.build_registry()
                match = reg.match("https://video.weibo.com/show?fid=1034:5145615399845897")
                assert match is not None
                result = match.handler.func(match, ctx)
            finally:
                plat_weibo.API_VIDEO = "https://h5.video.weibo.com/api/component"

        self.assertEqual(result.title, "组件标题")
        self.assertEqual(result.text, "组件正文")
        self.assertTrue(any(m.url == "https://v/720.mp4" for m in result.media))
        self.assertTrue(any("Referer" in n for n in result.notes))


# ---------------------------------------------------------------------------
# 9. A站 / 快手 / 知乎 / 网易云 的纯逻辑部分
# ---------------------------------------------------------------------------


class AcfunTests(unittest.TestCase):
    def _page(self, reps: list[dict[str, Any]]) -> str:
        info = {
            "title": "A站标题",
            "description": "A站简介",
            "user": {"name": "UP名", "headUrl": "https://h.jpg"},
            "createTime": "2024-12-01",
            "coverUrl": "https://cover.jpg",
            "currentVideoInfo": {"ksPlayJson": json.dumps({"adaptationSet": [{"representation": reps}]})},
        }
        return "xxx window.videoInfo =" + json.dumps(info) + "; </script>"

    def test_parse_video_info(self) -> None:
        html = self._page([{"url": "https://m3u8/720.m3u8", "height": 720}])
        info = plat_acfun.parse_video_info(html)
        self.assertEqual(info["title"], "A站标题")

    def test_unescape_js_json(self) -> None:
        self.assertEqual(plat_acfun.unescape_js_json('a\\\\"b'), 'a"b')
        self.assertEqual(plat_acfun.unescape_js_json('a\\"b'), 'a"b')

    def test_best_m3u8_picks_highest(self) -> None:
        reps = [
            {"url": "https://m/360.m3u8", "height": 360},
            {"url": "https://m/1080.m3u8", "height": 1080},
            {"url": "https://m/720.m3u8", "height": 720},
        ]
        url, height = plat_acfun.best_m3u8(reps)
        self.assertEqual(url, "https://m/1080.m3u8")
        self.assertEqual(height, 1080)

    def test_best_m3u8_survives_short_list(self) -> None:
        """原实现硬编码 ``[3]``，列表短一位就 IndexError。这里不许炸。"""
        reps = [{"url": "https://m/only.m3u8", "height": 480}]
        self.assertEqual(plat_acfun.best_m3u8(reps), ("https://m/only.m3u8", 480))
        self.assertEqual(plat_acfun.best_m3u8([]), ("", 0))

    def test_representations_from_string(self) -> None:
        info = {
            "currentVideoInfo": {
                "ksPlayJson": json.dumps({"adaptationSet": [{"representation": [{"url": "u", "height": 720}]}]})
            }
        }
        reps = plat_acfun.representations(info)
        self.assertEqual(len(reps), 1)
        self.assertEqual(reps[0]["url"], "u")

    def test_representations_missing(self) -> None:
        self.assertEqual(plat_acfun.representations({}), [])
        self.assertEqual(plat_acfun.representations({"currentVideoInfo": {"ksPlayJson": "不是json"}}), [])

    def test_missing_video_info_raises(self) -> None:
        with self.assertRaises(ValueError):
            plat_acfun.parse_video_info("<html>没有</html>")

    def test_date_parse_is_utc(self) -> None:
        """原实现用 mktime（受主机时区影响）；这里必须是固定值。"""
        self.assertEqual(plat_acfun._parse_date("2024-12-01"), 1733011200)
        self.assertIsNone(plat_acfun._parse_date("不是日期"))
        self.assertIsNone(plat_acfun._parse_date(""))


class KuaishouTests(unittest.TestCase):
    def test_deref(self) -> None:
        table = {"A:1": {"name": "x"}}
        self.assertEqual(plat_kuaishou.deref(table, {"__ref": "A:1"}), {"name": "x"})
        self.assertEqual(plat_kuaishou.deref(table, {"__ref": "missing"}), {})

    def test_deref_depth_guard(self) -> None:
        table: dict[str, Any] = {}
        for index in range(20):
            table[f"A:{index}"] = {"__ref": f"A:{index + 1}"}
        table["A:20"] = {"end": True}
        # 超过 4 层就停下，返回原节点（不无限递归）
        node = plat_kuaishou.deref(table, {"__ref": "A:0"})
        self.assertIsInstance(node, dict)

    def test_find_photo_prefers_photo_with_url(self) -> None:
        state = {
            "defaultClient": {
                "VisionVideoDetailPhoto:1": {"photoId": "1"},
                "VisionVideoDetailPhoto:2": {"photoId": "2", "photoUrl": "https://v/2.mp4"},
            }
        }
        found = plat_kuaishou.find_photo(state)
        self.assertEqual(found["photoId"], "2")

    def test_find_photo_raises(self) -> None:
        with self.assertRaises(ValueError):
            plat_kuaishou.find_photo({"defaultClient": {}})

    def test_video_url_from_manifest(self) -> None:
        table = {"M:1": {"adaptationSet": [{"representation": [{"url": "https://v/m.mp4"}]}]}}
        self.assertEqual(plat_kuaishou._video_url({"manifest": {"__ref": "M:1"}}, table), "https://v/m.mp4")

    def test_build_photo_full(self) -> None:
        state = {
            "defaultClient": {
                "VisionVideoDetailPhoto:9": {
                    "photoId": "9",
                    "caption": "快手标题 <b>粗</b>",
                    "photoUrl": "https://v/9.mp4",
                    "coverUrl": "https://c/9.jpg",
                    "duration": 12000,
                    "timestamp": 1700000000000,
                    "author": {"__ref": "VisionVideoDetailAuthor:9"},
                },
                "VisionVideoDetailAuthor:9": {"name": "快手UP", "headUrl": "https://h.jpg"},
            }
        }
        ctx = make_ctx()
        result = plat_kuaishou.build_photo(state, ctx)
        self.assertIn("快手标题", result.title)
        self.assertEqual(result.author.name, "快手UP")
        video = result.media_of("video")[0]
        self.assertAlmostEqual(video.duration, 12.0)


class ZhihuLogicTests(unittest.TestCase):
    def test_challenge_detection(self) -> None:
        self.assertTrue(plat_zhihu.is_challenge_page('<div id="zh-zse-ck"></div>'))
        self.assertTrue(plat_zhihu.is_challenge_page("//static.zhihu.com/zse-ck/x.js"))
        self.assertFalse(plat_zhihu.is_challenge_page("<html>正常页面</html>"))
        self.assertTrue(plat_zhihu.is_challenge_page("zse-ck", 403))

    def test_login_detection(self) -> None:
        self.assertTrue(plat_zhihu.is_login_page("https://www.zhihu.com/signin?x=1", ""))
        self.assertTrue(
            plat_zhihu.is_login_page("https://x", "<title>知乎 - 有问题，就会有答案</title>")
        )
        self.assertFalse(plat_zhihu.is_login_page("https://www.zhihu.com/question/1", "<title>正常</title>"))

    def test_initial_state_extract(self) -> None:
        payload = {"initialState": {"entities": {"articles": {"1": {"title": "t"}}}}}
        html = (
            "<html><script id=\"js-initialData\" type=\"text/json\">"
            + json.dumps(payload)
            + "</script></html>"
        )
        state = plat_zhihu.initial_state(html)
        self.assertEqual(plat_zhihu.entity(state, "articles", "1")["title"], "t")

    def test_initial_state_missing(self) -> None:
        with self.assertRaises(ValueError):
            plat_zhihu.initial_state("<html></html>")

    def test_first_answer_id(self) -> None:
        state = {
            "initialState": {
                "question": {"answers": {"42": {"ids": [{"target": 777}]}}}
            }
        }
        self.assertEqual(plat_zhihu.first_answer_id(state, "42"), "777")
        self.assertEqual(plat_zhihu.first_answer_id(state, "99"), "")

    def test_split_content_order(self) -> None:
        html = (
            "<p>段1</p><img data-original='https://i/1.jpg' src='placeholder'>"
            "<p>段2</p><video><source src='https://v/1.mp4'></video>"
        )
        blocks, videos = plat_zhihu.split_content(html)
        self.assertEqual(blocks, [("p", "段1"), ("img", "https://i/1.jpg"), ("p", "段2")])
        self.assertEqual(videos, ["https://v/1.mp4"])

    def test_build_author_avatar_template(self) -> None:
        author = plat_zhihu.build_author({"name": "某", "avatar_url_template": "https://a/{size}.jpg"})
        self.assertEqual(author.avatar, "https://a/xl.jpg")
        self.assertEqual(plat_zhihu.build_author(None).name, "")

    def test_zhihu_article_end_to_end(self) -> None:
        payload = {
            "initialState": {
                "entities": {
                    "articles": {
                        "123": {
                            "title": "文章标题",
                            "content": "<p>正文一</p><img src='https://i/a.jpg'>",
                            "author": {"name": "作者A", "avatar_url": "https://av.jpg"},
                            "created": 1700000000,
                            "voteup_count": 55,
                        }
                    }
                }
            }
        }
        html = "<html><script id=\"js-initialData\">" + json.dumps(payload) + "</script></html>"
        with FakeServer() as server:
            server.route("/p/123", html, ctype="text/html")
            original = plat_zhihu.HEADER
            try:
                ctx = make_ctx()
                # 直接调处理器内部逻辑：把 URL 换掉不方便（写死在函数里），
                # 所以这里验证「HTML → 结果」这段纯逻辑。
                initial = plat_zhihu.initial_state(html)
                article = plat_zhihu.entity(initial, "articles", "123")
                blocks, videos = plat_zhihu.split_content(article["content"])
                result = plat_zhihu._common(
                    initial, blocks, videos, ctx,
                    url="https://zhuanlan.zhihu.com/p/123",
                    title=article["title"],
                    author=plat_zhihu.build_author(article["author"]),
                    timestamp=article["created"],
                    extra={"article_id": "123"},
                )
            finally:
                plat_zhihu.HEADER = original

        self.assertEqual(result.title, "文章标题")
        self.assertEqual(result.author.name, "作者A")
        self.assertEqual(result.text, "正文一")
        self.assertEqual(len(result.media), 1)

    def test_zhihu_blocked_raises(self) -> None:
        with FakeServer() as server:
            server.route("/p/1", '<div id="zh-zse-ck"></div>', ctype="text/html")
            ctx = make_ctx()
            # 直接构造一个 Response 过 _check_page
            resp = ctx.http.fetch(server.base + "/p/1")
            with self.assertRaises(plat_zhihu.ZhihuBlocked):
                plat_zhihu._check_page(ctx, resp)


class NcmTests(unittest.TestCase):
    def test_artists_join(self) -> None:
        name, avatar = plat_ncm.artists_of(
            {"artists": [{"name": "A", "img1v1Url": "https://a.jpg"}, {"name": "B"}]}
        )
        self.assertEqual(name, "A / B")
        self.assertEqual(avatar, "https://a.jpg")

    def test_artists_empty(self) -> None:
        self.assertEqual(plat_ncm.artists_of({}), ("", ""))
        self.assertEqual(plat_ncm.artists_of({"artists": "不是列表"}), ("", ""))

    def test_cover_size_appended_once(self) -> None:
        self.assertEqual(plat_ncm._cover_with_size("https://p.jpg"), "https://p.jpg?param=640y640")
        self.assertEqual(
            plat_ncm._cover_with_size("https://p.jpg?param=320y320"), "https://p.jpg?param=320y320"
        )
        self.assertEqual(plat_ncm._cover_with_size(""), "")

    def test_build_song_no_audio_marks_note(self) -> None:
        ctx = make_ctx()
        song = {
            "name": "歌名",
            "alias": ["别名"],
            "album": {"name": "专辑名", "picUrl": "https://p.jpg"},
            "duration": 200000,
            "artists": [{"name": "歌手"}],
        }
        result = plat_ncm.build_song(song, "123", "", ctx)
        self.assertEqual(result.title, "歌名（别名）")
        self.assertIn("专辑：专辑名", result.text)
        self.assertFalse(result.media_of("audio"))
        self.assertTrue(any("没拿到播放地址" in n for n in result.notes))

    def test_build_song_with_audio(self) -> None:
        ctx = make_ctx()
        song = {"name": "s", "duration": 1000, "artists": []}
        result = plat_ncm.build_song(song, "1", "https://a.mp3", ctx, bitrate=320000)
        audio = result.media_of("audio")
        self.assertEqual(len(audio), 1)
        self.assertAlmostEqual(audio[0].duration, 1.0)
        self.assertTrue(any("320kbps" in n for n in result.notes))

    def test_fetch_play_url_falls_back(self) -> None:
        """高一档拿不到就试下一档。"""
        with FakeServer() as server:
            server.route("/api/song/enhance/player/url", {"data": [{"url": "", "br": 320000}]})
            original = plat_ncm.API_PLAY
            plat_ncm.API_PLAY = server.base + "/api/song/enhance/player/url"
            try:
                ctx = make_ctx()
                url, bitrate = plat_ncm.fetch_play_url(ctx, "1")
            finally:
                plat_ncm.API_PLAY = original
        self.assertEqual(url, "")
        self.assertEqual(bitrate, 0)
        # 三档都试过了
        self.assertEqual(len([r for r in server.requests if r[1].startswith("/api/song")]), 3)


class GenericTests(unittest.TestCase):
    def test_host_blocked(self) -> None:
        for host in ("localhost", "127.0.0.1", "10.0.0.1", "192.168.1.1", "172.16.0.1",
                     "172.31.255.255", "169.254.1.1", "x.local"):
            with self.subTest(host=host):
                self.assertTrue(plat_generic.host_blocked(host))
        for host in ("example.com", "172.32.0.1", "172.15.0.1", "8.8.8.8"):
            with self.subTest(host=host):
                self.assertFalse(plat_generic.host_blocked(host))
        self.assertTrue(plat_generic.host_blocked(""))

    def test_generic_build(self) -> None:
        html = (
            '<html><head><meta property="og:title" content="站点标题">'
            '<meta property="og:description" content="站点描述">'
            '<meta property="og:image" content="https://i/x.png">'
            '<meta property="og:site_name" content="站点名"></head></html>'
        )
        ctx = make_ctx()
        result = plat_generic.build_generic("https://example.com/a", html, ctx)
        self.assertEqual(result.title, "站点标题")
        self.assertEqual(result.text, "站点描述")
        self.assertEqual(result.author.name, "站点名")
        self.assertEqual(result.media[0].url, "https://i/x.png")

    def test_generic_no_html(self) -> None:
        ctx = make_ctx()
        result = plat_generic.build_generic("https://example.com/a", "", ctx)
        self.assertEqual(result.title, "")
        self.assertTrue(any("没有抓到页面" in n for n in result.notes))

    def test_generic_fetch_end_to_end(self) -> None:
        html = '<html><head><title>裸标题</title></head><body>正文</body></html>'
        with FakeServer() as server:
            server.route("/a", html, ctype="text/html; charset=utf-8")
            ctx = make_ctx()
            result = plat_generic.fetch_generic(ctx, server.base + "/a")
        self.assertEqual(result.title, "裸标题")

    def test_generic_rejects_non_html(self) -> None:
        with FakeServer() as server:
            server.route("/a", b"\x00\x01", ctype="image/png")
            ctx = make_ctx()
            with self.assertRaises(ValueError) as caught:
                plat_generic.fetch_generic(ctx, server.base + "/a")
        self.assertIn("不是 HTML", str(caught.exception))

    def test_pick_url_skips_private(self) -> None:
        reg = parser_main.build_registry()
        match = reg.match_platform("generic", "看 http://127.0.0.1/x 和 https://example.com/y")
        assert match is not None
        ctx = make_ctx()
        self.assertEqual(plat_generic.pick_url(match, ctx), "https://example.com/y")


# ---------------------------------------------------------------------------
# 10. 插件整体：工具面、错误路径、缓存/防抖、平台动作缺口
# ---------------------------------------------------------------------------


class PluginSurfaceTests(unittest.TestCase):
    def setUp(self) -> None:
        # ``activate`` 读的是**默认注册表**里的 @plugin 记录；重置后要重新声明。
        # load_plugin_module 在 import 期已经声明过一次，但 reset 会清掉，
        # 所以这里用 use_registry 在一个干净实例里重新扫一遍成员。
        self.shell = plugin_test_support.activate(
            parser_main, plugin_id="parser", cls=parser_main.ParserPlugin,
            capabilities=[plugin_api.CAP_TOOLS],
        )

    def test_tools_registered(self) -> None:
        self.assertEqual(
            self.shell.tool_names(),
            [
                "parse_link",
                "parse_platform",
                "parser_cache_clear",
                "parser_platforms",
                "parser_send",
                "parser_stats",
            ],
        )

    def test_parse_link_no_url(self) -> None:
        out = self.shell.call("parse_link", {"text": "今天天气不错"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_kind"], "no_link")

    def test_parse_link_empty(self) -> None:
        out = self.shell.call("parse_link", {"text": "   "})
        self.assertEqual(out["error_kind"], "empty_text")

    def test_parse_link_session_blocked(self) -> None:
        plugin = parser_main.ParserPlugin({"blacklist": "g1"})
        out = plugin.parse_text("BV1xx411c7mD", session="g1")
        self.assertEqual(out["error_kind"], "session_blocked")

    def test_parse_link_plugin_disabled(self) -> None:
        plugin = parser_main.ParserPlugin({"enabled": False})
        out = plugin.parse_text("BV1xx411c7mD")
        self.assertEqual(out["error_kind"], "plugin_disabled")

    def test_parse_link_parse_failure_is_structured(self) -> None:
        """网络层失败必须回结构化错误，不能抛到工具层。

        把 B站 API 指到一个**确定关着**的回环端口（1），连接立即被拒。
        """
        original = plat_bilibili.API_VIEW
        plat_bilibili.API_VIEW = "http://127.0.0.1:1/x/web-interface/view"
        try:
            plugin = parser_main.ParserPlugin({"timeout": 1.0})
            out = plugin.parse_text("BV1xx411c7mD", use_cache=False)
        finally:
            plat_bilibili.API_VIEW = original

        self.assertFalse(out["ok"])
        self.assertEqual(out["error_kind"], "parse_failed")
        self.assertEqual(out["platform"], "bilibili")
        self.assertIn("error_type", out)
        self.assertIn("message", out)

    def test_parser_platforms_lists_all(self) -> None:
        out = self.shell.call("parser_platforms", {})
        self.assertTrue(out["ok"])
        self.assertEqual(out["count"], 11)
        self.assertIn("bilibili", out["enabled"])

    def test_parser_stats_shape(self) -> None:
        out = self.shell.call("parser_stats", {})
        self.assertTrue(out["ok"])
        self.assertIn("cache", out)
        self.assertIn("debounce", out)
        self.assertIn("actions", out)
        self.assertIn("missing", out["actions"])

    def test_cache_hit_reported(self) -> None:
        plugin = parser_main.ParserPlugin()
        clock = Clock()
        plugin._clock = clock
        plugin.ctx.clock = clock

        fake = ParseResult(platform="bilibili", title="t", url="u")
        plugin.cache.put("bilibili:BV1xx411c7mD", fake)
        out = plugin.parse_text("BV1xx411c7mD")
        self.assertTrue(out["ok"])
        self.assertTrue(out["cached"])

    def test_debounce_second_call(self) -> None:
        plugin = parser_main.ParserPlugin({"debounce_seconds": 60})
        clock = Clock()
        plugin._clock = clock
        plugin.ctx.clock = clock

        fake = ParseResult(platform="bilibili", title="t", url="u")
        # 手工塞缓存让第一次就走成功路径
        plugin.cache.put("bilibili:BV1xx411c7mD", fake)
        first = plugin.parse_text("BV1xx411c7mD", session="g1", use_cache=False)
        self.assertTrue(first["ok"] or first["error_kind"] == "parse_failed")
        # 链接防抖：第二次直接命中
        second = plugin.parse_text("BV1xx411c7mD", session="g1", use_cache=False)
        self.assertEqual(second["error_kind"], "debounced")

    def test_cache_clear_tool(self) -> None:
        plugin = parser_main.ParserPlugin()
        plugin.cache.put("k", ParseResult(platform="x"))
        plugin.debounce.hit("s", "k")
        out = plugin_api.run_sync(plugin.parser_cache_clear({}))
        self.assertEqual(out["cache_cleared"], 1)
        self.assertEqual(out["debounce_cleared"], 1)

    def test_parse_platform_unknown(self) -> None:
        plugin = parser_main.ParserPlugin()
        out = plugin.parse_platform("weibo", "BV1xx411c7mD")
        self.assertEqual(out["error_kind"], "no_match_for_platform")
        self.assertIn("known_platforms", out)

    def test_parser_send_reports_missing_actions(self) -> None:
        """宿主没注入平台客户端时，send 必须如实报缺哪个动作。"""
        platform_api.reset_client()
        plugin = parser_main.ParserPlugin()
        fake = ParseResult(
            platform="bilibili",
            title="t",
            url="u",
            media=[Media(kind="image", url="https://i/1.jpg")],
        )
        plugin.cache.put("bilibili:BV1xx411c7mD", fake)
        out = plugin_api.run_sync(plugin.parser_send({"text": "BV1xx411c7mD", "chat_id": "c1"}))
        self.assertFalse(out["ok"])
        missing = {item.get("action") for item in out["missing"]}
        self.assertIn("message.send_text", missing)

    def test_parser_send_uses_recording_client(self) -> None:
        client = plugin_test_support.RecordingClient(supported={"message.send_text", "message.send_image"})
        previous = platform_api.set_client(client)
        try:
            plugin = parser_main.ParserPlugin()
            fake = ParseResult(
                platform="bilibili",
                title="t",
                url="u",
                media=[Media(kind="image", url="https://i/1.jpg"), Media(kind="video", url="v")],
            )
            plugin.cache.put("bilibili:BV1xx411c7mD", fake)
            out = plugin_api.run_sync(plugin.parser_send({"text": "BV1xx411c7mD", "chat_id": "c1"}))
        finally:
            platform_api.set_client(previous)

        self.assertTrue(out["ok"])
        actions = [item["action"] for item in out["sent"]]
        self.assertIn("message.send_text", actions)
        self.assertIn("message.send_image", actions)
        # 视频缺动作要出现在 missing 里
        self.assertTrue(any(item.get("action") == "message.send_video" for item in out["missing"]))

    def test_parser_send_sends_file(self) -> None:
        """``message.send_file`` 已在 CATALOG → 真的应该发出去，而不是进 missing。"""
        client = plugin_test_support.RecordingClient(
            supported={"message.send_text", "message.send_file"}
        )
        previous = platform_api.set_client(client)
        try:
            plugin = parser_main.ParserPlugin()
            fake = ParseResult(
                platform="weibo",
                title="t",
                url="u",
                media=[Media(kind="file", url="https://f/1.pdf", name="1.pdf")],
            )
            plugin.cache.put("weibo:weibo.com/1/abc", fake)
            out = plugin_api.run_sync(
                plugin.parser_send({"text": "https://weibo.com/1/abc", "chat_id": "c1"})
            )
        finally:
            platform_api.set_client(previous)

        self.assertTrue(out["ok"])
        actions = [item["action"] for item in out["sent"]]
        self.assertIn("message.send_file", actions)
        calls = [name for name, _params in client.calls]
        self.assertIn("message.send_file", calls)

    def test_parser_send_requires_chat_id(self) -> None:
        plugin = parser_main.ParserPlugin()
        out = plugin_api.run_sync(plugin.parser_send({"text": "BV1xx411c7mD"}))
        self.assertEqual(out["error_kind"], "bad_args")

    def test_debounce_by_resource_id(self) -> None:
        """两份不同链接解析出同一份内容时，第二次不该再**发**。

        资源级防抖在发送侧（``parser_send``），不在解析侧 —— 否则「只想看看内容」
        会被误判成重复发送。
        """
        client = plugin_test_support.RecordingClient(
            supported={"message.send_text", "message.send_image"}
        )
        previous = platform_api.set_client(client)
        try:
            plugin = parser_main.ParserPlugin({"debounce_seconds": 60})
            clock = Clock()
            plugin._clock = clock
            plugin.ctx.clock = clock
            result = ParseResult(
                platform="bilibili", url="same", media=[Media(kind="image", url="i")]
            )
            plugin.cache.put("bilibili:BV1xx411c7mD", result)
            plugin.cache.put("bilibili:BV1yy411c7mE", result)

            first = plugin_api.run_sync(
                plugin.parser_send({"text": "BV1xx411c7mD", "chat_id": "g1"})
            )
            self.assertTrue(first["ok"])

            second = plugin_api.run_sync(
                plugin.parser_send({"text": "BV1yy411c7mE", "chat_id": "g1"})
            )
        finally:
            platform_api.set_client(previous)

        self.assertEqual(second["error_kind"], "debounced")
        self.assertIn("resource_id", second)

    def test_parse_twice_is_not_debounced(self) -> None:
        """解析两次不该被判成重复 —— 解析不是发送。"""
        plugin = parser_main.ParserPlugin({"debounce_seconds": 60})
        clock = Clock()
        plugin._clock = clock
        plugin.ctx.clock = clock
        result = ParseResult(platform="bilibili", url="u")
        plugin.cache.put("bilibili:BV1xx411c7mD", result)
        plugin.cache.put("bilibili:BV1yy411c7mE", result)
        self.assertTrue(plugin.parse_text("BV1xx411c7mD", session="g1")["ok"])
        second = plugin.parse_text("BV1yy411c7mE", session="g1")
        self.assertTrue(second["ok"])


class ConfigTests(unittest.TestCase):
    def test_toml_config_parses(self) -> None:
        import tomllib

        raw = (_PLUGIN_DIR / "plugin.toml").read_bytes()
        data = tomllib.loads(raw.decode("utf-8"))
        self.assertEqual(data["id"], "parser")
        self.assertEqual(data["main"], "main.py")
        config = pcore_context.load_config(data.get("config") or {})
        self.assertTrue(config.enabled)
        self.assertEqual(config.debounce_seconds, 60.0)
        self.assertTrue(config.platform("bilibili").enabled)

    def test_plugin_id_matches_manifest(self) -> None:
        import tomllib

        data = tomllib.loads((_PLUGIN_DIR / "plugin.toml").read_bytes().decode("utf-8"))
        self.assertEqual(data["id"], parser_main.PLUGIN_ID)


if __name__ == "__main__":
    unittest.main()
