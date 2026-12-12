"""抖音：视频 / 图文（slides）。

# 原实现依赖什么

``iesdouyin.com/share/{ty}/{vid}/`` 的**分享页 HTML 里内嵌的 JSON**：

    <script>window._ROUTER_DATA = {...}</script>

结构是 ``loaderData["video_(id)/page"].videoInfoRes.item_list[0]``（视频）
或 ``loaderData["note_(id)/page"]``（图文）。原插件把它抽成 msgspec 结构体
（``VideoData`` / ``Video`` / ``Image``）。

另一条路是 ``aweme.snssdk.com/aweme/v1/play/?video_id=...`` 播放直链接口，
原插件用它把 ``playwm``（带水印）换成 ``play``（无水印）。

# 零依赖怎么做

1. 短链先跟重定向（``v.douyin.com/xxx`` → ``iesdouyin.com/share/...``）；
2. 拉分享页 HTML，从 ``_ROUTER_DATA`` 后配平取 JSON（``pcore.fetch``）；
3. 按原结构体路径逐个字段取，**取不到就给空**并记一条 note（不编造）；
4. 视频直链：原实现的 ``play_addr.url_list`` 里挑一条，把 ``playwm`` → ``play``。

# 关键坑（原实现也踩过）

- **ttwid**：不带这个匿名 Cookie，iesdouyin 会返回空壳页。原插件专门写了
  ``ensure_ttwid``：POST 到 ``ttwid.bytedance.com/ttwid/union/register/``，
  再 GET 返回的 ``redirect_url`` 收 Cookie。这里照搬，并且**只做一次**。
- **裸数字 ID**：有一条空关键词的处理器，正则是「前后都不是字母数字的 18~20 位
  数字」—— 因为纯数字 ID 也算抖音，所以关键词是空串（``"" in text`` 恒真，
  它永远会进正则阶段，只能靠正则本身收窄）。
"""

from __future__ import annotations

import random
from typing import Any

from pcore.fetch import dig, extract_json_after, script_blocks
from pcore.models import KIND_IMAGE, KIND_VIDEO, Author, Media, ParseResult, build_result
from pcore.registry import Match, Registry
from pcore.redirect import follow_and_reparse
from pcore.textutil import as_int, clean_html, normalise_scheme, query_of

PLATFORM = "douyin"
IOS_HEADER = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
    ),
    "Referer": "https://www.iesdouyin.com/",
}
TTWID_REGISTER_URL = "https://ttwid.bytedance.com/ttwid/union/register/"
#: 分享页的两种类型
NOTE_KINDS = ("video", "note", "slides")


def _ensure_ttwid(ctx) -> bool:
    """确保 jar 里有 ``ttwid``。已有就返回 True，注册成功也 True。

    原实现 ``ensure_ttwid`` 的三步：POST 注册 → 拿 ``redirect_url`` → GET 收 Cookie。
    ``urllib`` 的 ``HTTPCookieProcessor`` 会自动把 ``Set-Cookie`` 塞进 jar，
    所以这里不用手工解析响应头。
    """
    if "ttwid=" in (ctx.http.cookie_header("iesdouyin.com") or ""):
        return True
    payload = {
        "region": "cn",
        "aid": 1768,
        "needFid": False,
        "service": "www.iesdouyin.com",
        "union": True,
        "fid": "",
    }
    headers = dict(IOS_HEADER)
    headers["Content-Type"] = "application/json"
    try:
        resp = ctx.http.request("POST", TTWID_REGISTER_URL, json_body=payload, headers=headers)
    except Exception:  # noqa: BLE001 - 注册失败不该炸整个解析
        return False
    if resp.status >= 400:
        return False
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        body = {}
    callback = ""
    if isinstance(body, dict):
        callback = str(body.get("redirect_url") or "")
    if callback:
        try:
            ctx.http.request("GET", callback, headers=IOS_HEADER, follow_redirects=False)
        except Exception:  # noqa: BLE001
            pass
    return "ttwid=" in (ctx.http.cookie_header("iesdouyin.com") or "")


def _share_url(ty: str, vid: str) -> str:
    """原实现 ``_build_iesdouyin_url``。"""
    kind = ty if ty in NOTE_KINDS else "video"
    return f"https://www.iesdouyin.com/share/{kind}/{vid}/"


def _pick(items: Any) -> str:
    """从 ``url_list`` 里挑一条。原实现用 ``random.choice``，这里保持。

    用 ``random.choice`` 而不是 ``[0]`` 是有意的：抖音的 ``url_list`` 里各条
    互为镜像，固定挑第一条会在某台 CDN 故障时全挂。
    """
    if isinstance(items, list) and items:
        strings = [str(u) for u in items if u]
        if strings:
            return random.choice(strings)
    return ""


def _build_media(data: dict[str, Any], ctx) -> tuple[list[Media], list[str]]:
    """视频/图文 → 媒体列表。返回 ``(media, notes)``。"""
    notes: list[str] = []
    media: list[Media] = []

    video = data.get("video")
    images = data.get("images")

    if isinstance(images, list) and images:
        for entry in images:
            if not isinstance(entry, dict):
                continue
            url = _pick(entry.get("url_list"))
            if url:
                media.append(Media(kind=KIND_IMAGE, url=url))
            inner = entry.get("video")
            if isinstance(inner, dict):
                play = _pick(dig(inner, "play_addr", "url_list", default=[]))
                if play:
                    media.append(
                        Media(
                            kind=KIND_VIDEO,
                            url=play.replace("playwm", "play"),
                            cover=_pick(dig(inner, "cover", "url_list", default=[])),
                            duration=float(as_int(inner.get("duration")) or 0) / 1000.0,
                        )
                    )
        return media, notes

    if isinstance(video, dict):
        play_url = _pick(dig(video, "play_addr", "url_list", default=[]))
        cover = _pick(dig(video, "cover", "url_list", default=[]))
        duration = as_int(video.get("duration"))
        if play_url:
            media.append(
                Media(
                    kind=KIND_VIDEO,
                    url=play_url.replace("playwm", "play"),
                    cover=cover,
                    duration=float(duration or 0) / 1000.0 if duration else 0.0,
                )
            )
        elif cover:
            media.append(Media(kind=KIND_IMAGE, url=cover, alt="封面"))
            notes.append("没拿到播放直链（play_addr 为空），只给了封面")
    else:
        notes.append("这条作品既没有 video 也没有 images")
    return media, notes


def _router_of(html: str) -> dict[str, Any]:
    """从分享页 HTML 里取 ``_ROUTER_DATA``。取不到时退化到「最后一个能解的 script」。"""
    blocks = script_blocks(html)
    for block in blocks:
        if "_ROUTER_DATA" not in block:
            continue
        try:
            data = extract_json_after(block, "_ROUTER_DATA")
        except (LookupError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    # 兜底：有的页面把它塞在别的位置（``window.__INIT_PROPS__`` 等）
    for block in blocks:
        for anchor in ("_ROUTER_DATA", "__INIT_PROPS__", "__NEXT_DATA__"):
            if anchor in block:
                try:
                    data = extract_json_after(block, anchor)
                except (LookupError, ValueError):
                    continue
                if isinstance(data, dict):
                    return data
    raise ValueError("分享页里没有 _ROUTER_DATA")


def _item_of(router: dict[str, Any]) -> dict[str, Any]:
    """``loaderData`` 里找 ``video_(id)/page`` 或 ``note_(id)/page`` 的 item。"""
    loader = router.get("loaderData")
    if not isinstance(loader, dict):
        raise ValueError("_ROUTER_DATA 里没有 loaderData")
    for key in loader:
        if not isinstance(key, str):
            continue
        if not (key.startswith("video_") or key.startswith("note_")):
            continue
        page = loader[key]
        items = dig(page, "videoInfoRes", "item_list", default=None)
        if isinstance(items, list) and items:
            first = items[0]
            if isinstance(first, dict):
                return first
        # 新版结构：``videoInfoRes.item_list`` 换成 ``videoInfoRes.item_list[0].video``
        direct = dig(page, "videoInfoRes", "item_list", 0, default=None)
        if isinstance(direct, dict):
            return direct
    raise ValueError("loaderData 里没有 video_/note_ 页")


def _parse_share_page(ctx, ty: str, vid: str) -> ParseResult:
    """主流程：ttwid → 拉分享页 → 取 JSON → 组结果。"""
    _ensure_ttwid(ctx)
    url = _share_url(ty, vid)
    resp = ctx.http.fetch(url, headers=IOS_HEADER)
    html = resp.text
    router = _router_of(html)
    item = _item_of(router)

    author_raw = item.get("author") if isinstance(item.get("author"), dict) else {}
    author = Author(
        name=str(author_raw.get("nickname") or ""),
        avatar=_pick(dig(author_raw, "avatar_thumb", "url_list", default=[]))
        or _pick(dig(author_raw, "avatar_medium", "url_list", default=[])),
    )

    media, notes = _build_media(item, ctx)
    desc = str(item.get("desc") or "")
    timestamp = as_int(item.get("create_time"))

    return build_result(
        PLATFORM,
        title=clean_html(desc)[:80],
        text=ctx.clip_text(clean_html(desc)),
        url=url,
        author=author,
        timestamp=timestamp,
        media=ctx.clip_media(media),
        extra={
            "aweme_id": vid,
            "kind": ty,
            "duration_ms": as_int(dig(item, "video", "duration", default=None)),
        },
        notes=notes + ctx.take_notes(),
    )


def _parse_short(match: Match, ctx) -> ParseResult:
    """``v.douyin.com/xxx`` / ``jx.douyin.com/xxx`` → 跟重定向再解析。"""
    target = normalise_scheme(match.text)
    # 抖音短链通常是 1~2 跳
    return follow_and_reparse(ctx, target, PLATFORM, max_hops=3)


def _parse_item(match: Match, ctx) -> ParseResult:
    """按 ``vid``（和可选的 ``ty``）走分享页。"""
    groups = match.groups_dict()
    vid = groups.get("vid") or ""
    ty = groups.get("ty") or "video"
    if not vid:
        raise ValueError("抖音 aweme id 为空")
    if not vid.isdigit():
        raise ValueError(f"抖音 id 应该是纯数字，收到 {vid!r}")
    return _parse_share_page(ctx, ty, vid)


def _parse_bare_id(match: Match, ctx) -> ParseResult:
    """裸 19 位数字。原实现把它当 video 处理。"""
    vid = match.group("vid")
    if not vid:
        raise ValueError("抖音 id 为空")
    result = _parse_share_page(ctx, "video", vid)
    result.notes.append("输入里只有一个裸数字 ID，按抖音视频处理（原实现同）")
    return result


def register(reg: Registry) -> None:
    parser = reg.parser(
        PLATFORM,
        needs_cookie=False,
        description="抖音视频/图文（iesdouyin 分享页 + _ROUTER_DATA）",
    )

    parser.add("v.douyin", r"v\.douyin\.com/[a-zA-Z0-9_\-]+", _parse_short)
    parser.add("jx.douyin", r"jx\.douyin\.com/[a-zA-Z0-9_\-]+", _parse_short)

    # 照片/图文/视频三种页面共用一个处理器
    parser.add(
        "iesdouyin",
        r"iesdouyin\.com/share/(?P<ty>slides|video|note)/(?P<vid>\d+)",
        _parse_item,
    )
    parser.add(
        "m.douyin",
        r"m\.douyin\.com/share/(?P<ty>slides|video|note)/(?P<vid>\d+)",
        _parse_item,
    )
    parser.add(
        "jingxuan.douyin",
        r"jingxuan\.douyin\.com/m/(?P<ty>slides|video|note)/(?P<vid>\d+)",
        _parse_item,
    )
    parser.add("douyin", r"douyin\.com/(?P<ty>video|note)/(?P<vid>\d+)", _parse_item)
    parser.add("aweme_id", r"aweme_id[=:/\s]+(?P<vid>\d{10,})", _parse_item)
    parser.add("aweme", r"aweme/(?P<vid>\d{10,})", _parse_item)

    # 空关键词：只会被「整条消息就是一个 19 位数字」命中。
    # 必须放最后注册 —— 注册表按关键词长度降序排，空串天然排最后，
    # 但同长度内按平台内注册序，所以这里靠后写更稳。
    parser.add("", r"(?<![A-Za-z0-9_/=:%?&.\-])(?P<vid>\d{18,20})(?!\d)", _parse_bare_id)


__all__ = ["PLATFORM", "register"]
