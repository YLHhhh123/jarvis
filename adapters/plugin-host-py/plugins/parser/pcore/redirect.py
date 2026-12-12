"""短链重定向 + 回到注册表再匹配。

# 原实现怎么做的

``BaseParser.parse_with_redirect``：跟着单次重定向拿到新 URL，再
``self.search_url(redirect_url)`` 找回 keyword + Match，然后 ``self.parse(...)``。

三种平台都用到：``b23.tv``（B站）、``xhslink.com``（小红书）、``v.douyin.com``
（抖音）、``163cn.tv``（网易云）。抖音还有额外的坑：重定向响应里的
``Set-Cookie`` 要**先收进 jar**，否则后续请求拿不到 ttwid、直接 403。

# 这里的做法

- ``follow_once`` —— 只跟一次（原语义），返回 ``Location``；
- ``follow_chain`` —— 跟到稳定为止（有上限），抖音那种两跳的短链要用；
- ``follow_and_reparse`` —— 跟完回到注册表再匹配，匹配不到就抛
  ``RedirectError``（原实现的 ``RedirectException``）。

**没有 ``self``**：全部靠 ``ctx``，所以这段逻辑也能单独测。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .models import ParseResult
from .net import HttpError, StatusError
from .registry import Registry
from .runtime import get_registry
from .textutil import normalise_scheme

if TYPE_CHECKING:  # pragma: no cover - 只为类型
    from .context import ParseContext

#: 默认最多跟几跳。抖音实测 2 跳（v.douyin → iesdouyin），留余量到 5。
MAX_HOPS = 5


class RedirectError(RuntimeError):
    """拿不到重定向，或者重定向后仍然匹配不上任何平台。"""


def follow_once(
    ctx: "ParseContext",
    url: str,
    *,
    headers: dict[str, str] | None = None,
) -> str:
    """跟一次重定向，返回 ``Location``。没有重定向时返回空串。

    与原实现一致：**不跟随**，只看 3xx 的 Header，这样能顺带把
    ``Set-Cookie`` 收进 jar（``urllib`` 的 ``HTTPCookieProcessor`` 会自动处理）。
    """
    url = normalise_scheme(url)
    try:
        resp = ctx.http.request("GET", url, headers=headers, follow_redirects=False)
    except HttpError as exc:
        raise RedirectError(f"重定向请求失败 {url}: {exc}") from exc
    location = resp.header("location", "")
    return normalise_scheme(location, default="") if location else ""


def follow_chain(
    ctx: "ParseContext",
    url: str,
    *,
    headers: dict[str, str] | None = None,
    max_hops: int = MAX_HOPS,
) -> str:
    """跟到不再重定向为止，返回最终 URL。超跳数抛 ``RedirectError``。"""
    current = normalise_scheme(url)
    seen: set[str] = set()
    for _ in range(max_hops):
        if current in seen:
            raise RedirectError(f"重定向成环：{current}")
        seen.add(current)
        nxt = follow_once(ctx, current, headers=headers)
        if not nxt or nxt == current:
            return current
        current = nxt
    raise RedirectError(f"重定向超过 {max_hops} 跳，放弃：{url}")


def follow_and_reparse(
    ctx: "ParseContext",
    url: str,
    platform: str,
    *,
    registry: Registry | None = None,
    max_hops: int = 1,
) -> ParseResult:
    """跟重定向 → 用 ``platform`` 自己的处理器重新匹配 → 解析。

    ``registry`` 不传时用模块级的（由 ``main.py`` 注入）。``max_hops=1`` 是原
    语义；抖音那种两跳的传 2 或更多。
    """
    reg = registry or get_registry()
    final = url if max_hops <= 1 else follow_chain(ctx, url, max_hops=max_hops)
    if max_hops <= 1:
        final = follow_once(ctx, url) or url
    if not final:
        raise RedirectError(f"没能从 {url} 拿到跳转地址")

    found = reg.match_platform(platform, final)
    if found is None:
        # 同平台没匹配上时，允许跨平台 —— 有些短链会跳到别的站
        found = reg.match(final)
    if found is None:
        raise RedirectError(f"重定向到 {final} 之后没有平台认得出它")
    return found.handler.func(found, ctx)


__all__ = ["MAX_HOPS", "RedirectError", "follow_and_reparse", "follow_chain", "follow_once"]
