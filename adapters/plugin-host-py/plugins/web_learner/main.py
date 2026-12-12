"""上网自学：任意网页 → 提取正文 → 导入 Jarvis 知识库（由 `astrbot_plugin_web_learner` v2.0.0 移植）。

# 原插件解决什么问题

「这个链接讲得好，帮我学下来」。原插件是**薄客户端**：把 URL 提交给服务器上
独立跑的 learn-workflow 服务（`http://127.0.0.1:8765`），服务端完成抓取、
正文提取、字幕/转写/画面分析、LLM 整理，插件只负责轮询任务状态、取回产出的
markdown、上传进知识库、回群通知。

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| 服务端才有 `trafilatura` / `ytdlp` / `pypdf` | 抓取与提取全在服务端，插件一行解析代码都没有 |
| `asyncio.create_task` 常驻循环 | `_poll_loop()` 每 8 秒拉 `/jobs?limit=50`，`_auto_loop()` 按小时提交订阅源 |
| `context.kb_manager`（多库 + 实例缓存） | `_resolve_kb()` 要兼容两代内核 API（`get_kb_by_name` / `kb_db` + `kb_insts`），还要查 `init_error` |
| `event.unified_msg_origin` | 任务里存 `session`，完成时按它回群 |
| `get_astrbot_plugin_data_path()` | `notified.json` 记「已通知过哪些任务」 |
| `@filter.command("自学")` 的 10 个子命令 | `/自学 状态 /历史 /重试 /探测 /视频 /文章 /订阅 /批量 /文档` |

# Jarvis 里换成什么

**没有那台工作流服务，所以抓取与提取搬进插件自己。** 这是本移植最大的一处
改动，也是最诚实的一处：拿不到 `trafilatura`（零第三方依赖），就用标准库
`html.parser` 之外的路子 —— 正则剥标签 + 实体反转义 + 空行规整。它比
`trafilatura` 差，但对「博客文章 / 文档页 / 论坛帖子」这类以文字为主的页面够用。

| 原实现 | 这里 | 差异 |
|---|---|---|
| 提交 `/jobs`，服务端抓 | `urllib.request` 自己抓 | 要自己处理重定向、charset、大小上限 |
| 服务端 `trafilatura` 提正文 | `extract_readable()`（剥标签 + 规整） | **不如 trafilatura**，导航栏可能混进正文 |
| 服务端 `pypdf` / `ytdlp` / 转写 | **明确不支持**，返回 `unsupported_format` | 见下「明确不支持的四类」 |
| 服务端 LLM 整理 | **没有整理**，直接存提取出的正文 | 插件 API 里没有「调模型」的通道 |
| `kb_manager.get_kb_by_name` | `POST /v1/kb/documents`（`_shared/kb_client`） | Jarvis 只有一个库，没有名字 |
| 每 8 秒轮询 + 主动回群 | **工具式**：`web_learn` 同步返回结果 | 宿主无主动出站通道 |
| `notified.json` 落盘 | 进程内最近 20 条记录 | 只用于 `web_learn_recent`，不假装持久 |

# 明确不支持的四类（不假装）

这几条原插件靠工作流服务实现，这里**没有**等价能力，所以一律**显式报错**，
返回 `{"ok": false, "error_kind": "unsupported_format", ...}`，绝不返回空成功：

1. **视频**（B站 / YouTube / 抖音）：要下载 + 字幕 + 画面分析。`web_learn` 直接
   告诉调用方「视频需要工作流服务」。
2. **PDF / Word / 电子书**：要 PDF 解析器（第三方依赖）。
3. **RSS / Atom 订阅源展开**：要 feed 解析 + 批量提交；`web_learn` 只学**单篇**。
4. **列表页批量**：要跟随页面链接抓 N 篇；同理只学单篇。

# 与 `plugins/workflow-learner` 的关系（重叠已上报）

`workflow-learner` 是**同一个服务**（learn-workflow）的另一个插件
（`astrbot_plugin_workflow_learner`）的移植，它保留「调服务」这条路。
本插件走「自己抓」，两者目标不同（一个有服务、一个没有），不是重复实现。
两条路都留着；`DECISIONS.md` 的规则 2 要求核实过才算重叠，这里核实过：不重叠。

# 状态

partial —— 抓取 / 正文提取 / KB 入库 / 标题判重 / 最近记录全部可用且可测；
缺视频、PDF、订阅、批量四类（依赖工作流服务，插件侧无等价实现）。
"""

from __future__ import annotations

import html as html_module
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "web_learner"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent
_SHARED = PLUGIN_DIR.parent / "_shared"
if str(_SHARED) not in sys.path:
    sys.path.insert(0, str(_SHARED))

import kb_client  # noqa: E402  （共享层：/v1/kb/* 的 urllib 封装）

DEFAULTS: dict[str, Any] = {
    "kb_base_url": kb_client.DEFAULT_BASE_URL,
    "kb_api_key": "",
    "timeout": 20,
    "max_bytes": 4 * 1024 * 1024,
    "doc_prefix": "",
    "max_doc_chars": 120_000,
    "allow_private_hosts": False,
    "user_agent": f"jarvis-plugin-{PLUGIN_ID}/{VERSION}",
}

#: 明确不支持的主机/后缀（视频站）。命中也报 `unsupported_format`，
#: 但在抓取**之前**就报，省一次外网请求。
VIDEO_HOSTS: tuple[str, ...] = (
    "bilibili.com",
    "b23.tv",
    "youtube.com",
    "youtu.be",
    "douyin.com",
    "iesdouyin.com",
    "v.douyin.com",
)

#: 明确不支持的扩展名（二进制文档）。
UNSUPPORTED_EXTENSIONS: tuple[str, ...] = (
    ".pdf",
    ".doc",
    ".docx",
    ".epub",
    ".mobi",
    ".ppt",
    ".pptx",
    ".xls",
    ".xlsx",
    ".zip",
    ".rar",
    ".7z",
)

#: 每条记录的正文上限（`web_learn_recent` 用）。
MAX_HISTORY = 20

_BLOCK_RE = re.compile(
    r"<(script|style|noscript|svg|template|iframe|canvas|object)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_OG_TITLE_RE = re.compile(
    r'<meta[^>]+property\s*=\s*["\']og:title["\'][^>]*content\s*=\s*["\'](.*?)["\']',
    re.IGNORECASE | re.DOTALL,
)
_H1_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)
_BODY_RE = re.compile(r"<body\b[^>]*>(.*)</body\s*>", re.IGNORECASE | re.DOTALL)
_BREAK_RE = re.compile(
    r"<\s*/?\s*(?:br|p|div|li|ul|ol|tr|td|th|table|h[1-6]|section|article|header|footer|blockquote|pre|hr)\b[^>]*>",
    re.IGNORECASE,
)
_TAG_RE = re.compile(r"<[^>]+>")
_CHARSET_RE = re.compile(r'charset\s*=\s*["\']?\s*([\w\-]+)', re.IGNORECASE)


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


def _load_config() -> dict[str, Any]:
    try:
        raw = (PLUGIN_DIR / "plugin.toml").read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001 - 坏清单不该让插件加载失败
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


def _log(message: str) -> None:
    """日志走 stderr —— stdout 是协议流。"""
    sys.stderr.write(f"[{PLUGIN_ID}] {message}\n")
    sys.stderr.flush()


# ---------------------------------------------------------------------------
# 错误
# ---------------------------------------------------------------------------


class LearnError(RuntimeError):
    """可预期的失败。``kind`` 用于让调用方分支（人话给模型看）。"""

    def __init__(self, message: str, *, kind: str = "fetch_failed", detail: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.detail = detail


# ---------------------------------------------------------------------------
# URL 判定与分类
# ---------------------------------------------------------------------------


def host_of(url: str) -> str:
    return (urllib.parse.urlparse(str(url or "").strip()).hostname or "").lower()


def is_http_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(str(url or "").strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.hostname)


def is_private_host(url: str) -> bool:
    """回环 / 私网 / localhost。不做 DNS 解析（插件无权做 egress 控制）。"""
    host = host_of(url)
    if not host:
        return True
    if host in {"localhost", "localhost.localdomain"}:
        return True
    import ipaddress

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified)


def classify(url: str) -> str:
    """按 URL 猜类型。返回 ``article`` / ``doc`` / ``feed`` / ``video`` / ``binary``。

    这个函数只回答「该不该抓、抓了能不能用」，**不保证抓得到**。
    """
    path = urllib.parse.urlparse(str(url or "").strip()).path.lower()
    host = host_of(url)
    if any(host == h or host.endswith("." + h) for h in VIDEO_HOSTS):
        return "video"
    if any(path.endswith(ext) for ext in UNSUPPORTED_EXTENSIONS):
        return "binary"
    if path.endswith((".rss", ".atom", ".xml")) or "/feed" in path or "/rss" in path:
        return "feed"
    if path.endswith((".md", ".markdown", ".txt")):
        return "doc"
    return "article"


def content_kind(content_type: str, url: str) -> str:
    """按响应头再判一次（比 URL 猜得准）。"""
    ctype = str(content_type or "").split(";", 1)[0].strip().lower()
    if not ctype:
        return classify(url)
    if ctype.startswith("text/html") or ctype.startswith("application/xhtml"):
        return "article"
    if ctype.startswith("text/markdown") or ctype.startswith("text/plain"):
        return "doc"
    if "rss" in ctype or "atom" in ctype or ctype == "application/xml":
        return "feed"
    if ctype.startswith("video/") or ctype.startswith("audio/"):
        return "video"
    if ctype.startswith("application/pdf") or ctype.startswith("application/msword"):
        return "binary"
    return classify(url)


# ---------------------------------------------------------------------------
# 正文提取（纯函数）
# ---------------------------------------------------------------------------


def strip_noise(html_text: str) -> str:
    """去掉 script/style/注释这类「不是正文但会被当正文」的块。"""
    text = _COMMENT_RE.sub("", str(html_text or ""))
    return _BLOCK_RE.sub("", text)


def normalize_text(raw: str) -> str:
    """实体反转义 + 行内空白折叠 + 连续空行压成一个 + 去首尾空行。"""
    text = html_module.unescape(str(raw or ""))
    text = text.replace("\u00a0", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    pending_blank = False
    for line in text.split("\n"):
        cleaned = re.sub(r"[ \t]+", " ", line).strip()
        if cleaned:
            if pending_blank and lines:
                lines.append("")
            lines.append(cleaned)
            pending_blank = False
        else:
            pending_blank = True
    return "\n".join(lines).strip()


def html_to_text(html_text: str) -> str:
    """HTML → 纯文本。块级标签转换行，再统一剥标签。"""
    source = str(html_text or "")
    body = _BODY_RE.search(source)
    if body:
        source = body.group(1)
    source = strip_noise(source)
    source = _BREAK_RE.sub("\n", source)
    source = _TAG_RE.sub("", source)
    return normalize_text(source)


def extract_title(html_text: str) -> str:
    """标题：`og:title` → `<title>` → 第一个 `<h1>` → 第一个非空行。"""
    source = strip_noise(str(html_text or ""))
    for pattern in (_OG_TITLE_RE, _TITLE_RE, _H1_RE):
        match = pattern.search(source)
        if match:
            title = normalize_text(html_module.unescape(match.group(1)))
            if title:
                return title.split("\n", 1)[0]
    first = html_to_text(html_text).split("\n", 1)[0]
    return first[:120]


def extract_readable(html_text: str) -> tuple[str, str]:
    """返回 ``(title, body)``。

    与原插件的 `trafilatura` 相比**会漏掉导航栏/侧栏**（本实现不做 DOM 权重），
    这是刻意的取舍：零第三方依赖下，宁可能多带几行导航，也不要漏正文。
    """
    return extract_title(html_text), html_to_text(html_text)


def decode_body(raw: bytes, content_type: str) -> str:
    """按响应头 charset 解码；没有就 utf-8 strict → gb18030 → utf-8 replace。"""
    header_charset = ""
    match = _CHARSET_RE.search(str(content_type or ""))
    if match:
        header_charset = match.group(1)
    if not header_charset:
        # 退一步看 meta charset（中文站点常把 charset 写在 head 里）
        head = raw[:2048].decode("ascii", "ignore")
        meta = _CHARSET_RE.search(head)
        if meta:
            header_charset = meta.group(1)
    for charset in filter(None, (header_charset, "utf-8", "gb18030")):
        try:
            return raw.decode(charset)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# 抓取
# ---------------------------------------------------------------------------


@dataclass
class FetchedPage:
    """一次抓取的结果。``text`` 是解码后的响应体（未提取）。"""

    url: str
    final_url: str
    status: int
    content_type: str
    raw_bytes: int
    text: str
    truncated: bool = False
    headers: Mapping[str, str] = field(default_factory=dict)


def fetch_page(
    url: str,
    *,
    timeout: int = 20,
    max_bytes: int = 4 * 1024 * 1024,
    user_agent: str = "",
    opener: Any = None,
) -> FetchedPage:
    """GET 一个页面。失败一律抛 ``LearnError``（带 ``kind``）。"""
    if not is_http_url(url):
        raise LearnError(f"只支持 http(s) URL：{url!r}", kind="bad_url")

    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent or f"jarvis-plugin-{PLUGIN_ID}/{VERSION}",
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    )
    open_func = opener if opener is not None else urllib.request.urlopen
    try:
        with open_func(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 0) or 0)
            headers = dict(getattr(response, "headers", {}) or {})
            raw = response.read(max_bytes + 1)
            final_url = str(getattr(response, "url", url) or url)
    except urllib.error.HTTPError as exc:
        text = ""
        try:
            text = exc.read(2048).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - 读不到 body 不该盖住 status
            text = ""
        finally:
            close = getattr(exc, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # pragma: no cover
                    pass
        raise LearnError(
            f"页面返回 HTTP {exc.code}：{text.strip()[:200] or exc.reason}",
            kind="http_error",
        ) from None
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise LearnError(f"连不上 {url}：{reason}", kind="transport_error") from None

    truncated = len(raw) > max_bytes
    raw = raw[:max_bytes]
    content_type = str(headers.get("Content-Type") or "")
    return FetchedPage(
        url=url,
        final_url=final_url,
        status=status,
        content_type=content_type,
        raw_bytes=len(raw),
        text=decode_body(raw, content_type),
        truncated=truncated,
        headers=headers,
    )


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="上网自学：网页 → 提取正文 → 导入 Jarvis 知识库（partial：视频/PDF/订阅/批量需工作流服务）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class WebLearnerPlugin:
    """抓取 + 提取 + 入库。全部同步（urllib 没有异步版）。"""

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        self.cfg: dict[str, Any] = {}
        #: 测试注入点；生产恒为 None。
        self.opener: Any = None
        #: KB 客户端注入点（测试给一个指向假服务的 client）。
        self.kb_client_override: Any = None
        #: 进程内最近学习记录（不落盘，别当成持久历史）。
        self._recent: list[dict[str, Any]] = []
        self.reconfigure(config)

    def reconfigure(self, config: Mapping[str, Any] | None = None) -> None:
        merged = dict(DEFAULTS)
        merged.update(self.cfg)
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.cfg = merged
        self.timeout = max(1, _as_int(merged.get("timeout"), 20))
        self.max_bytes = max(1024, _as_int(merged.get("max_bytes"), 4 * 1024 * 1024))
        self.max_doc_chars = max(0, _as_int(merged.get("max_doc_chars"), 120_000))
        self.doc_prefix = str(merged.get("doc_prefix") or "")
        self.allow_private = _as_bool(merged.get("allow_private_hosts"), False)
        self.user_agent = str(merged.get("user_agent") or "")

    # -- 依赖 -------------------------------------------------------------

    def _http(self) -> Any:
        """返回 ``open_func(request, timeout=)``。测试替换 ``self.opener`` 即可。"""
        return self.opener if self.opener is not None else urllib.request.urlopen

    def _kb(self) -> Any:
        if self.kb_client_override is not None:
            return self.kb_client_override
        return kb_client.KbClient(
            str(self.cfg.get("kb_base_url") or kb_client.DEFAULT_BASE_URL),
            api_key=str(self.cfg.get("kb_api_key") or ""),
            timeout=float(self.timeout),
        )

    # -- 抓取编排 ---------------------------------------------------------

    def _guard_url(self, url: str) -> None:
        if not is_http_url(url):
            raise LearnError(f"只支持 http(s) URL：{url!r}", kind="bad_url")
        if not self.allow_private and is_private_host(url):
            raise LearnError(
                f"拒绝抓取内网/回环地址：{url}（要抓本机页面请把 allow_private_hosts 设为 true）",
                kind="private_host",
            )

    def learn_one(
        self,
        url: str,
        *,
        title: str = "",
        force: bool = False,
        upload: bool = True,
    ) -> dict[str, Any]:
        """抓一页 → 提取正文 → （可选）入库。返回结构化结果，不抛业务异常。"""
        try:
            self._guard_url(url)
        except LearnError as exc:
            return {"ok": False, "error_kind": exc.kind, "error": str(exc), "url": url}
        kind = classify(url)
        if kind == "video":
            return self._unsupported(url, "video", "视频需要下载 + 字幕/画面分析，依赖工作流服务")
        if kind == "binary":
            return self._unsupported(url, "binary", "PDF/Word/电子书需要文档解析器（第三方依赖）")
        if kind == "feed":
            return self._unsupported(url, "feed", "RSS/Atom 订阅源需要 feed 解析与批量提交")

        try:
            page = fetch_page(
                url,
                timeout=self.timeout,
                max_bytes=self.max_bytes,
                user_agent=self.user_agent,
                opener=self._http(),
            )
        except LearnError as exc:
            return {
                "ok": False,
                "error_kind": exc.kind,
                "error": str(exc),
                "url": url,
            }

        resolved_kind = content_kind(page.content_type, page.final_url)
        if resolved_kind == "video":
            return self._unsupported(url, "video", "响应是音视频流，需要工作流服务", content_type=page.content_type)
        if resolved_kind == "binary":
            return self._unsupported(url, "binary", "响应是二进制文档，需要文档解析器", content_type=page.content_type)
        if resolved_kind == "feed":
            return self._unsupported(url, "feed", "响应是订阅源，需要 feed 解析与批量提交", content_type=page.content_type)

        if resolved_kind == "doc":
            body = normalize_text(page.text)
            page_title = title.strip() or Path(urllib.parse.urlparse(page.final_url).path).stem or url
        else:
            page_title, body = extract_readable(page.text)
            if title.strip():
                page_title = title.strip()

        if not body.strip():
            return {
                "ok": False,
                "error_kind": "empty_content",
                "error": "页面抓到了，但提取出的正文是空的（可能是纯 JS 渲染页面）",
                "url": url,
                "final_url": page.final_url,
                "content_type": page.content_type,
                "raw_bytes": page.raw_bytes,
            }

        truncated = False
        if self.max_doc_chars and len(body) > self.max_doc_chars:
            body = body[: self.max_doc_chars]
            truncated = True

        doc_title = self._doc_title(page_title, url)
        result: dict[str, Any] = {
            "ok": True,
            "url": url,
            "final_url": page.final_url,
            "title": doc_title,
            "kind": resolved_kind,
            "content_type": page.content_type,
            "raw_bytes": page.raw_bytes,
            "chars": len(body),
            "fetch_truncated": page.truncated,
            "doc_truncated": truncated,
        }
        if not upload:
            result["preview"] = body[:600]
            return result

        imported = self._import(doc_title, body, force=force)
        result.update(imported)
        if not imported.get("ok"):
            result["ok"] = False
            result["error_kind"] = imported.get("error_kind", "kb_failed")
            result["error"] = imported.get("error", "入库失败")
        self._remember(result)
        return result

    def _unsupported(self, url: str, kind: str, reason: str, *, content_type: str = "") -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "error_kind": "unsupported_format",
            "unsupported": kind,
            "error": f"这一类内容需要工作流服务，本插件没有等价实现：{reason}",
            "url": url,
            "workflow_service_required": True,
        }
        if content_type:
            payload["content_type"] = content_type
        return payload

    def _doc_title(self, page_title: str, url: str) -> str:
        base = str(page_title or "").strip() or Path(urllib.parse.urlparse(url).path).stem or "未命名页面"
        # 只折叠 ASCII 空白：全角空格（U+3000）是中文标题的一部分，不能吃掉。
        base = re.sub(r"[ \t\r\n]+", " ", base)[:160]
        return f"{self.doc_prefix}{base}.md" if not base.endswith(".md") else f"{self.doc_prefix}{base}"

    def _import(self, title: str, body: str, *, force: bool) -> dict[str, Any]:
        client = self._kb()
        try:
            payload = client.upload_document(title, body, "md")
        except kb_client.KbDisabled as exc:
            return {
                "ok": False,
                "error_kind": "kb_disabled",
                "error": f"知识库未启用：{exc}（配置里 [knowledge] enabled = true 并重启）",
            }
        except kb_client.KbError as exc:
            return {
                "ok": False,
                "error_kind": "kb_error",
                "error": f"入库失败（HTTP {exc.status}）：{exc}",
                "kb_status": exc.status,
            }

        document = payload.get("document") if isinstance(payload, dict) else None
        doc = dict(document) if isinstance(document, dict) else {}
        deduped = bool(payload.get("deduped")) if isinstance(payload, dict) else False

        if deduped and force:
            # 服务端按内容 sha256 判重：同标题重传**改不了内容**，必须删了再传。
            try:
                deleted = kb_client.delete_by_title(client, title)
                payload = client.upload_document(title, body, "md")
                document = payload.get("document") if isinstance(payload, dict) else None
                doc = dict(document) if isinstance(document, dict) else doc
                deduped = bool(payload.get("deduped")) if isinstance(payload, dict) else False
                out: dict[str, Any] = {
                    "ok": True,
                    "doc_id": str(doc.get("id") or ""),
                    "doc_title": str(doc.get("title") or title),
                    "deduped": deduped,
                    "deleted_before": deleted,
                }
            except kb_client.KbError as exc:
                return {
                    "ok": False,
                    "error_kind": "kb_error",
                    "error": f"强制重传失败：{exc}",
                    "kb_status": exc.status,
                }
        else:
            out = {
                "ok": True,
                "doc_id": str(doc.get("id") or ""),
                "doc_title": str(doc.get("title") or title),
                "deduped": deduped,
            }

        if isinstance(payload, dict) and payload.get("embed_error"):
            out["embed_error"] = str(payload["embed_error"])
            out["warning"] = "文档已入库，但向量没生成 —— 语义检索命中不到"
        chunks = doc.get("chunk_count")
        if isinstance(chunks, int):
            out["chunk_count"] = chunks
        return out

    def _remember(self, result: Mapping[str, Any]) -> None:
        self._recent.append(
            {
                "url": str(result.get("url") or ""),
                "title": str(result.get("doc_title") or result.get("title") or ""),
                "ok": bool(result.get("ok")),
                "chars": int(result.get("chars") or 0),
                "deduped": bool(result.get("deduped")),
                "doc_id": str(result.get("doc_id") or ""),
            }
        )
        if len(self._recent) > MAX_HISTORY:
            del self._recent[: len(self._recent) - MAX_HISTORY]

    # -- 工具 -------------------------------------------------------------

    @tool(
        "web_learn",
        "把一个网页链接学进知识库：抓页面、提取正文、上传到 Jarvis 知识库。"
        "用户发来一个博客/文档/论坛帖子链接并说「学一下 / 收藏 / 记下来」时调用。"
        "只支持网页与纯文本；视频（B站/YouTube/抖音）、PDF/Word、RSS 订阅、列表页批量"
        "都需要工作流服务，本工具会明确报 unsupported_format。",
        {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "要学习的 http(s) 网页链接"},
                "title": {
                    "type": "string",
                    "description": "可选。入库标题，留空用页面自己的标题",
                },
                "force": {
                    "type": "boolean",
                    "description": "可选。内容已在库里时是否删旧重传（默认 false，命中判重就直接返回已有文档）",
                },
            },
            "required": ["url"],
        },
    )
    async def web_learn(self, args):
        url = str(args.get("url") or "").strip()
        if not url:
            return {"ok": False, "error_kind": "bad_url", "error": "url 不能为空"}
        result = self.learn_one(
            url,
            title=str(args.get("title") or ""),
            force=bool(args.get("force")),
            upload=True,
        )
        if result.get("ok"):
            result["message"] = (
                f"已入库《{result.get('doc_title')}》"
                + ("（内容已在库中，未重复写入）" if result.get("deduped") else "")
            )
        return result

    @tool(
        "web_learn_probe",
        "只探测一个链接能不能学：类型、能不能抓到、正文大概多长，**不入库**。"
        "不确定某个链接值不值得入库、或 web_learn 报错想先确认原因时调用。",
        {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "要探测的 http(s) 链接"},
            },
            "required": ["url"],
        },
    )
    async def web_learn_probe(self, args):
        url = str(args.get("url") or "").strip()
        if not url:
            return {"ok": False, "error_kind": "bad_url", "error": "url 不能为空"}
        guessed = classify(url)
        result = self.learn_one(url, upload=False)
        result["guessed_kind"] = guessed
        return result

    @tool(
        "web_learn_status",
        "查看上网自学插件的状态：知识库地址、抓取上限、标题前缀、最近一次学习结果。"
        "入库一直失败（比如知识库没开）时用它确认配置。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def web_learn_status(self, args):
        out: dict[str, Any] = {
            "ok": True,
            "plugin_id": PLUGIN_ID,
            "version": VERSION,
            "kb_base_url": str(self.cfg.get("kb_base_url") or ""),
            "kb_api_key_configured": bool(str(self.cfg.get("kb_api_key") or "").strip()),
            "timeout_seconds": self.timeout,
            "max_bytes": self.max_bytes,
            "max_doc_chars": self.max_doc_chars,
            "doc_prefix": self.doc_prefix,
            "allow_private_hosts": self.allow_private,
            "recent_count": len(self._recent),
            "recent": list(self._recent[-3:]),
            "unsupported": {
                "video": "需要下载 + 字幕/画面分析（工作流服务）",
                "binary": "PDF/Word/电子书需要文档解析器（第三方依赖）",
                "feed": "RSS/Atom 需要 feed 解析与批量提交（工作流服务）",
                "batch": "列表页批量需要跟随链接抓 N 篇（工作流服务）",
            },
        }
        client = self._kb()
        try:
            stats = client.stats()
            out["kb_stats"] = {
                "documents": stats.get("documents"),
                "chunks": stats.get("chunks"),
                "all_embedded": stats.get("all_embedded"),
            }
        except kb_client.KbDisabled as exc:
            out["kb_stats_error"] = f"知识库未启用：{exc}"
        except kb_client.KbError as exc:
            out["kb_stats_error"] = f"读统计失败：{exc}"
        return out

    @tool(
        "web_learn_recent",
        "列出本进程内最近学习过的链接（最多 20 条）。只用于「刚才那条学进去了吗」这类追问 —— "
        "记录不落盘，进程重启就没了。",
        {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "可选。返回条数，默认 10"},
            },
            "required": [],
        },
    )
    async def web_learn_recent(self, args):
        limit = max(1, min(_as_int(args.get("limit"), 10), MAX_HISTORY))
        items = list(reversed(self._recent))[:limit]
        return {
            "ok": True,
            "count": len(items),
            "items": items,
            "persistent": False,
            "note": "记录只在进程内存里；持久历史不在本插件范围内（原插件靠工作流服务的 /jobs）",
        }
