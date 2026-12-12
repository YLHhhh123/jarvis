"""知乎：专栏文章 / 回答 / 问题 / 想法（pin）。

# 原实现依赖什么

``zhihu/request.py`` 的核心是三种「先试 JSON、再退 HTML」的取数策略：

1. ``<script id="js-initialData" type="text/json">`` —— 知乎的页面级初始状态。
   这是**唯一稳定**的免登录入口。结构：``initialState.entities.{articles,
   answers, questions}``，按 id 索引。
2. ``www.zhihu.com/api/v4/pins/<id>`` —— 想法（pin）的 v4 API。
3. 中间还做了**两种反爬检测**：
   - ``_is_challenge_page`` —— 页面里有 ``zh-zse-ck`` / ``static.zhihu.com/zse-ck``
     就是被「安全验证」拦了，直接换策略；
   - ``_is_login_page`` —— 跳到 ``/signin`` 或标题是「知乎 - 有问题，就会有答案」
     就是被要求登录。

这三段判定是原实现里最有价值的部分（**它把"拿不到"和"被拦了"分开了**），
这里逐条保留并给出可区分的错误信息。

# 内容块解析

知乎正文是 ``content`` / ``content_html`` 里的 HTML，含 ``<p>`` / ``<img>`` /
``<video>`` / ``<figure>``。原实现 ``zhihu/content.py``（41KB）做了一套完整的
块级解析 + 内联视频源解析。

这里做**简版**：按 ``<p>`` / ``<img>`` / ``<video>`` 的文档序切成图文块，
图片地址从 ``data-original`` / ``data-actualsrc`` / ``src`` 依次尝试
（知乎懒加载把真地址放 ``data-original``）。**没搬**：``<figure>`` 的比例
还原、``video`` 的多码率选择、``<code>`` 的语言标注。

# 明确没搬

- 登录态下的完整回答列表（``_load_answer_for_question`` 会翻页）；
- 视频的真实源（``v.zhihu.com`` 的 ``playlist`` 要签名）；
- ``zse-ck`` 的 JS 挑战解算（属浏览器行为）。
"""

from __future__ import annotations

import re
from typing import Any

from pcore.fetch import dig, scan_blocks
from pcore.models import KIND_IMAGE, KIND_VIDEO, Author, Media, ParseResult, build_result
from pcore.registry import Match, Registry
from pcore.textutil import as_int, clean_html

PLATFORM = "zhihu"
HEADER = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/132.0.0.0 Safari/537.36"
    ),
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "referer": "https://www.zhihu.com/",
}
API_PIN = "https://www.zhihu.com/api/v4/pins/"

#: 初始状态脚本
INITIAL_RE = re.compile(
    r'<script[^>]*id\s*=\s*["\']js-initialData["\'][^>]*>(.*?)</script\s*>',
    re.S | re.I,
)
#: 挑战页 / 登录页的特征串
CHALLENGE_MARKERS = ('id="zh-zse-ck"', "static.zhihu.com/zse-ck/", 'appname":"zse_ck"')
LOGIN_TITLE = "<title>知乎 - 有问题，就会有答案</title>"
#: 正文块扫描：``<p>`` 取文本，``<img>`` 取地址，``<video>`` 取内部 ``<source>``。
#: 走 ``pcore.fetch.scan_blocks``（线性扫标签），不用「一条正则配一对标签」。


class ZhihuBlocked(ValueError):
    """被反爬/登录墙拦了。与「数据格式不对」区分开，调用方能据此提示换 Cookie。"""


def is_challenge_page(html: str, status: int = 200) -> bool:
    """原 ``_is_challenge_page``。大小写不敏感（原实现先 ``lower()``）。"""
    lowered = (html or "").lower()
    for marker in CHALLENGE_MARKERS:
        if marker.lower() in lowered:
            return True
    return status == 403 and "zse-ck" in lowered


def is_login_page(final_url: str, html: str) -> bool:
    """原 ``_is_login_page``。"""
    lowered_url = (final_url or "").lower()
    if "/signin" in lowered_url or "/signup" in lowered_url:
        return True
    return LOGIN_TITLE.lower() in (html or "").lower()


def initial_state(html: str) -> dict[str, Any]:
    """从 ``js-initialData`` 里取 ``initialState``。取不到抛 ``ValueError``。"""
    match = INITIAL_RE.search(html or "")
    if match is None:
        raise ValueError("页面里没有 js-initialData（可能被拦或改版）")
    import json

    raw = match.group(1).strip()
    if not raw:
        raise ValueError("js-initialData 是空的")
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"js-initialData 不是合法 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("js-initialData 不是对象")
    state = payload.get("initialState")
    if not isinstance(state, dict):
        raise ValueError("js-initialData 里没有 initialState")
    return payload


def entities(initial: dict[str, Any]) -> dict[str, Any]:
    """``initialState.entities``。原 ``_entities``。"""
    bucket = dig(initial, "initialState", "entities", default=None)
    return bucket if isinstance(bucket, dict) else {}


def entity(initial: dict[str, Any], kind: str, entity_id: str) -> dict[str, Any]:
    """取 ``entities.<kind>.<id>``。原实现每种实体都这么取。"""
    found = dig(entities(initial), kind, entity_id, default=None)
    return found if isinstance(found, dict) else {}


def first_answer_id(initial: dict[str, Any], question_id: str) -> str:
    """原 ``_pick_first_answer_id``：``initialState.question.answers[<qid>].ids[0].target``。"""
    ids = dig(initial, "initialState", "question", "answers", question_id, "ids", default=None)
    if not isinstance(ids, list) or not ids:
        return ""
    head = ids[0]
    if not isinstance(head, dict):
        return ""
    target = head.get("target")
    return str(target) if target else ""


def split_content(html: str) -> tuple[list[tuple[str, str]], list[str]]:
    """按文档序把正文拆成 ``[(kind, value)]``，并单独返回视频地址列表。

    原实现在 ``content.py`` 里做的事更细（图注、比例、代码块），这里只保
    「文字段 / 图片 / 视频」三类的顺序 —— 那是渲染时需要的信息量上限。

    实现走 ``pcore.fetch.scan_blocks``（线性扫标签），不是「一条正则配一对标签」：
    后者遇到 ``<img>``（无闭合元素）会一路吃到文档末尾。
    """
    blocks_raw = scan_blocks(
        html,
        text_tags=("p",),
        void_tags=("img",),
        container_tags=("video",),
        src_keys=("data-original", "data-actualsrc", "data-src", "src"),
    )
    blocks: list[tuple[str, str]] = []
    videos: list[str] = []
    for kind, value, attrs in blocks_raw:
        if kind == "text":
            if value:
                blocks.append(("p", value))
        elif kind == "void":
            if value:
                blocks.append(("img", value))
        elif kind == "media":
            sources = attrs.get("__sources__") or ""
            picked = [part for part in sources.split("|") if part]
            if picked:
                videos.extend(picked)
            elif attrs.get("src"):
                videos.append(attrs["src"])
    return blocks, videos


def build_author(node: Any) -> Author:
    """知乎的 author 对象：``name`` + ``avatar_url_template``（``{size}`` 占位）。"""
    if not isinstance(node, dict):
        return Author()
    avatar = str(node.get("avatar_url") or node.get("avatarUrl") or "")
    template = str(node.get("avatar_url_template") or "")
    if not avatar and template:
        avatar = template.replace("{size}", "xl")
    return Author(name=str(node.get("name") or ""), avatar=avatar)


def need_meta(blocks: list[tuple[str, str]]) -> str:
    """把前几个文本块拼成摘要（原实现 ``_build_card_summary`` 的思路）。"""
    picked = [value for kind, value in blocks if kind == "p"][:3]
    return "\n".join(picked)


def _check_page(ctx, resp) -> str:
    """统一做反爬/登录判定，返回 HTML 正文。被拦抛 ``ZhihuBlocked``。"""
    html = resp.text
    if is_challenge_page(html, resp.status):
        raise ZhihuBlocked(
            "被知乎安全验证拦截（zse-ck 挑战页）；需要有效 Cookie，或稍后重试"
        )
    if is_login_page(resp.url, html):
        raise ZhihuBlocked("被知乎要求登录（跳到 /signin 或返回登录页）；需要 Cookie")
    if resp.status >= 400:
        raise ValueError(f"知乎返回 HTTP {resp.status}")
    return html


def _common(initial: dict[str, Any], blocks, videos, ctx, *, url: str, title: str,
            author: Author, timestamp: int | None, extra: dict[str, Any]) -> ParseResult:
    """把「已解析的块」拼成结果。四个入口共用，保证字段口径一致。

    **正文不丢字**：``text`` 收全部段落（不是只收末尾那段）。原实现把
    「图片前的文字」挂到图片块的 ``text`` 上，于是末尾缓冲区为空时正文就没了 ——
    对聊天场景来说那才是用户最想读的东西。这里两处都填：图片带自己的前导文字，
    ``text`` 拿全文。
    """
    media: list[Media] = []
    paragraphs: list[str] = []
    buffer: list[str] = []
    for kind, value in blocks:
        if kind == "p":
            buffer.append(value)
            paragraphs.append(value)
        else:
            media.append(Media(kind=KIND_IMAGE, url=value, text="\n\n".join(buffer).strip()))
            buffer = []
    trailing = "\n\n".join(buffer).strip()
    for video in videos:
        media.append(Media(kind=KIND_VIDEO, url=video))
    body = "\n\n".join(paragraphs).strip() or trailing
    return build_result(
        PLATFORM,
        title=title,
        text=ctx.clip_text(body),
        url=url,
        author=author,
        timestamp=timestamp,
        media=ctx.clip_media(media),
        extra=extra,
        notes=ctx.take_notes(),
    )


def _parse_article(match: Match, ctx) -> ParseResult:
    article_id = match.group("article_id")
    if not article_id:
        raise ValueError("知乎文章 id 为空")
    url = f"https://zhuanlan.zhihu.com/p/{article_id}"
    resp = ctx.http.fetch(url, headers=HEADER)
    html = _check_page(ctx, resp)
    initial = initial_state(html)
    article = entity(initial, "articles", article_id)
    if not article:
        raise ValueError(f"知乎文章数据不存在（id={article_id}）")
    blocks, videos = split_content(
        str(article.get("content") or article.get("content_html") or "")
    )
    return _common(
        initial,
        blocks,
        videos,
        ctx,
        url=url,
        title=str(article.get("title") or ""),
        author=build_author(article.get("author")),
        timestamp=as_int(article.get("created") or article.get("updated")),
        extra={"article_id": article_id, "voteup": as_int(article.get("voteup_count"))},
    )


def _parse_answer(match: Match, ctx) -> ParseResult:
    question_id = match.group("question_id") or ""
    answer_id = match.group("answer_id") or ""
    if not question_id or not answer_id:
        raise ValueError("知乎回答 URL 缺 question_id 或 answer_id")
    url = f"https://www.zhihu.com/question/{question_id}/answer/{answer_id}"
    resp = ctx.http.fetch(url, headers=HEADER)
    html = _check_page(ctx, resp)
    initial = initial_state(html)
    answer = entity(initial, "answers", answer_id)
    if not answer:
        raise ValueError(f"知乎回答数据不存在（id={answer_id}）")
    question = entity(initial, "questions", question_id)
    blocks, videos = split_content(
        str(answer.get("content") or answer.get("content_html") or "")
    )
    return _common(
        initial,
        blocks,
        videos,
        ctx,
        url=url,
        title=str(question.get("title") or ""),
        author=build_author(answer.get("author")),
        timestamp=as_int(answer.get("created_time") or answer.get("updated_time")),
        extra={
            "question_id": question_id,
            "answer_id": answer_id,
            "voteup": as_int(answer.get("voteup_count")),
        },
    )


def _parse_question(match: Match, ctx) -> ParseResult:
    question_id = match.group("question_id")
    if not question_id:
        raise ValueError("知乎问题 id 为空")
    url = f"https://www.zhihu.com/question/{question_id}"
    resp = ctx.http.fetch(url, headers=HEADER)
    html = _check_page(ctx, resp)
    initial = initial_state(html)
    question = entity(initial, "questions", question_id)
    if not question:
        raise ValueError(f"知乎问题数据不存在（id={question_id}）")

    blocks: list[tuple[str, str]] = []
    detail = clean_html(str(question.get("detail") or ""))
    if detail:
        blocks.append(("p", detail))

    answer_id = first_answer_id(initial, question_id)
    notes: list[str] = []
    if answer_id:
        answer = entity(initial, "answers", answer_id)
        answer_blocks, videos = split_content(
            str(answer.get("content") or answer.get("content_html") or "")
        )
        blocks.extend(answer_blocks)
        notes.append(f"只取首条回答（answer_id={answer_id}），未翻页")
    else:
        videos = []
        notes.append("这个问题页里没有取到任何回答，只给了问题描述")

    result = _common(
        initial,
        blocks,
        videos,
        ctx,
        url=url,
        title=str(question.get("title") or ""),
        author=build_author(question.get("author")),
        timestamp=as_int(question.get("created")),
        extra={
            "question_id": question_id,
            "answer_count": as_int(question.get("answer_count")),
            "first_answer_id": answer_id,
        },
    )
    result.notes.extend(notes)
    return result


def _parse_pin(match: Match, ctx) -> ParseResult:
    pin_id = match.group("pin_id")
    if not pin_id:
        raise ValueError("知乎想法 id 为空")
    url = f"https://www.zhihu.com/pin/{pin_id}"
    resp = ctx.http.fetch(f"{API_PIN}{pin_id}", headers=dict(HEADER, accept="application/json"))
    if resp.status in (403, 404):
        raise ZhihuBlocked(f"知乎想法 API 返回 {resp.status}（可能需要 Cookie 或已删除）")
    if resp.status >= 400:
        raise ValueError(f"知乎想法 API 返回 HTTP {resp.status}")
    payload = resp.json()
    if not isinstance(payload, dict) or not payload:
        raise ValueError("知乎想法 API 返回空对象")

    content = str(payload.get("content_html") or payload.get("content") or "")
    blocks, videos = split_content(content)
    return _common(
        {},
        blocks,
        videos,
        ctx,
        url=url,
        title="",
        author=build_author(payload.get("author")),
        timestamp=as_int(payload.get("created_time") or payload.get("created")),
        extra={
            "pin_id": pin_id,
            "like_count": as_int(payload.get("like_count")),
            "comment_count": as_int(payload.get("comment_count")),
        },
    )


def register(reg: Registry) -> None:
    parser = reg.parser(
        PLATFORM,
        needs_cookie=True,
        description="知乎专栏/回答/问题/想法（js-initialData + v4 API；有反爬）",
    )
    parser.add(
        "zhuanlan.zhihu.com/p/",
        r"zhuanlan\.zhihu\.com/p/(?P<article_id>\d+)(?:[/?#][^\s]*)?",
        _parse_article,
    )
    parser.add(
        "/answer/",
        r"zhihu\.com/question/(?P<question_id>\d+)/answer/(?P<answer_id>\d+)(?:[/?#][^\s]*)?",
        _parse_answer,
    )
    parser.add(
        "www.zhihu.com/question/",
        r"zhihu\.com/question/(?P<question_id>\d+)(?!\d)(?!/answer)(?:[/?#][^\s]*)?",
        _parse_question,
    )
    parser.add(
        "www.zhihu.com/pin/",
        r"zhihu\.com/pin/(?P<pin_id>\d+)(?:[/?#][^\s]*)?",
        _parse_pin,
    )


__all__ = [
    "PLATFORM",
    "ZhihuBlocked",
    "build_author",
    "entities",
    "entity",
    "first_answer_id",
    "initial_state",
    "is_challenge_page",
    "is_login_page",
    "split_content",
]
