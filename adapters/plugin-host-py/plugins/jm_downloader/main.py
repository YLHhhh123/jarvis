"""JM 本子查询与下载（由 `astrbot_plugin_jm_downloader` v1.2.0 移植）。

# 原插件解决什么问题

三个指令：

    /jm <ID>             下载本子 → 加密 zip + 封面 + 简介 + 解压密码
    /jm搜 <关键词> [页码]  在站内搜索
    /jm详情 <ID>          看详情（作者、标签、浏览/喜欢/评论数、简介）

下载完把「封面 / 简介 / 压缩包 / 密码」四段内容用合并转发发出去，然后删本地。

# AstrBot 的什么机制迫使它那样实现

1. **`jmcomic` 这个第三方库承担了全部抓取。** 镜像域名探测、加密参数、
   HTML 解析都在库里。插件只调 `client.get_album_detail(aid)` /
   `client.search_site(kw, page)` / `jmcomic.download_album(aid, opt)`。
2. **出站形状按平台分叉。** 原文件的 100 行注释全在讲这一件事：
   aiocqhttp 用 `Nodes([Node(...)])` 合并转发；qq_official 的
   `_parse_to_qqofficial()` 不认 `Nodes`，会**静默丢弃**（`logger.debug`
   之后什么都不做），所以必须拆成 3 条普通消息，一条只带一个媒体段。
   `chain_deliverable()` 是那套「发出去 vs 被吞掉」的预检补丁。
3. **加密用 `pyzipper` 的 AES-256。** 标准库 `zipfile` 不能写加密包，
   所以原插件依赖 `pyzipper` + 随机强密码（`secrets.choice` 从
   大小写+数字+符号里取，直到四类都出现）。
4. **发送后清理。** `shutil.rmtree(task_dir)`，因为容器磁盘小。

# Jarvis 里换成什么

- **`jmcomic` → 自己用 `urllib.request` 打同一组 HTTP 接口。**
  照 `jmcomic` 的行为实现三件事：详情走 `/api/v1/album/<id>`（JSON）、
  搜索走站内 `/search/photos`（HTML，用正则抠 `/album/<id>/` 与标题）、
  每个图片分册走 `/api/v1/photo/<pid>`（JSON，给出文件名列表），
  图片本体在 `<img-base>/media/photos/<pid>/<file>`。
  **这是对 HTTP 表面的重写，不是逐字节复刻库的内部逻辑**：
  镜像域名探测、站点改版后的兜底、加密参数都退化了。
- **`pyzipper` AES → 标准库 `zipfile`（不加密）。** 零依赖约束下没有
  AES 选项，而写一个「有密码但密码没用」的包是骗人。所以：**不生成密码**，
  打一个明文 zip，并在结果里明说「未加密」。
- **出站形状整个删掉。** 宿主只能返回文本，没有合并转发、没有媒体段、
  也没有「一条消息几个媒体」的限制 —— 那 100 行平台适配在 Jarvis 里
  没有对应物。下载结果给出**本地文件路径**，投递交给平台侧。
- **三个能力改成 `@tool`。** 原插件只能用指令，模型无法自己调；
  Jarvis 里 `jm_search` / `jm_detail` / `jm_download` 都是工具。
- **保留 `enabled` / `max_search` / `clean_after_send` / `proxy` 四个配置项**，
  但 `proxy` 只能作用于 `urllib` 的 `ProxyHandler`（http/https 代理；
  socks5 不支持，标准库没有）。

# 状态

partial —— 搜索、详情、逐张下载、打包、清理都能跑；
**投递（把文件发给用户）与加密（AES zip）两处没有对应能力**，
README 里逐条写明。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "jm_downloader"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: 详情与图片分册走 API 域；搜索走站点 HTML。原库会探测多个镜像，
#: 这里只留一个可配置入口 —— 镜像探测需要第三方库的算法。
DEFAULT_API_BASE = "https://www.cdnutc.club"
DEFAULT_WEB_BASE = "https://www.cdnutc.club"
DEFAULT_IMG_BASE = "https://cdn-msp.cdnutc.club"

DEFAULT_MAX_SEARCH = 10
DEFAULT_TIMEOUT = 20

#: 单次响应体上限。详情 JSON 很小，图片按 32 MiB 兜。
MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_IMAGE_BYTES = 32 * 1024 * 1024

#: 认得的图片后缀。原插件用同一个集合判「目录里有没有图」。
IMG_SUFFIX = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp"})

#: 搜索页里抠结果的两种正则。先试带 `video-title` 的结构，再退到裸 /album/ 链接。
_RE_TITLE_BLOCK = re.compile(
    r'<div[^>]*class="[^"]*video-title[^"]*"[^>]*>\s*<a[^>]*href="([^"]*?/album/(\d+)[^"]*)"[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_RE_ALBUM_LINK = re.compile(r'href="([^"]*?/album/(\d+)/?[^"]*)"[^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
_RE_TAG_STRIP = re.compile(r"<[^>]+>")
_RE_PAGECOUNT = re.compile(r'class="[^"]*pagecount[^"]*"[^>]*>\s*(\d+)\s*/\s*(\d+)', re.IGNORECASE)

USER_AGENT = "jarvis-plugin-jm_downloader/0.1.0"


def _load_config() -> dict:
    try:
        raw = (PLUGIN_DIR / "plugin.toml").read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:
        return {}
    section = data.get("config")
    if not isinstance(section, dict):
        return {}
    return {k: v for k, v in section.items() if not isinstance(v, dict)}


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(value, (int, float)):
        return bool(value)
    return default


class JmError(RuntimeError):
    """可预期的失败（连不上 / 解析不出 / 站点改版）。人话，能直接给模型。"""


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass
class AlbumDetail:
    """一本本子的元数据。字段对齐原插件用到的那几个。"""

    album_id: str
    title: str = ""
    author: str = ""
    tags: list[str] = field(default_factory=list)
    works: list[str] = field(default_factory=list)
    description: str = ""
    page_count: int = 0
    photo_ids: list[str] = field(default_factory=list)
    cover_url: str = ""

    def as_text(self) -> str:
        """渲染成原 `_build_album_text` 那种分块文本。"""
        lines = [f"📖 {self.title or self.album_id}"]
        if self.author:
            lines.append(f"👤 作者：{self.author}")
        if self.works:
            lines.append(f"🎯 作品：{'、'.join(self.works[:6])}")
        if self.tags:
            lines.append(f"🏷 标签：{'、'.join(self.tags[:12])}")
        if self.description:
            lines.append(f"📝 简介：{self.description[:200]}")
        lines.append(f"📎 本子ID：{self.album_id}")
        return "\n".join(lines)

    def as_dict(self) -> dict:
        return {
            "album_id": self.album_id,
            "title": self.title,
            "author": self.author,
            "tags": self.tags,
            "works": self.works,
            "description": self.description,
            "page_count": self.page_count,
            "photo_count": len(self.photo_ids),
            "cover_url": self.cover_url,
            "text": self.as_text(),
        }


@dataclass
class SearchHit:
    album_id: str
    title: str
    tags: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"album_id": self.album_id, "title": self.title, "tags": self.tags}


@dataclass
class DownloadResult:
    album_id: str
    title: str
    image_dir: str
    images: int
    zip_path: str = ""
    cover_path: str = ""
    errors: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------


def _first_str(value: Any) -> str:
    """作者/作品字段既可能是字符串也可能是数组，取第一个非空。"""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str) and item.strip():
                return item.strip()
            if isinstance(item, dict):
                name = item.get("name")
                if isinstance(name, str) and name.strip():
                    return name.strip()
    return ""


def _str_list(value: Any) -> list[str]:
    """标签/作品列表：元素可能是字符串或 `{"name": ...}`。"""
    out: list[str] = []
    if isinstance(value, str):
        return [v.strip() for v in re.split(r"[,，]", value) if v.strip()]
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
            elif isinstance(item, dict):
                name = item.get("name")
                if isinstance(name, str) and name.strip():
                    out.append(name.strip())
    return out


def parse_album_json(payload: Any, album_id: str) -> AlbumDetail:
    """把 `/api/v1/album/<id>` 的响应解成 `AlbumDetail`。

    站点改版过几次，字段名不稳。这里按「能认几个认几个」处理，
    一个字段都没有也不会炸 —— 只有 `series` 缺失会被当成真错误（下载无从下手）。
    """
    if not isinstance(payload, dict):
        raise JmError("详情接口返回的不是对象")

    series = payload.get("series")
    photo_ids: list[str] = []
    if isinstance(series, list):
        for item in series:
            if isinstance(item, dict):
                pid = item.get("id")
                if pid is None:
                    pid = item.get("photo_id")
                if pid is not None:
                    photo_ids.append(str(pid))
            elif isinstance(item, (str, int)):
                photo_ids.append(str(item))

    title = _first_str(payload.get("name")) or _first_str(payload.get("title"))
    author = _first_str(payload.get("author")) or _first_str(payload.get("author_name"))
    tags = _str_list(payload.get("tags"))
    works = _str_list(payload.get("works")) or _str_list(payload.get("work"))
    if not works and _first_str(payload.get("series_name")):
        works = [_first_str(payload.get("series_name"))]

    desc = payload.get("description")
    if not isinstance(desc, str):
        desc = "" if desc is None else str(desc)

    page_count = _as_int(payload.get("page_count"), 0)
    if page_count <= 0:
        page_count = _as_int(payload.get("total_page"), 0)

    cover = ""
    image = payload.get("image")
    if isinstance(image, str) and image.strip():
        cover = image.strip()
    elif isinstance(image, dict):
        cover = _first_str(image.get("url"))

    if not photo_ids:
        raise JmError(
            "详情里没有 series（图片分册列表）。可能是站点改版，或者这本需要登录才能看。"
        )

    return AlbumDetail(
        album_id=album_id,
        title=title,
        author=author,
        tags=tags,
        works=works,
        description=desc,
        page_count=page_count or len(photo_ids),
        photo_ids=photo_ids,
        cover_url=cover,
    )


def parse_search_html(html: str, *, limit: int) -> tuple[list[SearchHit], int]:
    """从搜索页 HTML 里抠结果，返回 `(hits, 总页数)`。

    两轮：先试带 `video-title` 的结构（站点正常时的形状），
    抠不到再退到所有 `/album/<id>` 链接。第二轮噪声更多，
    但胜在站点小改版时不至于一条都出不来。
    """
    hits: list[SearchHit] = []
    seen: set[str] = set()

    for pattern in (_RE_TITLE_BLOCK, _RE_ALBUM_LINK):
        for match in pattern.finditer(html or ""):
            album_id = match.group(2)
            if album_id in seen:
                continue
            raw_title = _RE_TAG_STRIP.sub("", match.group(3) or "")
            title = re.sub(r"\s+", " ", raw_title).strip()
            if not title:
                continue
            seen.add(album_id)
            hits.append(SearchHit(album_id=album_id, title=title))
            if len(hits) >= limit:
                return hits, _page_count(html)
        if hits:
            break

    return hits, _page_count(html)


def _page_count(html: str) -> int:
    match = _RE_PAGECOUNT.search(html or "")
    if not match:
        return 0
    return _as_int(match.group(2), 0)


def parse_photo_json(payload: Any) -> list[str]:
    """`/api/v1/photo/<pid>` 的响应 → 图片文件名列表。"""
    if not isinstance(payload, dict):
        raise JmError("图片分册接口返回的不是对象")
    series = payload.get("series")
    if not isinstance(series, list):
        raise JmError("图片分册接口没有 series 字段")
    files: list[str] = []
    for item in series:
        if isinstance(item, str) and item.strip():
            files.append(item.strip())
        elif isinstance(item, dict):
            name = item.get("name") or item.get("file")
            if isinstance(name, str) and name.strip():
                files.append(name.strip())
    return files


class JmClient:
    """零依赖的 JM 抓取客户端。

    所有网络都走 `urllib.request`。`opener` 是测试注入点：传一个
    `(request, timeout) -> response-like` 的可调用对象就能完全离线。
    """

    def __init__(
        self,
        *,
        api_base: str = DEFAULT_API_BASE,
        web_base: str = DEFAULT_WEB_BASE,
        img_base: str = DEFAULT_IMG_BASE,
        proxy: str = "",
        timeout: int = DEFAULT_TIMEOUT,
        opener=None,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.web_base = web_base.rstrip("/")
        self.img_base = img_base.rstrip("/")
        self.timeout = timeout
        self.proxy = proxy.strip()
        self._opener = opener
        self._urlopen = self._build_opener()

    def _build_opener(self):
        """有代理就用 ProxyHandler，没有就走默认 opener。"""
        if not self.proxy:
            return urllib.request.urlopen
        handler = urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy})
        return urllib.request.build_opener(handler).open

    # -- 底层 -------------------------------------------------------------

    def fetch(self, url: str, *, limit: int = MAX_JSON_BYTES) -> bytes:
        """GET 一段字节。三类失败翻成人话。

        `self._opener` 优先（测试注入）；否则用实例上按代理配置建好的 opener。
        """
        opener = self._opener if self._opener is not None else self._urlopen
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with opener(request, timeout=self.timeout) as resp:
                return resp.read(limit)
        except urllib.error.HTTPError as exc:
            # HTTPError 是 tempfile 包装器，必须 close，否则 GC 时漏 socket。
            close = getattr(exc, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # pragma: no cover
                    pass
            raise JmError(f"请求失败 HTTP {exc.code}：{url}") from exc
        except urllib.error.URLError as exc:
            raise JmError(f"连不上：{url}（{getattr(exc, 'reason', exc)}）") from exc
        except TimeoutError as exc:
            raise JmError(f"请求超时（{self.timeout}s）：{url}") from exc

    def fetch_json(self, url: str) -> Any:
        raw = self.fetch(url)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise JmError(f"返回的不是合法 JSON：{url}") from exc

    def fetch_text(self, url: str) -> str:
        raw = self.fetch(url)
        return raw.decode("utf-8", errors="replace")

    # -- 业务 -------------------------------------------------------------

    def album_detail(self, album_id: str) -> AlbumDetail:
        aid = str(album_id).strip()
        if not aid.isdigit():
            raise JmError("本子 ID 必须是纯数字，如 422866")
        payload = self.fetch_json(f"{self.api_base}/api/v1/album/{aid}")
        return parse_album_json(payload, aid)

    def search(self, keyword: str, page: int = 1, *, limit: int = DEFAULT_MAX_SEARCH) -> dict:
        """站内搜索。返回值直接是可给模型的 dict。"""
        kw = str(keyword or "").strip()
        if not kw:
            raise JmError("搜索关键词不能为空")
        query = urllib.parse.urlencode({"search_query": kw, "page": max(1, page)})
        url = f"{self.web_base}/search/photos?{query}"
        html = self.fetch_text(url)
        hits, page_count = parse_search_html(html, limit=limit)
        return {
            "keyword": kw,
            "page": page,
            "page_count": page_count,
            "hits": [h.as_dict() for h in hits],
            "url": url,
        }

    def photo_images(self, photo_id: str) -> list[str]:
        payload = self.fetch_json(f"{self.api_base}/api/v1/photo/{photo_id}")
        files = parse_photo_json(payload)
        return [
            f"{self.img_base}/media/photos/{photo_id}/{urllib.parse.quote(name)}" for name in files
        ]

    def download_album(
        self,
        album_id: str,
        dest: Path,
        *,
        progress=None,
        max_images: int = 0,
    ) -> DownloadResult:
        """把一本下到 `dest` 下。返回 `DownloadResult`，单张失败不中断整本。

        `progress(stage, done, total)` 是可选回调，让工具能把进度写日志。
        `max_images > 0` 只下前 N 张（调参/限额用）。
        """
        detail = self.album_detail(album_id)
        image_dir = dest / str(album_id)
        image_dir.mkdir(parents=True, exist_ok=True)

        errors: list[str] = []
        written = 0
        total = len(detail.photo_ids)
        for index, pid in enumerate(detail.photo_ids, start=1):
            if max_images and written >= max_images:
                break
            try:
                urls = self.photo_images(pid)
            except JmError as exc:
                errors.append(f"分册 {pid}：{exc}")
                continue
            for order, url in enumerate(urls, start=1):
                name = f"{index:03d}_{order:03d}_{Path(urllib.parse.unquote(url)).name}"
                target = image_dir / name
                try:
                    raw = self.fetch(url, limit=MAX_IMAGE_BYTES)
                except JmError as exc:
                    errors.append(f"{pid}/{order}：{exc}")
                    continue
                if not raw:
                    errors.append(f"{pid}/{order}：响应为空")
                    continue
                target.write_bytes(raw)
                written += 1
            if progress is not None:
                try:
                    progress("download", index, total)
                except Exception:  # pragma: no cover - 回调自己坏不该影响下载
                    pass

        cover_path = ""
        if detail.cover_url:
            try:
                raw = self.fetch(detail.cover_url, limit=MAX_IMAGE_BYTES)
                if raw:
                    cover = dest / f"cover{_suffix_of(detail.cover_url)}"
                    cover.write_bytes(raw)
                    cover_path = str(cover)
            except JmError as exc:
                errors.append(f"封面：{exc}")

        return DownloadResult(
            album_id=str(album_id),
            title=detail.title,
            image_dir=str(image_dir),
            images=written,
            cover_path=cover_path,
            errors=errors,
        )


def _suffix_of(url: str) -> str:
    """从 URL 里取后缀，取不到就 `.jpg`。"""
    suffix = Path(urllib.parse.urlparse(url).path).suffix.lower()
    return suffix if suffix in IMG_SUFFIX else ".jpg"


def find_image_dir(root: Path) -> Path | None:
    """递归找第一个含图片的目录（原插件的 `_find_image_dir`）。

    原插件靠这个绕开「按标题建目录、标题里带特殊字符」的问题。
    """
    if not root.is_dir():
        return None
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix.lower() in IMG_SUFFIX:
            return path.parent
    return None


def make_zip(src_dir: Path, zip_path: Path) -> tuple[int, str]:
    """把目录内文件打成一个 **未加密** 的 zip，返回 `(文件数, 警告)`。

    原插件用 `pyzipper` 打 AES-256 加密包并生成 16 位强密码。
    标准库 `zipfile` **不能写加密包**，所以这里只能明文打包，
    并把「未加密」作为警告一路带到结果里 —— 不能让用户以为有密码保护。
    """
    files = [p for p in sorted(src_dir.iterdir()) if p.is_file()] if src_dir.is_dir() else []
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as archive:
        for path in files:
            archive.write(path, arcname=path.name)
    return len(files), "zip 未加密（标准库 zipfile 不能写 AES，原插件的 pyzipper 加密包没有对应实现）"


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


class JmDownloaderPlugin:
    """查询 + 下载。下载放线程池跑，避免卡住宿主的事件循环。"""

    def __init__(self, config: dict | None = None, *, client: JmClient | None = None) -> None:
        merged = _load_config()
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.config = merged

        self.enabled = _as_bool(merged.get("enabled"), True)
        self.max_search = _as_int(merged.get("max_search"), DEFAULT_MAX_SEARCH)
        if self.max_search <= 0:
            self.max_search = DEFAULT_MAX_SEARCH
        self.clean_after_send = _as_bool(merged.get("clean_after_send"), True)
        self.proxy = str(merged.get("proxy") or "").strip()

        work = str(merged.get("work_dir") or "").strip()
        if work:
            self.work_dir = Path(work) if Path(work).is_absolute() else PLUGIN_DIR / work
        else:
            data_root = os.environ.get("JARVIS_DATA_DIR")
            self.work_dir = (
                Path(data_root) / PLUGIN_ID / "downloads"
                if data_root
                else PLUGIN_DIR / "data" / "downloads"
            )

        self.client = client or JmClient(
            api_base=str(merged.get("api_base") or DEFAULT_API_BASE),
            web_base=str(merged.get("web_base") or DEFAULT_WEB_BASE),
            img_base=str(merged.get("img_base") or DEFAULT_IMG_BASE),
            proxy=self.proxy,
            timeout=_as_int(merged.get("timeout"), DEFAULT_TIMEOUT),
        )
        #: 下载是重活，串行跑。原插件用 asyncio.Lock，这里用线程锁 ——
        #: 因为真正的 IO 在 `asyncio.to_thread` 里。
        self._download_lock = threading.Lock()

    def _disabled(self) -> dict:
        return {"ok": False, "error": "JM 插件已停用（[config].enabled = false）"}

    # -- 工具 -------------------------------------------------------------

    @tool(
        "jm_detail",
        "查一本 JM 本子的详情：标题、作者、作品、标签、简介、页数与分册数。"
        "用户给了一个本子 ID 想知道它是什么时调用。",
        {
            "type": "object",
            "properties": {
                "album_id": {"type": "string", "description": "本子 ID（纯数字）"},
            },
            "required": ["album_id"],
        },
    )
    async def jm_detail(self, args):
        if not self.enabled:
            return self._disabled()
        album_id = str(args.get("album_id") or "").strip()
        if not album_id.isdigit():
            return {"ok": False, "error": "本子 ID 必须是纯数字，如 422866"}
        try:
            detail = self.client.album_detail(album_id)
        except JmError as exc:
            return {"ok": False, "error": str(exc), "album_id": album_id}
        return {"ok": True, **detail.as_dict()}

    @tool(
        "jm_search",
        "在 JM 站内搜索本子。返回命中的 ID 与标题列表，配合 jm_detail / jm_download 使用。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "搜索关键词"},
                "page": {"type": "integer", "description": "页码，从 1 开始，可省略"},
            },
            "required": ["keyword"],
        },
    )
    async def jm_search(self, args):
        if not self.enabled:
            return self._disabled()
        keyword = str(args.get("keyword") or "").strip()
        if not keyword:
            return {"ok": False, "error": "关键词不能为空"}
        page = _as_int(args.get("page"), 1)
        if page <= 0:
            page = 1
        try:
            result = self.client.search(keyword, page, limit=self.max_search)
        except JmError as exc:
            return {"ok": False, "error": str(exc), "keyword": keyword, "page": page}
        result["ok"] = True
        if not result["hits"]:
            result["note"] = "没有解析到结果。可能是站点改版导致 HTML 结构变了，或者这一页真的空。"
        return result

    @tool(
        "jm_download",
        "下载一本 JM 本子到本地：逐张存图、打成一个 zip。返回本地路径与文件数。"
        "注意：本宿主只能落盘，不能把文件发给用户 —— 投递需要平台能力。",
        {
            "type": "object",
            "properties": {
                "album_id": {"type": "string", "description": "本子 ID（纯数字）"},
                "max_images": {
                    "type": "integer",
                    "description": "最多下载多少张图，0 或不填表示全部",
                },
            },
            "required": ["album_id"],
        },
    )
    async def jm_download(self, args):
        if not self.enabled:
            return self._disabled()
        album_id = str(args.get("album_id") or "").strip()
        if not album_id.isdigit():
            return {"ok": False, "error": "本子 ID 必须是纯数字，如 422866"}
        max_images = max(0, _as_int(args.get("max_images"), 0))

        # urllib 是阻塞的；放进线程池，别堵住宿主的事件循环
        # （堵住的后果是所有帧都不回，内核会以为宿主死了）。
        import asyncio

        try:
            result = await asyncio.to_thread(self._sync_download, album_id, max_images)
        except JmError as exc:
            return {"ok": False, "error": str(exc), "album_id": album_id}
        except OSError as exc:
            return {"ok": False, "error": f"写文件失败：{exc}", "album_id": album_id}
        return result

    def _sync_download(self, album_id: str, max_images: int) -> dict:
        """同步下载全流程。在线程里跑。"""
        if not self._download_lock.acquire(timeout=1):
            return {"ok": False, "error": "已有一次下载在进行，请稍后再试"}
        try:
            dest = self.work_dir / album_id
            shutil.rmtree(dest, ignore_errors=True)
            dest.mkdir(parents=True, exist_ok=True)

            result = self.client.download_album(album_id, dest, max_images=max_images)
            if result.images == 0:
                return {
                    "ok": False,
                    "error": "一张图都没下下来",
                    "album_id": album_id,
                    "errors": result.errors[:10],
                }

            image_dir = find_image_dir(dest) or Path(result.image_dir)
            zip_path = dest / f"JM_{album_id}.zip"
            count, zip_warning = make_zip(image_dir, zip_path)

            payload = {
                "ok": True,
                "album_id": album_id,
                "title": result.title,
                "images": result.images,
                "image_dir": str(image_dir),
                "zip_path": str(zip_path),
                "zip_entries": count,
                "cover_path": result.cover_path,
                "errors": result.errors[:10],
                "delivery": "unsupported",
                "note": (
                    "文件已经落盘，但本宿主不能把文件发给用户：工具结果只进模型上下文。"
                    "请把路径交给具备媒体投递能力的平台侧，或直接告诉用户去这个路径取。"
                ),
                "zip_warning": zip_warning,
            }
            if self.clean_after_send:
                # 原插件在「发送后」删；这里没有发送动作，所以保留到下一次下载时
                # 由 `shutil.rmtree` 覆盖 —— 删了用户就拿不到了。
                payload["clean_note"] = (
                    "clean_after_send=true 但本宿主没有投递步骤，因此不自动删除；"
                    "下次下载同一本时会先清空旧目录。"
                )
            return payload
        finally:
            self._download_lock.release()

    @tool(
        "jm_status",
        "查看 JM 插件的运行状态：是否启用、工作目录、搜索上限、代理、站点地址。"
        "排查「为什么搜不到 / 下不下来」时先看它。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def jm_status(self, args):
        return {
            "ok": True,
            "enabled": self.enabled,
            "work_dir": str(self.work_dir),
            "max_search": self.max_search,
            "clean_after_send": self.clean_after_send,
            "proxy": self.proxy or "",
            "api_base": self.client.api_base,
            "web_base": self.client.web_base,
            "img_base": self.client.img_base,
            "delivery": "unsupported",
            "zip_encryption": "unsupported",
        }


JmDownloaderPlugin = plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="JM 本子查询与下载：搜索/详情/逐张下载并打包（投递与加密需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS],
)(JmDownloaderPlugin)
