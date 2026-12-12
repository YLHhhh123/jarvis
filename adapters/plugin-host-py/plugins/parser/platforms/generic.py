"""通用网页兜底：``og:`` 元数据。

# 为什么加这个（原插件没有）

原插件的注册表里只有「认得出的平台」。一条没人认的链接在聊天里就是死链 ——
模型看不到标题，用户也拿不到摘要。

``og:`` / ``twitter:`` 的 ``<meta>`` 是**绝大多数站点**都会给的，纯 HTTP 就能拿。
所以这里加一个**优先级最低**的兜底：只有在所有平台都没匹配上、且配置开了
``generic_fallback`` 时才跑。

# 为什么关键词是哨兵串而不是空串

原打算用空关键词 + 「含 http」的正则做兜底，但那会让它抢走所有链接：
空关键词让 ``"" in text`` 恒真，正则又匹配任何 URL，于是「B站链接」也会被
通用解析先吃掉。

这里改成**显式哨兵关键词**（``FALLBACK_KEYWORD``）：``Registry.match`` 只有
在文本真的含这个串时才命中它；而 ``main.parse_text`` 在「所有平台都没认领」
时直接走 ``match_platform("generic", url)`` —— 那条路径不看关键词。这样
两条入口互不干扰。

# 不发请求的条件

- 文本里没有 ``http(s)://``；
- 域名是内网/回环（``localhost`` / ``127.`` / ``10.`` / ``192.168.`` / ``.local``）
  —— 这是 SSRF 防线，不是"安全声明"：让机器人去访问内网地址没有业务意义。
"""

from __future__ import annotations

from typing import Any

from pcore.fetch import html_meta, html_title
from pcore.models import KIND_IMAGE, Author, Media, ParseResult, build_result
from pcore.registry import Match, Registry
from pcore.textutil import find_urls, host_of, normalise_scheme, truncate

PLATFORM = "generic"
#: 触发关键词。**故意选一个正常文本里绝不会出现的串** —— 见模块文档。
FALLBACK_KEYWORD = "\x00generic-fallback\x00"
HEADER = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/132.0.0.0 Safari/537.36"
    ),
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
#: 不允许兜底抓的域名前缀（内网 / 回环 / 链路本地）
BLOCKED_HOST_PREFIXES = (
    "localhost",
    "127.",
    "0.",
    "10.",
    "192.168.",
    "169.254.",
    "::1",
)
BLOCKED_HOST_SUFFIXES = (".local", ".internal", ".localhost")
#: 显式只认这两种内容类型（避免把二进制当 HTML 解）
HTML_TYPES = ("text/html", "application/xhtml+xml", "text/plain")


def host_blocked(host: str) -> bool:
    """内网 / 回环判定。``172.16``–``172.31`` 也拦（私有段）。"""
    if not host:
        return True
    if host.startswith(BLOCKED_HOST_PREFIXES):
        return True
    if host.endswith(BLOCKED_HOST_SUFFIXES):
        return True
    if host.startswith("172."):
        parts = host.split(".")
        if len(parts) >= 2 and parts[1].isdigit() and 16 <= int(parts[1]) <= 31:
            return True
    return False


def pick_url(match: Match, ctx) -> str:
    """从文本里挑一个**可抓的** URL（跳过内网/回环）。

    先看命中片段本身，再退回整条消息 —— 命中片段常常只框住了第一个（可能是
    内网）地址，而用户真正想解析的放在后面。
    """
    for source in (match.text, match.matched.string or ""):
        for url in find_urls(source):
            normalised = normalise_scheme(url)
            if not host_blocked(host_of(normalised)):
                return normalised
    return ""


def build_generic(url: str, html: str, ctx) -> ParseResult:
    """``og:`` / ``<title>`` → 结果。``html`` 为空时只给 URL。"""
    meta = html_meta(html) if html else {}
    title = str(meta.get("title") or "") or (html_title(html) if html else "")
    description = str(meta.get("description") or "")
    image = str(meta.get("image") or "")
    site = str(meta.get("site") or "") or host_of(url)
    canonical = str(meta.get("url") or "") or url

    media: list[Media] = []
    if image:
        media.append(Media(kind=KIND_IMAGE, url=normalise_scheme(image), alt="预览图"))

    notes: list[str] = []
    if not html:
        notes.append("没有抓到页面内容，只给了链接本身")
    elif not title:
        notes.append("页面没有 og:title，也没有 <title>")

    return build_result(
        PLATFORM,
        title=truncate(title, 120),
        text=ctx.clip_text(description),
        url=canonical,
        author=Author(name=site),
        media=ctx.clip_media(media),
        extra={"site": site, "meta_keys": sorted(meta)},
        notes=notes + ctx.take_notes(),
    )


def fetch_generic(ctx, url: str) -> ParseResult:
    """抓一次页面并组结果。非 HTML 内容类型不解析正文。"""
    if not url:
        raise ValueError("没有可抓的 URL（文本里没有公网 http(s) 链接）")
    try:
        resp = ctx.http.fetch(url, headers=HEADER, expect=(200, 203, 206))
    except Exception as exc:  # noqa: BLE001 - 兜底路径失败要有可读信息
        raise ValueError(f"抓取 {url} 失败：{exc}") from exc
    ctype = resp.header("content-type", "").lower()
    if ctype and not any(allowed in ctype for allowed in HTML_TYPES):
        raise ValueError(f"{url} 不是 HTML（content-type={ctype}），不做通用解析")
    return build_generic(url, resp.text, ctx)


def _parse_generic(match: Match, ctx) -> ParseResult:
    url = pick_url(match, ctx)
    if not url:
        raise ValueError("命中了通用兜底，但文本里没有可抓的公网链接")
    return fetch_generic(ctx, url)


def register(reg: Registry) -> None:
    parser = reg.parser(
        PLATFORM,
        needs_cookie=False,
        description="通用网页兜底（og:/twitter: 元数据；仅公网 HTTP(S)）",
        fallback=True,
    )
    # 哨兵关键词：不会被任何真实文本命中，只有在 main.py 显式
    # ``match_platform("generic", url)`` 时才走到这个处理器。
    parser.add(
        FALLBACK_KEYWORD,
        r"(?P<url>https?://[^\s\"'<>\\]+)",
        _parse_generic,
    )


__all__ = [
    "BLOCKED_HOST_PREFIXES",
    "BLOCKED_HOST_SUFFIXES",
    "PLATFORM",
    "build_generic",
    "fetch_generic",
    "host_blocked",
    "pick_url",
    "register",
]
