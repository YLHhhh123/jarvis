"""文本与 URL 的小工具。

原插件把这类逻辑散在三个地方：

- ``core/utils.py``：``extract_json_url``（QQ 卡片里挖 URL）、``generate_file_name``
- ``core/data.py``：``formatted_datetime``、``display_duration``
- 各 parser 内部：``_mid2id``（微博 id 换算）、``clean_html``

这里收成一组**纯函数**，全部可以脱离网络单测。
"""

from __future__ import annotations

import hashlib
import html
import re
import time
import urllib.parse
from typing import Any, Iterable

#: 从文本里挖 URL。原插件 ``core/utils.py:URL_RE`` 逐字照抄。
URL_RE = re.compile(r"https?://[^\s\"'<>\\]+")

#: 零宽字符。微博正文里全是这些，不去掉会算进字数。
ZERO_WIDTH = "\u200b\u200c\u200d\ufeff"

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\u3000]+")
#: 段落级标签 → 换行。``<br>`` 是常见的「一行内折行」，``</p>``/``</div>`` 是段落边界。
#: 不先做这一步的话，``strip_tags`` 会把两段粘成一行（原插件靠 BeautifulSoup 的
#: ``get_text`` 分隔符参数处理，零依赖只能自己来）。
_BREAK_RE = re.compile(r"<br\s*/?>|</(?:p|div|li|tr|h[1-6])\s*>", re.I)


def strip_tags(raw: str) -> str:
    """去掉 HTML 标签。原插件 ``re.sub(r"<[^>]*>", "", text)``。"""
    if not raw:
        return ""
    return _TAG_RE.sub("", raw)


def unescape(raw: str) -> str:
    """HTML 实体反转义（``&amp;`` → ``&``）。"""
    return html.unescape(raw or "")


def clean_html(raw: str) -> str:
    """去标签 + 反转义 + 去零宽 + 压空白。段落边界保留成 ``\\n``。"""
    if not raw:
        return ""
    # 先把段落级标签换成换行，再剥剩下的标签 —— 顺序不能反
    text = _BREAK_RE.sub("\n", raw)
    text = strip_tags(text)
    text = unescape(text)
    for ch in ZERO_WIDTH:
        text = text.replace(ch, "")
    lines = [_WS_RE.sub(" ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def clean_nickname(raw: Any) -> str:
    """昵称清理。原 phigros ``_extract_b30_data`` 里的 ``clean_nickname`` 同义。"""
    if not isinstance(raw, str) or not raw:
        return ""
    return strip_tags(raw).strip()


def truncate(text: str, limit: int, suffix: str = "…") -> str:
    """截断到 ``limit`` 字符（含后缀）。

    ``limit`` 太小放不下后缀时**不加后缀**，直接硬切 —— 原实现的做法是
    ``text[: limit - len(suffix)] + suffix``，``limit < len(suffix)`` 时会取到
    负索引，结果是「后半段 + 后缀」，比不截断还长。
    """
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= len(suffix):
        return text[:limit]
    return text[: limit - len(suffix)] + suffix


def find_urls(text: str) -> list[str]:
    """挖出文本里全部 URL（保持出现顺序，去重）。"""
    seen: set[str] = set()
    out: list[str] = []
    for match in URL_RE.finditer(text or ""):
        url = match.group(0)
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


def normalise_scheme(url: str, default: str = "https://") -> str:
    """``b23.tv/xxx`` → ``https://b23.tv/xxx``；已有协议的原样返回。"""
    if not url:
        return ""
    if url.startswith(("http://", "https://")):
        return url
    if url.startswith("//"):
        return "https:" + url
    return default + url.lstrip("/")


def host_of(url: str) -> str:
    """取主机名（小写、去端口）。解析不出来时给空串。"""
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def query_of(url: str) -> dict[str, str]:
    """取 query 参数（同名取最后一个）。"""
    try:
        pairs = urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query, keep_blank_values=True)
    except ValueError:
        return {}
    out: dict[str, str] = {}
    for key, value in pairs:
        out[key] = value
    return out


def path_of(url: str) -> str:
    try:
        return urllib.parse.urlsplit(url).path
    except ValueError:
        return ""


def url_key(url: str) -> str:
    """把 URL 归一成缓存键：去 fragment、去 utm_*、参数排序。

    原插件的防抖直接拿 ``searched.group(0)`` 当键，于是 ``?a=1&b=2`` 与
    ``?b=2&a=1`` 会被当成两个链接各解析一遍。这里归一化一次。
    """
    if not url:
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    kept = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in {"share_source", "share_medium"}
    ]
    query = urllib.parse.urlencode(sorted(kept))
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def md5_hex(raw: str) -> str:
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def guess_suffix(url: str, default: str = "") -> str:
    """从 URL 路径猜扩展名。拿不到就给 ``default``。"""
    ext = ""
    try:
        ext = urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]
    except ValueError:
        return default
    if "." not in ext:
        return default
    suffix = "." + ext.rsplit(".", 1)[-1].lower()
    if len(suffix) > 8 or not suffix[1:].isalnum():
        return default
    return suffix


def generate_file_name(url: str, default_suffix: str = "") -> str:
    """``md5(url)[:16] + 后缀``。原 ``core/utils.py`` 同名函数逐字对齐。"""
    return md5_hex(url)[:16] + guess_suffix(url, default_suffix)


def format_timestamp(value: int | float | None, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """秒级时间戳 → 本地时间字符串。None / 非法值给空串（不编造）。"""
    if value is None:
        return ""
    try:
        return time.strftime(fmt, time.localtime(float(value)))
    except (OSError, OverflowError, ValueError):
        return ""


def format_duration(seconds: float) -> str:
    """``m:ss``。与原 ``VideoContent.display_duration`` 同格式。"""
    total = int(max(0.0, float(seconds or 0)))
    return f"{total // 60}:{total % 60:02d}"


def first_of(mapping: Any, *keys: str, default: Any = None) -> Any:
    """按顺序取第一个存在且非空的键。原插件到处是这种「兼容多种键名」的写法。"""
    if not isinstance(mapping, dict):
        return default
    for key in keys:
        value = mapping.get(key)
        if value not in (None, "", [], {}):
            return value
    return default


def as_float(value: Any) -> float | None:
    """安全转 float。原 ``safe_float_convert``。"""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def as_int(value: Any) -> int | None:
    """安全转 int（先过 float，兼容 ``"12.0"``）。"""
    num = as_float(value)
    if num is None:
        return None
    try:
        return int(num)
    except (ValueError, OverflowError):
        return None


def like_number(text: Any) -> bool:
    """判断是不是「一整个数字串」。抖音的裸 ID 判定要用。"""
    raw = str(text or "").strip()
    return raw.isdigit()


def join_nonempty(parts: Iterable[Any], sep: str = " ") -> str:
    return sep.join(str(p) for p in parts if p not in (None, "", []))


__all__ = [
    "URL_RE",
    "ZERO_WIDTH",
    "as_float",
    "as_int",
    "clean_html",
    "clean_nickname",
    "find_urls",
    "first_of",
    "format_duration",
    "format_timestamp",
    "generate_file_name",
    "guess_suffix",
    "host_of",
    "join_nonempty",
    "like_number",
    "md5_hex",
    "normalise_scheme",
    "path_of",
    "query_of",
    "strip_tags",
    "truncate",
    "unescape",
    "url_key",
]
