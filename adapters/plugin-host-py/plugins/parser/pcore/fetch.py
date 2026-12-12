"""平台无关的取数原语。

原插件每个 parser 里都有一份「从 HTML 里挖 JSON」的私货：小红书挖
``__INITIAL_STATE__``、抖音挖 ``window._ROUTER_DATA``、B站挖
``window.__INITIAL_STATE__``、微博挖 ``$render_data``。四处逻辑同构，只是锚点不同，
于是各写一遍正则，各自有各自的坑（有的带 ``JSON.parse("...")`` 包装、有的
被 ``decodeURIComponent`` 裹了、有的直接是裸 JSON）。

这里只提供**两种**能力，剩下的交给调用方：

1. ``extract_json_after(text, anchor)`` —— 从锚点往后做括号配平，取出一个完整
   JSON 值。**不用正则**：正则数不清嵌套括号，而且字符串里出现的 ``}`` 会让
   正则提前收尾。
2. ``extract_json_assignment(text, *names)`` —— 专门处理
   ``window.XXX = {...}`` / ``XXX = JSON.parse("{...}")`` 这类赋值。

# 为什么括号配平必须手写

HTML 里内嵌 JSON 的常见坑：

- ``</script>`` 出现在字符串里会把 ``<script>`` 提前切断（所以先按 script 切块）；
- 字符串里的 ``{`` / ``}`` / ``"`` 必须跳过，否则配平错位；
- ``\\"`` 转义要跳过下一个字符。

这三条任何一个漏了，取出来的都只是**前缀**，``json.loads`` 报错的位置离真正
原因很远（报在末尾，人却在看开头）。
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable

#: 抓 ``<script>`` 块。``re.S`` 让 ``.`` 跨行；非贪婪避免跨块。
SCRIPT_RE = re.compile(r"<script\b[^>]*>(.*?)</script\s*>", re.S | re.I)

#: ``<meta property="og:title" content="...">`` 两种属性顺序都要认。
META_RE = re.compile(r"<meta\b([^>]*?)/?>", re.S | re.I)
ATTR_RE = re.compile(r"""([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""")

#: ``<title>...</title>``
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title\s*>", re.S | re.I)


def script_blocks(html: str) -> list[str]:
    """取出全部 ``<script>`` 的正文。"""
    if not html:
        return []
    return [m.group(1) for m in SCRIPT_RE.finditer(html)]


def _scan_value(text: str, start: int) -> tuple[str, int] | None:
    """从 ``text[start]`` 起配平出一个 JSON 值，返回 ``(原文, 结束下标)``。

    ``start`` 必须是 ``{`` 或 ``[``。字符串态下跳过转义，所以 ``"}"`` 不会算进层级。
    """
    if start >= len(text) or text[start] not in "{[":
        return None
    pairs = {"{": "}", "[": "]"}
    stack: list[str] = []
    in_string = False
    escaped = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in pairs:
            stack.append(pairs[ch])
        elif ch in "}]":
            if not stack or stack[-1] != ch:
                return None
            stack.pop()
            if not stack:
                return text[start : idx + 1], idx + 1
    return None


def extract_json_after(text: str, anchor: str, *, start_search: int = 0) -> Any:
    """从 ``anchor`` 之后第一个 ``{`` / ``[`` 起配平并解出 JSON。

    锚点本身要出现在文本里，否则抛 ``LookupError``（调用方据此降级）。
    ``anchor`` 之后如果没有合法 JSON，抛 ``ValueError``。
    """
    if not text:
        raise LookupError("文本为空")
    pos = text.find(anchor, start_search)
    if pos < 0:
        raise LookupError(f"找不到锚点 {anchor!r}")
    cursor = pos + len(anchor)
    for idx in range(cursor, len(text)):
        if text[idx] in "{[":
            scanned = _scan_value(text, idx)
            if scanned is None:
                continue
            raw, _end = scanned
            try:
                return json.loads(raw)
            except ValueError:
                continue
    raise ValueError(f"锚点 {anchor!r} 之后没有可解析的 JSON")


_ASSIGN_TMPL = r"{}" + r"\s*=\s*"
#: ``JSON.parse("...")`` / ``JSON.parse('...')``。内层必须允许转义引号，
#: 否则 ``JSON.parse("{\"k\": 1}")`` 会只吃到 ``{\``。
_PARSE_CALL_RE = re.compile(r"JSON\.parse\(\s*(['\"])((?:\\.|(?!\1).)*)\1\s*\)", re.S)


def _decode_js_string(inner: str) -> str:
    """把 ``JSON.parse("...")`` 里那段**JS 字符串字面量**解出来。

    输入是已经被正则剥掉外层引号的内容，所以这里要处理的是「JS 字符串里的
    转义」：``\\"`` → ``"``、``\\\\`` → ``\\``、``\\n`` → 换行 等。

    直接 ``json.loads('"' + inner + '"')`` 在大多数情况能用，但只要内容里
    本身含有**未转义的双引号**（``JSON.parse("{ "a": 1 }")`` 这种非规范写法）
    就会炸。所以先试严格解析，失败再退回「手工去转义」。
    """
    try:
        return json.loads('"' + inner + '"')
    except ValueError:
        pass
    out: list[str] = []
    index = 0
    while index < len(inner):
        ch = inner[index]
        if ch != "\\" or index + 1 >= len(inner):
            out.append(ch)
            index += 1
            continue
        nxt = inner[index + 1]
        mapping = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f"}
        if nxt in mapping:
            out.append(mapping[nxt])
            index += 2
            continue
        if nxt == "u" and index + 5 < len(inner):
            try:
                out.append(chr(int(inner[index + 2 : index + 6], 16)))
                index += 6
                continue
            except ValueError:
                pass
        out.append(nxt)
        index += 2
    return "".join(out)


def extract_json_assignment(text: str, *names: str) -> Any:
    """处理 ``window.NAME = {...}`` / ``NAME = JSON.parse('{...}')``。

    每个名字都试一遍，第一个成功的返回。全失败抛 ``LookupError``。
    """
    if not text:
        raise LookupError("文本为空")
    errors: list[str] = []
    for name in names:
        pattern = re.compile(_ASSIGN_TMPL.format(re.escape(name)))
        match = pattern.search(text)
        if match is None:
            errors.append(f"{name}: 未出现")
            continue
        tail = text[match.end() :]
        # 先看是不是 JSON.parse("...") 包装
        stripped = tail.lstrip()
        parse_call = _PARSE_CALL_RE.match(stripped)
        if parse_call is not None:
            decoded = _decode_js_string(parse_call.group(2))
            try:
                return json.loads(decoded)
            except ValueError as exc:
                errors.append(f"{name}: JSON.parse 内容解不动（{exc}）")
                continue
        base = len(tail) - len(stripped)
        for idx in range(base, len(tail)):
            if tail[idx] not in "{[":
                continue
            scanned = _scan_value(tail, idx)
            if scanned is None:
                continue
            raw, _end = scanned
            try:
                return json.loads(raw)
            except ValueError as exc:
                errors.append(f"{name}: 配平出的 JSON 解不动（{exc}）")
            break
        else:
            errors.append(f"{name}: 等号后没有 JSON")
    raise LookupError("; ".join(errors) or "没有可尝试的变量名")


def html_meta(html: str) -> dict[str, str]:
    """抓 ``<meta>`` 的 ``property`` / ``name`` → ``content``。

    ``og:title`` 与 ``twitter:title`` 都留原键，另外额外给一份 ``title`` /
    ``description`` / ``image`` 的**首选值**（优先级：og > twitter > 普通 meta）。
    """
    found: dict[str, str] = {}
    if not html:
        return found
    for match in META_RE.finditer(html):
        attrs: dict[str, str] = {}
        for attr in ATTR_RE.finditer(match.group(1)):
            key = attr.group(1).lower()
            value = attr.group(2) or attr.group(3) or attr.group(4) or ""
            attrs[key] = value
        name = (attrs.get("property") or attrs.get("name") or "").strip().lower()
        content = attrs.get("content")
        if name and content is not None and name not in found:
            found[name] = content

    for target, keys in (
        ("title", ("og:title", "twitter:title")),
        ("description", ("og:description", "twitter:description", "description")),
        ("image", ("og:image", "twitter:image", "twitter:image:src")),
        ("site", ("og:site_name",)),
        ("url", ("og:url",)),
    ):
        for key in keys:
            if found.get(key):
                found.setdefault(target, found[key])
                break
    return found


def html_title(html: str) -> str:
    """``<title>`` 的文本（已去标签）。没有就空串。"""
    if not html:
        return ""
    match = TITLE_RE.search(html)
    if match is None:
        return ""
    from .textutil import clean_html

    return clean_html(match.group(1))


def first_json(blocks: Iterable[str], anchor: str) -> Any:
    """在多个 script 块里依次找 ``anchor`` 后的 JSON，先成功者返回。"""
    last: Exception | None = None
    for block in blocks:
        if anchor not in block:
            continue
        try:
            return extract_json_after(block, anchor)
        except (LookupError, ValueError) as exc:
            last = exc
    raise LookupError(f"所有 script 块都没有可用 JSON（锚点 {anchor!r}）：{last}")


def dig(data: Any, *path: str | int, default: Any = None) -> Any:
    """按路径深取，任一层缺失就给 ``default``。原插件到处是 ``.get().get()`` 链。"""
    current = data
    for step in path:
        if isinstance(step, int):
            if not isinstance(current, (list, tuple)) or not (-len(current) <= step < len(current)):
                return default
            current = current[step]
        else:
            if not isinstance(current, dict):
                return default
            if step not in current:
                return default
            current = current[step]
        if current is None:
            return default
    return current


# ---------------------------------------------------------------------------
# HTML 块扫描
# ---------------------------------------------------------------------------

#: 任何标签的起止。用它做一次线性扫描，比「一条正则匹配一对标签」可靠得多 ——
#: 后者遇到 ``<img>`` 这种没有闭合标签的元素时会一路吃到字符串末尾。
TAG_TOKEN_RE = re.compile(r"<(/)?([A-Za-z][-A-Za-z0-9]*)\b([^>]*?)(/)?>", re.S)
#: 属性解析（值可带单/双引号或不带）
ATTR_VALUE_RE = re.compile(r"""([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""")


def parse_attrs(raw: str) -> dict[str, str]:
    """把标签里的属性原文解成 ``{小写名: 值}``。同名取第一个。"""
    out: dict[str, str] = {}
    for match in ATTR_VALUE_RE.finditer(raw or ""):
        key = match.group(1).lower()
        value = match.group(2) or match.group(3) or match.group(4) or ""
        out.setdefault(key, value)
    return out


def scan_blocks(
    html: str,
    *,
    text_tags: tuple[str, ...] = ("p",),
    void_tags: tuple[str, ...] = ("img",),
    container_tags: tuple[str, ...] = ("video", "figure"),
    src_keys: tuple[str, ...] = ("src",),
) -> list[tuple[str, str, dict[str, str]]]:
    """线性扫一遍 HTML，按**文档序**产出块事件。

    返回 ``[(kind, value, attrs)]``，kind 是：

    - ``"text"`` —— ``text_tags`` 里的标签的内容（已 ``clean_html``）；value 是文本
    - ``"void"`` —— ``void_tags`` 里的标签（如 ``img``）；value 是 ``src_keys`` 取到的地址
    - ``"media"`` —— ``container_tags`` 里的标签（如 ``video``）；value 是内部 ``<source src>``

    **为什么不用「一条正则匹配一对标签」**：``<(p|img)>(.*?)</\\1>`` 遇 ``<img>``
    这种没有闭合的元素时，唯一的出路是让 ``.*?`` 吃到字符串末尾 —— 之后所有
    段落都被吞掉。原实现用 BeautifulSoup 不会踩这个坑，零依赖必须自己扫。
    """
    if not html:
        return []
    text_set = {tag.lower() for tag in text_tags}
    void_set = {tag.lower() for tag in void_tags}
    container_set = {tag.lower() for tag in container_tags}
    wanted = text_set | void_set | container_set

    blocks: list[tuple[str, str, dict[str, str]]] = []
    # 当前正在收集文本的标签栈（支持 ``<p>`` 里套 ``<a>``）
    open_tag: str | None = None
    close_tag: str | None = None
    buffer: list[str] = []
    container_attrs: dict[str, str] = {}
    container_tag = ""
    container_sources: list[str] = []

    cursor = 0
    for token in TAG_TOKEN_RE.finditer(html):
        # 标签之前的裸文本
        chunk = html[cursor : token.start()]
        if chunk:
            if open_tag is not None:
                buffer.append(chunk)
            elif container_tag:
                pass
        cursor = token.end()

        is_close = bool(token.group(1))
        tag = token.group(2).lower()
        attrs_raw = token.group(3) or ""
        self_closing = bool(token.group(4))

        # 容器内部的 ``<source>`` / ``<track>``：先于 ``wanted`` 过滤处理，
        # 否则 ``<video><source src=...></video>`` 里的地址会被丢掉。
        if container_tag and tag in {"source", "track"}:
            if not is_close:
                attrs = parse_attrs(attrs_raw)
                value = attrs.get("src") or ""
                if value:
                    container_sources.append(value)
            continue

        if tag not in wanted:
            continue

        if is_close:
            if open_tag is not None and tag == open_tag:
                text = _flush(buffer)
                if text:
                    blocks.append(("text", text, {}))
                open_tag = None
                buffer = []
            if container_tag and tag == container_tag:
                merged = parse_attrs(attrs_raw)
                merged.update(container_attrs)
                if container_sources:
                    merged["__sources__"] = "|".join(container_sources)
                blocks.append(("media", container_tag, merged))
                container_tag = ""
                container_attrs = {}
                container_sources = []
            continue

        # 开始标签
        if self_closing or tag in void_set:
            attrs = parse_attrs(attrs_raw)
            # 先收掉还没结算的文本块（``<p>a<img></p>`` 里 a 应该在 img 之前）
            if open_tag is None and buffer:
                text = _flush(buffer)
                if text:
                    blocks.append(("text", text, {}))
            value = ""
            for key in src_keys:
                if attrs.get(key):
                    value = attrs[key]
                    break
            if not value:
                for key in ("data-original", "data-actualsrc", "data-src", "src"):
                    if attrs.get(key):
                        value = attrs[key]
                        break
            blocks.append(("void", value, attrs))
            continue

        if tag in container_set:
            container_tag = tag
            container_attrs = parse_attrs(attrs_raw)
            container_sources = []
            continue

        # ``text_tags`` 里的普通标签：开始收集
        if open_tag is None:
            open_tag = tag
            buffer = []
        else:
            # 嵌套（``<p><a>``）时保留内层文本
            buffer.append(html[token.end() : token.end()])

    # 收尾：文档结束时还没关的文本块
    if open_tag is not None:
        text = _flush(buffer)
        if text:
            blocks.append(("text", text, {}))
    return blocks


def _flush(buffer: list[str]) -> str:
    from .textutil import clean_html

    return clean_html("".join(buffer))


def first_src(attrs: dict[str, str], *keys: str) -> str:
    """按顺序取第一个非空属性。"""
    for key in keys:
        value = attrs.get(key)
        if value:
            return value
    return ""


__all__ = [
    "ATTR_RE",
    "ATTR_VALUE_RE",
    "META_RE",
    "SCRIPT_RE",
    "TAG_TOKEN_RE",
    "TITLE_RE",
    "dig",
    "extract_json_after",
    "extract_json_assignment",
    "first_json",
    "first_src",
    "html_meta",
    "html_title",
    "parse_attrs",
    "scan_blocks",
    "script_blocks",
]
