"""AI 看视频（由 `astrbot_plugin_video_vision` v1.1.0 移植，含自包含抖音下载器）。

# 原插件解决什么问题

用户丢一个抖音链接过来，AI 只会说「我看不了视频」。原插件把这条链路补上：

1. **下载**：抖音短链 → 重定向 → 提取视频 ID → 注册匿名 `ttwid` → 抓 share 页 →
   解析 `window._ROUTER_DATA` → 取直链 → 下载 mp4（自包含，不依赖 yt-dlp）；
2. **理解**：两条路 —— `direct` 模式用 ffmpeg 抽音频 + 关键帧直接喂全模态模型
   （原文实测质量更好），失败回退到 8900 `video-workflow` 服务；
3. **追问**：`sessions.json` 记住每个会话最近一次的总结，`question` 参数在它上面追问。

原文的注释写得很清楚：`direct` 优先，因为「8900 服务只喂关键帧、无转写时只能
说出时长分辨率」。

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| `aiohttp` 是宿主依赖 | `ClientSession` + `FormData` + `iter_chunked` |
| `event.set_extra("video_vision_auto_summary", ...)` + `on_llm_request` | 私聊自动解析：先把摘要挂到 extra，再在下一个 LLM 请求里插成 system 消息 |
| `event.is_private_chat() is not True: return` | 只在私聊触发（`except` 里也 return —— 拿不到就保守跳过） |
| 指纹 `origin|link` + 5 分钟内去重 | 同一条链接不重复下载 |
| `DATA_DIR / "sessions.json"` | 会话追问的持久化 |
| `subprocess.run(["ffmpeg", ...])` | 抽音频与关键帧 |

# Jarvis 里换成什么

| 原实现 | 这里 | 差异 |
|---|---|---|
| `aiohttp` | `urllib.request`（下载、视觉 API、multipart 回退） | 零第三方依赖 |
| `client.iter_chunked` + 累计字节 | `response.read(max_bytes + 1)` 一次读 + 超限即弃 | 行为等价，**失败更早** |
| `asyncio.Lock` 串行化 | 不需要（宿主工具调用本来就是一次一条） | —— |
| `subprocess.run(["ffmpeg", ...])` | **原样保留**（`subprocess.run` 标准库） | ffmpeg 是外部二进制，缺了要如实报 |
| `event.set_extra` + `on_llm_request` 注入 | `on_llm_request` 读插件内的 `_pending_summaries`（按会话键） | 会话键来自 payload 的 `ident` |
| `sessions.json` | `state_dir/.../sessions.json`（`plugin_config.state_dir`） | 落盘，带 100 条上限 |
| `@filter.llm_tool` | `@tool video_vision` | |
| 私聊自动监听 | **不做**（见下） | 无消息链、无 `is_private_chat` |

# 平台与运行环境缺口（partial 的三条）

1. **私聊自动解析做不到。** 原插件靠 `@filter.event_message_type(ALL)` 拿
   `event.message_str` 与 `is_private_chat()`。Jarvis 的 `on_turn_begin` 只有
   `user_text` + `ident`：`ident` 里**没有「是否私聊」**（协议文档明确说
   `group_id` 缺席 ≠ 私聊），也拿不到消息链里的文件段。所以「私聊发链接自动
   解析」这条入口不存在；`video_vision` 工具仍然可以主动调用。
2. **ffmpeg / ffprobe 是外部二进制。** 宿主是零第三方依赖的 Python，但 ffmpeg
   不是 Python 包。没装时 `direct` 模式会**明确报** `ffmpeg_missing`（并附上
   `shutil.which` 的结果），而不是返回空总结。装了就能用，已按原文命令行照抄。
3. **视觉模型要有。** 走 OpenAI 兼容 `/v1/chat/completions` 的
   `image_url` + `data:image/jpeg;base64,...`。**宿主不提供模型**（`chat_provider`
   是「我当模型」，不是「我调模型」），所以必须由部署方在配置里给一个能看图的
   端点与 key。没配时工具返回 `vision_not_configured`，不假装看过。
   音频轨（`input_audio`）只在模型支持时有用 —— 原文注释也承认这点，失败就
   只走画面。

# 状态

partial —— 抖音下载（短链/ttwid/share 页/`_ROUTER_DATA`/直链/大小上限）、
关键帧抽取（ffmpeg）、OpenAI 兼容视觉调用、multipart 回退到 video-workflow、
会话追问全部实现且可测；缺私聊自动入口（无平台事件信息）、缺 ffmpeg 与视觉
模型时明确报错（不静默）。
"""

from __future__ import annotations

import base64
import json
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import plugin_api
from plugin_api import Continue, Modified, hook, plugin, tool

PLUGIN_ID = "video_vision"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent
_SHARED = PLUGIN_DIR.parent / "_shared"
if str(_SHARED) not in sys.path:
    sys.path.insert(0, str(_SHARED))

import plugin_config  # noqa: E402  （state_dir 之类的落盘约定）

DEFAULTS: dict[str, Any] = {
    "workflow_base_url": "",
    "api_base": "",
    "newapi_api_key": "",
    "vlm_model": "",
    "max_frames": 6,
    "frame_max_px": 640,
    "max_video_mb": 200,
    "max_audio_sec": 120,
    "timeout": 360,
    "output_limit": 4000,
    "direct_mode": True,
    "summary_detail": "brief",
    "user_agent": "",
    "log_enabled": False,
}

#: iOS UA。抖音 share 页对移动端 UA 才给 `_ROUTER_DATA`（原文常量）。
IOS_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1 Edg/132.0.0.0"
)

TTWID_REGISTER_URL = "https://ttwid.bytedance.com/ttwid/union/register/"
PLAY_RATIOS = ("1080p", "720p", "540p", "360p")

#: 视觉总结提示词（原文一字未改）。
VISION_PROMPT = (
    "请结合画面和音频，总结这个视频的主要内容：讲了什么、谁在说/唱、"
    "核心观点或情绪、关键情节。用中文简洁回答，不要只描述分辨率和时长。"
)

#: 单次响应体上限（Share 页 / 视觉 API 响应）。share 页含大量 JSON，8 MiB 够。
MAX_PAGE_BYTES = 8 * 1024 * 1024

#: 会话记录上限（原文 100）。
MAX_SESSIONS = 100


# ---------------------------------------------------------------------------
# 配置与工具函数
# ---------------------------------------------------------------------------


def _load_config() -> dict[str, Any]:
    try:
        raw = (PLUGIN_DIR / "plugin.toml").read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    section = data.get("config")
    if not isinstance(section, dict):
        return {}
    return {k: v for k, v in section.items() if not isinstance(v, dict)}


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "on", "yes", "开", "启用"):
            return True
        if lowered in ("0", "false", "off", "no", "关", "禁用"):
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _log(message: str, enabled: bool = False) -> None:
    if enabled:
        sys.stderr.write(f"[{PLUGIN_ID}] {message}\n")
        sys.stderr.flush()


class VideoError(RuntimeError):
    """可预期失败。``kind`` 让调用方分支。"""

    def __init__(self, message: str, *, kind: str = "failed", detail: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.detail = detail


# ---------------------------------------------------------------------------
# 抖音：URL/ID 解析（原文 `extract_video_id` 正则为唯一真源）
# ---------------------------------------------------------------------------


ID_PATTERNS: tuple[str, ...] = (
    r"(?:www\.)?iesdouyin\.com/share/(?:video|note|slides)/(\d+)",
    r"(?:www|m)\.douyin\.com/(?:video|note)/(\d+)",
    r"aweme_id[=:/\s]+(\d+)",
    r"aweme/(\d+)",
    r"(?<!\d)(\d{18,20})(?!\d)",
)

DEFAULT_USER_AGENTS = {"ua": IOS_UA}


def extract_video_id(text: str) -> str:
    """从分享链接/口令/纯数字里提取抖音视频 ID。"""
    raw = str(text or "").strip()
    for pattern in ID_PATTERNS:
        match = re.search(pattern, raw)
        if match:
            return match.group(1)
    raise VideoError(f"未能从输入中提取抖音视频 ID：{raw[:80]}", kind="bad_link")


def find_douyin_link(text: str) -> str | None:
    """从一段消息文本里找抖音链接（原文 `_find_douyin_link` 的四个分支）。"""
    if not text:
        return None
    match = re.search(
        r"https?://(?:v|jx)\.douyin\.com/[a-zA-Z0-9_\-]+"
        r"|https?://(?:www|m)\.douyin\.com/(?:video|note|slides)/\d+"
        r"|https?://(?:www\.)?iesdouyin\.com/(?:video|note|slides)/\d+",
        text,
    )
    if match:
        return match.group(0)
    match = re.search(r"(?<!\d)\d{18,20}(?!\d)", text)
    if match:
        return match.group(0)
    return None


def is_douyin_input(text: str) -> bool:
    raw = str(text or "").strip()
    if not raw:
        return False
    if "douyin.com" in raw or "iesdouyin.com" in raw:
        return True
    return bool(re.fullmatch(r"\d{18,20}", raw))


def find_item_list(obj: Any) -> list[dict[str, Any]] | None:
    """递归找 `item_list`（原文 `_find_item_list`，兼容 loaderData 下各种 page key）。"""
    if isinstance(obj, dict):
        items = obj.get("item_list")
        if isinstance(items, list) and items:
            return items
        for value in obj.values():
            found = find_item_list(value)
            if found:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = find_item_list(value)
            if found:
                return found
    return None


def video_url_from_item(item: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """从 item 里取视频直链和 play_token（原文同名函数）。"""
    video = item.get("video") or {}
    play_addr = video.get("play_addr") or {}
    url_list = play_addr.get("url_list") or []
    url: str | None = None
    if url_list:
        url = str(url_list[0]).replace("playwm", "play")
    token = play_addr.get("uri")
    if not token:
        for candidate in url_list:
            match = re.search(r"video_id=([^&]+)", str(candidate))
            if match:
                token = match.group(1)
                break
    return url, str(token) if token else None


# ---------------------------------------------------------------------------
# HTTP 小工具（urllib，一次读、超限即弃）
# ---------------------------------------------------------------------------


def _open(request: urllib.request.Request, *, timeout: float, opener: Any = None) -> Any:
    open_func = opener if opener is not None else urllib.request.urlopen
    return open_func(request, timeout=timeout)


def http_get_bytes(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 60,
    max_bytes: int = MAX_PAGE_BYTES,
    opener: Any = None,
) -> tuple[int, Mapping[str, str], str, bytes]:
    """GET 一个 URL。返回 ``(status, headers, final_url, body)``，超限抛 ``VideoError``。"""
    request = urllib.request.Request(url, headers=dict(headers or {}))
    try:
        with _open(request, timeout=timeout, opener=opener) as response:
            status = int(getattr(response, "status", 0) or 0)
            response_headers = dict(getattr(response, "headers", {}) or {})
            final_url = str(getattr(response, "url", url) or url)
            raw = response.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        close = getattr(exc, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # pragma: no cover
                pass
        raise VideoError(f"HTTP {exc.code}：{url}", kind="http_error") from None
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
        raise VideoError(f"连不上 {url}：{getattr(exc, 'reason', exc)}", kind="transport_error") from None
    if len(raw) > max_bytes:
        raise VideoError(f"响应超过 {max_bytes} 字节上限：{url}", kind="too_large")
    return status, response_headers, final_url, raw


def http_post_json(
    url: str,
    payload: Mapping[str, Any],
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 60,
    max_bytes: int = MAX_PAGE_BYTES,
    opener: Any = None,
) -> tuple[int, Any]:
    """POST 一个 JSON，返回 ``(status, decoded)``。非 JSON 抛 ``VideoError``。"""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    outgoing = {"Content-Type": "application/json", "Accept": "application/json"}
    outgoing.update({str(k): str(v) for k, v in (headers or {}).items()})
    request = urllib.request.Request(url, data=body, headers=outgoing, method="POST")
    try:
        with _open(request, timeout=timeout, opener=opener) as response:
            status = int(getattr(response, "status", 0) or 0)
            raw = response.read(max_bytes)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(2048).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            detail = ""
        finally:
            close = getattr(exc, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # pragma: no cover
                    pass
        raise VideoError(
            f"HTTP {exc.code}：{detail.strip()[:300] or url}", kind="http_error"
        ) from None
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
        raise VideoError(f"连不上 {url}：{getattr(exc, 'reason', exc)}", kind="transport_error") from None
    try:
        return status, json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise VideoError(f"{url} 返回的不是 JSON：{raw[:200]!r}", kind="bad_json") from exc


def build_multipart(
    fields: Mapping[str, str],
    file_field: str,
    filename: str,
    file_bytes: bytes,
    *,
    content_type: str = "video/mp4",
) -> tuple[bytes, str]:
    """手搓 multipart/form-data（标准库没有构造器）。

    返回 ``(body, content_type_header)``。字段顺序按 ``fields`` 的插入序 ——
    与原插件的 `form.add_field` 顺序一致。
    """
    boundary = f"----jarvis{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(f"--{boundary}\r\n".encode())
        parts.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        parts.append(str(value).encode("utf-8"))
        parts.append(b"\r\n")
    parts.append(f"--{boundary}\r\n".encode())
    parts.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'.encode()
    )
    parts.append(f"Content-Type: {content_type}\r\n\r\n".encode())
    parts.append(file_bytes)
    parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


# ---------------------------------------------------------------------------
# 下载器
# ---------------------------------------------------------------------------


class DouyinDownloader:
    """抖音下载器。所有网络调用都走传入的 ``opener``（测试可注入）。"""

    def __init__(self, *, opener: Any = None, user_agent: str = "", timeout: float = 120) -> None:
        self.opener = opener
        self.user_agent = user_agent or IOS_UA
        self.timeout = timeout
        #: 自动注册的 ttwid（原实现靠 aiohttp 的 cookie jar，这里手动存）。
        self.cookies: dict[str, str] = {}

    # -- 内部 -------------------------------------------------------------

    def _headers(self, *, referer: str = "", json_body: bool = False) -> dict[str, str]:
        headers = {"User-Agent": self.user_agent}
        if referer:
            headers["Referer"] = referer
        if json_body:
            headers["Content-Type"] = "application/json"
        if self.cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        return headers

    def _capture_cookies(self, headers: Mapping[str, str]) -> None:
        raw = headers.get("Set-Cookie") or headers.get("set-cookie") or ""
        for piece in str(raw).split(","):
            if "=" not in piece:
                continue
            name, _, rest = piece.partition("=")
            name = name.strip()
            value = rest.split(";", 1)[0].strip()
            if name and value:
                self.cookies[name] = value

    def ensure_ttwid(self) -> bool:
        """注册匿名 ttwid。返回是否拿到了。

        失败**不抛** —— 原文注释写明「游客态有时不需要 ttwid」，所以这里降级。
        """
        if "ttwid" in self.cookies:
            return True
        payload = {
            "region": "cn",
            "aid": 1768,
            "needFid": False,
            "service": "www.iesdouyin.com",
            "union": True,
            "fid": "",
        }
        body = json.dumps(payload).encode()
        request = urllib.request.Request(
            TTWID_REGISTER_URL,
            data=body,
            headers=self._headers(referer="https://www.iesdouyin.com/", json_body=True),
            method="POST",
        )
        try:
            with _open(request, timeout=min(self.timeout, 30), opener=self.opener) as response:
                self._capture_cookies(dict(getattr(response, "headers", {}) or {}))
                data = json.loads(response.read(MAX_PAGE_BYTES).decode("utf-8", "replace") or "{}")
            redirect = data.get("redirect_url") if isinstance(data, dict) else None
            if redirect:
                try:
                    request = urllib.request.Request(
                        str(redirect), headers=self._headers(referer="https://www.iesdouyin.com/")
                    )
                    with _open(request, timeout=min(self.timeout, 30), opener=self.opener) as response:
                        self._capture_cookies(dict(getattr(response, "headers", {}) or {}))
                except Exception:  # noqa: BLE001 - 拿不到 cookie 也能继续试
                    pass
        except (VideoError, urllib.error.URLError, ValueError, OSError):
            return False
        return "ttwid" in self.cookies

    def resolve_short_link(self, text: str) -> str:
        """短链 `v.douyin.com/xxx` 重定向成最终 URL。失败原样返回。"""
        if not re.search(r"(v|jx)\.douyin\.com/", str(text or "")):
            return str(text or "")
        match = re.search(r"https?://(?:v|jx)\.douyin\.com/[a-zA-Z0-9_\-]+", str(text or ""))
        if not match:
            return str(text or "")
        request = urllib.request.Request(match.group(0), headers=self._headers())
        try:
            with _open(request, timeout=min(self.timeout, 30), opener=self.opener) as response:
                return str(getattr(response, "url", match.group(0)) or match.group(0))
        except Exception:  # noqa: BLE001 - 重定向失败时用原文去提 ID
            return str(text or "")

    def probe_play_url(self, video_id: str, referer: str) -> str | None:
        """按清晰度探测可用直链，取体积最大的那个（原文 `_probe_play_url`）。"""
        best: str | None = None
        best_size = 0
        for ratio in PLAY_RATIOS:
            url = f"https://aweme.snssdk.com/aweme/v1/play/?video_id={video_id}&ratio={ratio}"
            headers = self._headers(referer=referer)
            headers["Range"] = "bytes=0-1"
            request = urllib.request.Request(url, headers=headers)
            try:
                with _open(request, timeout=min(self.timeout, 20), opener=self.opener) as response:
                    if int(getattr(response, "status", 200) or 200) >= 400:
                        continue
                    response_headers = dict(getattr(response, "headers", {}) or {})
                    content_range = str(response_headers.get("Content-Range") or "")
                    content_length = str(response_headers.get("Content-Length") or "")
                    size = 0
                    match = re.search(r"/(\d+)\s*$", content_range)
                    if match:
                        size = int(match.group(1))
                    elif content_length.isdigit():
                        size = int(content_length)
                    if size > best_size:
                        best_size = size
                        best = str(getattr(response, "url", url) or url)
            except Exception:  # noqa: BLE001 - 单个清晰度探测失败不影响其它
                continue
        return best

    def parse_share_page(self, page_text: str) -> tuple[str, str | None, str | None]:
        """从 share 页里抠出 `(desc, direct_url, token)`。"""
        match = re.search(r"window\._ROUTER_DATA\s*=\s*(.*?)</script>", page_text, re.S)
        if not match:
            raise VideoError("分享页中未找到 _ROUTER_DATA", kind="parse_error")
        try:
            router = json.loads(match.group(1).strip())
        except ValueError as exc:
            raise VideoError(f"_ROUTER_DATA 解析失败：{exc}", kind="parse_error") from exc
        items = find_item_list(router)
        if not items:
            raise VideoError("_ROUTER_DATA 中未找到视频数据", kind="parse_error")
        item = items[0]
        desc = str(item.get("desc") or "")[:200]
        direct_url, token = video_url_from_item(item)
        return desc, direct_url, token

    # -- 主流程 -----------------------------------------------------------

    def download(self, source: str, dest_dir: str | Path, *, max_mb: int = 200) -> tuple[Path, str]:
        """下载一个抖音视频。返回 ``(路径, 描述)``。"""
        target = Path(dest_dir)
        target.mkdir(parents=True, exist_ok=True)
        resolved = self.resolve_short_link(source)
        video_id = extract_video_id(resolved)

        self.ensure_ttwid()

        referer = f"https://www.iesdouyin.com/share/video/{video_id}/"
        page_text = ""
        for candidate in (referer, f"https://www.douyin.com/video/{video_id}"):
            try:
                status, headers, final_url, raw = http_get_bytes(
                    candidate,
                    headers=self._headers(referer="https://www.iesdouyin.com/"),
                    timeout=min(self.timeout, 30),
                    opener=self.opener,
                )
            except VideoError:
                continue
            self._capture_cookies(headers)
            if status == 200 and raw:
                page_text = raw.decode("utf-8", "replace")
                referer = final_url or candidate
                break
        if not page_text:
            raise VideoError("无法获取抖音分享页（可能被风控或链接失效）", kind="blocked")

        desc, direct_url, token = self.parse_share_page(page_text)
        if token:
            probed = self.probe_play_url(token, referer)
            if probed:
                direct_url = probed
        if not direct_url:
            raise VideoError("未提取到视频直链", kind="no_stream")

        limit = max(1, int(max_mb)) * 1024 * 1024
        _status, _headers, _final, data = http_get_bytes(
            direct_url,
            headers=self._headers(referer=referer),
            timeout=self.timeout,
            max_bytes=limit,
            opener=self.opener,
        )
        if not data:
            raise VideoError("下载到的视频为空", kind="empty_download")
        path = target / f"dv_{video_id}_{int(time.time())}.mp4"
        path.write_bytes(data)
        return path, desc


# ---------------------------------------------------------------------------
# 关键帧抽取（ffmpeg；缺了就明确报）
# ---------------------------------------------------------------------------


def ffmpeg_available() -> dict[str, Any]:
    """探测 ffmpeg / ffprobe 是否可用。工具与错误信息共用这一份。"""
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    return {
        "ffmpeg": ffmpeg,
        "ffprobe": ffprobe,
        "available": bool(ffmpeg and ffprobe),
    }


def probe_duration(video_path: Path, *, runner: Any = None, timeout: float = 30) -> float:
    """读视频时长（秒）。读不到返回 0（原文的 `except: duration = 0`）。"""
    run = runner or subprocess.run
    try:
        result = run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        payload = json.loads(getattr(result, "stdout", "") or "{}")
        return float(payload["format"]["duration"])
    except Exception:  # noqa: BLE001 - 时长拿不到就按 0 处理（原文行为）
        return 0.0


def extract_frames(
    video_path: Path,
    tmp_dir: Path,
    *,
    n_frames: int = 6,
    max_px: int = 640,
    duration: float = 0.0,
    runner: Any = None,
    timeout: float = 30,
) -> list[bytes]:
    """均匀抽 N 帧，返回 JPEG 字节列表。单帧失败跳过（原文行为）。

    抽帧位置：`duration * (i + 0.5) / n`；`duration` 为 0 时退回 `i * 5` 秒。
    缩放：`scale=<max_px>:-1`（保持宽高比）。
    """
    run = runner or subprocess.run
    tmp_dir.mkdir(parents=True, exist_ok=True)
    count = max(1, int(n_frames))
    frames: list[bytes] = []
    for index in range(count):
        second = duration * (index + 0.5) / count if duration else index * 5
        path = tmp_dir / f"f_{video_path.stem}_{index}.jpg"
        try:
            run(
                [
                    "ffmpeg",
                    "-y",
                    "-ss",
                    str(round(second, 1)),
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    "-vf",
                    f"scale={int(max_px)}:-1",
                    str(path),
                ],
                capture_output=True,
                timeout=timeout,
            )
            if path.exists() and path.stat().st_size > 500:
                frames.append(path.read_bytes())
        except Exception:  # noqa: BLE001 - 单帧失败不影响其它帧
            pass
        finally:
            try:
                path.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass
    return frames


def extract_audio(
    video_path: Path,
    tmp_dir: Path,
    *,
    max_seconds: int = 120,
    runner: Any = None,
    timeout: float = 90,
) -> bytes:
    """抽前 N 秒音频（wav 16k mono）。失败返回空 bytes（原文行为）。"""
    run = runner or subprocess.run
    tmp_dir.mkdir(parents=True, exist_ok=True)
    path = tmp_dir / f"a_{video_path.stem}.wav"
    try:
        run(
            [
                "ffmpeg",
                "-y",
                "-t",
                str(int(max_seconds)),
                "-i",
                str(video_path),
                "-vn",
                "-ar",
                "16000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                str(path),
            ],
            capture_output=True,
            timeout=timeout,
        )
        if path.exists() and path.stat().st_size > 1000:
            return path.read_bytes()
    except Exception:  # noqa: BLE001
        return b""
    finally:
        try:
            path.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
    return b""


# ---------------------------------------------------------------------------
# 视觉调用
# ---------------------------------------------------------------------------


def build_vision_message(frames: Sequence[bytes], audio: bytes = "") -> list[dict[str, Any]]:
    """拼 OpenAI 兼容的 `content` 数组（原文结构，顺序：text → audio → images）。"""
    content: list[dict[str, Any]] = [{"type": "text", "text": VISION_PROMPT}]
    if audio:
        content.append(
            {
                "type": "input_audio",
                "input_audio": {
                    "data": base64.b64encode(audio).decode(),
                    "format": "wav",
                },
            }
        )
    for frame in frames:
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{base64.b64encode(frame).decode()}"},
            }
        )
    return content


def parse_vision_response(payload: Any) -> str:
    """从 `/v1/chat/completions` 响应里取正文。"""
    if not isinstance(payload, Mapping):
        raise VideoError("视觉模型返回的结构不对（不是对象）", kind="bad_vision_response")
    error = payload.get("error")
    if error:
        raise VideoError(f"视觉模型报错：{str(error)[:300]}", kind="vision_error")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise VideoError("视觉模型没有返回 choices", kind="bad_vision_response")
    first = choices[0] if isinstance(choices[0], Mapping) else {}
    message = first.get("message") if isinstance(first.get("message"), Mapping) else {}
    text = message.get("content")
    if not isinstance(text, str) or not text.strip():
        raise VideoError("视觉模型返回了空内容", kind="empty_vision_response")
    return text.strip()


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="AI 看视频：抖音链接/视频文件 → 下载 → 关键帧 → 视觉模型总结（partial：需 ffmpeg 与视觉端点）",
    capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
)
class VideoVisionPlugin:
    """下载 + 抽帧 + 视觉总结 + 会话追问。"""

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        self.cfg: dict[str, Any] = {}
        #: 测试注入点。
        self.opener: Any = None
        self.runner: Any = None
        self.state_dir_override: Path | None = None
        self._sessions: dict[str, dict[str, Any]] = {}
        #: 待注入的摘要（会话键 → 文本），`on_llm_request` 消费后清掉。
        self._pending: dict[str, str] = {}
        self.reconfigure(config)
        self._sessions = self._load_sessions()

    def reconfigure(self, config: Mapping[str, Any] | None = None) -> None:
        merged = dict(DEFAULTS)
        merged.update(self.cfg)
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.cfg = merged
        self.api_base = str(merged.get("api_base") or "").strip().rstrip("/")
        self.api_key = str(merged.get("newapi_api_key") or "").strip()
        self.vlm_model = str(merged.get("vlm_model") or "").strip()
        self.workflow_base = str(merged.get("workflow_base_url") or "").strip().rstrip("/")
        self.max_frames = max(1, min(_as_int(merged.get("max_frames"), 6), 6))
        self.frame_max_px = max(64, _as_int(merged.get("frame_max_px"), 640))
        self.max_video_mb = max(1, _as_int(merged.get("max_video_mb"), 200))
        self.max_audio_sec = max(0, _as_int(merged.get("max_audio_sec"), 120))
        self.timeout = max(5, _as_int(merged.get("timeout"), 360))
        self.output_limit = max(0, _as_int(merged.get("output_limit"), 4000))
        self.direct_mode = _as_bool(merged.get("direct_mode"), True)
        self.summary_detail = str(merged.get("summary_detail") or "brief")
        if self.summary_detail not in ("brief", "detailed"):
            self.summary_detail = "brief"
        self.log_enabled = _as_bool(merged.get("log_enabled"), False)

    # -- 依赖 -------------------------------------------------------------

    def tmp_dir(self) -> Path:
        base = self.state_dir_override
        if base is None:
            base = plugin_config.state_dir(PLUGIN_ID)
        target = Path(base) / "tmp"
        target.mkdir(parents=True, exist_ok=True)
        return target

    def sessions_path(self) -> Path:
        base = self.state_dir_override
        if base is None:
            base = plugin_config.state_dir(PLUGIN_ID)
        return Path(base) / "sessions.json"

    def _load_sessions(self) -> dict[str, dict[str, Any]]:
        try:
            raw = self.sessions_path().read_bytes()
        except OSError:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): v for k, v in data.items() if isinstance(v, dict)}

    def _save_sessions(self) -> None:
        try:
            if len(self._sessions) > MAX_SESSIONS:
                ordered = sorted(
                    self._sessions.items(),
                    key=lambda item: float(item[1].get("ts") or 0),
                    reverse=True,
                )[:MAX_SESSIONS]
                self._sessions = dict(ordered)
            self.sessions_path().write_bytes(
                json.dumps(self._sessions, ensure_ascii=False, indent=1).encode("utf-8")
            )
        except OSError as exc:
            _log(f"会话记录保存失败：{exc}", True)

    # -- 会话 -------------------------------------------------------------

    @staticmethod
    def session_key(payload: Mapping[str, Any]) -> str:
        ident = payload.get("ident") if isinstance(payload.get("ident"), Mapping) else {}
        for key in ("session_id", "sender_id"):
            value = ident.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    def remember(self, key: str, summary: str, source: str) -> None:
        if not key:
            return
        self._sessions[key] = {
            "summary": summary[:4000],
            "source": source,
            "ts": time.time(),
        }
        self._save_sessions()

    def recall(self, key: str) -> dict[str, Any] | None:
        if not key:
            return None
        entry = self._sessions.get(key)
        return dict(entry) if entry else None

    # -- 视觉 -------------------------------------------------------------

    def vision_configured(self) -> bool:
        return bool(self.api_base and self.api_key and self.vlm_model)

    def summarize_frames(self, frames: Sequence[bytes], audio: bytes = "") -> str:
        """调 OpenAI 兼容视觉端点。缺配置直接报 ``vision_not_configured``。"""
        if not self.vision_configured():
            raise VideoError(
                "没有配置视觉端点（api_base / newapi_api_key / vlm_model 至少要有一组），"
                "本插件不内置模型",
                kind="vision_not_configured",
            )
        payload = {
            "model": self.vlm_model,
            "messages": [{"role": "user", "content": build_vision_message(frames, audio)}],
        }
        status, data = http_post_json(
            f"{self.api_base}/chat/completions",
            payload,
            headers={"Authorization": f"Bearer {self.api_key}"},
            timeout=self.timeout,
            opener=self.opener,
        )
        text = parse_vision_response(data)
        if self.output_limit and len(text) > self.output_limit:
            text = text[: self.output_limit] + "…（已截断）"
        return text

    def summarize_via_workflow(self, video_path: Path) -> str:
        """回退：把视频交给 video-workflow 服务（multipart）。"""
        if not self.workflow_base:
            raise VideoError(
                "workflow_base_url 没配，且 direct 模式不可用 —— 没有别的总结通道",
                kind="workflow_not_configured",
            )
        fields = {
            "api_base": self.api_base,
            "api_key": self.api_key,
            "model": self.vlm_model,
            "max_frames": str(self.max_frames),
            "summary_detail": self.summary_detail,
        }
        body, content_type = build_multipart(
            fields, "video", video_path.name, video_path.read_bytes()
        )
        request = urllib.request.Request(
            f"{self.workflow_base}/v1/video/understand",
            data=body,
            headers={"Content-Type": content_type, "Accept": "application/json"},
            method="POST",
        )
        try:
            with _open(request, timeout=self.timeout, opener=self.opener) as response:
                raw = response.read(MAX_PAGE_BYTES)
        except urllib.error.HTTPError as exc:
            raise VideoError(f"视频理解服务 HTTP {exc.code}", kind="http_error") from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            raise VideoError(f"连不上视频理解服务：{getattr(exc, 'reason', exc)}", kind="transport_error") from None
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            raise VideoError(f"视频理解服务返回异常：{raw[:300]!r}", kind="bad_json") from None
        if payload.get("code") != 0:
            raise VideoError(
                f"视频理解失败：{payload.get('message', str(payload)[:200])}", kind="workflow_error"
            )
        summary = str((payload.get("data") or {}).get("summary") or "")
        if not summary:
            raise VideoError("视频理解服务未返回总结内容", kind="empty_vision_response")
        return summary[: self.output_limit] + ("…（已截断）" if self.output_limit and len(summary) > self.output_limit else "")

    def summarize(self, video_path: Path) -> tuple[str, str]:
        """总结视频。返回 ``(摘要, 实际走的模式)``。

        `direct` 优先（原文的实测结论），失败回退 workflow。两条都失败时抛
        **最后一条**错误 —— 但错误里带上前一条的原因，否则「为什么回退了还失败」
        查不出来。
        """
        direct_error: VideoError | None = None
        if self.direct_mode:
            tools = ffmpeg_available()
            if not tools["available"]:
                direct_error = VideoError(
                    "direct 模式需要 ffmpeg 与 ffprobe，当前找不到"
                    f"（ffmpeg={tools['ffmpeg']}, ffprobe={tools['ffprobe']}）",
                    kind="ffmpeg_missing",
                )
            else:
                try:
                    tmp = self.tmp_dir()
                    duration = probe_duration(video_path, runner=self.runner)
                    frames = extract_frames(
                        video_path,
                        tmp,
                        n_frames=self.max_frames,
                        max_px=self.frame_max_px,
                        duration=duration,
                        runner=self.runner,
                    )
                    audio = (
                        extract_audio(video_path, tmp, max_seconds=self.max_audio_sec, runner=self.runner)
                        if self.max_audio_sec
                        else b""
                    )
                    if not frames and not audio:
                        raise VideoError("抽帧与抽音频都失败（视频可能损坏）", kind="extract_failed")
                    return self.summarize_frames(frames, audio), "direct"
                except VideoError as exc:
                    direct_error = exc

        try:
            return self.summarize_via_workflow(video_path), "workflow"
        except VideoError as exc:
            if direct_error is not None:
                # 两条都失败时，把**更可诊断**的那条放前面：
                # `workflow_not_configured` 只是「没配」，`direct_error` 才是真原因
                # （ffmpeg 缺失 / 视觉端点没配 / 抽帧失败）。反过来说会让用户
                # 去配 workflow 服务，而真正的问题在别处。
                if exc.kind == "workflow_not_configured":
                    raise VideoError(
                        f"{direct_error}（workflow 回退也没配：{exc}）",
                        kind=direct_error.kind,
                    ) from None
                raise VideoError(
                    f"{exc}（direct 模式也失败：{direct_error}）", kind=exc.kind
                ) from None
            raise

    # -- 主入口 -----------------------------------------------------------

    def look(
        self,
        source: str,
        *,
        question: str = "",
        session_key: str = "",
    ) -> dict[str, Any]:
        """看一个视频（或基于上次总结追问）。返回结构化结果，不抛业务异常。"""
        query = str(question or "").strip()
        if query:
            previous = self.recall(session_key)
            if not previous or not previous.get("summary"):
                return {
                    "ok": False,
                    "error_kind": "no_previous_summary",
                    "error": "当前会话还没有可追问的视频，请先给一个抖音链接或视频文件",
                }
            return {
                "ok": True,
                "mode": "follow_up",
                "question": query,
                "source": previous.get("source"),
                "summary": previous.get("summary"),
                "follow_up_text": (
                    f"以下是我之前对某个视频的总结：\n{previous['summary']}\n\n"
                    f"现在针对这个视频提问：{query}\n"
                    "请基于上面的总结回答；若总结里没有相关信息，说明总结中未包含该细节。"
                ),
            }

        raw = str(source or "").strip()
        if not raw:
            return {"ok": False, "error_kind": "empty_source", "error": "视频来源为空"}

        downloaded: Path | None = None
        try:
            local = Path(raw)
            if local.is_file():
                video_path = local
                label = str(video_path)
            elif is_douyin_input(raw):
                downloader = DouyinDownloader(opener=self.opener, timeout=min(self.timeout, 120))
                video_path, desc = downloader.download(
                    raw, self.tmp_dir(), max_mb=self.max_video_mb
                )
                downloaded = video_path
                label = f"抖音视频（{desc[:60]}）" if desc else "抖音视频"
            else:
                return {
                    "ok": False,
                    "error_kind": "bad_source",
                    "error": "无法识别视频来源：请传抖音链接/纯视频 ID，或本机视频文件路径",
                }

            summary, mode = self.summarize(video_path)
            self.remember(session_key, summary, label)
            return {
                "ok": True,
                "mode": mode,
                "source": label,
                "summary": summary,
                "chars": len(summary),
                "session_saved": bool(session_key),
            }
        except VideoError as exc:
            return {
                "ok": False,
                "error_kind": exc.kind,
                "error": str(exc),
                "source": raw,
                "ffmpeg": ffmpeg_available(),
                "vision_configured": self.vision_configured(),
            }
        finally:
            if downloaded is not None:
                try:
                    downloaded.unlink(missing_ok=True)
                except OSError:
                    pass

    # -- 钩子 -------------------------------------------------------------

    @hook("on_llm_request", priority=100)
    async def inject_summary(self, ctx):
        """把「刚看过的视频总结」插进上下文。

        原文靠 `event.set_extra` + `on_llm_request` 的 extra 传递；Jarvis 没有
        extra，所以插件自己按会话键暂存，这里消费一次即清（幂等：同一轮不会
        被插两遍）。
        """
        payload = ctx.payload if isinstance(ctx.payload, Mapping) else {}
        key = self.session_key(payload)
        notice = self._pending.pop(key, "") if key else ""
        if not notice:
            return Continue()
        messages = payload.get("messages")
        if not isinstance(messages, list):
            return Continue()
        updated = [{"role": "system", "content": notice}] + [
            dict(item) if isinstance(item, Mapping) else item for item in messages
        ]
        out = dict(payload)
        out["messages"] = updated
        return Modified(payload=out)

    # -- 工具 -------------------------------------------------------------

    @tool(
        "video_vision",
        "看一个视频并总结它的主要内容。参数 source 可以是抖音分享链接/纯视频 ID，"
        "或本机上的视频文件绝对路径。用户问「这个视频讲了什么」「帮我看下这个视频」，"
        "或想知道某个视频的内容时调用。同一会话内可以传 question 基于上一次的总结追问。"
        "注意：总结需要部署方配好视觉模型端点；没配时工具会明确报 vision_not_configured。",
        {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "抖音链接/分享文本/纯视频 ID，或本机视频文件绝对路径",
                },
                "question": {
                    "type": "string",
                    "description": "可选。对该视频的追问（基于本会话最近一次总结回答）",
                },
            },
            "required": ["source"],
        },
    )
    async def video_vision(self, args):
        source = str(args.get("source") or "").strip()
        question = str(args.get("question") or "").strip()
        key = str(args.get("session_key") or "").strip()
        result = self.look(source, question=question, session_key=key)
        if result.get("ok") and result.get("mode") in ("direct", "workflow"):
            result["message"] = f"已看完整理（{result['chars']} 字，走 {result['mode']} 通道）"
        return result

    @tool(
        "video_vision_status",
        "查看 AI 看视频插件的状态：视觉端点是否配好、ffmpeg 是否可用、workflow 回退地址、"
        "会话记录数。想看视频一直失败时先调它。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def video_vision_status(self, args):
        tools = ffmpeg_available()
        return {
            "ok": True,
            "plugin_id": PLUGIN_ID,
            "version": VERSION,
            "vision": {
                "configured": self.vision_configured(),
                "api_base": self.api_base,
                "model": self.vlm_model,
                "api_key_configured": bool(self.api_key),
                "protocol": "OpenAI 兼容 /chat/completions，图片走 image_url + data:image/jpeg;base64",
            },
            "ffmpeg": tools,
            "direct_mode": self.direct_mode,
            "workflow_base_url": self.workflow_base,
            "limits": {
                "max_frames": self.max_frames,
                "frame_max_px": self.frame_max_px,
                "max_video_mb": self.max_video_mb,
                "max_audio_sec": self.max_audio_sec,
                "timeout_seconds": self.timeout,
                "output_limit": self.output_limit,
            },
            "sessions": len(self._sessions),
            "capability_gap": {
                "private_auto_parse": False,
                "reason": "Jarvis 的 payload 只有 user_text + ident，没有 is_private_chat / 消息链",
                "ffmpeg_required": not tools["available"],
                "vision_model_required": not self.vision_configured(),
            },
        }

    @tool(
        "video_vision_download",
        "只下载抖音视频到本机临时目录并返回路径与描述，**不做总结**。"
        "想自己处理文件、或只想验证链接能不能下时调用。下载的文件不会被自动删除。",
        {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "抖音链接/分享文本/纯视频 ID"},
                "max_mb": {
                    "type": "integer",
                    "description": "可选。体积上限（MB），默认用插件配置",
                },
            },
            "required": ["source"],
        },
    )
    async def video_vision_download(self, args):
        source = str(args.get("source") or "").strip()
        if not source:
            return {"ok": False, "error_kind": "empty_source", "error": "source 不能为空"}
        limit = max(1, _as_int(args.get("max_mb", self.max_video_mb), self.max_video_mb))
        downloader = DouyinDownloader(opener=self.opener, timeout=min(self.timeout, 120))
        try:
            path, desc = downloader.download(source, self.tmp_dir(), max_mb=limit)
        except VideoError as exc:
            return {"ok": False, "error_kind": exc.kind, "error": str(exc), "source": source}
        return {
            "ok": True,
            "path": str(path),
            "bytes": path.stat().st_size if path.exists() else 0,
            "description": desc,
            "note": "文件留在磁盘上（本工具不自动删）；总结请用 video_vision 或 video_vision_summarize_file",
        }

    @tool(
        "video_vision_summarize_file",
        "总结**本机已存在**的视频文件（不下载）。适合视频已经在服务器上、"
        "或先用 video_vision_download 下好了。需要 ffmpeg 或已配置的 workflow 服务。",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "本机视频文件绝对路径"},
                "save_to_session": {
                    "type": "boolean",
                    "description": "可选。是否记进当前会话（用于追问），默认 false",
                },
            },
            "required": ["path"],
        },
    )
    async def video_vision_summarize_file(self, args):
        raw = str(args.get("path") or "").strip()
        if not raw:
            return {"ok": False, "error_kind": "empty_source", "error": "path 不能为空"}
        path = Path(raw)
        if not path.is_file():
            return {
                "ok": False,
                "error_kind": "file_not_found",
                "error": f"文件不存在：{path}",
            }
        key = str(args.get("session_key") or "").strip() if _as_bool(args.get("save_to_session"), False) else ""
        try:
            summary, mode = self.summarize(path)
        except VideoError as exc:
            return {
                "ok": False,
                "error_kind": exc.kind,
                "error": str(exc),
                "ffmpeg": ffmpeg_available(),
                "vision_configured": self.vision_configured(),
            }
        if key:
            self.remember(key, summary, str(path))
        return {
            "ok": True,
            "mode": mode,
            "summary": summary,
            "chars": len(summary),
            "session_saved": bool(key),
        }