"""A站（AcFun）：视频。

# 原实现依赖什么

``acfun.py`` 打 ``?quickViewId=videoInfo_new&ajaxpipe=1`` 拿一段**半 JSON**：

    window.videoInfo = {...}</script>

原实现做两次替换（``\\\\"`` → ``\\"`` → ``"``）再把 ``</script>`` 当边界切。
那段数据里：

- ``title`` / ``description`` / ``user.name`` / ``createTime``；
- ``currentVideoInfo.ksPlayJson`` 是**字符串化的 JSON**，里面
  ``adaptationSet[0].representation`` 是从 4K 到 360P 的码率列表，
  原实现**固定取第 4 个**（``[3]``，即 720P 左右）并下 m3u8 再拼 ts。

零依赖这里做两件事：

1. 完整解析 ``ksPlayJson`` 并**按分辨率排序选最优**（而不是硬编码 ``[3]``）
   —— 原实现的 ``[3]`` 在码率列表变短时会 ``IndexError``，这是个真 bug；
2. **不拼 m3u8 的 ts 分片**（那是下载器行为），只给 m3u8 地址。

# 明确没搬

- m3u8 → ts 拼接下载（原 ``download_video`` + ``_parse_m3u8``，共 60 行）；
- 登录态的 4K 清晰度。
"""

from __future__ import annotations

import json
import re
from typing import Any

from pcore.models import KIND_IMAGE, KIND_VIDEO, Author, Media, ParseResult, build_result
from pcore.registry import Match, Registry
from pcore.textutil import as_float, as_int, clean_html

PLATFORM = "acfun"
HEADER = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/132.0.0.0 Safari/537.36"
    ),
    "referer": "https://www.acfun.cn/",
}
#: 原实现的正则，逐字照抄
INFO_RE = re.compile(r"window\.videoInfo\s*=(.*?)</script>", re.S)


def unescape_js_json(raw: str) -> str:
    """去掉 HTML 里的一层转义：``\\\\"`` → ``\\"`` → ``"``。

    **只在明确需要时调用**（见 ``parse_video_info`` 的尝试顺序）。合法 JSON
    里 ``\\"`` 是字符串内的转义引号，无条件替换会把字符串边界弄坏 —— 这是
    原实现的隐患，这里把它降级成「解不动时的补救措施」。

    两遍替换的语义：先把双重转义 ``\\\\"`` 收成 ``\\"``，再把单层 ``\\"`` 收成 ``"``。
    """
    once = raw.replace('\\\\"', '\\"')
    return once.replace('\\"', '"')


def parse_video_info(html: str) -> dict[str, Any]:
    """从 ``window.videoInfo =`` 后面取出 JSON 对象。

    三种候选形态都试（原实现只试了第三种）：

    1. **原样**：页面里的就是合法 JSON（绝大多数情况）；
    2. ``\\\\"`` → ``\\"``：被 HTML 转义过一层；
    3. ``\\"`` → ``"``：被包在 JS 字符串里（老页面）。

    「先最保守、再逐步激进」的顺序很重要 —— 激进替换会把合法 JSON 弄坏。
    """
    match = INFO_RE.search(html or "")
    if match is None:
        raise ValueError("页面里没有 window.videoInfo（可能改版或被拦）")
    body = match.group(1).strip().rstrip(";").strip()

    attempts = (
        body,
        body.replace('\\\\"', '\\"'),
        unescape_js_json(body),
    )
    last_error: Exception | None = None
    for candidate in attempts:
        try:
            data = json.loads(candidate)
        except ValueError as exc:
            last_error = exc
            continue
        if isinstance(data, dict):
            return data
        last_error = ValueError("window.videoInfo 不是对象")
    raise ValueError(f"window.videoInfo 不是合法 JSON：{last_error}")


def representations(video_info: dict[str, Any]) -> list[dict[str, Any]]:
    """``currentVideoInfo.ksPlayJson`` → ``adaptationSet[0].representation``。

    ``ksPlayJson`` 是**字符串化的 JSON**（原实现也要再 ``json.loads`` 一次）。
    **解不动时返回空列表**，不抛 —— 这条链路只是「拿清晰度列表」，
    解析失败不该让整条视频解析挂掉（调用方据此记 note）。
    """
    raw = video_info.get("currentVideoInfo", {}).get("ksPlayJson")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if not isinstance(raw, dict):
        return []
    sets = raw.get("adaptationSet")
    if not isinstance(sets, list) or not sets:
        return []
    first = sets[0]
    if not isinstance(first, dict):
        return []
    reps = first.get("representation")
    return [r for r in reps if isinstance(r, dict)] if isinstance(reps, list) else []


def best_m3u8(reps: list[dict[str, Any]]) -> tuple[str, int]:
    """挑码率最高的可用地址，返回 ``(url, height)``。

    原实现硬编码 ``[3]``。这里按 ``height`` 降序挑，缺 ``height`` 的排最后 ——
    **在列表变短时不会炸**，且结果更符合「要清晰的就给最清晰的」。
    """
    if not reps:
        return "", 0
    def score(entry: dict[str, Any]) -> int:
        for key in ("height", "videoHeight", "qualityLabel"):
            value = entry.get(key)
            height = as_int(value)
            if height:
                return height
            if isinstance(value, str) and value.endswith("P"):
                height = as_int(value[:-1])
                if height:
                    return height
        return 0

    ordered = sorted(reps, key=score, reverse=True)
    for entry in ordered:
        url = str(entry.get("url") or "")
        if url:
            return url, score(entry)
    return "", 0


def _parse(match: Match, ctx) -> ParseResult:
    acid = match.group("acid")
    if not acid:
        raise ValueError("AcFun ac 号为空")
    url = f"https://www.acfun.cn/v/ac{acid}"
    ajax_url = f"{url}?quickViewId=videoInfo_new&ajaxpipe=1"
    resp = ctx.http.fetch(ajax_url, headers=HEADER)
    info = parse_video_info(resp.text)

    title = str(info.get("title") or "")
    description = clean_html(str(info.get("description") or ""))
    user = info.get("user") if isinstance(info.get("user"), dict) else {}
    author = Author(
        name=str(user.get("name") or ""),
        avatar=str(user.get("headUrl") or user.get("avatar") or ""),
    )
    created = str(info.get("createTime") or "")

    reps = representations(info)
    m3u8, height = best_m3u8(reps)
    cover = str(info.get("coverUrl") or info.get("pic") or "")

    notes: list[str] = []
    if not m3u8:
        notes.append("没拿到 m3u8 地址（ksPlayJson 里没有可用 representation）")
    elif height:
        notes.append(f"选了 {height}P 的码率（原实现硬编码取第 4 档）")
    notes.append("m3u8 的 ts 分片拼接属于下载器行为，本移植只给 m3u8 地址")

    media: list[Media] = []
    if cover:
        media.append(Media(kind=KIND_IMAGE, url=cover, alt="封面"))
    if m3u8:
        media.append(Media(kind=KIND_VIDEO, url=m3u8, cover=cover))

    return build_result(
        PLATFORM,
        title=title,
        text=ctx.clip_text(f"简介: {description}" if description else ""),
        url=url,
        author=author,
        timestamp=as_int(info.get("createTimeMillis")) or _parse_date(created),
        media=ctx.clip_media(media),
        extra={
            "acid": as_int(acid),
            "duration_ms": as_int(info.get("duration")),
            "representations": len(reps),
            "stereo": info.get("stereoType"),
        },
        keyword=match.keyword,
        notes=notes + ctx.take_notes(),
    )


def _parse_date(raw: str) -> int | None:
    """``2024-12-01`` → 时间戳。原实现用 ``time.strptime`` + ``mktime``。

    这里用 ``datetime`` 显式带 UTC 时区，避免主机时区影响（原实现那版
    在东八区以外会偏 8 小时）。
    """
    from datetime import datetime, timezone

    text = (raw or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d"):
        try:
            dt = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return int(dt.replace(tzinfo=timezone.utc).timestamp())
    return None


def register(reg: Registry) -> None:
    parser = reg.parser(
        PLATFORM,
        needs_cookie=False,
        description="A站视频（videoInfo_new ajaxpipe；只给 m3u8，不拼 ts）",
    )
    parser.add("acfun.cn", r"(?:ac=|/ac)(?P<acid>\d+)", _parse)


__all__ = [
    "PLATFORM",
    "best_m3u8",
    "parse_video_info",
    "register",
    "representations",
    "unescape_js_json",
]
