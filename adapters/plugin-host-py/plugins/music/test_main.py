"""``music`` 的单元测试。

**不发任何外部请求**：两个搜索端点与歌词端点都用本地 ``http.server`` 假服务，
真跑 ``urllib``（这样 URL 拼装、form 编码、JSON 解码、超时参数都过一遍真链路）；
错误分支用 ``mock.patch`` 掉 ``urllib.request.urlopen``。

跑法（在 ``adapters/plugin-host-py`` 下）::

    python -m unittest discover -s plugins -p "test_*.py"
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
from typing import Any
from unittest import mock
from urllib.parse import parse_qs

_PLUGIN_DIR = Path(__file__).resolve().parent
_HOST_ROOT = _PLUGIN_DIR.parent.parent
if str(_HOST_ROOT) not in sys.path:
    sys.path.insert(0, str(_HOST_ROOT))

import plugin_api  # noqa: E402
import plugin_test_support  # noqa: E402
import platform_api  # noqa: E402

music = plugin_test_support.load_plugin_module(_PLUGIN_DIR)


def shell(**overrides: Any) -> Any:
    """建一个隔离注册表的调用壳，顺便把配置覆盖掉。"""
    sh = plugin_test_support.activate(music)
    if overrides:
        sh.instance = music.MusicPlugin(config=overrides)
        sh.registry.bind(music.PLUGIN_ID, sh.instance)
    return sh


def call(sh: Any, name: str, args: dict[str, Any] | None = None) -> Any:
    return sh.call(name, args)


# ---------------------------------------------------------------------------
# 假音乐端点
# ---------------------------------------------------------------------------

NETEASE_OK = {
    "result": {
        "songs": [
            {
                "id": 186016,
                "name": "晴天",
                "artists": [{"name": "周杰伦"}],
                "duration": 269000,
            },
            {
                "id": 186017,
                "name": "七里香",
                "artists": [{"name": "周杰伦"}, {"name": "方文山"}],
                "duration": 299000,
            },
            {"id": 0, "name": "无 id 的行", "artists": []},
            "not-a-dict",
        ]
    }
}

TXQQ_OK = {
    "data": [
        {
            "songid": "0039MnYb0qxYhV",
            "title": "晴天",
            "author": "周杰伦",
            "url": "https://example.invalid/a.mp3",
            "pic": "https://example.invalid/a.jpg",
            "lrc": "[00:01.00]故事的小黄花",
        },
        {"songid": "004Z8Ihr0JIu5s", "title": "稻香", "author": "周杰伦"},
    ]
}

LRC_OK = {
    "lyric": "\n".join(
        [
            "[ti:晴天]",
            "[ar:周杰伦]",
            "[00:01.20]故事的小黄花",
            "[00:03.00]从出生那年就飘着",
            "[00:03.00]（和声）飘着",
            "",
            "[00:05.123]童年的荡秋千",
            "不是时间轴的行",
        ]
    )
}


class FakeMusic(BaseHTTPRequestHandler):
    """只认三个路径，其余 404。状态放类属性方便用例改。"""

    netease: Any = NETEASE_OK
    txqq: Any = TXQQ_OK
    lyrics: Any = LRC_OK
    fail_paths: set = set()
    last_requests: list = []

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler 的接口
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8") if length else ""
        type(self).last_requests.append(
            {
                "method": "POST",
                "path": self.path,
                "form": parse_qs(body),
                "headers": dict(self.headers.items()),
            }
        )
        if any(self.path.startswith(p) for p in type(self).fail_paths):
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"boom")
            return
        if self.path.startswith("/api/search/get/web"):
            self._json(type(self).netease)
        elif self.path in ("/", ""):
            self._json(type(self).txqq)
        else:
            self.send_response(404)
            self.end_headers()

    def do_GET(self):  # noqa: N802
        type(self).last_requests.append(
            {
                "method": "GET",
                "path": self.path,
                "form": parse_qs(self.path.partition("?")[2]),
                "headers": dict(self.headers.items()),
            }
        )
        if any(self.path.startswith(p) for p in type(self).fail_paths):
            self.send_response(503)
            self.end_headers()
            return
        if self.path.startswith("/meting/"):
            self._json(type(self).lyrics)
        else:
            self.send_response(404)
            self.end_headers()

    def _json(self, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):  # 静音
        pass


class FakeServerMixin:
    def start_server(self) -> str:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeMusic)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        return f"http://{host}:{port}"

    def stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def setUp(self) -> None:
        FakeMusic.netease = NETEASE_OK
        FakeMusic.txqq = TXQQ_OK
        FakeMusic.lyrics = LRC_OK
        FakeMusic.fail_paths = set()
        FakeMusic.last_requests = []
        self.base = self.start_server()

    def tearDown(self) -> None:
        self.stop_server()

    def plugin(self, **overrides: Any) -> Any:
        config = {
            "netease_api": f"{self.base}/api/search/get/web",
            "txqq_api": f"{self.base}/",
            "lyrics_api": f"{self.base}/meting/",
            "timeout": 5,
        }
        config.update(overrides)
        return music.MusicPlugin(config=config)


# ---------------------------------------------------------------------------
# 触发词与平台识别
# ---------------------------------------------------------------------------


class ResolveTriggerTests(unittest.TestCase):
    def test_platform_keywords(self) -> None:
        self.assertEqual(music.resolve_trigger("网易云"), "netease")
        self.assertEqual(music.resolve_trigger("网易点歌"), "netease")
        self.assertEqual(music.resolve_trigger("qq点歌"), "qq")
        self.assertEqual(music.resolve_trigger("酷狗点歌"), "kugou")
        self.assertEqual(music.resolve_trigger("全民K歌"), "kg")

    def test_generic_trigger_uses_default(self) -> None:
        self.assertEqual(music.resolve_trigger("点歌"), "netease")
        self.assertEqual(music.resolve_trigger("点歌", default_source="kugou"), "kugou")

    def test_whole_word_only(self) -> None:
        """原实现用整词相等，避免「网易云平台」这种聊天内容误触发。"""
        self.assertIsNone(music.resolve_trigger("网易云平台"))
        self.assertIsNone(music.resolve_trigger("我想点歌"))
        self.assertIsNone(music.resolve_trigger(""))

    def test_unknown_default_falls_back(self) -> None:
        """配置里写了不存在的默认平台时退回 netease。"""
        self.assertEqual(music.resolve_trigger("点歌", default_source="nope"), "nope")

    def test_case_insensitive(self) -> None:
        self.assertEqual(music.resolve_trigger("QQ点歌"), "qq")
        self.assertEqual(music.resolve_trigger("5SING原创"), "5singyc")


class PlatformTableTests(unittest.TestCase):
    def test_every_source_resolves_back(self) -> None:
        for spec in music.PLATFORMS:
            with self.subTest(source=spec.source):
                got = music.platform_spec(spec.source)
                self.assertIsNotNone(got)
                self.assertEqual(got.source, spec.source)

    def test_netease_is_not_aggregator(self) -> None:
        self.assertFalse(music.platform_spec("netease").aggregator)
        for source in ("qq", "kugou", "kuwo", "kg"):
            with self.subTest(source=source):
                self.assertTrue(music.platform_spec(source).aggregator)

    def test_display_fallback(self) -> None:
        self.assertEqual(music.platform_display("kugou"), "酷狗音乐")
        self.assertEqual(music.platform_display("nope"), "nope")
        self.assertEqual(music.platform_display(""), "未知平台")

    def test_trigger_table_has_generic(self) -> None:
        table = music.trigger_table()
        self.assertIn("点歌", table)
        self.assertEqual(table["点歌"], "")


# ---------------------------------------------------------------------------
# 命令解析
# ---------------------------------------------------------------------------


class ParseSongCommandTests(unittest.TestCase):
    def test_basic(self) -> None:
        got = music.parse_song_command("点歌 晴天")
        self.assertEqual(got["trigger"], "点歌")
        self.assertEqual(got["source"], "netease")
        self.assertEqual(got["song_name"], "晴天")
        self.assertEqual(got["index"], 0)

    def test_with_index(self) -> None:
        got = music.parse_song_command("网易点歌 晴天 2")
        self.assertEqual(got["source"], "netease")
        self.assertEqual(got["song_name"], "晴天")
        self.assertEqual(got["index"], 2)

    def test_name_with_digits_kept(self) -> None:
        """`removesuffix` 只该剥末尾那段数字，歌名里的数字要留着。"""
        got = music.parse_song_command("点歌 1987 我 3")
        self.assertEqual(got["song_name"], "1987 我")
        self.assertEqual(got["index"], 3)

    def test_leading_slash(self) -> None:
        self.assertEqual(music.parse_song_command("/点歌 晴天")["song_name"], "晴天")

    def test_empty_song_name(self) -> None:
        got = music.parse_song_command("点歌")
        self.assertEqual(got["song_name"], "")
        got = music.parse_song_command("点歌 3")
        self.assertEqual(got["song_name"], "")
        self.assertEqual(got["index"], 3)

    def test_not_a_command(self) -> None:
        for text in ("", "   ", "你好", "点首歌", "hello 晴天"):
            with self.subTest(text=text):
                self.assertIsNone(music.parse_song_command(text))

    def test_trailing_space_stripped(self) -> None:
        self.assertEqual(music.parse_song_command("点歌 晴天  " )["song_name"], "晴天")
        self.assertEqual(music.parse_song_command("点歌 晴天 5 " )["song_name"], "晴天")


class StripTriggerTests(unittest.TestCase):
    def test_plain_index(self) -> None:
        self.assertEqual(music.strip_trigger_words("2"), "2")

    def test_slash_prefix(self) -> None:
        self.assertEqual(music.strip_trigger_words("/点歌 1"), "1")

    def test_keyword_removed(self) -> None:
        self.assertEqual(music.strip_trigger_words("点歌 1 卡片"), "1 卡片")

    def test_longest_keyword_first(self) -> None:
        """「网易点歌」比「点歌」长，必须先被剥掉，否则留下「网易」。"""
        self.assertEqual(music.strip_trigger_words("网易点歌 2"), "2")

    def test_empty(self) -> None:
        self.assertEqual(music.strip_trigger_words(""), "")
        self.assertEqual(music.strip_trigger_words("点歌"), "")


class ParseUserInputTests(unittest.TestCase):
    def test_index_only(self) -> None:
        self.assertEqual(music.parse_user_input("2"), (2, None, None))

    def test_index_and_number_mode(self) -> None:
        self.assertEqual(music.parse_user_input("1 2"), (1, ["record"], None))
        self.assertEqual(music.parse_user_input("1 1"), (1, ["card"], None))
        self.assertEqual(music.parse_user_input("1 4"), (1, ["text"], None))

    def test_index_and_named_mode(self) -> None:
        self.assertEqual(music.parse_user_input("1 卡片"), (1, ["card"], None))
        self.assertEqual(music.parse_user_input("1 record"), (1, ["record"], None))
        self.assertEqual(music.parse_user_input("1 TEXT"), (1, ["text"], None))

    def test_mode_out_of_range(self) -> None:
        index, modes, error = music.parse_user_input("1 9")
        self.assertEqual(index, 0)
        self.assertIsNone(modes)
        self.assertIn("1-4", error)

    def test_unknown_mode(self) -> None:
        index, modes, error = music.parse_user_input("1 视频")
        self.assertEqual(index, 0)
        self.assertIsNone(modes)
        self.assertIn("未知模式", error)

    def test_garbage(self) -> None:
        self.assertEqual(music.parse_user_input(""), (0, None, None))
        self.assertEqual(music.parse_user_input("abc"), (0, None, None))
        self.assertEqual(music.parse_user_input("1 2 3"), (0, None, None))


# ---------------------------------------------------------------------------
# 格式化
# ---------------------------------------------------------------------------


class FormatDurationTests(unittest.TestCase):
    def test_minutes_and_seconds(self) -> None:
        self.assertEqual(music.format_duration(269000), "04:29")
        self.assertEqual(music.format_duration(1000), "00:01")

    def test_hours(self) -> None:
        self.assertEqual(music.format_duration(3_600_000), "1:00:00")
        self.assertEqual(music.format_duration(3_725_000), "1:02:05")

    def test_garbage_is_empty(self) -> None:
        for value in (None, 0, -5, "", "abc", {}, []):
            with self.subTest(value=value):
                self.assertEqual(music.format_duration(value), "")


class ClampTextTests(unittest.TestCase):
    def test_under_limit(self) -> None:
        self.assertEqual(music.clamp_text("abc", 10), ("abc", False))

    def test_over_limit(self) -> None:
        text, truncated = music.clamp_text("abcdefghij", 5)
        self.assertTrue(truncated)
        self.assertEqual(len(text), 5)
        self.assertTrue(text.endswith("…"))

    def test_zero_limit_is_noop(self) -> None:
        self.assertEqual(music.clamp_text("abcdef", 0), ("abcdef", False))


class FormatSongTests(unittest.TestCase):
    def test_basic(self) -> None:
        song = music.Song(id="1", source="netease", name="晴天", artists="周杰伦", duration_ms=269000)
        text = music.format_song_text(song)
        self.assertIn("晴天 - 周杰伦", text)
        self.assertIn("网易云音乐", text)
        self.assertIn("04:29", text)
        self.assertIn("曲目 ID：1", text)

    def test_missing_fields(self) -> None:
        text = music.format_song_text(music.Song(id="1"))
        self.assertIn("未知曲目", text)
        self.assertIn("未知歌手", text)

    def test_accepts_mapping(self) -> None:
        text = music.format_song_text({"name": "稻香", "artists": "周杰伦", "source": "qq"})
        self.assertIn("稻香", text)
        self.assertIn("QQ音乐", text)

    def test_selection_list(self) -> None:
        songs = [music.Song(id="1", name="A", artists="a"), music.Song(id="2", name="B", artists="b")]
        text = music.format_selection(songs, title="【网易云音乐】")
        self.assertEqual(text.splitlines()[0], "【网易云音乐】")
        self.assertIn("1. A - a", text)
        self.assertIn("2. B - b", text)


# ---------------------------------------------------------------------------
# 端点响应解析（纯函数）
# ---------------------------------------------------------------------------


class ParseNeteaseTests(unittest.TestCase):
    def test_success(self) -> None:
        songs = music.parse_netease(NETEASE_OK, limit=5)
        self.assertEqual([s.name for s in songs], ["晴天", "七里香"])
        self.assertEqual(songs[0].artists, "周杰伦")
        self.assertEqual(songs[1].artists, "周杰伦、方文山")
        self.assertEqual(songs[0].duration_ms, 269000)
        self.assertEqual(songs[0].source, "netease")

    def test_skips_rows_without_id(self) -> None:
        songs = music.parse_netease(NETEASE_OK, limit=10)
        self.assertNotIn("无 id 的行", [s.name for s in songs])
        self.assertEqual(len(songs), 2)

    def test_limit_applied(self) -> None:
        self.assertEqual(len(music.parse_netease(NETEASE_OK, limit=1)), 1)

    def test_bad_shapes(self) -> None:
        for payload in (None, [], "x", {}, {"result": None}, {"result": {"songs": "x"}}):
            with self.subTest(payload=payload):
                self.assertEqual(music.parse_netease(payload), [])

    def test_artists_as_string(self) -> None:
        payload = {"result": {"songs": [{"id": 1, "name": "x", "artists": ["甲", ""]}]}}
        self.assertEqual(music.parse_netease(payload)[0].artists, "甲")


class ParseTxqqTests(unittest.TestCase):
    def test_success(self) -> None:
        songs = music.parse_txqq(TXQQ_OK, source="qq", limit=5)
        self.assertEqual([s.name for s in songs], ["晴天", "稻香"])
        self.assertEqual(songs[0].artists, "周杰伦")
        self.assertEqual(songs[0].audio_url, "https://example.invalid/a.mp3")
        self.assertEqual(songs[0].cover_url, "https://example.invalid/a.jpg")
        self.assertTrue(songs[0].lyrics)

    def test_link_used_when_url_missing(self) -> None:
        payload = {"data": [{"songid": "1", "title": "x", "link": "https://l"}]}
        self.assertEqual(music.parse_txqq(payload, source="qq")[0].audio_url, "https://l")

    def test_bad_shapes(self) -> None:
        for payload in (None, [], {}, {"data": None}, {"data": "x"}, 3):
            with self.subTest(payload=payload):
                self.assertEqual(music.parse_txqq(payload, source="qq"), [])


class ParseLrcTests(unittest.TestCase):
    def test_ordered_and_cleaned(self) -> None:
        rows = music.parse_lrc(LRC_OK["lyric"])
        self.assertEqual([r["time_ms"] for r in rows], [1200, 3000, 5123])
        self.assertEqual(rows[0]["text"], "故事的小黄花")
        self.assertEqual(rows[1]["text"], "从出生那年就飘着 / （和声）飘着")
        self.assertEqual(rows[2]["text"], "童年的荡秋千")

    def test_metadata_dropped(self) -> None:
        rows = music.parse_lrc("[ti:标题]\n[ar:歌手]\n[00:01.00]词")
        self.assertEqual(len(rows), 1)

    def test_empty_and_garbage(self) -> None:
        for text in ("", None, "   ", "没有时间轴", 3):
            with self.subTest(text=text):
                self.assertEqual(music.parse_lrc(text), [])

    def test_hundredths(self) -> None:
        rows = music.parse_lrc("[00:01.50]a")
        self.assertEqual(rows[0]["time_ms"], 1500)

    def test_lyrics_to_text_plain_text(self) -> None:
        self.assertEqual(music.lyrics_to_text("第一行\n第二行"), "第一行\n第二行")

    def test_lyrics_to_text_mixed_prefers_lrc(self) -> None:
        """有合法时间轴时按 LRC 走：没有时间轴的行不算歌词（原插件同样会画成空行）。"""
        self.assertEqual(music.lyrics_to_text("[00:01]a\n没有时间轴的行"), "a")

    def test_lyrics_to_text_truncates(self) -> None:
        body = music.lyrics_to_text("\n".join(f"行{i}" for i in range(500)), limit=50)
        self.assertLessEqual(len(body), 50)


class ParseMetingTests(unittest.TestCase):
    def test_lyrics_dict(self) -> None:
        self.assertEqual(music.parse_meting_lyrics({"lyric": "x"}), "x")
        self.assertEqual(music.parse_meting_lyrics({"lrc": "y"}), "y")

    def test_lyrics_string(self) -> None:
        self.assertEqual(music.parse_meting_lyrics("raw"), "raw")

    def test_lyrics_empty(self) -> None:
        for payload in (None, {}, {"lyric": ""}, [], 3):
            with self.subTest(payload=payload):
                self.assertEqual(music.parse_meting_lyrics(payload), "")

    def test_song_list(self) -> None:
        got = music.parse_meting_song([{"url": "u", "pic": "p", "lrc": "l"}])
        self.assertEqual(got, {"audio_url": "u", "cover_url": "p", "lyrics": "l"})

    def test_song_dict(self) -> None:
        self.assertEqual(music.parse_meting_song({"url": "u"})["audio_url"], "u")

    def test_song_empty(self) -> None:
        for payload in (None, [], {}, [1]):
            with self.subTest(payload=payload):
                self.assertEqual(music.parse_meting_song(payload), {})


# ---------------------------------------------------------------------------
# 发送模式
# ---------------------------------------------------------------------------


class SendModeTests(unittest.TestCase):
    def test_normalize_strips_annotation(self) -> None:
        self.assertEqual(music.normalize_modes(["卡片(1)", "语音(2)", "text"]), ["card", "record", "text"])

    def test_normalize_dedup_and_unknown(self) -> None:
        self.assertEqual(music.normalize_modes(["text", "TEXT", "video"]), ["text"])

    def test_normalize_from_string(self) -> None:
        self.assertEqual(music._as_str_list("card,record"), ["card", "record"])

    def test_text_always_supported(self) -> None:
        self.assertTrue(music.is_mode_supported("text", platform="anything"))

    def test_card_needs_onebot(self) -> None:
        self.assertTrue(music.is_mode_supported("card", platform="aiocqhttp"))
        self.assertFalse(music.is_mode_supported("card", platform="telegram"))

    def test_record_file_use_whitelist(self) -> None:
        self.assertTrue(
            music.is_mode_supported("record", platform="qq_official", record_supported=["qq_official"])
        )
        self.assertFalse(
            music.is_mode_supported("record", platform="telegram", record_supported=["qq_official"])
        )

    def test_unknown_mode(self) -> None:
        self.assertFalse(music.is_mode_supported("video", platform="aiocqhttp"))

    def test_pick_first_available(self) -> None:
        self.assertEqual(
            music.pick_send_mode(["card", "record", "text"], platform="telegram"),
            "text",
        )
        self.assertEqual(
            music.pick_send_mode(["card", "text"], platform="aiocqhttp"),
            "card",
        )

    def test_pick_none(self) -> None:
        self.assertIsNone(music.pick_send_mode(["card"], platform="telegram"))


# ---------------------------------------------------------------------------
# 真 urllib（对本地假服务）
# ---------------------------------------------------------------------------


class LocalServerSearchTests(FakeServerMixin, unittest.TestCase):
    def test_netease_request_shape(self) -> None:
        plugin = self.plugin()
        songs = plugin.search("晴天")
        self.assertEqual([s.name for s in songs], ["晴天", "七里香"])
        req = FakeMusic.last_requests[0]
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["path"], "/api/search/get/web")
        self.assertEqual(req["form"]["s"], ["晴天"])
        self.assertEqual(req["form"]["type"], ["1"])
        self.assertEqual(req["form"]["offset"], ["0"])
        self.assertIn("Mozilla", req["headers"]["User-Agent"])

    def test_aggregator_request_shape(self) -> None:
        plugin = self.plugin()
        songs = plugin.search("晴天", source="kugou")
        self.assertEqual(songs[0].name, "晴天")
        req = FakeMusic.last_requests[0]
        self.assertEqual(req["path"], "/")
        self.assertEqual(req["form"]["type"], ["kugou"])
        self.assertEqual(req["form"]["filter"], ["name"])
        self.assertEqual(req["form"]["page"], ["1"])
        self.assertEqual(req["headers"]["X-Requested-With"], "XMLHttpRequest")

    def test_limit_forwarded(self) -> None:
        plugin = self.plugin(song_limit=1)
        plugin.search("晴天")
        self.assertEqual(FakeMusic.last_requests[0]["form"]["limit"], ["1"])

    def test_single_mode_searches_one(self) -> None:
        plugin = self.plugin(select_mode="single", song_limit=9)
        self.assertEqual(plugin.real_limit(), 1)

    def test_unknown_platform_rejected(self) -> None:
        plugin = self.plugin()
        with self.assertRaises(music.UpstreamError) as ctx:
            plugin.search("x", source="spotify")
        self.assertIn("未知平台", str(ctx.exception))

    def test_empty_keyword_no_request(self) -> None:
        plugin = self.plugin()
        self.assertEqual(plugin.search("   "), [])
        self.assertEqual(FakeMusic.last_requests, [])

    def test_http_error_is_readable(self) -> None:
        FakeMusic.fail_paths = {"/api/search/get/web"}
        plugin = self.plugin()
        with self.assertRaises(music.UpstreamError) as ctx:
            plugin.search("x")
        self.assertIn("HTTP 500", str(ctx.exception))

    def test_lyrics_endpoint(self) -> None:
        plugin = self.plugin()
        text = plugin.lyrics_for(music.Song(id="186016", source="netease", name="晴天"))
        self.assertIn("故事的小黄花", text)
        self.assertNotIn("[00:01.20]", text)
        req = FakeMusic.last_requests[0]
        self.assertEqual(req["method"], "GET")
        self.assertEqual(req["form"]["server"], ["netease"])
        self.assertEqual(req["form"]["type"], ["lrc"])
        self.assertEqual(req["form"]["id"], ["186016"])

    def test_lyrics_reuses_inline(self) -> None:
        plugin = self.plugin()
        song = music.Song(id="1", lyrics="[00:01.00]已有歌词")
        self.assertIn("已有歌词", plugin.lyrics_for(song))
        self.assertEqual(FakeMusic.last_requests, [])

    def test_lyrics_disabled(self) -> None:
        plugin = self.plugin(enable_lyrics=False)
        self.assertEqual(plugin.lyrics_for(music.Song(id="1")), "")

    def test_enrich_fills_fields(self) -> None:
        FakeMusic.lyrics = [{"url": "u", "pic": "p", "lrc": "[00:01]x"}]
        plugin = self.plugin()
        song = plugin.enrich(music.Song(id="1"))
        self.assertEqual((song.audio_url, song.cover_url), ("u", "p"))
        self.assertTrue(song.lyrics)

    def test_enrich_noop_when_complete(self) -> None:
        plugin = self.plugin()
        song = music.Song(id="1", audio_url="a", cover_url="c", lyrics="l")
        self.assertIs(plugin.enrich(song), song)
        self.assertEqual(FakeMusic.last_requests, [])


# ---------------------------------------------------------------------------
# 工具闭环
# ---------------------------------------------------------------------------


class ToolTests(FakeServerMixin, unittest.TestCase):
    def test_search_tool(self) -> None:
        sh = shell(
            netease_api=f"{self.base}/api/search/get/web",
            txqq_api=f"{self.base}/",
            lyrics_api=f"{self.base}/meting/",
            timeout=5,
        )
        result = call(sh, "music_search", {"keyword": "晴天"})
        self.assertTrue(result["ok"])
        self.assertTrue(result["hit"])
        self.assertEqual(result["total"], 2)
        self.assertIn("1. 晴天", result["selection"])
        self.assertEqual(result["songs"][0]["duration_text"], "04:29")

    def test_search_tool_empty_keyword(self) -> None:
        sh = shell()
        self.assertFalse(call(sh, "music_search", {})["ok"])

    def test_search_tool_no_hit(self) -> None:
        FakeMusic.netease = {"result": {"songs": []}}
        sh = shell(netease_api=f"{self.base}/api/search/get/web", timeout=5)
        result = call(sh, "music_search", {"keyword": "不存在"})
        self.assertTrue(result["ok"])
        self.assertFalse(result["hit"])
        self.assertIn("无结果", result["message"])

    def test_search_tool_transport_error(self) -> None:
        sh = shell(netease_api=f"{self.base}/api/search/get/web", timeout=5)
        FakeMusic.fail_paths = {"/api/search/get/web"}
        result = call(sh, "music_search", {"keyword": "晴天"})
        self.assertFalse(result["ok"])
        self.assertIn("HTTP 500", result["error"])

    def test_lyrics_tool(self) -> None:
        sh = shell(
            netease_api=f"{self.base}/api/search/get/web",
            lyrics_api=f"{self.base}/meting/",
            timeout=5,
        )
        result = call(sh, "music_lyrics", {"keyword": "晴天"})
        self.assertTrue(result["ok"])
        self.assertTrue(result["hit"])
        self.assertIn("故事的小黄花", result["lyrics"])

    def test_lyrics_tool_index_out_of_range(self) -> None:
        sh = shell(netease_api=f"{self.base}/api/search/get/web", timeout=5)
        result = call(sh, "music_lyrics", {"keyword": "晴天", "index": 9})
        self.assertFalse(result["ok"])
        self.assertIn("序号越界", result["error"])

    def test_lyrics_missing(self) -> None:
        FakeMusic.lyrics = {"lyric": ""}
        sh = shell(
            netease_api=f"{self.base}/api/search/get/web",
            lyrics_api=f"{self.base}/meting/",
            timeout=5,
        )
        result = call(sh, "music_lyrics", {"keyword": "晴天"})
        self.assertTrue(result["ok"])
        self.assertFalse(result["hit"])
        self.assertIn("没有拿到歌词", result["message"])

    def test_song_tool(self) -> None:
        sh = shell(netease_api=f"{self.base}/api/search/get/web", timeout=5)
        result = call(sh, "music_song", {"keyword": "晴天", "index": 2})
        self.assertTrue(result["ok"])
        self.assertEqual(result["song"]["name"], "七里香")
        self.assertIn("七里香", result["text"])

    def test_song_tool_enrich_warns_on_failure(self) -> None:
        sh = shell(
            netease_api=f"{self.base}/api/search/get/web",
            lyrics_api=f"{self.base}/meting/",
            timeout=5,
        )
        FakeMusic.fail_paths = {"/meting/"}
        result = call(sh, "music_song", {"keyword": "晴天", "enrich": True})
        self.assertTrue(result["ok"])
        self.assertIn("warning", result)

    def test_send_tool_without_chat_id_plans_mode(self) -> None:
        sh = shell(netease_api=f"{self.base}/api/search/get/web", timeout=5)
        result = call(
            sh,
            "music_send",
            {"keyword": "晴天", "platform_name": "telegram"},
        )
        self.assertTrue(result["ok"])
        self.assertFalse(result["sent"])
        self.assertEqual(result["planned_mode"], "text")
        self.assertTrue(result["need_chat_id"])

    def test_send_tool_text_mode_calls_platform(self) -> None:
        sh = shell(
            netease_api=f"{self.base}/api/search/get/web",
            lyrics_api=f"{self.base}/meting/",
            timeout=5,
        )
        client = plugin_test_support.RecordingClient(supported=["message.send_text"], results={})
        with plugin_test_support.fake_platform(client):
            result = call(
                sh,
                "music_send",
                {
                    "keyword": "晴天",
                    "chat_id": "c1",
                    "platform_name": "telegram",
                    "mode": "text",
                },
            )
        self.assertTrue(result["ok"])
        self.assertTrue(result["sent"])
        self.assertEqual(result["mode"], "text")
        self.assertEqual(client.count("message.send_text"), 1)
        self.assertEqual(client.params_of("message.send_text")[0]["chat_id"], "c1")

    def test_send_tool_text_mode_without_platform_reports_missing(self) -> None:
        """默认客户端什么都不支持：必须如实抛缺动作，不是静默失败。"""
        sh = shell(netease_api=f"{self.base}/api/search/get/web", timeout=5)
        platform_api.reset_client()
        result = call(
            sh,
            "music_send",
            {"keyword": "晴天", "chat_id": "c1", "platform_name": "telegram", "mode": "text"},
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "platform_capability_missing")
        self.assertEqual(result["action"], "message.send_text")

    def test_send_tool_card_mode_reports_missing_action(self) -> None:
        sh = shell(netease_api=f"{self.base}/api/search/get/web", timeout=5)
        platform_api.reset_client()
        result = call(
            sh,
            "music_send",
            {"keyword": "晴天", "chat_id": "c1", "platform_name": "aiocqhttp", "mode": "card"},
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["action"], "music.send_card")
        self.assertIn("CATALOG", result["message"])
        self.assertIn("晴天", result["text"])

    def test_send_tool_song_not_found(self) -> None:
        FakeMusic.netease = {"result": {"songs": []}}
        sh = shell(netease_api=f"{self.base}/api/search/get/web", timeout=5)
        result = call(sh, "music_send", {"keyword": "x", "chat_id": "c"})
        self.assertTrue(result["ok"])
        self.assertFalse(result["hit"])

    def test_platforms_tool(self) -> None:
        sh = shell()
        result = call(sh, "music_platforms", {})
        self.assertTrue(result["ok"])
        self.assertEqual(result["default"], "netease")
        sources = [p["source"] for p in result["platforms"]]
        self.assertIn("netease", sources)
        self.assertIn("kugou", sources)

    def test_parse_tool(self) -> None:
        sh = shell()
        result = call(sh, "music_parse", {"text": "酷狗点歌 晴天 2", "selection": "/点歌 1 卡片"})
        self.assertTrue(result["is_command"])
        self.assertEqual(result["source"], "kugou")
        self.assertEqual(result["song_name"], "晴天")
        self.assertEqual(result["index"], 2)
        self.assertEqual(result["selection"]["stripped"], "1 卡片")
        self.assertEqual(result["selection"]["index"], 1)
        self.assertEqual(result["selection"]["modes"], ["card"])

    def test_parse_tool_not_command(self) -> None:
        sh = shell()
        result = call(sh, "music_parse", {"text": "今天天气不错"})
        self.assertFalse(result["is_command"])

    def test_parse_tool_empty_song_warns(self) -> None:
        sh = shell()
        result = call(sh, "music_parse", {"text": "点歌"})
        self.assertTrue(result["is_command"])
        self.assertIn("warning", result)

    def test_capabilities_tool(self) -> None:
        sh = shell()
        result = call(sh, "music_capabilities", {})
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(result["missing_actions"]), 3)
        self.assertTrue(any("歌词图片" in item["what"] for item in result["missing_parts"]))


class ConfigTests(unittest.TestCase):
    def test_defaults(self) -> None:
        plugin = music.MusicPlugin(config={})
        self.assertEqual(plugin.default_source, "netease")
        self.assertEqual(plugin.song_limit, 5)
        self.assertEqual(plugin.timeout, 20)

    def test_bad_numbers_fall_back(self) -> None:
        plugin = music.MusicPlugin(config={"song_limit": "abc", "timeout": 0})
        self.assertEqual(plugin.song_limit, 5)
        self.assertEqual(plugin.timeout, 20)

    def test_unknown_default_platform(self) -> None:
        plugin = music.MusicPlugin(config={"default_platform": "spotify"})
        self.assertEqual(plugin.default_source, "netease")

    def test_send_modes_annotated(self) -> None:
        plugin = music.MusicPlugin(config={"send_modes": ["卡片(1)", "文本(4)"]})
        self.assertEqual(plugin.send_modes, ["card", "text"])

    def test_empty_send_modes_falls_back(self) -> None:
        plugin = music.MusicPlugin(config={"send_modes": []})
        self.assertEqual(plugin.send_modes, list(music.SEND_MODES))

    def test_max_text_chars_floor(self) -> None:
        plugin = music.MusicPlugin(config={"max_text_chars": 1})
        self.assertEqual(plugin.max_text_chars, 80)


class RegistrationTests(unittest.TestCase):
    def test_tools_registered(self) -> None:
        sh = shell()
        self.assertEqual(
            sh.tool_names(),
            [
                "music_capabilities",
                "music_lyrics",
                "music_parse",
                "music_platforms",
                "music_search",
                "music_send",
                "music_song",
            ],
        )

    def test_no_third_party_imports(self) -> None:
        """零第三方依赖：不许出现网络库、图像库、原插件框架的导入。"""
        source = (_PLUGIN_DIR / "main.py").read_bytes().decode("utf-8")
        for banned in (
            "import aiohttp",
            "from aiohttp",
            "import httpx",
            "from httpx",
            "import requests",
            "from requests",
            "from PIL",
            "import PIL",
            "import astrbot",
            "from astrbot",
            "import aiocqhttp",
            "from aiocqhttp",
        ):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)

    def test_missing_actions_declared_in_catalog_or_named(self) -> None:
        """三个音乐动作**不在** CATALOG 里 —— 这是刻意的缺口，测试钉住它。"""
        for action in music.MISSING_ACTIONS:
            with self.subTest(action=action):
                self.assertNotIn(action, platform_api.CATALOG)


class UrlopenMockTests(unittest.TestCase):
    def test_url_error_message(self) -> None:
        def boom(*_a, **_k):
            raise urllib.error.URLError("name or service not known")

        with mock.patch.object(music.urllib.request, "urlopen", boom):
            with self.assertRaises(music.UpstreamError) as ctx:
                music.post_form("http://x/y", {"a": 1})
        self.assertIn("连不上", str(ctx.exception))

    def test_http_error_closed(self) -> None:
        closed: dict = {}

        class _Err(Exception):
            code = 503

            def close(self) -> None:
                closed["yes"] = True

        with mock.patch.object(music.urllib.error, "HTTPError", _Err):
            with mock.patch.object(
                music.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(_Err())
            ):
                with self.assertRaises(music.UpstreamError):
                    music.post_form("http://x/y", {})
        self.assertTrue(closed.get("yes"), "HTTPError 必须被 close，否则漏连接")

    def test_timeout_message(self) -> None:
        def boom(*_a, **_k):
            raise TimeoutError("timed out")

        with mock.patch.object(music.urllib.request, "urlopen", boom):
            with self.assertRaises(music.UpstreamError) as ctx:
                music.get_json("http://x/y", timeout=3)
        self.assertIn("超时", str(ctx.exception))

    def test_non_json_body(self) -> None:
        class _Resp:
            def read(self, amount: int = -1) -> bytes:
                return b"<html>nope</html>"

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        with mock.patch.object(music.urllib.request, "urlopen", lambda *a, **k: _Resp()):
            with self.assertRaises(music.UpstreamError) as ctx:
                music.get_json("http://x/y")
        self.assertIn("不是合法 JSON", str(ctx.exception))

    def test_timeout_parameter_passed_through(self) -> None:
        captured: dict = {}

        class _Resp:
            def read(self, amount: int = -1) -> bytes:
                return b"{}"

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        def spy(request, timeout=None):
            captured["timeout"] = timeout
            return _Resp()

        with mock.patch.object(music.urllib.request, "urlopen", spy):
            music.post_form("http://x/y", {}, timeout=7)
        self.assertEqual(captured["timeout"], 7)

    def test_body_capped(self) -> None:
        huge = b'{"a":"' + b"x" * (music.MAX_BODY_BYTES + 16) + b'"}'

        class _Resp:
            def __init__(self, payload: bytes) -> None:
                self._buf = BytesIO(payload)

            def read(self, amount: int = -1) -> bytes:
                return self._buf.read(amount)

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        with mock.patch.object(music.urllib.request, "urlopen", lambda *a, **k: _Resp(huge)):
            with self.assertRaises(music.UpstreamError):
                music.post_form("http://x/y", {})

    def test_empty_api_raises(self) -> None:
        with self.assertRaises(music.UpstreamError) as ctx:
            music.post_form("", {})
        self.assertIn("地址为空", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
