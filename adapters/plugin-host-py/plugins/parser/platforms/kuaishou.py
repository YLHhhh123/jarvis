"""快手：短视频 / 图集。

# 原实现依赖什么

``kuaishou.py`` 只有三条 ``@handle``（``v.kuaishou.com`` / ``kuaishou.com`` /
``chenzhongtech.com``），核心是：短链 → 页面 ``<script>`` 里的
``window.__APOLLO_STATE__``（或 ``__NUXT__``）JSON，取 ``photo`` 对象。

零依赖换成同一套：拉 HTML → 找锚点 → 配平取 JSON → 按 Apollo 的
``<Type>:<id>`` 引用表解析。

# Apollo 状态的特殊之处

``__APOLLO_STATE__`` 不是普通嵌套 JSON，而是**扁平引用表**：

    {"defaultClient": {"VisionVideoDetailPhoto:3xyz": {...}, "VisionVideoDetailAuthor:3abc": {...}}}

``visibility`` 等字段可能存成 ``{"__ref": "VisionVideoDetailAuthor:3abc"}``。
所以取完对象还要 ``deref()`` 一层。

# 明确没搬

- ``/fw/photo/<id>`` 的签名接口（要 ``sig``/``__NS_sig3``，属 JS 逆向范畴）；
  这里只解页面内嵌数据。
"""

from __future__ import annotations

from typing import Any

from pcore.fetch import dig, extract_json_after, script_blocks
from pcore.models import KIND_IMAGE, KIND_VIDEO, Author, Media, ParseResult, build_result
from pcore.registry import Match, Registry
from pcore.redirect import follow_chain
from pcore.textutil import as_int, clean_html, normalise_scheme

PLATFORM = "kuaishou"
HEADER = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 15; SM-G998B) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/132.0.0.0 Mobile Safari/537.36"
    ),
    "Referer": "https://v.kuaishou.com/",
}
ANCHORS = ("__APOLLO_STATE__", "__NUXT__", "__INITIAL_STATE__")


def deref(table: dict[str, Any], node: Any, depth: int = 0) -> Any:
    """展开 ``{"__ref": "Type:id"}``。超深或环时返回原节点。"""
    if depth > 4:
        return node
    if isinstance(node, dict) and "__ref" in node and len(node) <= 2:
        target = table.get(str(node["__ref"]))
        if target is not None:
            return deref(table, target, depth + 1)
        return {}
    return node


def photo_table(state: dict[str, Any]) -> dict[str, Any]:
    """把 ``defaultClient``（或根）当引用表返回。"""
    client = state.get("defaultClient")
    if isinstance(client, dict):
        return client
    return state if isinstance(state, dict) else {}


def find_photo(state: dict[str, Any]) -> dict[str, Any]:
    """在引用表里找第一个 ``*Photo:*`` 且带 caption / photoUrl 的条目。"""
    table = photo_table(state)
    fallback: dict[str, Any] | None = None
    for key, value in table.items():
        if not isinstance(key, str) or not key.endswith(tuple("Photo")) and "Photo:" not in key:
            continue
        if not isinstance(value, dict):
            continue
        if value.get("photoUrl") or value.get("caption") or value.get("manifest"):
            return value
        if fallback is None:
            fallback = value
    if fallback is not None:
        return fallback
    # 有的页面把 photo 直接塞成 ``{"photo": {...}}``
    direct = dig(state, "photo", default=None)
    if isinstance(direct, dict) and direct:
        return direct
    raise ValueError("快手页面里没有 photo 数据")


def _video_url(photo: dict[str, Any], table: dict[str, Any]) -> str:
    """取播放地址。优先级与原页面一致：``photoUrl`` > ``manifest`` 的 ``adaptationSet``。"""
    direct = photo.get("photoUrl")
    if isinstance(direct, str) and direct:
        return direct
    manifest = deref(table, photo.get("manifest"))
    if isinstance(manifest, str):
        return manifest
    if isinstance(manifest, dict):
        sets = manifest.get("adaptationSet")
        if isinstance(sets, list):
            for entry in sets:
                if not isinstance(entry, dict):
                    continue
                for rep in entry.get("representation") or []:
                    if isinstance(rep, dict) and rep.get("url"):
                        return str(rep["url"])
    for key in ("srcNoMark", "playUrl"):
        value = photo.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def build_photo(state: dict[str, Any], ctx, *, keyword: str = "") -> ParseResult:
    table = photo_table(state)
    photo = find_photo(state)

    author_raw = deref(table, photo.get("author"))
    if not isinstance(author_raw, dict):
        author_raw = {}
    author = Author(
        name=str(author_raw.get("name") or author_raw.get("userName") or ""),
        avatar=str(author_raw.get("headUrl") or author_raw.get("avatar") or ""),
    )

    caption = clean_html(str(photo.get("caption") or ""))
    cover = str(photo.get("coverUrl") or photo.get("cover") or "")
    duration_ms = as_int(photo.get("duration"))

    media: list[Media] = []
    video = _video_url(photo, table)
    if video:
        media.append(
            Media(
                kind=KIND_VIDEO,
                url=video,
                cover=cover,
                duration=float(duration_ms or 0) / 1000.0 if duration_ms else 0.0,
            )
        )
    elif cover:
        media.append(Media(kind=KIND_IMAGE, url=cover, alt="封面"))

    # 图集
    for image in photo.get("imageUrls") or photo.get("images") or []:
        if isinstance(image, list):
            continue
        url = image if isinstance(image, str) else str(dig(image, "url", default="") or "")
        if url:
            media.append(Media(kind=KIND_IMAGE, url=url))

    notes: list[str] = []
    if not video:
        notes.append("没拿到播放地址（photoUrl 与 manifest 都为空），只给了封面/图集")

    return build_result(
        PLATFORM,
        title=caption[:60],
        text=ctx.clip_text(caption),
        url=str(photo.get("shareUrl") or photo.get("photoUrl") or ""),
        author=author,
        timestamp=as_int(photo.get("timestamp") or photo.get("createTime")),
        media=ctx.clip_media(media),
        extra={
            "photo_id": str(photo.get("id") or photo.get("photoId") or ""),
            "liked": as_int(photo.get("likedCount")),
            "view": as_int(photo.get("viewCount")),
        },
        keyword=keyword,
        notes=notes + ctx.take_notes(),
    )


def _load_state(html: str) -> dict[str, Any]:
    last = ""
    for anchor in ANCHORS:
        for block in script_blocks(html):
            if anchor not in block:
                continue
            try:
                data = extract_json_after(block, anchor)
            except (LookupError, ValueError) as exc:
                last = str(exc)
                continue
            if isinstance(data, dict):
                return data
    raise ValueError(f"快手页面里没有可解析的内嵌数据（{last or '无锚点'}）")


def _parse_page(ctx, url: str, keyword: str) -> ParseResult:
    resp = ctx.http.fetch(url, headers=HEADER)
    state = _load_state(resp.text)
    return build_photo(state, ctx, keyword=keyword)


def _parse_link(match: Match, ctx) -> ParseResult:
    """``v.kuaishou.com`` / ``kuaishou.com/short-video`` / ``chenzhongtech.com/fw/photo``。

    短链要跟一次重定向；长链直接拉。
    """
    raw = normalise_scheme(match.text)
    # 短链（v.kuaishou / chenzhongtech）要走跳转，长链直接打
    is_short = any(tag in raw for tag in ("v.kuaishou.com", "chenzhongtech.com"))
    target = follow_chain(ctx, raw, max_hops=4) if is_short else raw
    return _parse_page(ctx, target, match.keyword)


def register(reg: Registry) -> None:
    parser = reg.parser(
        PLATFORM,
        needs_cookie=False,
        description="快手短视频/图集（页面内嵌 Apollo 状态；播放地址尽力而为）",
    )
    parser.add("v.kuaishou", r"v\.kuaishou\.com/[A-Za-z\d._?%&+\-=/#]+", _parse_link)
    parser.add(
        "kuaishou",
        r"(?:www\.)?kuaishou\.com/[A-Za-z\d._?%&+\-=/#]+",
        _parse_link,
    )
    parser.add(
        "chenzhongtech",
        r"(?:v\.m\.)?chenzhongtech\.com/fw/[A-Za-z\d._?%&+\-=/#]+",
        _parse_link,
    )


__all__ = ["PLATFORM", "build_photo", "deref", "find_photo", "photo_table", "register"]
