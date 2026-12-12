"""小红书：笔记（图文 / 视频）。

# 原实现的两条路

``xhs.py`` 先试 ``/explore/<id>?<长 query>``，失败退回 ``/discovery/item/<id>?<query>``
—— 这两个路径在服务端是同一个笔记的两个入口，但**风控策略不同**，所以原实现
``try/except`` 兜一层。

两条路都是：拉 HTML → 从内嵌 JSON 里取

    note.noteDetailMap[<xhs_id>].note

这个 JSON 在页面里的锚点，各版本叫法不同（``window.__INITIAL_STATE__``）。
注意它**不是合法 JSON**：小红书会在里面塞 ``undefined``，原实现靠 ``json5``
或正则预处理。这里用「替换 ``undefined`` → ``null``」再解，并记一条 note。

# 关键坑

- **``xsec_token`` 必须跟着 query 一起带**。笔记 id 单独打不开，会跳登录墙。
  原实现的 ``@handle`` 正则特意把 ``(?P<query>...)`` 整段捕下来就是为了这个。
- **``xsec_source`` / ``app_platform``** 是可选的，但缺了会降级成「网页版」。
- 图片地址在 ``imageList[].urlDefault``，视频在 ``video.media.stream.h264[].masterUrl``。

# 明确没搬

- 评论（要登录）；
- ``xhslink.cn`` 那种短链的 JS 二次跳转（只跟 HTTP 302）。
"""

from __future__ import annotations

import re
from typing import Any

from pcore.fetch import dig
from pcore.models import KIND_IMAGE, KIND_VIDEO, Author, Media, ParseResult, build_result
from pcore.registry import Match, Registry
from pcore.redirect import follow_and_reparse
from pcore.textutil import as_float, as_int, clean_html, normalise_scheme

PLATFORM = "xhs"
BASE = "https://www.xiaohongshu.com"
HEADER = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
    ),
    "accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,"
        "image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
    ),
    "origin": "https://www.xiaohongshu.com",
    "x-requested-with": "XMLHttpRequest",
    "sec-fetch-site": "same-origin",
    "sec-fetch-mode": "cors",
    "sec-fetch-dest": "empty",
}
#: 页面内嵌 JSON 的候选锚点
ANCHORS = ("__INITIAL_STATE__", "__INIT_PROPS__")
#: 小红书会往 JSON 里塞裸 ``undefined``
UNDEFINED_RE = re.compile(r"(?<=[:,\[])\s*undefined\s*(?=[,}\]])")


def _load_state(html: str) -> dict[str, Any]:
    """从 HTML 里取 ``__INITIAL_STATE__``，容忍 ``undefined``。"""
    from pcore.fetch import extract_json_after, script_blocks

    blocks = script_blocks(html)
    last_error = ""
    for anchor in ANCHORS:
        for block in blocks:
            if anchor not in block:
                continue
            cursor = block.find(anchor)
            while cursor >= 0:
                tail = block[cursor:]
                # 先原样解，失败就先把 undefined 换成 null 再解
                for candidate in (tail, UNDEFINED_RE.sub("null", tail)):
                    try:
                        data = extract_json_after(candidate, anchor)
                    except (LookupError, ValueError) as exc:
                        last_error = str(exc)
                        continue
                    if isinstance(data, dict):
                        return data
                    last_error = f"{anchor} 解出来的不是对象"
                cursor = block.find(anchor, cursor + len(anchor))
    raise ValueError(f"小红书页面里没有可解析的笔记数据（{last_error or '无锚点'}）")


def note_of(state: dict[str, Any], xhs_id: str) -> dict[str, Any]:
    """``note.noteDetailMap[id].note``。id 缺失时退化到「唯一的那个 note」。"""
    detail_map = dig(state, "note", "noteDetailMap", default={}) or {}
    if isinstance(detail_map, dict):
        entry = detail_map.get(xhs_id)
        if isinstance(entry, dict):
            note = entry.get("note")
            if isinstance(note, dict) and note:
                return note
        # 页面把 id 换成了别的前缀时，取第一个有内容的
        for value in detail_map.values():
            if isinstance(value, dict):
                note = value.get("note")
                if isinstance(note, dict) and note:
                    return note
    # 另一种结构：``noteData`` / ``noteDetail``
    for path in (("note", "noteData"), ("noteDetail",), ("noteDetailMap",), ("noteData",)):
        candidate = dig(state, *path, default=None)
        if isinstance(candidate, dict) and candidate.get("imageList"):
            return candidate
    raise ValueError(f"找不到笔记 {xhs_id} 的详情")


def media_of(note: dict[str, Any], ctx) -> list[Media]:
    """``imageList`` + ``video`` → 媒体列表。"""
    media: list[Media] = []
    note_type = str(note.get("type") or "normal")

    video_url = ""
    if note_type == "video":
        video = note.get("video")
        if isinstance(video, dict):
            # 新版：``media.stream.h264[].masterUrl``
            streams = dig(video, "media", "stream", "h264", default=None)
            if isinstance(streams, list):
                for stream in streams:
                    if isinstance(stream, dict) and stream.get("masterUrl"):
                        video_url = str(stream["masterUrl"])
                        break
            if not video_url:
                video_url = str(dig(video, "consumer", "originVideoKey", default="") or "")
                if video_url and not video_url.startswith("http"):
                    video_url = "https://sns-video-bd.xhscdn.com/" + video_url

    images: list[str] = []
    image_list = note.get("imageList")
    if isinstance(image_list, list):
        for image in image_list:
            if not isinstance(image, dict):
                continue
            url = str(image.get("urlDefault") or image.get("url") or "")
            if not url:
                # ``infoList[].url`` 是另一套字段
                for info in image.get("infoList") or []:
                    if isinstance(info, dict) and info.get("url"):
                        url = str(info["url"])
                        break
            if url:
                images.append(url)

    cover = images[0] if images else ""
    if video_url:
        media.append(Media(kind=KIND_VIDEO, url=video_url, cover=cover))
    for url in images:
        media.append(Media(kind=KIND_IMAGE, url=url))
    return media


def build_note(note: dict[str, Any], xhs_id: str, ctx) -> ParseResult:
    """把 ``note`` 对象转成结果。"""
    user = note.get("user") if isinstance(note.get("user"), dict) else {}
    author = Author(
        name=str(user.get("nickname") or user.get("nickName") or ""),
        avatar=str(user.get("avatar") or user.get("image") or ""),
    )
    title = str(note.get("title") or "")
    desc = clean_html(str(note.get("desc") or ""))
    timestamp = as_int(note.get("time") or note.get("createTime"))
    interact = note.get("interactInfo") if isinstance(note.get("interactInfo"), dict) else {}

    notes: list[str] = []
    if not ctx.has_cookies(PLATFORM):
        notes.append(
            "小红书匿名访问常被降级：能拿到标题与图片，但正文/评论可能为空或跳登录墙"
        )

    return build_result(
        PLATFORM,
        title=title or desc[:40],
        text=ctx.clip_text(desc),
        url=f"{BASE}/explore/{xhs_id}",
        author=author,
        timestamp=timestamp,
        media=ctx.clip_media(media_of(note, ctx)),
        extra={
            "note_id": xhs_id,
            "type": str(note.get("type") or "normal"),
            "interact": {
                "liked": str(interact.get("likedCount") or ""),
                "collected": str(interact.get("collectedCount") or ""),
                "comment": str(interact.get("commentCount") or ""),
            },
        },
        keyword="",
        notes=notes + ctx.take_notes(),
    )


def _fetch_note(ctx, url: str, xhs_id: str) -> ParseResult:
    resp = ctx.http.fetch(url, headers=HEADER)
    state = _load_state(resp.text)
    note = note_of(state, xhs_id)
    return build_note(note, xhs_id, ctx)


def _parse_note(match: Match, ctx) -> ParseResult:
    """主入口。原实现的顺序：先 ``explore``，失败退 ``discovery/item``。"""
    groups = match.groups_dict()
    query = groups.get("query") or ""
    xhs_id = groups.get("xhs_id") or ""
    if not xhs_id:
        raise ValueError("小红书笔记 id 为空")

    # ``query`` 里带着 ``xsec_token``，是打开笔记的必要条件；没有它时直接用 id。
    first = f"{BASE}/explore/{query or xhs_id}"
    try:
        result = _fetch_note(ctx, first, xhs_id)
        result.keyword = match.keyword
        return result
    except Exception as first_error:  # noqa: BLE001 - 与原实现的两路口径一致
        fallback = f"{BASE}/discovery/item/{query or xhs_id}"
        try:
            result = _fetch_note(ctx, fallback, xhs_id)
        except Exception as second_error:  # noqa: BLE001
            raise ValueError(
                f"小红书两条路径都失败：explore={first_error}；discovery={second_error}"
            ) from second_error
        result.notes.append(f"explore 路径失败（{first_error}），已退回 discovery/item")
        result.keyword = match.keyword
        return result


def _parse_short(match: Match, ctx) -> ParseResult:
    """``xhslink.com`` / ``xhslink.cn`` 短链。"""
    return follow_and_reparse(ctx, normalise_scheme(match.text), PLATFORM, max_hops=3)


def register(reg: Registry) -> None:
    parser = reg.parser(
        PLATFORM,
        needs_cookie=True,
        description="小红书笔记（页面 __INITIAL_STATE__；匿名常降级，Cookie 可提升完整度）",
    )
    parser.add("xhslink.com", r"xhslink\.com/[A-Za-z0-9._?%&+=/#@\-]+", _parse_short)
    parser.add("xhslink.cn", r"xhslink\.cn/[A-Za-z0-9._?%&+=/#@\-]+", _parse_short)
    parser.add(
        "xiaohongshu.com",
        r"(?:explore|discovery/item)/(?P<query>(?P<xhs_id>[0-9a-zA-Z]+)\?[A-Za-z0-9._%&+=/#@\-]+)",
        _parse_note,
    )
    # 不带 query 的短形式（``/explore/<id>`` 结尾）也认，否则分享时被截断就失配
    parser.add(
        "xiaohongshu.com/note",
        r"xiaohongshu\.com/(?:explore|discovery/item)/(?P<xhs_id>[0-9a-zA-Z]{16,})",
        _parse_note,
    )


__all__ = ["PLATFORM", "build_note", "media_of", "note_of", "register"]
