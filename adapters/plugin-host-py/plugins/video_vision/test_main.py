"""`video_vision` 的单元测试。

**不发任何外部请求、不依赖 ffmpeg 真的存在。** 四块：

1. 纯函数：抖音 ID 提取、`_ROUTER_DATA` 解析、直链选取、multipart 构造、
   视觉请求体构造、响应解析；
2. 下载器：注入假 opener 走完「短链 → ttwid → share 页 → 直链 → 下载」全链路，
   并覆盖超限/无数据/风控三条失败；
3. 抽帧/抽音频：注入假 `runner`，验证 ffmpeg 命令行与失败跳过；
4. 插件：`look()` 的每条分支、`on_llm_request` 注入、`sessions.json` 持久化、
   四个工具。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
_SHARED = HERE.parent / "_shared"
for _p in (str(HOST_DIR), str(_SHARED)):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import plugin_test_support  # noqa: E402

plugin_main = plugin_test_support.load_plugin_module(HERE)

import plugin_api  # noqa: E402

VIDEO_ID = "7300000000000000000"

ROUTER_DATA = {
    "loaderData": {
        "video_(id)/page": {
            "videoInfoRes": {
                "item_list": [
                    {
                        "desc": "弹唱一段民谣",
                        "video": {
                            "play_addr": {
                                "url_list": [
                                    "https://v3-web.douyinvod.com/playwm/?video_id=v0200fg10000"
                                ],
                                "uri": "v0200fg10000",
                            }
                        },
                    }
                ]
            }
        }
    }
}

SHARE_PAGE = (
    "<html><head><title>抖音</title></head><body><script>"
    "window._ROUTER_DATA = " + json.dumps(ROUTER_DATA, ensure_ascii=False) + "</script></body></html>"
)


# ---------------------------------------------------------------------------
# 假 opener
# ---------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, *, body: bytes = b"", status: int = 200, url: str = "", headers: dict | None = None):
        self._body = body
        self.status = status
        self.url = url
        self.headers = dict(headers or {})

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            return self._body
        return self._body[:size]

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_exc) -> bool:
        return False


class FakeOpener:
    """按 URL 前缀路由的假 urllib opener。记录每次请求。

    没配路由的 URL 一律返回 404（不是抛 AssertionError）—— 真实的 urllib 在
    4xx 时也确实会走 `HTTPError` 分支，那样「候选页面全部失败」这类测试才有意义。
    """

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.requests: list[dict[str, Any]] = []
        self.unrouted: list[str] = []

    def __call__(self, request, timeout=None):
        url = request.full_url if hasattr(request, "full_url") else str(request)
        headers = dict(getattr(request, "headers", {}) or {})
        body = getattr(request, "data", None)
        self.requests.append({"url": url, "headers": headers, "body": body, "timeout": timeout})
        for prefix, handler in self.routes.items():
            if url.startswith(prefix):
                value = handler(url, headers, body) if callable(handler) else handler
                if isinstance(value, Exception):
                    raise value
                return value
        self.unrouted.append(url)
        return FakeResponse(body=b"", status=404, url=url)


def make_downloader(routes: dict[str, Any]) -> tuple[plugin_main.DouyinDownloader, FakeOpener]:
    opener = FakeOpener(routes)
    return plugin_main.DouyinDownloader(opener=opener, timeout=5), opener


def make_plugin(tmpdir: Path | None = None, **config):
    # ``__init__`` 会调 ``plugin_config.state_dir(PLUGIN_ID)`` 读会话记录，
    # 而 ``state_dir()`` 自己就 ``mkdir`` —— 也就是说**构造的那一刻**仓库里
    # 就多出一个 ``plugins/video_vision/var``。事后设 ``state_dir_override``
    # 只能改「以后写到哪」，改不掉已经建出来的目录。
    # 所以构造前先把 ``state_dir`` 本身劫持到临时目录。
    if tmpdir is not None:
        with mock.patch.object(
            plugin_main.plugin_config,
            "state_dir",
            lambda _pid, *, base=None: Path(tmpdir),
        ):
            shell = plugin_test_support.activate(
                plugin_main,
                capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
            )
    else:
        shell = plugin_test_support.activate(
            plugin_main,
            capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
        )
    instance = shell.instance
    if tmpdir is not None:
        instance.state_dir_override = Path(tmpdir)
        # 构造时还不知道 state_dir，要从新目录重新读一次会话记录。
        instance._sessions = instance._load_sessions()
    if config:
        instance.reconfigure(config)
    return shell, instance


def call(shell, tool_name, args=None):
    return shell.call(tool_name, args or {})


# ---------------------------------------------------------------------------
# ID / 链接
# ---------------------------------------------------------------------------


class IdTests(unittest.TestCase):
    def test_share_url(self):
        self.assertEqual(
            plugin_main.extract_video_id(f"https://www.iesdouyin.com/share/video/{VIDEO_ID}/"), VIDEO_ID
        )

    def test_www_video_url(self):
        self.assertEqual(
            plugin_main.extract_video_id(f"https://www.douyin.com/video/{VIDEO_ID}"), VIDEO_ID
        )

    def test_aweme_params(self):
        self.assertEqual(
            plugin_main.extract_video_id(f"aweme_id={VIDEO_ID}&x=1"), VIDEO_ID
        )
        self.assertEqual(plugin_main.extract_video_id(f"aweme/{VIDEO_ID}"), VIDEO_ID)

    def test_bare_digits(self):
        self.assertEqual(plugin_main.extract_video_id(f"看这个 {VIDEO_ID} 哈"), VIDEO_ID)

    def test_bad(self):
        with self.assertRaises(plugin_main.VideoError) as ctx:
            plugin_main.extract_video_id("没有数字")
        self.assertEqual(ctx.exception.kind, "bad_link")

    def test_short_link_extraction_prefers_url(self):
        self.assertEqual(plugin_main.find_douyin_link("看 https://v.douyin.com/abc123 好"), "https://v.douyin.com/abc123")

    def test_find_link_falls_back_to_digits(self):
        self.assertEqual(plugin_main.find_douyin_link(f"{VIDEO_ID}"), VIDEO_ID)

    def test_find_link_none(self):
        self.assertIsNone(plugin_main.find_douyin_link("普通消息"))
        self.assertIsNone(plugin_main.find_douyin_link(""))

    def test_is_douyin_input(self):
        self.assertTrue(plugin_main.is_douyin_input("https://v.douyin.com/x"))
        self.assertTrue(plugin_main.is_douyin_input(VIDEO_ID))
        self.assertFalse(plugin_main.is_douyin_input("/tmp/a.mp4"))
        self.assertFalse(plugin_main.is_douyin_input("12345"))


# ---------------------------------------------------------------------------
# _ROUTER_DATA
# ---------------------------------------------------------------------------


class RouterDataTests(unittest.TestCase):
    def test_find_item_list_deep(self):
        items = plugin_main.find_item_list(ROUTER_DATA)
        self.assertEqual(items[0]["desc"], "弹唱一段民谣")

    def test_find_item_list_absent(self):
        self.assertIsNone(plugin_main.find_item_list({"a": {"b": []}}))
        self.assertIsNone(plugin_main.find_item_list([{"x": 1}]))

    def test_video_url_prefers_play(self):
        url, token = plugin_main.video_url_from_item(ROUTER_DATA["loaderData"]["video_(id)/page"]["videoInfoRes"]["item_list"][0])
        self.assertIn("/play/", url)
        self.assertNotIn("playwm", url)
        self.assertEqual(token, "v0200fg10000")

    def test_token_from_query_when_uri_missing(self):
        item = {"video": {"play_addr": {"url_list": ["https://x/?video_id=abc"]}}}
        _url, token = plugin_main.video_url_from_item(item)
        self.assertEqual(token, "abc")

    def test_no_play_addr(self):
        self.assertEqual(plugin_main.video_url_from_item({}), (None, None))

    def test_parse_share_page(self):
        downloader, _opener = make_downloader({})
        desc, url, token = downloader.parse_share_page(SHARE_PAGE)
        self.assertEqual(desc, "弹唱一段民谣")
        self.assertIn("/play/", url)
        self.assertEqual(token, "v0200fg10000")

    def test_parse_share_page_no_router(self):
        downloader, _opener = make_downloader({})
        with self.assertRaises(plugin_main.VideoError) as ctx:
            downloader.parse_share_page("<html>被风控</html>")
        self.assertEqual(ctx.exception.kind, "parse_error")

    def test_parse_share_page_bad_json(self):
        downloader, _opener = make_downloader({})
        with self.assertRaises(plugin_main.VideoError) as ctx:
            downloader.parse_share_page("window._ROUTER_DATA = {bad}</script>")
        self.assertEqual(ctx.exception.kind, "parse_error")

    def test_parse_share_page_no_items(self):
        downloader, _opener = make_downloader({})
        with self.assertRaises(plugin_main.VideoError) as ctx:
            downloader.parse_share_page('window._ROUTER_DATA = {"a":1}</script>')
        self.assertEqual(ctx.exception.kind, "parse_error")


# ---------------------------------------------------------------------------
# 下载全链路
# ---------------------------------------------------------------------------


def full_routes(*, video_bytes: bytes = b"\x00" * 2000, share_status: int = 200, share_body: bytes | None = None):
    body = share_body if share_body is not None else SHARE_PAGE.encode("utf-8")

    def share(url, headers, _body):
        return FakeResponse(body=body, status=share_status, url=url)

    return {
        # ttwid 端点负责下发 cookie（真实的抖音也是在这里 Set-Cookie）
        "https://ttwid.bytedance.com/": FakeResponse(
            body=b"{}", url="https://ttwid.bytedance.com/", headers={"Set-Cookie": "ttwid=t1; Path=/"}
        ),
        "https://www.iesdouyin.com/share/video/": share,
        "https://aweme.snssdk.com/aweme/v1/play/": FakeResponse(
            body=b"\x00", status=206, url="https://cdn.example/v.mp4", headers={"Content-Length": "999"}
        ),
        "https://cdn.example/v.mp4": FakeResponse(body=video_bytes, url="https://cdn.example/v.mp4"),
    }


class DownloadTests(unittest.TestCase):
    def test_full_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            downloader, opener = make_downloader(full_routes())
            path, desc = downloader.download(f"https://www.douyin.com/video/{VIDEO_ID}", tmp, max_mb=10)
            self.assertTrue(path.is_file())
            self.assertEqual(desc, "弹唱一段民谣")
            self.assertEqual(path.read_bytes(), b"\x00" * 2000)
            self.assertIn("ttwid", downloader.cookies)
            urls = [item["url"] for item in opener.requests]
            self.assertTrue(any("ttwid" in url for url in urls))
            self.assertTrue(any("iesdouyin" in url for url in urls))
            # 直链要优先用探测结果（含 Content-Length 的那个）
            self.assertTrue(any("cdn.example/v.mp4" in url for url in urls))

    def test_cookie_forwarded(self):
        with tempfile.TemporaryDirectory() as tmp:
            downloader, opener = make_downloader(full_routes())
            downloader.download(f"https://www.douyin.com/video/{VIDEO_ID}", tmp, max_mb=10)
            share_requests = [r for r in opener.requests if "iesdouyin" in r["url"]]
            self.assertTrue(share_requests)
            self.assertIn("ttwid=t1", share_requests[0]["headers"].get("Cookie", ""))

    def test_size_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            big = b"\x00" * (3 * 1024 * 1024)
            downloader, _opener = make_downloader(full_routes(video_bytes=big))
            with self.assertRaises(plugin_main.VideoError) as ctx:
                downloader.download(f"https://www.douyin.com/video/{VIDEO_ID}", tmp, max_mb=1)
            self.assertEqual(ctx.exception.kind, "too_large")
            # 超限不该留下半截文件
            self.assertEqual(list(Path(tmp).glob("*.mp4")), [])

    def test_empty_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            downloader, _opener = make_downloader(full_routes(video_bytes=b""))
            with self.assertRaises(plugin_main.VideoError) as ctx:
                downloader.download(f"https://www.douyin.com/video/{VIDEO_ID}", tmp, max_mb=1)
            self.assertEqual(ctx.exception.kind, "empty_download")

    def test_share_page_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            routes = full_routes(share_status=403)
            downloader, _opener = make_downloader(routes)
            # 第二个候选 www.douyin.com/video/... 也没路由 → 全部失败
            with self.assertRaises(plugin_main.VideoError) as ctx:
                downloader.download(f"https://www.douyin.com/video/{VIDEO_ID}", tmp, max_mb=1)
            self.assertEqual(ctx.exception.kind, "blocked")

    def test_share_page_fallback_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            routes = full_routes(share_status=403)
            routes["https://www.douyin.com/video/"] = FakeResponse(
                body=SHARE_PAGE.encode("utf-8"), status=200, url="https://www.douyin.com/video/x"
            )
            downloader, _opener = make_downloader(routes)
            path, _desc = downloader.download(f"https://www.douyin.com/video/{VIDEO_ID}", tmp, max_mb=10)
            self.assertTrue(path.is_file())

    def test_short_link_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            routes = full_routes()
            routes["https://v.douyin.com/abc"] = FakeResponse(
                body=b"", status=200, url=f"https://www.douyin.com/video/{VIDEO_ID}"
            )
            downloader, opener = make_downloader(routes)
            path, _desc = downloader.download("https://v.douyin.com/abc", tmp, max_mb=10)
            self.assertTrue(path.is_file())
            self.assertTrue(any(r["url"].startswith("https://v.douyin.com/") for r in opener.requests))

    def test_ttwid_failure_is_tolerated(self):
        with tempfile.TemporaryDirectory() as tmp:
            routes = full_routes()
            routes["https://ttwid.bytedance.com/"] = OSError("network down")
            downloader, _opener = make_downloader(routes)
            path, _desc = downloader.download(f"https://www.douyin.com/video/{VIDEO_ID}", tmp, max_mb=10)
            self.assertTrue(path.is_file())
            self.assertEqual(downloader.cookies.get("ttwid"), None)

    def test_probe_failure_keeps_share_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            routes = full_routes()
            routes["https://aweme.snssdk.com/aweme/v1/play/"] = OSError("probe down")
            routes["https://v3-web.douyinvod.com/play/?video_id=v0200fg10000"] = FakeResponse(
                body=b"\x11" * 1000, url="https://v3-web.douyinvod.com/play/?video_id=v0200fg10000"
            )
            downloader, _opener = make_downloader(routes)
            path, _desc = downloader.download(f"https://www.douyin.com/video/{VIDEO_ID}", tmp, max_mb=10)
            self.assertEqual(path.read_bytes(), b"\x11" * 1000)


# ---------------------------------------------------------------------------
# ffmpeg 层（假 runner）
# ---------------------------------------------------------------------------


class FakeRunner:
    def __init__(self, *, duration: str = "10.0", write_frame: bytes = b"J" * 1000, write_audio: bytes = b"A" * 2000):
        self.duration = duration
        self.write_frame = write_frame
        self.write_audio = write_audio
        self.calls: list[list[str]] = []

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        if args[0] == "ffprobe":
            return mock.Mock(stdout=json.dumps({"format": {"duration": self.duration}}))
        # ffmpeg：按输出路径写文件
        target = Path(args[-1])
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.suffix == ".jpg" and self.write_frame:
            target.write_bytes(self.write_frame)
        elif target.suffix == ".wav" and self.write_audio:
            target.write_bytes(self.write_audio)
        return mock.Mock(stdout="", returncode=0)


class FfmpegTests(unittest.TestCase):
    def test_available_shape(self):
        info = plugin_main.ffmpeg_available()
        self.assertEqual(set(info), {"ffmpeg", "ffprobe", "available"})
        self.assertEqual(info["available"], bool(info["ffmpeg"] and info["ffprobe"]))

    def test_probe_duration(self):
        runner = FakeRunner(duration="42.5")
        self.assertEqual(plugin_main.probe_duration(Path("a.mp4"), runner=runner), 42.5)
        self.assertEqual(runner.calls[0][0], "ffprobe")
        self.assertIn("format=duration", runner.calls[0])

    def test_probe_duration_failure(self):
        def boom(_args, **_kwargs):
            raise OSError("no ffprobe")

        self.assertEqual(plugin_main.probe_duration(Path("a.mp4"), runner=boom), 0.0)

    def test_extract_frames_command_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeRunner()
            frames = plugin_main.extract_frames(
                Path(tmp) / "a.mp4", Path(tmp), n_frames=3, max_px=640, duration=30, runner=runner
            )
            self.assertEqual(len(frames), 3)
            self.assertEqual(frames[0], b"J" * 1000)
            commands = [call for call in runner.calls if call[0] == "ffmpeg"]
            self.assertEqual(len(commands), 3)
            # 位置：duration * (i + 0.5) / n → 5, 15, 25
            ss_values = [call[call.index("-ss") + 1] for call in commands]
            self.assertEqual(ss_values, ["5.0", "15.0", "25.0"])
            self.assertIn("scale=640:-1", commands[0])
            self.assertIn("-frames:v", commands[0])
            # 临时帧要清掉
            self.assertEqual(list(Path(tmp).glob("f_*.jpg")), [])

    def test_extract_frames_without_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeRunner()
            plugin_main.extract_frames(Path(tmp) / "a.mp4", Path(tmp), n_frames=2, duration=0, runner=runner)
            commands = [call for call in runner.calls if call[0] == "ffmpeg"]
            ss_values = [call[call.index("-ss") + 1] for call in commands]
            self.assertEqual(ss_values, ["0", "5"])

    def test_extract_frames_skips_small_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeRunner(write_frame=b"tiny")  # < 500 字节
            frames = plugin_main.extract_frames(Path(tmp) / "a.mp4", Path(tmp), n_frames=2, runner=runner)
            self.assertEqual(frames, [])

    def test_extract_frames_tolerates_failures(self):
        def boom(args, **_kwargs):
            if args[0] == "ffmpeg":
                raise OSError("boom")
            return mock.Mock(stdout="{}")

        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                plugin_main.extract_frames(Path(tmp) / "a.mp4", Path(tmp), n_frames=2, runner=boom), []
            )

    def test_extract_audio_command_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeRunner()
            audio = plugin_main.extract_audio(Path(tmp) / "a.mp4", Path(tmp), max_seconds=90, runner=runner)
            self.assertEqual(audio, b"A" * 2000)
            command = runner.calls[0]
            self.assertEqual(command[command.index("-t") + 1], "90")
            self.assertEqual(command[command.index("-ar") + 1], "16000")
            self.assertEqual(command[command.index("-ac") + 1], "1")
            self.assertIn("-vn", command)

    def test_extract_audio_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeRunner(write_audio=b"")
            self.assertEqual(
                plugin_main.extract_audio(Path(tmp) / "a.mp4", Path(tmp), runner=runner), b""
            )


# ---------------------------------------------------------------------------
# 视觉请求体
# ---------------------------------------------------------------------------


class VisionPayloadTests(unittest.TestCase):
    def test_message_order_and_encoding(self):
        content = plugin_main.build_vision_message([b"frame1", b"frame2"], b"audio")
        self.assertEqual(content[0]["type"], "text")
        self.assertIn("画面和音频", content[0]["text"])
        self.assertEqual(content[1]["type"], "input_audio")
        self.assertEqual(content[1]["input_audio"]["format"], "wav")
        self.assertEqual(content[2]["type"], "image_url")
        self.assertTrue(content[2]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(len(content), 4)

    def test_message_without_audio(self):
        content = plugin_main.build_vision_message([b"f"])
        self.assertEqual([item["type"] for item in content], ["text", "image_url"])

    def test_parse_response(self):
        payload = {"choices": [{"message": {"content": "  一段总结  "}}]}
        self.assertEqual(plugin_main.parse_vision_response(payload), "一段总结")

    def test_parse_response_error(self):
        with self.assertRaises(plugin_main.VideoError) as ctx:
            plugin_main.parse_vision_response({"error": {"message": "quota"}})
        self.assertEqual(ctx.exception.kind, "vision_error")

    def test_parse_response_missing_choices(self):
        with self.assertRaises(plugin_main.VideoError) as ctx:
            plugin_main.parse_vision_response({"choices": []})
        self.assertEqual(ctx.exception.kind, "bad_vision_response")

    def test_parse_response_empty_content(self):
        with self.assertRaises(plugin_main.VideoError) as ctx:
            plugin_main.parse_vision_response({"choices": [{"message": {"content": "  "}}]})
        self.assertEqual(ctx.exception.kind, "empty_vision_response")

    def test_parse_response_not_object(self):
        with self.assertRaises(plugin_main.VideoError):
            plugin_main.parse_vision_response(["nope"])


class MultipartTests(unittest.TestCase):
    def test_shape(self):
        body, content_type = plugin_main.build_multipart(
            {"api_base": "http://x/v1", "max_frames": "6"}, "video", "a.mp4", b"VIDEOBYTES"
        )
        self.assertTrue(content_type.startswith("multipart/form-data; boundary="))
        boundary = content_type.split("boundary=", 1)[1].encode()
        self.assertIn(b"--" + boundary, body)
        self.assertIn(b'name="api_base"', body)
        self.assertIn(b"http://x/v1", body)
        self.assertIn(b'filename="a.mp4"', body)
        self.assertIn(b"Content-Type: video/mp4", body)
        self.assertIn(b"VIDEOBYTES", body)
        self.assertTrue(body.rstrip().endswith(b"--" + boundary + b"--"))

    def test_field_order_preserved(self):
        body, _ct = plugin_main.build_multipart(
            {"a": "1", "b": "2", "c": "3"}, "video", "x.mp4", b"d"
        )
        self.assertLess(body.index(b'name="a"'), body.index(b'name="b"'))
        self.assertLess(body.index(b'name="b"'), body.index(b'name="c"'))


# ---------------------------------------------------------------------------
# 插件：summarize / look
# ---------------------------------------------------------------------------


def write_video(tmp: Path, payload: bytes = b"\x00" * 100) -> Path:
    path = Path(tmp) / "sample.mp4"
    path.write_bytes(payload)
    return path


class SummarizeTests(unittest.TestCase):
    def test_vision_not_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            instance.runner = FakeRunner()
            with mock.patch.object(plugin_main, "ffmpeg_available", return_value={"ffmpeg": "/x", "ffprobe": "/y", "available": True}):
                with self.assertRaises(plugin_main.VideoError) as ctx:
                    instance.summarize(write_video(tmp))
            self.assertEqual(ctx.exception.kind, "vision_not_configured")
            self.assertIn("不内置模型", str(ctx.exception))

    def test_ffmpeg_missing_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            with mock.patch.object(
                plugin_main, "ffmpeg_available", return_value={"ffmpeg": None, "ffprobe": None, "available": False}
            ):
                with self.assertRaises(plugin_main.VideoError) as ctx:
                    instance.summarize(write_video(tmp))
            self.assertEqual(ctx.exception.kind, "ffmpeg_missing")
            self.assertIn("ffprobe", str(ctx.exception))

    def test_direct_mode_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(
                Path(tmp), api_base="http://vision/v1", newapi_api_key="k", vlm_model="m"
            )
            instance.runner = FakeRunner()
            captured: dict[str, Any] = {}

            def fake_post(url, payload, **_kwargs):
                captured["url"] = url
                captured["payload"] = payload
                return 200, {"choices": [{"message": {"content": "视频讲了弹唱"}}]}

            with mock.patch.object(plugin_main, "ffmpeg_available", return_value={"ffmpeg": "/x", "ffprobe": "/y", "available": True}), \
                 mock.patch.object(plugin_main, "http_post_json", side_effect=fake_post):
                summary, mode = instance.summarize(write_video(tmp))
            self.assertEqual(mode, "direct")
            self.assertEqual(summary, "视频讲了弹唱")
            self.assertEqual(captured["url"], "http://vision/v1/chat/completions")
            self.assertEqual(captured["payload"]["model"], "m")
            content = captured["payload"]["messages"][0]["content"]
            self.assertEqual(content[0]["type"], "text")
            self.assertTrue(any(item["type"] == "image_url" for item in content))

    def test_output_limit_truncates(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(
                Path(tmp), api_base="http://vision/v1", newapi_api_key="k", vlm_model="m", output_limit=5
            )
            instance.runner = FakeRunner()
            with mock.patch.object(plugin_main, "ffmpeg_available", return_value={"ffmpeg": "/x", "ffprobe": "/y", "available": True}), \
                 mock.patch.object(plugin_main, "http_post_json", return_value=(200, {"choices": [{"message": {"content": "0123456789"}}]})):
                summary, _mode = instance.summarize(write_video(tmp))
            self.assertTrue(summary.startswith("01234"))
            self.assertIn("已截断", summary)

    def test_direct_failure_falls_back_to_workflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(
                Path(tmp),
                api_base="",
                newapi_api_key="",
                vlm_model="",
                workflow_base_url="http://wf",
                direct_mode=True,
            )
            instance.runner = FakeRunner()
            with mock.patch.object(plugin_main, "ffmpeg_available", return_value={"ffmpeg": "/x", "ffprobe": "/y", "available": True}), \
                 mock.patch.object(plugin_main, "_open", return_value=FakeResponse(body=json.dumps({"code": 0, "data": {"summary": "服务给的总结"}}).encode())):
                summary, mode = instance.summarize(write_video(tmp))
            self.assertEqual(mode, "workflow")
            self.assertEqual(summary, "服务给的总结")

    def test_both_paths_fail_reports_both(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp), workflow_base_url="http://wf")
            instance.runner = FakeRunner()
            with mock.patch.object(plugin_main, "ffmpeg_available", return_value={"ffmpeg": None, "ffprobe": None, "available": False}), \
                 mock.patch.object(plugin_main, "_open", side_effect=OSError("wf down")):
                with self.assertRaises(plugin_main.VideoError) as ctx:
                    instance.summarize(write_video(tmp))
            message = str(ctx.exception)
            self.assertEqual(ctx.exception.kind, "transport_error")
            self.assertIn("direct 模式也失败", message)

    def test_workflow_not_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp), workflow_base_url="", direct_mode=False)
            with self.assertRaises(plugin_main.VideoError) as ctx:
                instance.summarize(write_video(tmp))
            self.assertEqual(ctx.exception.kind, "workflow_not_configured")

    def test_workflow_bad_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp), workflow_base_url="http://wf", direct_mode=False)
            body = json.dumps({"code": 7, "message": "模型炸了"}).encode()
            with mock.patch.object(plugin_main, "_open", return_value=FakeResponse(body=body)):
                with self.assertRaises(plugin_main.VideoError) as ctx:
                    instance.summarize(write_video(tmp))
            self.assertEqual(ctx.exception.kind, "workflow_error")
            self.assertIn("模型炸了", str(ctx.exception))

    def test_workflow_non_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp), workflow_base_url="http://wf", direct_mode=False)
            with mock.patch.object(plugin_main, "_open", return_value=FakeResponse(body=b"<html>")):
                with self.assertRaises(plugin_main.VideoError) as ctx:
                    instance.summarize(write_video(tmp))
            self.assertEqual(ctx.exception.kind, "bad_json")


class LookTests(unittest.TestCase):
    def test_empty_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            result = instance.look("")
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_kind"], "empty_source")

    def test_bad_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            result = instance.look("随便一个字符串")
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_kind"], "bad_source")

    def test_local_file_summarized(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(
                Path(tmp), api_base="http://v/v1", newapi_api_key="k", vlm_model="m"
            )
            instance.runner = FakeRunner()
            video = write_video(tmp)
            with mock.patch.object(plugin_main, "ffmpeg_available", return_value={"ffmpeg": "/x", "ffprobe": "/y", "available": True}), \
                 mock.patch.object(plugin_main, "http_post_json", return_value=(200, {"choices": [{"message": {"content": "总结"}}]})):
                result = instance.look(str(video), session_key="qq:1")
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["mode"], "direct")
            self.assertEqual(result["summary"], "总结")
            self.assertTrue(result["session_saved"])
            self.assertEqual(instance.recall("qq:1")["summary"], "总结")

    def test_douyin_source_downloads_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(
                Path(tmp), api_base="http://v/v1", newapi_api_key="k", vlm_model="m"
            )
            instance.runner = FakeRunner()
            instance.opener = FakeOpener(full_routes())
            with mock.patch.object(plugin_main, "ffmpeg_available", return_value={"ffmpeg": "/x", "ffprobe": "/y", "available": True}), \
                 mock.patch.object(plugin_main, "http_post_json", return_value=(200, {"choices": [{"message": {"content": "抖音总结"}}]})):
                result = instance.look(f"https://www.douyin.com/video/{VIDEO_ID}", session_key="k")
            self.assertTrue(result["ok"], result)
            self.assertIn("抖音视频", result["source"])
            # 下载的临时文件要被删掉
            self.assertEqual(list((Path(tmp) / "tmp").glob("*.mp4")), [])

    def test_download_failure_passthrough(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            # 没有任何路由 → 分享页 404 → 明确报 blocked，而不是抛未捕获异常
            instance.opener = FakeOpener({})
            result = instance.look(f"https://www.douyin.com/video/{VIDEO_ID}")
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_kind"], "blocked")

    def test_follow_up_without_previous(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            result = instance.look("", question="讲了什么", session_key="qq:9")
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_kind"], "no_previous_summary")

    def test_follow_up_with_previous(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            instance.remember("qq:9", "之前的总结", "抖音视频")
            result = instance.look("", question="谁在唱", session_key="qq:9")
            self.assertTrue(result["ok"])
            self.assertEqual(result["mode"], "follow_up")
            self.assertIn("之前的总结", result["follow_up_text"])
            self.assertIn("谁在唱", result["follow_up_text"])

    def test_summarize_error_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            video = write_video(tmp)
            instance.workflow_base = ""
            with mock.patch.object(
                plugin_main, "ffmpeg_available", return_value={"ffmpeg": None, "ffprobe": None, "available": False}
            ):
                result = instance.look(str(video))
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_kind"], "ffmpeg_missing")
            self.assertIn("vision_configured", result)
            self.assertFalse(result["vision_configured"])


# ---------------------------------------------------------------------------
# 会话持久化 + 钩子
# ---------------------------------------------------------------------------


class SessionTests(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            instance.remember("k1", "总结一", "源一")
            saved = Path(tmp) / "sessions.json"
            self.assertTrue(saved.is_file())
            data = json.loads(saved.read_text("utf-8"))
            self.assertEqual(data["k1"]["summary"], "总结一")

            # 新实例从磁盘读回
            shell2, instance2 = make_plugin(Path(tmp))
            self.assertEqual(instance2.recall("k1")["source"], "源一")

    def test_sessions_capped(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            for index in range(plugin_main.MAX_SESSIONS + 10):
                instance._sessions[f"k{index}"] = {"summary": "x", "ts": float(index)}
            instance._save_sessions()
            self.assertLessEqual(len(instance._sessions), plugin_main.MAX_SESSIONS)
            # 保留了时间戳最大的那些
            self.assertIn(f"k{plugin_main.MAX_SESSIONS + 9}", instance._sessions)

    def test_summary_truncated_to_4000(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            instance.remember("k", "长" * 5000, "s")
            self.assertEqual(len(instance._sessions["k"]["summary"]), 4000)

    def test_empty_key_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            instance.remember("", "x", "s")
            self.assertIsNone(instance.recall(""))

    def test_broken_sessions_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "sessions.json").write_text("not json", "utf-8")
            shell, instance = make_plugin(Path(tmp))
            self.assertEqual(instance._sessions, {})


class HookTests(unittest.TestCase):
    def run_request_hook(self, shell, payload):
        records = shell.registry.hooks_for("on_llm_request")
        assert records
        ctx = type("Ctx", (), {"hook": "on_llm_request", "payload": payload})()
        return plugin_api.run_sync(plugin_api.invoke(records[0].callable(), ctx))

    def test_no_pending_continue(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            outcome = self.run_request_hook(
                shell, {"messages": [{"role": "user", "content": "问"}], "ident": {"session_id": "s"}}
            )
            self.assertIsInstance(outcome, plugin_api.Continue)

    def test_injects_and_consumes(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            instance._pending["s"] = "【系统提示：已看过视频】总结内容"
            outcome = self.run_request_hook(
                shell, {"messages": [{"role": "user", "content": "问"}], "ident": {"session_id": "s"}}
            )
            self.assertIsInstance(outcome, plugin_api.Modified)
            self.assertEqual(outcome.payload["messages"][0]["role"], "system")
            self.assertIn("总结内容", outcome.payload["messages"][0]["content"])
            self.assertEqual(outcome.payload["messages"][1]["content"], "问")
            # 只注入一次
            again = self.run_request_hook(
                shell, {"messages": [{"role": "user", "content": "问"}], "ident": {"session_id": "s"}}
            )
            self.assertIsInstance(again, plugin_api.Continue)

    def test_no_ident_does_not_inject(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            instance._pending[""] = "x"
            outcome = self.run_request_hook(shell, {"messages": [{"role": "user", "content": "问"}]})
            self.assertIsInstance(outcome, plugin_api.Continue)

    def test_sender_id_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            instance._pending["42"] = "摘要"
            outcome = self.run_request_hook(
                shell, {"messages": [], "ident": {"sender_id": "42"}}
            )
            # messages 是空列表也插（原文是 insert(0) 到 contexts，没有 messages 判空）
            self.assertIsInstance(outcome, plugin_api.Modified)
            self.assertEqual(len(outcome.payload["messages"]), 1)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


class ToolTests(unittest.TestCase):
    def test_tool_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, _i = make_plugin(Path(tmp))
            self.assertEqual(
                shell.tool_names(),
                [
                    "video_vision",
                    "video_vision_download",
                    "video_vision_status",
                    "video_vision_summarize_file",
                ],
            )

    def test_status_declares_gaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, _i = make_plugin(Path(tmp))
            result = call(shell, "video_vision_status")
            self.assertTrue(result["ok"])
            self.assertFalse(result["vision"]["configured"])
            self.assertFalse(result["capability_gap"]["private_auto_parse"])
            self.assertIn("is_private_chat", result["capability_gap"]["reason"])
            self.assertIn("ffmpeg", result)
            self.assertIn("limits", result)

    def test_status_with_vision_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, _i = make_plugin(
                Path(tmp), api_base="http://v/v1", newapi_api_key="k", vlm_model="m"
            )
            result = call(shell, "video_vision_status")
            self.assertTrue(result["vision"]["configured"])
            self.assertFalse(result["capability_gap"]["vision_model_required"])

    def test_download_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            instance.opener = FakeOpener(full_routes())
            result = call(shell, "video_vision_download", {"source": f"https://www.douyin.com/video/{VIDEO_ID}"})
            self.assertTrue(result["ok"], result)
            self.assertTrue(Path(result["path"]).is_file())
            self.assertEqual(result["description"], "弹唱一段民谣")
            self.assertIn("不自动删", result["note"])

    def test_download_tool_bad_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            instance.opener = FakeOpener({})
            result = call(shell, "video_vision_download", {"source": "没有ID"})
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_kind"], "bad_link")

    def test_download_tool_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, _i = make_plugin(Path(tmp))
            result = call(shell, "video_vision_download", {"source": " "})
            self.assertEqual(result["error_kind"], "empty_source")

    def test_summarize_file_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(
                Path(tmp), api_base="http://v/v1", newapi_api_key="k", vlm_model="m"
            )
            instance.runner = FakeRunner()
            video = write_video(tmp)
            with mock.patch.object(plugin_main, "ffmpeg_available", return_value={"ffmpeg": "/x", "ffprobe": "/y", "available": True}), \
                 mock.patch.object(plugin_main, "http_post_json", return_value=(200, {"choices": [{"message": {"content": "S"}}]})):
                result = call(
                    shell,
                    "video_vision_summarize_file",
                    {"path": str(video), "save_to_session": True, "session_key": "q"},
                )
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["summary"], "S")
            self.assertTrue(result["session_saved"])
            self.assertEqual(instance.recall("q")["summary"], "S")

    def test_summarize_file_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, _i = make_plugin(Path(tmp))
            result = call(shell, "video_vision_summarize_file", {"path": str(Path(tmp) / "nope.mp4")})
            self.assertEqual(result["error_kind"], "file_not_found")

    def test_summarize_file_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, _i = make_plugin(Path(tmp))
            self.assertEqual(call(shell, "video_vision_summarize_file", {"path": ""})["error_kind"], "empty_source")

    def test_video_vision_tool_error_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            result = call(shell, "video_vision", {"source": "无意义输入"})
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_kind"], "bad_source")

    def test_video_vision_tool_follow_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp))
            instance.remember("s1", "总结体", "源")
            result = call(
                shell, "video_vision", {"source": "", "question": "细节", "session_key": "s1"}
            )
            self.assertTrue(result["ok"])
            self.assertEqual(result["mode"], "follow_up")


class ConfigTests(unittest.TestCase):
    def test_clamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp), max_frames=99, frame_max_px=1, max_video_mb=0)
            self.assertEqual(instance.max_frames, 6)
            self.assertEqual(instance.frame_max_px, 64)
            self.assertEqual(instance.max_video_mb, 1)

    def test_bad_summary_detail(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell, instance = make_plugin(Path(tmp), summary_detail="weird")
            self.assertEqual(instance.summary_detail, "brief")

    def test_manifest(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_bytes().decode("utf-8"))
        self.assertEqual(data["id"], plugin_main.PLUGIN_ID)
        self.assertEqual(data["capabilities"], ["hooks", "tools"])


if __name__ == "__main__":
    unittest.main()
