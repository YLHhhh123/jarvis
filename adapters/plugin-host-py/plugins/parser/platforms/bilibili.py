"""B站：视频 / 动态 / 图文 / 直播 / 番剧链接。

# 原实现依赖什么

``bilibili-api-python`` + ``curl_cffi``（浏览器指纹伪装）+ ``msgspec`` 结构体。
拿的东西是 ``/x/web-interface/view``（视频）、``/x/polymer/web-dynamic/v1/detail``
（动态）、``/x/polymer/web-dynamic/v1/opus/detail``（图文）、房间信息接口（直播）。

零依赖条件下换成**直接打这几个 web 端 JSON 接口**。差别：

| 项 | 原实现 | 这里 |
| --- | --- | --- |
| 视频流地址 | ``get_download_url`` + 选流器（DASH 排序、编码偏好） | 只拿 ``cid`` 与标题，**不给直链**（要签名 + 防盗链，见 README） |
| 图文节点 | ``OpusInfo`` 结构体逐节点拼 | 读 ``opus.module_content`` 的 ``paragraphs`` |
| 风控 | ``curl_cffi`` 的 chrome131 指纹 | 普通 UA + Referer，**可能被 -352 拦**（见 README） |
| AI 总结 | cookie 有效时调 ``get_ai_conclusion`` | 不搬（要登录态） |

# 关键词表

原插件的 8 条 ``@handle`` 全部保留，正则逐字照抄 —— 它们是「链接长什么样」的
唯一真源，改了就等于改了识别范围。额外加一条 ``b23.tv``（原插件在
``_parse_short_link`` 里单独处理，这里走同一个注册表）。
"""

from __future__ import annotations

from typing import Any

from pcore.fetch import dig
from pcore.models import KIND_IMAGE, KIND_VIDEO, Author, Media, ParseResult, build_result
from pcore.registry import Match, Registry
from pcore.redirect import follow_and_reparse
from pcore.textutil import as_float, as_int, clean_html, normalise_scheme, query_of, truncate

PLATFORM = "bilibili"
API_VIEW = "https://api.bilibili.com/x/web-interface/view"
API_DYNAMIC = "https://api.bilibili.com/x/polymer/web-dynamic/v1/detail"
API_OPUS = "https://api.bilibili.com/x/polymer/web-dynamic/v1/opus/detail"
API_ROOM = "https://api.live.bilibili.com/room/v1/Room/get_info"
API_NAVCARD = "https://api.bilibili.com/x/web-interface/nav/stat"

HEADERS = {
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
    "Accept": "application/json, text/plain, */*",
}


def _api(ctx, url: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """打一个 B站 API 并检查 ``code``。``code != 0`` 时抛 ``ValueError`` 带原文。"""
    data = ctx.http.fetch_json(url, params=params, headers=HEADERS)
    if not isinstance(data, dict):
        raise ValueError(f"B站返回的不是对象：{type(data).__name__}")
    code = as_int(data.get("code"))
    if code not in (0, None):
        message = str(data.get("message") or data.get("msg") or "")
        raise ValueError(f"B站 API code={code} message={message}")
    payload = data.get("data")
    return payload if isinstance(payload, dict) else {}


def _author_of(owner: Any) -> Author:
    if not isinstance(owner, dict):
        return Author()
    return Author(
        name=str(owner.get("name") or ""),
        avatar=str(owner.get("face") or ""),
    )


def _stat_line(stat: Any) -> str:
    """把统计数据拼成一行。与原 ``formatted_stats_info`` 的字段与单位一致。"""
    if not isinstance(stat, dict):
        return ""
    pairs = (
        ("👍", stat.get("like")),
        ("🪙", stat.get("coin")),
        ("⭐", stat.get("favorite")),
        ("↩️", stat.get("share")),
        ("💬", stat.get("reply")),
        ("👀", stat.get("view")),
        ("💭", stat.get("danmaku")),
    )
    parts: list[str] = []
    for label, value in pairs:
        num = as_int(value)
        if num is None:
            continue
        shown = f"{num / 10000:.1f}万" if num > 10000 else str(num)
        parts.append(f"{label} {shown}")
    return " ".join(parts)


def _parse_video(match: Match, ctx) -> ParseResult:
    """``/x/web-interface/view`` —— bvid 或 aid 二选一，分 P 用 ``page_num``。"""
    groups = match.groups_dict()
    bvid = groups.get("bvid") or ""
    avid = as_int(groups.get("avid"))
    page_num = as_int(groups.get("page_num")) or 1

    params: dict[str, Any] = {}
    if bvid:
        params["bvid"] = bvid
    elif avid is not None:
        params["aid"] = avid
    else:
        raise ValueError("既没有 bvid 也没有 avid")

    data = _api(ctx, API_VIEW, params=params)
    bvid = str(data.get("bvid") or bvid)
    title = str(data.get("title") or "")
    desc = str(data.get("desc") or "")
    pages = data.get("pages")
    duration = as_int(data.get("duration")) or 0
    timestamp = as_int(data.get("pubdate"))
    cover = str(data.get("pic") or "")

    # 分 P：原实现 ``extract_info_with_page`` 用 ``(page_num-1) % len(pages)`` 取模，
    # 所以 p=999 会绕回第一集，而不是报错。
    page_index = 0
    page_label = ""
    if isinstance(pages, list) and len(pages) > 1:
        page_index = (page_num - 1) % len(pages)
        page = pages[page_index]
        if isinstance(page, dict):
            page_label = str(page.get("part") or "")
            duration = as_int(page.get("duration")) or duration
            cover = str(page.get("first_frame") or cover)
            timestamp = as_int(page.get("ctime")) or timestamp

    url = f"https://bilibili.com/{bvid}"
    if page_index > 0:
        url += f"?p={page_index + 1}"

    if page_label:
        title = f"{title} | 分集 - {page_label}"

    notes: list[str] = []
    stat_line = _stat_line(data.get("stat"))
    if stat_line:
        notes.append(f"统计：{stat_line}")
    if data.get("cid") is None and not bvid:
        notes.append("未取到 cid，无法提供视频流直链")
    notes.append(
        "视频流直链需要 bilibili 的签名与 Referer 防盗链，本移植不下载媒体，"
        "只返回视频页 URL 与元数据"
    )

    contents: list[Media] = []
    if cover:
        contents.append(Media(kind=KIND_IMAGE, url=cover, alt="封面"))
    contents.append(
        Media(kind=KIND_VIDEO, url=url, cover=cover, duration=float(duration or 0))
    )

    text_parts = []
    if desc:
        text_parts.append(f"简介: {desc}")
    return build_result(
        PLATFORM,
        title=title,
        text="\n".join(text_parts),
        url=url,
        author=_author_of(data.get("owner")),
        timestamp=timestamp,
        media=ctx.clip_media(contents),
        extra={
            "bvid": bvid,
            "aid": as_int(data.get("aid")),
            "cid": as_int(data.get("cid")),
            "page_index": page_index,
            "page_num": page_num,
            "pages": len(pages) if isinstance(pages, list) else 1,
            "stats": data.get("stat") if isinstance(data.get("stat"), dict) else {},
            "duration_seconds": duration,
        },
        keyword=match.keyword,
        notes=notes + ctx.take_notes(),
    )


def _parse_dynamic(match: Match, ctx) -> ParseResult:
    """动态详情。图片在 ``item.modules.module_dynamic`` 与 ``major.draw.items``。"""
    dynamic_id = match.group("dynamic_id")
    if not dynamic_id:
        raise ValueError("动态 id 为空")
    data = _api(ctx, API_DYNAMIC, params={"id": dynamic_id})
    item = data.get("item")
    if not isinstance(item, dict):
        raise ValueError("动态详情缺 item")

    modules = item.get("modules") if isinstance(item.get("modules"), dict) else {}
    author_mod = modules.get("module_author") if isinstance(modules.get("module_author"), dict) else {}
    dynamic_mod = modules.get("module_dynamic") if isinstance(modules.get("module_dynamic"), dict) else {}

    title = ""
    desc_text = ""
    desc = dynamic_mod.get("desc")
    if isinstance(desc, dict):
        title = str(desc.get("text") or "")
        desc_text = str(desc.get("text") or "")

    media: list[Media] = []
    major = dynamic_mod.get("major")
    if isinstance(major, dict):
        opus = major.get("opus")
        if isinstance(opus, dict):
            title = str(opus.get("title") or title)
            for paragraph in dig(opus, "summary", "rich_text_nodes", default=[]) or []:
                if isinstance(paragraph, dict) and paragraph.get("type") == "RICH_TEXT_NODE_TYPE_TEXT":
                    desc_text += str(paragraph.get("text") or "")
            for pic in dig(opus, "pics", default=[]) or []:
                if isinstance(pic, dict) and pic.get("url"):
                    media.append(Media(kind=KIND_IMAGE, url=str(pic["url"])))
        draw = major.get("draw")
        if isinstance(draw, dict):
            for entry in draw.get("items") or []:
                if isinstance(entry, dict) and entry.get("src"):
                    media.append(Media(kind=KIND_IMAGE, url=str(entry["src"])))
        archive = major.get("archive")
        if isinstance(archive, dict):
            title = str(archive.get("title") or title)
            cover = str(archive.get("cover") or "")
            if cover:
                media.append(Media(kind=KIND_IMAGE, url=cover, alt="视频封面"))
            bvid = str(archive.get("bvid") or "")
            if bvid:
                media.append(
                    Media(
                        kind=KIND_VIDEO,
                        url=f"https://bilibili.com/{bvid}",
                        cover=cover,
                        duration=float(as_int(archive.get("duration_text")) or 0),
                    )
                )

    notes: list[str] = []
    if not media:
        notes.append("这条动态没有图片或视频")
    return build_result(
        PLATFORM,
        title=title,
        text=ctx.clip_text(clean_html(desc_text)),
        url=f"https://t.bilibili.com/{dynamic_id}",
        author=Author(
            name=str(author_mod.get("name") or ""),
            avatar=str(author_mod.get("face") or ""),
        ),
        timestamp=as_int(author_mod.get("pub_ts")),
        media=ctx.clip_media(media),
        extra={"dynamic_id": dynamic_id, "type": str(item.get("type") or "")},
        keyword=match.keyword,
        notes=notes + ctx.take_notes(),
    )


def _parse_opus(match: Match, ctx) -> ParseResult:
    """图文动态（``/opus/<id>``）。节点按 ``paragraphs`` 顺序拼图文块。"""
    opus_id = match.group("opus_id") or match.group("read_id")
    if not opus_id:
        raise ValueError("opus id 为空")
    data = _api(ctx, API_OPUS, params={"id": opus_id})
    if not data:
        raise ValueError("opus 详情为空")
    item = data.get("item") if isinstance(data.get("item"), dict) else data

    author = Author(
        name=str(dig(item, "basic", "name", default="") or ""),
        avatar=str(dig(item, "basic", "avatar", default="") or ""),
    )
    title = str(dig(item, "basic", "title", default="") or "")
    paragraphs = dig(item, "modules", "module_content", "paragraphs", default=[]) or []

    media: list[Media] = []
    buffer: list[str] = []
    for paragraph in paragraphs:
        if not isinstance(paragraph, dict):
            continue
        text_node = paragraph.get("text")
        if isinstance(text_node, dict):
            nodes = text_node.get("nodes") or []
            for node in nodes:
                if isinstance(node, dict) and node.get("word"):
                    buffer.append(str(node.get("word")))
        pic = paragraph.get("pic")
        if isinstance(pic, dict) and pic.get("url"):
            media.append(
                Media(
                    kind=KIND_IMAGE,
                    url=str(pic["url"]),
                    text=truncate("".join(buffer).strip(), 300),
                    alt="图文",
                )
            )
            buffer = []

    tail = "".join(buffer).strip()
    return build_result(
        PLATFORM,
        title=title,
        text=ctx.clip_text(tail),
        url=f"https://bilibili.com/opus/{opus_id}",
        author=author,
        timestamp=as_int(dig(item, "basic", "pub_time", default=None)),
        media=ctx.clip_media(media),
        extra={"opus_id": opus_id},
        keyword=match.keyword,
        notes=ctx.take_notes(),
    )


def _parse_live(match: Match, ctx) -> ParseResult:
    """直播间信息。原实现还把封面与关键帧都下载了，这里只给 URL。"""
    room_id = match.group("room_id")
    if not room_id:
        raise ValueError("直播间 id 为空")
    data = _api(ctx, API_ROOM, params={"room_id": room_id})
    media: list[Media] = []
    cover = str(data.get("user_cover") or data.get("keyframe") or "")
    if cover:
        media.append(Media(kind=KIND_IMAGE, url=cover, alt="直播间封面"))
    if data.get("keyframe"):
        media.append(Media(kind=KIND_IMAGE, url=str(data["keyframe"]), alt="关键帧"))
    return build_result(
        PLATFORM,
        title=str(data.get("title") or f"直播间 {room_id}"),
        text=str(data.get("description") or ""),
        url=f"https://live.bilibili.com/{room_id}",
        author=Author(name=str(data.get("uname") or ""), avatar=str(data.get("user_cover") or "")),
        media=ctx.clip_media(media),
        extra={
            "room_id": as_int(room_id),
            "online": as_int(data.get("online")),
            "live_status": as_int(data.get("live_status")),
        },
        keyword=match.keyword,
        notes=["直播流地址需要 WSS 握手与签名，本移植只返回房间信息"] + ctx.take_notes(),
    )


def _parse_favlist(match: Match, ctx) -> ParseResult:
    """收藏夹。原实现只取第一页（20 条）并给每个视频一个封面。"""
    fav_id = match.group("fav_id")
    if not fav_id:
        raise ValueError("收藏夹 id 为空")
    url = "https://api.bilibili.com/x/v3/fav/resource/list"
    data = _api(ctx, url, params={"media_id": fav_id, "ps": 20, "pn": 1})
    medias = dig(data, "medias", default=[]) or []
    info = data.get("info") if isinstance(data.get("info"), dict) else {}
    upper = info.get("upper") if isinstance(info.get("upper"), dict) else {}
    media: list[Media] = []
    for entry in medias:
        if not isinstance(entry, dict):
            continue
        cover = str(entry.get("cover") or "")
        media.append(
            Media(
                kind=KIND_IMAGE,
                url=cover,
                text=str(entry.get("title") or ""),
                alt="收藏",
            )
        )
    return build_result(
        PLATFORM,
        title=str(info.get("title") or f"收藏夹 {fav_id}"),
        text=f"共 {as_int(data.get('media_count')) or len(medias)} 个视频",
        url=f"https://space.bilibili.com/{upper.get('mid') or ''}/favlist?fid={fav_id}",
        author=Author(name=str(upper.get("name") or ""), avatar=str(upper.get("face") or "")),
        media=ctx.clip_media(media),
        extra={"fav_id": as_int(fav_id), "count": len(medias)},
        keyword=match.keyword,
        notes=["收藏夹只取第一页（20 条），与原实现一致"] + ctx.take_notes(),
    )


def _parse_short(match: Match, ctx) -> ParseResult:
    """短链（``b23.tv`` / ``bili2233.cn``）：跟一次 302 再回到注册表匹配。"""
    return follow_and_reparse(ctx, normalise_scheme(match.text), PLATFORM, max_hops=1)


def _parse_bm_audio(match: Match, ctx) -> ParseResult:
    """``bm<BV号>``：要音频。原实现走 ``extract_download_urls`` 的 audio 流。"""
    bvid = match.group("bvid") or ""
    if not bvid:
        raise ValueError("缺少 bvid")
    page_num = as_int(match.group("page_num")) or 1
    return build_result(
        PLATFORM,
        title=f"BiliBili_audio_{bvid}",
        url=f"https://bilibili.com/{bvid}",
        extra={"bvid": bvid, "page_num": page_num, "audio_requested": True},
        keyword=match.keyword,
        notes=[
            "音频流需要 bilibili 的 DASH 签名（wbi + referer 防盗链），"
            "本移植不签名、不下载，只记下请求意图"
        ] + ctx.take_notes(),
    )


def register(reg: Registry) -> None:
    """把 B站的处理器都挂上。正则与原插件 ``core/parsers/bilibili/__init__.py`` 一致。"""
    parser = reg.parser(
        PLATFORM,
        needs_cookie=False,
        description="B站视频/动态/图文/直播/收藏夹（web API，无签名下载）",
    )

    # -- 短链 -----------------------------------------------------------
    parser.add("b23.tv", r"b23\.tv/[A-Za-z\d\._?%&+\-=/#]+", _parse_short)
    parser.add("bili2233", r"bili2233\.cn/[A-Za-z\d\._?%&+\-=/#]+", _parse_short)

    # -- 视频（BV / av）--------------------------------------------------
    # 裸 BV/av/bm 一律**整串锚定**（``^...$``）。不锚的话 ``bmBV1xx411c7mD``
    # 会先命中 ``BV`` 那条（两个关键词都是 2 字符，同长度按平台内注册序），
    # 于是「要音频」的意图被吃掉。原实现也是锚定的。
    parser.add(
        "BV",
        r"^(?P<bvid>BV[0-9a-zA-Z]{10})(?:\s)?(?P<page_num>\d{1,3})?$",
        _parse_video,
    )
    parser.add(
        "/BV",
        r"bilibili\.com(?:/video)?/(?P<bvid>BV[0-9a-zA-Z]{10})(?:\?p=(?P<page_num>\d{1,3}))?",
        _parse_video,
    )
    parser.add(
        "av",
        r"^av(?P<avid>\d{6,})(?:\s)?(?P<page_num>\d{1,3})?$",
        _parse_video,
    )
    parser.add(
        "/av",
        r"bilibili\.com(?:/video)?/av(?P<avid>\d{6,})(?:\?p=(?P<page_num>\d{1,3}))?",
        _parse_video,
    )
    parser.add(
        "bm",
        r"^bm(?P<bvid>BV[0-9a-zA-Z]{10})(?:\s(?P<page_num>\d{1,3}))?$",
        _parse_bm_audio,
    )

    # -- 动态 / 图文 -----------------------------------------------------
    parser.add("/dynamic/", r"bilibili\.com/dynamic/(?P<dynamic_id>\d+)", _parse_dynamic)
    parser.add("t.bili", r"t\.bilibili\.com/(?P<dynamic_id>\d+)", _parse_dynamic)
    parser.add("/opus/", r"bilibili\.com/opus/(?P<opus_id>\d+)", _parse_opus)
    parser.add("/read/", r"bilibili\.com/read/cv(?P<read_id>\d+)", _parse_opus)

    # -- 直播 / 收藏夹 ---------------------------------------------------
    parser.add("live.bili", r"live\.bilibili\.com/(?P<room_id>\d+)", _parse_live)
    parser.add("/favlist", r"favlist\?fid=(?P<fav_id>\d+)", _parse_favlist)


__all__ = ["PLATFORM", "register"]
