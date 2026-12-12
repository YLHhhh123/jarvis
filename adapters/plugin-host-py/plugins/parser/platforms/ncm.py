"""网易云音乐：单曲 / 直链 / 私人直链。

# 原实现依赖什么

三条 ``@handle``：

1. ``163cn.tv/<key>`` —— 短链，跟 302 后回到注册表；
2. ``y.music.163.com/m/song?id=`` / ``music.163.com/#/song?id=`` —— 打两个 API：
   ``/api/song/detail/`` 拿元数据、``/api/song/enhance/player/url`` 拿播放地址；
3. ``music.126.net/*.mp3`` 与 ``/song/media/outer/url`` —— 本身就是直链，直接当音频。

# 与原实现的差

- 原实现在 ``_parse_song`` 里对音频用的是 ``create_video_content``（一个历史笔误，
  音频被当视频内容），这里用 ``KIND_AUDIO``（正确语义）；
- 原实现 ``print`` 了歌曲 JSON（调试残留），这里不打印；
- 播放地址可能是 ``null``（版权限制/需要会员）—— 原实现会拼出 ``url=""``
  的空音频对象，这里**不塞空媒体**，改记一条 note；
- 音质降到 320k（原实现写死 ``br=320000``，保持），拿不到时自动降一档再试。

# 明确没搬

- 歌单 / 专辑 / 电台（原插件也没有，只做了单曲）。
"""

from __future__ import annotations

from typing import Any

from pcore.fetch import dig
from pcore.models import KIND_AUDIO, KIND_IMAGE, Author, Media, ParseResult, build_result
from pcore.registry import Match, Registry
from pcore.redirect import follow_and_reparse
from pcore.textutil import as_int, clean_html, normalise_scheme

PLATFORM = "ncm"
API_DETAIL = "https://music.163.com/api/song/detail/"
API_PLAY = "https://music.163.com/api/song/enhance/player/url"
HEADER = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/132.0.0.0 Safari/537.36"
    ),
    "Referer": "https://music.163.com",
}
#: 尝试的码率，从高到低。原实现只试 320000。
BITRATES = (320000, 192000, 128000)


def _cover_with_size(url: str, size: int = 640) -> str:
    """原实现拼 ``?param=640y640``。已有 ``?param=`` 时不重复拼。"""
    if not url:
        return ""
    if "param=" in url:
        return url
    return f"{url}?param={size}y{size}"


def artists_of(song: dict[str, Any]) -> tuple[str, str]:
    """歌手名与头像。原实现 ``" / ".join(ar["name"])``。"""
    raw = song.get("artists") or song.get("ar") or []
    if not isinstance(raw, list):
        return "", ""
    names: list[str] = []
    avatar = ""
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "")
        if name:
            names.append(name)
        if not avatar:
            avatar = str(entry.get("img1v1Url") or entry.get("picUrl") or "")
    return " / ".join(names), avatar


def build_song(song: dict[str, Any], song_id: str, audio_url: str, ctx,
               *, bitrate: int = 0) -> ParseResult:
    """把 ``/api/song/detail`` 的一首歌拼成结果。"""
    title = str(song.get("name") or "")
    aliases = song.get("alias") or song.get("tns") or []
    sub_title = ""
    if isinstance(aliases, list) and aliases:
        sub_title = str(aliases[0] or "")
    album = song.get("album") if isinstance(song.get("album"), dict) else {}
    album_name = str(album.get("name") or "")
    cover = _cover_with_size(str(album.get("picUrl") or ""))
    duration_ms = as_int(song.get("duration") or song.get("dt"))
    author_name, author_avatar = artists_of(song)

    media: list[Media] = []
    if cover:
        media.append(Media(kind=KIND_IMAGE, url=cover, alt="专辑封面"))
    notes: list[str] = []
    if audio_url:
        media.append(
            Media(
                kind=KIND_AUDIO,
                url=audio_url,
                cover=cover,
                duration=float(duration_ms or 0) / 1000.0 if duration_ms else 0.0,
                name=title,
            )
        )
        if bitrate:
            notes.append(f"播放地址码率 {bitrate // 1000}kbps")
    else:
        notes.append(
            "没拿到播放地址（版权限制 / 需要会员 / 该地区不可播），只给了元数据与封面"
        )

    display = f"{title}（{sub_title}）" if sub_title else title
    return build_result(
        PLATFORM,
        title=display,
        text=ctx.clip_text(f"专辑：{album_name}" if album_name else ""),
        url=f"https://music.163.com/#/song?id={song_id}",
        author=Author(name=author_name, avatar=author_avatar),
        media=ctx.clip_media(media),
        extra={
            "song_id": song_id,
            "album": album_name,
            "duration_ms": duration_ms,
            "bitrate": bitrate,
            "alias": sub_title,
        },
        notes=notes + ctx.take_notes(),
    )


def fetch_play_url(ctx, song_id: str) -> tuple[str, int]:
    """按码率从高到低试 ``/api/song/enhance/player/url``。返回 ``(url, bitrate)``。"""
    for bitrate in BITRATES:
        try:
            payload = ctx.http.fetch_json(
                API_PLAY,
                params={"ids": f"[{song_id}]", "br": bitrate},
                headers=HEADER,
            )
        except Exception:  # noqa: BLE001 - 某一档失败就试下一档
            continue
        entries = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(entries, list) or not entries:
            continue
        first = entries[0]
        if not isinstance(first, dict):
            continue
        url = str(first.get("url") or "")
        if url:
            actual = as_int(first.get("br")) or bitrate
            return url, actual
    return "", 0


def _parse_song(match: Match, ctx) -> ParseResult:
    song_id = match.group("song_id")
    if not song_id:
        raise ValueError("歌曲 id 为空")
    try:
        detail = ctx.http.fetch_json(
            API_DETAIL,
            params={"id": song_id, "ids": f"[{song_id}]"},
            headers=HEADER,
        )
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"请求网易云歌曲信息失败：{exc}") from exc
    songs = detail.get("songs") if isinstance(detail, dict) else None
    if not isinstance(songs, list) or not songs:
        raise ValueError(f"网易云没有返回歌曲 {song_id}（id 不存在或被限制）")
    song = songs[0]
    if not isinstance(song, dict) or not song:
        raise ValueError("网易云返回的歌曲对象是空的")

    audio_url, bitrate = fetch_play_url(ctx, song_id)
    result = build_song(song, song_id, audio_url, ctx, bitrate=bitrate)
    result.keyword = match.keyword
    return result


def _parse_short(match: Match, ctx) -> ParseResult:
    """``163cn.tv/<key>``。"""
    return follow_and_reparse(ctx, normalise_scheme(match.text), PLATFORM, max_hops=3)


def _parse_direct(match: Match, ctx) -> ParseResult:
    """已经是音频直链（``music.126.net/*.mp3`` 或 ``outer/url``）。"""
    url = match.text
    if not url:
        raise ValueError("直链为空")
    return build_result(
        PLATFORM,
        title="网易云音乐" if "music.126.net" in url else "网易云音乐（私人直链）",
        text="直链音频",
        url=url,
        media=ctx.clip_media([Media(kind=KIND_AUDIO, url=url)]),
        extra={"direct": True},
        keyword=match.keyword,
        notes=ctx.take_notes(),
    )


def register(reg: Registry) -> None:
    parser = reg.parser(
        PLATFORM,
        needs_cookie=False,
        description="网易云单曲/直链（官方 api；播放地址受版权限制）",
    )
    parser.add("163cn.tv", r"163cn\.tv/(?P<short_key>\w+)", _parse_short)
    parser.add("y.music.163.com", r"y\.music\.163\.com/m/song\?.*id=(?P<song_id>\d+)", _parse_song)
    parser.add("music.163.com", r"music\.163\.com/#/song\?.*id=(?P<song_id>\d+)", _parse_song)
    parser.add(
        "music.163.com/song/media/outer/url",
        r"(?P<direct>https?://music\.163\.com/song/media/outer/url\?[^>\s]+)",
        _parse_direct,
    )
    parser.add("music.126.net", r"(?P<direct>https?://[^/\s]*music\.126\.net/[^\s]*\.mp3(?:\?[^\s]*)?)", _parse_direct)


__all__ = ["BITRATES", "PLATFORM", "artists_of", "build_song", "fetch_play_url", "register"]
