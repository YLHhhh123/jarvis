"""TikTok：视频 / 短链。

# 原实现依赖什么

``tiktok.py`` 只有一条 ``@handle``，靠 ``yt-dlp``（``downloader.ytdlp_extract_info``）
拿元数据，再下载视频。

零依赖条件下有两条可行路线：

1. ``oEmbed``（``https://www.tiktok.com/oembed?url=...``）—— 官方、免鉴权，
   返回 ``title`` / ``author_name`` / ``author_url`` / ``thumbnail_url`` / ``html``。
   拿不到视频直链，但元数据齐。
2. 页面里内嵌的 ``__UNIVERSAL_DATA_FOR_REHYDRATION__`` JSON —— 能拿到播放地址，
   但结构随版本变、常有反爬壳。

这里**先走 oEmbed**（稳定），拿不到再退回页面 JSON（尽力）。两条都失败就
抛错，不编造。

# 与原实现的差

- 不下载视频（原实现 ``ytdlp_download_video``）—— 直链交给平台侧；
- 不拿 ``channel_id``（TikTok 用 ``author_uniqueId``，不是 YouTube 的 channel）。
"""

from __future__ import annotations

from typing import Any

from pcore.fetch import dig, extract_json_after, script_blocks
from pcore.models import KIND_IMAGE, KIND_VIDEO, Author, Media, ParseResult, build_result
from pcore.registry import Match, Registry
from pcore.redirect import follow_and_reparse
from pcore.textutil import clean_html, normalise_scheme, truncate

PLATFORM = "tiktok"
OEMBED = "https://www.tiktok.com/oembed"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/132.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.tiktok.com/",
}
#: 页面里内嵌数据的那几个锚点（按命中率排）
PAGE_ANCHORS = (
    "__UNIVERSAL_DATA_FOR_REHYDRATION__",
    "SIGI_STATE",
    "__NEXT_DATA__",
)


def _via_oembed(ctx, url: str) -> dict[str, Any] | None:
    """oEmbed。404/非 JSON 时返回 None（让调用方退回页面解析）。"""
    try:
        data = ctx.http.fetch_json(OEMBED, params={"url": url}, headers=HEADERS)
    except Exception:  # noqa: BLE001 - 这是「尽量」路径，失败要能降级
        return None
    return data if isinstance(data, dict) and data.get("title") else None


def _item_from_page(html: str) -> dict[str, Any] | None:
    """从页面内嵌 JSON 里找 ``itemStruct``。找不到给 None。"""
    for anchor in PAGE_ANCHORS:
        for block in script_blocks(html):
            if anchor not in block:
                continue
            try:
                data = extract_json_after(block, anchor)
            except (LookupError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            found = _find_item_struct(data)
            if found:
                return found
    return None


def _find_item_struct(node: Any, depth: int = 0) -> dict[str, Any] | None:
    """递归找 ``itemStruct``。TikTok 会把它埋在不同层级。"""
    if depth > 8:
        return None
    if isinstance(node, dict):
        candidate = node.get("itemStruct")
        if isinstance(candidate, dict) and candidate:
            return candidate
        for value in node.values():
            found = _find_item_struct(value, depth + 1)
            if found:
                return found
    elif isinstance(node, list):
        for value in node[:20]:
            found = _find_item_struct(value, depth + 1)
            if found:
                return found
    return None


def _build_from_item(item: dict[str, Any], ctx) -> ParseResult:
    """``itemStruct`` → ParseResult。结构参照 TikTok 的 web 端字段名。"""
    author_raw = item.get("author") if isinstance(item.get("author"), dict) else {}
    author = Author(
        name=str(author_raw.get("nickname") or author_raw.get("uniqueId") or ""),
        avatar=str(author_raw.get("avatarThumb") or author_raw.get("avatarMedium") or ""),
    )
    desc = str(item.get("desc") or "")
    cover = str(dig(item, "video", "cover", default="") or dig(item, "video", "originCover", default="") or "")
    duration = dig(item, "video", "duration", default=None)
    play = str(dig(item, "video", "playAddr", default="") or "")

    media: list[Media] = []
    if play:
        media.append(
            Media(
                kind=KIND_VIDEO,
                url=play,
                cover=cover,
                duration=float(duration or 0),
            )
        )
    elif cover:
        media.append(Media(kind=KIND_IMAGE, url=cover, alt="封面"))

    for image in item.get("imagePost", {}).get("images", []) if isinstance(item.get("imagePost"), dict) else []:
        url = str(dig(image, "imageURL", "urlList", 0, default="") or "")
        if url:
            media.append(Media(kind=KIND_IMAGE, url=url))

    return build_result(
        PLATFORM,
        title=clean_html(desc)[:80],
        text=ctx.clip_text(clean_html(desc)),
        url=str(item.get("shareUrl") or ""),
        author=author,
        timestamp=dig(item, "createTime", default=None),
        media=ctx.clip_media(media),
        extra={
            "video_id": str(item.get("id") or ""),
            "stats": item.get("stats") if isinstance(item.get("stats"), dict) else {},
        },
        notes=ctx.take_notes(),
    )


def _parse_video(match: Match, ctx) -> ParseResult:
    """主入口：oEmbed 优先，页面 JSON 兜底。"""
    url = normalise_scheme(match.text)
    oembed = _via_oembed(ctx, url)
    if oembed is not None:
        cover = str(oembed.get("thumbnail_url") or "")
        media: list[Media] = []
        if cover:
            media.append(Media(kind=KIND_IMAGE, url=cover, alt="封面"))
            media.append(Media(kind=KIND_VIDEO, url=url, cover=cover))
        return build_result(
            PLATFORM,
            title=clean_html(str(oembed.get("title") or ""))[:80],
            text=ctx.clip_text(clean_html(str(oembed.get("title") or ""))),
            url=url,
            author=Author(
                name=str(oembed.get("author_name") or ""),
                avatar="",
                description=str(oembed.get("author_url") or ""),
            ),
            media=media,
            extra={
                "source": "oembed",
                "author_url": str(oembed.get("author_url") or ""),
                "width": oembed.get("width"),
                "height": oembed.get("height"),
            },
            notes=[
                "TikTok 的播放直链需要签名（msToken/X-Bogus），本移植只给 oEmbed 元数据"
            ]
            + ctx.take_notes(),
        )

    # 退回页面解析
    resp = ctx.http.fetch(url, headers=HEADERS)
    item = _item_from_page(resp.text)
    if item is None:
        raise ValueError("TikTok 的 oEmbed 与页面内嵌数据都没拿到有效条目")
    result = _build_from_item(item, ctx)
    if result.notes and not any("页面" in n for n in result.notes):
        result.notes.append("结果来自页面内嵌 JSON，结构随 TikTok 版本可能变动")
    return result


def _parse_short(match: Match, ctx) -> ParseResult:
    """``vt.tiktok.com/xxx`` / ``vm.tiktok.com/xxx``：跟重定向。"""
    return follow_and_reparse(ctx, normalise_scheme(match.text), PLATFORM, max_hops=3)


def register(reg: Registry) -> None:
    parser = reg.parser(
        PLATFORM,
        needs_cookie=False,
        description="TikTok（oEmbed 元数据；播放直链需签名，未搬）",
    )
    parser.add(
        "tiktok.com",
        r"(?:www|vt|vm)\.tiktok\.com/[A-Za-z0-9._?%&+\-=/#@]*",
        _parse_video,
    )
    parser.add("tiktok", r"tiktok\.com/@[A-Za-z0-9._]+/video/\d+", _parse_video)


__all__ = ["PLATFORM", "register"]
