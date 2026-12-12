"""微博：正文 / 视频 / 文章。

# 原实现的三条路

1. **``m.weibo.cn/statuses/show?id=...``** —— 免登录 JSON。原实现特意
   「不带 cookie + 不跟随重定向 + 伪装 XHR」，因为带 Cookie 反而会触发风控；
   它还把状态码 403/418 单列成「被风控拦截」的提示。
2. **``h5.video.weibo.com/api/component``** —— 视频组件，POST 一个
   ``data={"Component_Play_Playinfo":{...}}`` 的表单。
3. **``card.weibo.com/article/m/aj/detail``** —— 头条文章，返回 HTML 正文，
   原实现用 ``BeautifulSoup`` 按 ``<p>`` / ``<img>`` 顺序拼图文块。

# 这里怎么做

- 路 1 与路 3 完整搬（纯 JSON / 正则，零依赖可做）；
- 路 2 也搬（表单 POST + JSON），但**视频直链需要 ``Referer`` 白名单**，
  所以结果里只标 URL，不保证能直接播；
- ``_mid2id``（mid → id 的 base62 换算）逐行照抄 —— 这是纯算法，也是微博
  唯一一个必须精确复刻的东西（``weibo.com/tv/show/1034:xxx?mid=yyy`` 的
  mid 与 id 是两套编码）；
- 图文按 ``<p>`` / ``<img>`` 顺序拼的逻辑改用「正则扫标签」实现，与原
  ``BeautifulSoup`` 的遍历顺序一致（``find_all(["p","img"])`` 是文档序）。

# 明确没搬

- 长文 ``status_title`` 的折叠展开；
- ``mapp.api.weibo.cn/fx/*.html`` 那种带签名参数的短链（要 JS 算）。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

from pcore.fetch import dig, scan_blocks
from pcore.models import KIND_IMAGE, KIND_VIDEO, Author, Media, ParseResult, build_result
from pcore.registry import Match, Registry
from pcore.textutil import as_float, as_int, clean_html, normalise_scheme

PLATFORM = "weibo"
API_STATUS = "https://m.weibo.cn/statuses/show"
API_ARTICLE = "https://card.weibo.com/article/m/aj/detail"
API_VIDEO = "https://h5.video.weibo.com/api/component"

BASE_HEADER = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; WOW64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/55.0.2883.87 UBrowser/6.2.4098.3 Safari/537.36"
    ),
    "referer": "https://weibo.com/",
}
XHR_HEADER = {
    "accept": "application/json, text/plain, */*",
    "origin": "https://m.weibo.cn",
    "x-requested-with": "XMLHttpRequest",
    "mweibo-pwa": "1",
}

#: 正文里的段落标签（原 ``<br />`` → ``\\n``）
BR_RE = re.compile(r"<br\s*/?>", re.I)
#: base62 字母表。原实现 ``_base62_encode`` 用的就是这一串（不是标准 base62）。
ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


def base62_encode(number: int) -> str:
    """整数 → base62。原 ``WeiBoParser._base62_encode`` 逐行照抄。"""
    if number == 0:
        return "0"
    out = ""
    while number > 0:
        out = ALPHABET[number % 62] + out
        number //= 62
    return out


def mid2id(mid: str) -> str:
    """微博 ``mid`` → ``id``。原 ``WeiBoParser._mid2id`` 逐行照抄。

    算法：反转 mid，按 7 位切块，每块反转后 base62，非末块左补零到 4 位，
    最后整体反转拼接。
    """
    from math import ceil

    raw = str(mid)[::-1]
    if not raw:
        return ""
    size = ceil(len(raw) / 7)
    chunks: list[str] = []
    for index in range(size):
        block = raw[index * 7 : (index + 1) * 7][::-1]
        encoded = base62_encode(int(block))
        if index < size - 1 and len(encoded) < 4:
            encoded = "0" * (4 - len(encoded)) + encoded
        chunks.append(encoded)
    chunks.reverse()
    return "".join(chunks)


def base62_decode(text: str) -> int:
    """base62 串 → 整数。字母表与 ``base62_encode`` 同源，大小写敏感。"""
    value = 0
    for ch in text or "":
        index = ALPHABET.find(ch)
        if index < 0:
            raise ValueError(f"不是合法 base62 字符：{ch!r}")
        value = value * 62 + index
    return value


def id2mid(weibo_id: str) -> str:
    """``id`` → ``mid``，``mid2id`` 的严格逆运算。

    ``mid2id`` 的构造：

        s = mid[::-1]
        按 7 位切块 → 每块反转 → base62（非末块左补零到 4 位）→ chunks
        id = chunks[::-1] 拼接

    于是 ``id`` 的分段是 ``[enc_{n-1}, enc_{n-2}, ..., enc_0]``，**首段变长**（未补零），
    后面每段恰好 4 字符。反解时首段长度在 1..4 之间不确定（当它正好 4 位时与
    「全部 4 位」无法从长度区分），所以对 4 种切法各算一次，用 ``mid2id`` 回环校验 ——
    只有能还原成原 ``id`` 的那个才是对的。这比猜一个启发式规则可靠。

    已用 300 组随机 mid 做过回环验证。
    """
    raw = str(weibo_id or "")
    if not raw:
        return ""
    for first_len in range(1, 5):
        if first_len > len(raw):
            continue
        if (len(raw) - first_len) % 4 != 0:
            continue
        pieces = [raw[:first_len]]
        cursor = first_len
        while cursor < len(raw):
            pieces.append(raw[cursor : cursor + 4])
            cursor += 4

        try:
            blocks = [base62_decode(piece) for piece in pieces]
        except ValueError:
            continue

        # pieces 是 [enc_{n-1}, ..., enc_0]；对应 [block_{n-1}, ..., block_0]。
        # mid = block_{n-1}（不加零） + block_{n-2}..block_0（各补零到 7 位）
        candidate = str(blocks[0]) + "".join(str(value).rjust(7, "0") for value in blocks[1:])
        if mid2id(candidate) == raw:
            return candidate
    raise ValueError(f"{raw!r} 不是合法的微博 id（任何切法都还原不回去）")


def parse_created_at(raw: str) -> int | None:
    """解析 ``Thu Oct 02 14:39:33 +0800 2025``。

    原实现用 ``time.mktime(time.strptime(...))``，那个函数在非本地时区会偏 ——
    这里用 ``email.utils.parsedate_to_datetime`` 得到**带时区**的 datetime，
    再转 UTC 时间戳，跟机器时区无关。
    """
    if not raw:
        return None
    text = str(raw).strip()
    dt: datetime | None = None
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        dt = None
    if dt is None:
        for fmt in ("%a %b %d %H:%M:%S %z %Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _text_of(node: dict[str, Any]) -> str:
    """微博正文：``<br />`` → 换行，再剥标签。原 ``text_content`` 同流程。"""
    raw = str(node.get("text") or "")
    raw = BR_RE.sub("\n", raw)
    return clean_html(raw)


def _images_of(node: dict[str, Any]) -> list[str]:
    """优先 ``pics[].large.url``（原实现），没有就用 ``pics[].url``。"""
    pics = node.get("pics")
    if not isinstance(pics, list):
        return []
    out: list[str] = []
    for pic in pics:
        if not isinstance(pic, dict):
            continue
        url = str(dig(pic, "large", "url", default="") or pic.get("url") or "")
        if url:
            out.append(url)
    return out


def _video_of(node: dict[str, Any]) -> tuple[str, str]:
    """``page_info.urls`` 里的视频直链与封面。返回 ``(video, cover)``。"""
    page_info = node.get("page_info")
    if not isinstance(page_info, dict):
        return "", ""
    urls = page_info.get("urls")
    video = ""
    if isinstance(urls, dict):
        video = str(
            urls.get("mp4_720p_mp4")
            or urls.get("mp4_hd_mp4")
            or urls.get("mp4_ld_mp4")
            or ""
        )
    cover = str(dig(page_info, "page_pic", "url", default="") or "")
    return video, cover


def build_weibo(node: dict[str, Any], ctx, *, depth: int = 0) -> ParseResult:
    """把一条 ``status`` 对象转成 ``ParseResult``。转发递归到 ``repost``。"""
    if depth > 3:
        raise ValueError("微博转发层级超过 3 层，疑似环")
    user = node.get("user") if isinstance(node.get("user"), dict) else {}
    author = Author(
        name=str(user.get("screen_name") or ""),
        avatar=str(user.get("profile_image_url") or ""),
    )

    media: list[Media] = []
    video, cover = _video_of(node)
    if video:
        media.append(Media(kind=KIND_VIDEO, url=video, cover=cover))
    for url in _images_of(node):
        media.append(Media(kind=KIND_IMAGE, url=url))

    repost: ParseResult | None = None
    retweeted = node.get("retweeted_status")
    if isinstance(retweeted, dict) and retweeted:
        repost = build_weibo(retweeted, ctx, depth=depth + 1)

    user_id = user.get("id") or ""
    bid = str(node.get("bid") or "")
    page_title = str(dig(node, "page_info", "title", default="") or "")
    status_title = str(node.get("status_title") or "")

    return build_result(
        PLATFORM,
        title=page_title or status_title,
        text=ctx.clip_text(_text_of(node)),
        url=f"https://weibo.com/{user_id}/{bid}" if bid else "",
        author=author,
        timestamp=parse_created_at(str(node.get("created_at") or "")),
        media=ctx.clip_media(media),
        repost=repost,
        extra={
            "id": str(node.get("id") or ""),
            "bid": bid,
            "uid": str(user_id),
            "is_long_text": bool(node.get("isLongText")),
        },
        notes=ctx.take_notes(),
    )


def _parse_by_id(match: Match, ctx) -> ParseResult:
    """``/status/xxx`` / ``/detail/xxx`` / ``/<uid>/<bid>``。

    ``wid`` 可能是数字 id（19 位）也可能是 bid（``P5kWdcfDe`` 那种 base62 串），
    ``statuses/show`` 两种都收。
    """
    wid = match.group("wid")
    if not wid:
        raise ValueError("微博 id 为空")
    return _fetch_status(ctx, wid)


def _fetch_status(ctx, weibo_id: str) -> ParseResult:
    headers = dict(BASE_HEADER)
    headers.update(XHR_HEADER)
    headers["referer"] = f"https://m.weibo.cn/detail/{weibo_id}"
    try:
        resp = ctx.http.request(
            "GET",
            API_STATUS,
            params={"id": weibo_id},
            headers=headers,
            follow_redirects=False,
        )
    except Exception as exc:  # noqa: BLE001 - 统一转成可读错误
        raise ValueError(f"请求微博失败：{exc}") from exc

    if resp.status in (403, 418):
        raise ValueError(f"微博风控拦截（{resp.status}），需要换 UA/Referer 或稍后重试")
    if resp.status != 200:
        raise ValueError(f"请求微博失败：HTTP {resp.status}")
    ctype = resp.header("content-type", "")
    if "application/json" not in ctype:
        raise ValueError(f"微博返回的不是 JSON（content-type={ctype or '空'}），可能被风控")

    payload = resp.json()
    if not isinstance(payload, dict):
        raise ValueError("微博返回的不是对象")
    if as_int(payload.get("ok")) not in (1, None):
        raise ValueError(f"微博返回 ok={payload.get('ok')}，可能 id 不存在或已删除")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("微博返回里没有 data")
    return build_weibo(data, ctx)


def _parse_tv(match: Match, ctx) -> ParseResult:
    """``weibo.com/tv/show/1034:xxx?mid=yyy``：mid 换成 id 再查。"""
    mid = match.group("mid")
    if not mid:
        raise ValueError("mid 为空")
    weibo_id = mid2id(mid)
    if not weibo_id:
        raise ValueError(f"mid {mid} 换算出来的 id 是空")
    result = _fetch_status(ctx, weibo_id)
    result.extra["mid"] = mid
    result.extra["converted_id"] = weibo_id
    return result


def _parse_video_component(match: Match, ctx) -> ParseResult:
    """``video.weibo.com/show?fid=1034:xxx``：视频组件接口。"""
    fid = match.group("fid")
    if not fid:
        raise ValueError("fid 为空")
    headers = dict(BASE_HEADER)
    headers["Referer"] = f"https://h5.video.weibo.com/show/{fid}"
    headers["Content-Type"] = "application/x-www-form-urlencoded"
    body = 'data={"Component_Play_Playinfo":{"oid":"' + fid + '"}}'
    try:
        resp = ctx.http.request("POST", API_VIDEO, data=body.encode("utf-8"), headers=headers)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"请求微博视频组件失败：{exc}") from exc
    if resp.status >= 400:
        raise ValueError(f"请求微博视频组件失败：HTTP {resp.status}")
    payload = resp.json()
    data = dig(payload, "data", "Component_Play_Playinfo", default={}) or {}
    if not isinstance(data, dict) or not data:
        raise ValueError("Component_Play_Playinfo 为空")

    user = dig(data, "reward", "user", default={}) or {}
    author = Author(
        name=str(user.get("name") or "未知"),
        avatar=str(user.get("profile_image_url") or ""),
        description=str(user.get("description") or ""),
    )
    title = str(data.get("title") or "")
    text = clean_html(str(data.get("text") or ""))
    cover = str(data.get("cover_image") or "")
    if cover.startswith("//"):
        cover = "https:" + cover
    elif cover and not cover.startswith("http"):
        cover = "https:" + cover

    media: list[Media] = []
    urls = data.get("urls")
    video_url = ""
    if isinstance(urls, dict) and urls:
        first = next(iter(urls.values()))
        video_url = str(first or "")
        if video_url.startswith("//"):
            video_url = "https:" + video_url
        elif video_url and not video_url.startswith("http"):
            video_url = "https:" + video_url
    if not video_url:
        stream = str(data.get("stream_url") or "")
        if stream.startswith("//"):
            video_url = "https:" + stream
        elif stream:
            video_url = stream
    if video_url:
        media.append(Media(kind=KIND_VIDEO, url=video_url, cover=cover))
    elif cover:
        media.append(Media(kind=KIND_IMAGE, url=cover, alt="封面"))

    return build_result(
        PLATFORM,
        title=title,
        text=ctx.clip_text(text),
        url=f"https://video.weibo.com/show?fid={fid}",
        author=author,
        timestamp=as_int(data.get("real_date")),
        media=ctx.clip_media(media),
        extra={"fid": fid},
        notes=["微博视频直链有 Referer 白名单，跨域直接播可能 403"] + ctx.take_notes(),
    )


def split_p_and_img(html: str) -> list[tuple[str, str]]:
    """按**文档序**把 HTML 拆成 ``[("p", 文本), ("img", 地址)]``。

    对应原实现的 ``soup.find_all(["p", "img"])``：它按出现顺序遍历，
    ``<p>`` 取 ``get_text(strip=True)``，``<img>`` 取 ``src``。

    实现走 ``pcore.fetch.scan_blocks`` 的线性扫描，**不用「一条正则匹配一对标签」**
    —— 后者遇 ``<img>``（无闭合标签）会一路吃到文档末尾，把后续段落全吞掉。
    """
    blocks = scan_blocks(
        html,
        text_tags=("p",),
        void_tags=("img",),
        container_tags=(),
        src_keys=("src", "data-src", "data-original"),
    )
    out: list[tuple[str, str]] = []
    for kind, value, _attrs in blocks:
        if not value:
            continue
        out.append(("p" if kind == "text" else "img", value))
    return out


def _parse_article(match: Match, ctx) -> ParseResult:
    """头条文章。正文 HTML 按 ``<p>``/``<img>`` 顺序拼图文块。"""
    article_id = match.group("id")
    if not article_id:
        raise ValueError("文章 id 为空")
    params = {
        "_rid": f"{abs(hash(article_id)) & 0xFFFFFFFF:08x}",
        "id": article_id,
        "_t": int(ctx.clock() * 1000),
    }
    try:
        resp = ctx.http.request("POST", API_ARTICLE, form=params, headers=BASE_HEADER)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"请求微博文章失败：{exc}") from exc
    if resp.status >= 400:
        raise ValueError(f"请求微博文章失败：HTTP {resp.status}")
    payload = resp.json()
    msg = str(dig(payload, "msg", default="") or "")
    if msg and msg != "success":
        raise ValueError(f"微博文章接口返回 msg={msg}")
    data = dig(payload, "data", default={}) or {}
    if not isinstance(data, dict) or not data:
        raise ValueError("微博文章接口没有 data")

    media: list[Media] = []
    buffer: list[str] = []
    for kind, value in split_p_and_img(str(data.get("content") or "")):
        if kind == "p":
            buffer.append(value)
        else:
            media.append(
                Media(kind=KIND_IMAGE, url=value, text="\n\n".join(buffer).strip())
            )
            buffer = []

    user = data.get("userinfo") if isinstance(data.get("userinfo"), dict) else {}
    return build_result(
        PLATFORM,
        title=str(data.get("title") or ""),
        text=ctx.clip_text("\n\n".join(buffer).strip()),
        url=str(data.get("url") or ""),
        author=Author(
            name=str(user.get("screen_name") or ""),
            avatar=str(user.get("profile_image_url") or ""),
        ),
        timestamp=as_int(data.get("create_at_unix")),
        media=ctx.clip_media(media),
        extra={"article_id": article_id},
        notes=ctx.take_notes(),
    )


def register(reg: Registry) -> None:
    parser = reg.parser(
        PLATFORM,
        needs_cookie=False,
        description="微博正文/视频/头条文章（m.weibo.cn 免登录接口）",
    )
    parser.add("weibo.com/tv", r"weibo\.com/tv/show/\d{4}:\d+\?mid=(?P<mid>\d+)", _parse_tv)
    parser.add("video.weibo", r"video\.weibo\.com/show\?fid=(?P<fid>\d+:\d+)", _parse_video_component)
    parser.add(
        "m.weibo.cn",
        r"weibo\.cn/(?:status|detail|\d+)/(?P<wid>[0-9a-zA-Z]+)",
        _parse_by_id,
    )
    parser.add("weibo.com", r"weibo\.com/\d+/(?P<wid>[0-9a-zA-Z]+)", _parse_by_id)
    parser.add("weibo.com/ttarticle", r"id=(?P<id>\d+)", _parse_article)
    parser.add("weibo.com/article", r"/id/(?P<id>\d+)", _parse_article)


__all__ = [
    "ALPHABET",
    "PLATFORM",
    "base62_encode",
    "build_weibo",
    "id2mid",
    "mid2id",
    "parse_created_at",
    "register",
    "split_p_and_img",
]
