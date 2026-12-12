"""油管：视频 / Shorts / 音频请求。

# 原实现依赖什么

``yt-dlp``（``downloader.ytdlp_extract_info``）拿标题/时长/缩略图/channel_id，
再 POST ``youtubei/v1/browse`` 拿频道名与头像，最后 ``ytdlp_download_video``
下载 ``bv*[height<=720]+ba``。

零依赖有两条可行路线：

1. **oEmbed**（``https://www.youtube.com/oembed?url=...&format=json``）——
   官方、免鉴权，给 ``title`` / ``author_name`` / ``author_url`` / ``thumbnail_url``。
   **不给时长、不给播放地址**。
2. 页面 ``ytInitialPlayerResponse`` JSON —— 给时长与流地址，但 YouTube 会随
   客户端类型返回不同结果，且需要 ``consent`` Cookie。

这里**只走路 1**，并把「没有时长 / 没有直链」写进 ``notes`` —— 这与原插件
的差距是**诚实标注**的，不是悄悄少字段。

# 为什么不做 yt-dlp

零第三方依赖是硬约束，而 yt-dlp 的签名算法（nsig）需要 JS 解释器。
README 里写清了：要下载/精确时长，得由宿主侧接一个外部下载器。
"""

from __future__ import annotations

from typing import Any

from pcore.models import KIND_IMAGE, KIND_VIDEO, Author, Media, ParseResult, build_result
from pcore.registry import Match, Registry
from pcore.textutil import clean_html, normalise_scheme

PLATFORM = "youtube"
OEMBED = "https://www.youtube.com/oembed"
HEADER = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/132.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.youtube.com/",
}
#: 缩略图模板：YouTube 对任何 video id 都有这几个尺寸
THUMB_TEMPLATE = "https://i.ytimg.com/vi/{vid}/hqdefault.jpg"


def video_id_of(url: str) -> str:
    """从各种 YouTube URL 里取 11 位 video id。取不到给空串。"""
    from pcore.textutil import path_of, query_of

    query = query_of(url)
    if query.get("v"):
        return query["v"]
    path = path_of(url).strip("/")
    if not path:
        return ""
    parts = path.split("/")
    if parts[0] in {"shorts", "embed", "live", "v"} and len(parts) >= 2:
        return parts[1]
    if parts[0] == "watch":
        return ""
    # youtu.be/<id>
    if "youtu.be" in url:
        return parts[-1]
    return ""


def _via_oembed(ctx, url: str) -> dict[str, Any] | None:
    try:
        data = ctx.http.fetch_json(OEMBED, params={"url": url, "format": "json"}, headers=HEADER)
    except Exception:  # noqa: BLE001 - 私有/受限视频会 401/404
        return None
    return data if isinstance(data, dict) and data.get("title") else None


def _build(url: str, oembed: dict[str, Any], ctx) -> ParseResult:
    vid = video_id_of(url)
    title = clean_html(str(oembed.get("title") or ""))
    channel = str(oembed.get("author_name") or "")
    channel_url = str(oembed.get("author_url") or "")
    thumb = str(oembed.get("thumbnail_url") or "")
    if not thumb and vid:
        thumb = THUMB_TEMPLATE.format(vid=vid)

    media: list[Media] = []
    if thumb:
        media.append(Media(kind=KIND_IMAGE, url=thumb, alt="缩略图"))
    media.append(Media(kind=KIND_VIDEO, url=url, cover=thumb))

    return build_result(
        PLATFORM,
        title=title[:100],
        text=ctx.clip_text(title),
        url=url,
        author=Author(name=channel, description=channel_url),
        media=ctx.clip_media(media),
        extra={
            "video_id": vid,
            "width": oembed.get("width"),
            "height": oembed.get("height"),
            "provider": str(oembed.get("provider_name") or ""),
        },
        notes=[
            "只走 oEmbed：拿到标题/频道/缩略图，**没有时长与播放直链**"
            "（YouTube 的 nsig 签名需要 JS 解释器，零依赖做不到）",
        ]
        + ctx.take_notes(),
    )


def _parse_video(match: Match, ctx) -> ParseResult:
    url = normalise_scheme(match.text)
    oembed = _via_oembed(ctx, url)
    if oembed is None:
        raise ValueError(f"YouTube oEmbed 没有返回数据（视频可能私有/受限/已删除）：{url}")
    return _build(url, oembed, ctx)


def _audio_request(match: Match, ctx) -> ParseResult:
    """``ym<youtube url>``：原插件用它下载音频。这里只标意图。"""
    sub = match.group("url") or ""
    if not sub:
        raise ValueError("ym 后面没有 YouTube 链接")
    result = _parse_video_loose(ctx, normalise_scheme(sub))
    result.extra["audio_requested"] = True
    result.notes.append(
        "ym（取音频）需要外部下载器抽音轨，本移植只记录请求意图，不产出音频文件"
    )
    return result


def _parse_video_loose(ctx, url: str) -> ParseResult:
    oembed = _via_oembed(ctx, url)
    if oembed is None:
        raise ValueError(f"YouTube oEmbed 没有返回数据：{url}")
    return _build(url, oembed, ctx)


def register(reg: Registry) -> None:
    parser = reg.parser(
        PLATFORM,
        needs_cookie=False,
        description="油管（oEmbed 元数据；无时长/直链，需外部下载器）",
    )
    parser.add("youtu", r"youtu\.be/[A-Za-z\d\._?%&\+\-=/#]+", _parse_video)
    parser.add(
        "youtube",
        r"youtube\.com/(?:watch\?v=[A-Za-z\d_\-]+|shorts/[A-Za-z\d_\-]+|live/[A-Za-z\d_\-]+)",
        _parse_video,
    )
    parser.add(
        "ym",
        r"(?<![A-Za-z])ym(?P<url>https?://(?:www\.)?(?:youtu\.be/[A-Za-z\d_\-]+|youtube\.com/(?:watch\?v=|shorts/)[A-Za-z\d_\-]+))",
        _audio_request,
    )


__all__ = ["PLATFORM", "THUMB_TEMPLATE", "register", "video_id_of"]
