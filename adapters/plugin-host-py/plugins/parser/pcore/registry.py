"""解析器注册表：URL/文本 → 平台 → 具体处理器。

# 原实现怎么做的

``BaseParser.__init_subclass__`` 里用 ``dir(cls)`` 扫 ``@handle(keyword, pattern)``
标记的方法，攒成 ``cls._key_patterns``；插件启动时把所有解析器子类汇成一张
**keyword → 正则** 的全局表，按 **关键词长度降序** 排，匹配时先 `if kw not in
text: continue`，再做 `pattern.search(text)`。

两个细节必须保留，否则行为会变：

1. **长关键词优先**。``BV`` 与 ``bilibili.com/BV`` 都含 ``BV``，短的先匹配就会
   把长链当裸 BV 号处理。
2. **关键词是「先筛后匹配」**。原实现靠它做廉价的预过滤 —— 一条普通聊天消息
   在第一步就被 `kw not in text` 挡掉，不会跑 77 条正则。
3. **空关键词合法**。抖音有一条 ``@handle("", ...)``，正则是「前后都不是字母数字的
   18~20 位数字」—— 因为纯数字 ID 也算抖音，所以关键词是空串。

# 这里的做法

同一个算法，但：

- 注册表是**实例**不是类级全局（测试要干净现场，与原 ``Registry`` 的教训一致）；
- ``match()`` 返回**命中的关键词 + Match 对象**，与 ``BaseParser.search_url`` 同构；
- 平台可以被配置关掉（原插件的 ``parser.<name>.enable``），关掉的平台在
  ``enabled_patterns()`` 阶段就被滤掉，匹配阶段看不到它。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Iterable, Pattern

from .models import ParseResult


@dataclass(frozen=True, slots=True)
class Handler:
    """一条 ``@handle`` 注册。"""

    keyword: str
    pattern: Pattern[str]
    func: Callable[..., ParseResult]
    method_name: str = ""

    @property
    def group_names(self) -> tuple[str, ...]:
        """这个正则里有名字的分组（诊断用：能看出提取了什么字段）。"""
        return tuple(self.pattern.groupindex)


@dataclass(slots=True)
class ParserEntry:
    """一个平台的解析器声明。

    ``fetch`` 是真正干活的函数，签名 ``fetch(ctx, handler, match) -> ParseResult``，
    其中 ``ctx`` 是 ``ParseContext``（带 http / 配置）。

    ``fallback`` 为真表示这个平台**不参与**常规关键词匹配（``Registry.match``），
    只能通过 ``match_platform`` 显式触发 —— 通用网页兜底就是这样：它的关键词
    是个哨兵串，正常文本永远命不中。
    """

    platform: str
    handlers: list[Handler] = field(default_factory=list)
    #: 需要 Cookie 才能拿到完整结果的平台（缺 Cookie 时结果里的 ``notes`` 会写明）
    needs_cookie: bool = False
    #: 平台级说明，进 README 与清单
    description: str = ""
    #: 只在显式 ``match_platform`` 时可用，不参与常规匹配
    fallback: bool = False

    def add(self, keyword: str, pattern: str, func: Callable[..., ParseResult]) -> Handler:
        handler = Handler(
            keyword=keyword,
            pattern=re.compile(pattern),
            func=func,
            method_name=getattr(func, "__name__", ""),
        )
        self.handlers.append(handler)
        return handler

    def ordered(self) -> list[Handler]:
        """长关键词优先。原实现 ``_key_patterns.sort(key=lambda x: -len(x[0]))``。"""
        return sorted(self.handlers, key=lambda h: -len(h.keyword))


@dataclass(frozen=True, slots=True)
class Match:
    """一次命中。``keyword`` 与 ``matched`` 就是原 ``search_url`` 的两个返回值。"""

    platform: str
    keyword: str
    matched: re.Match
    handler: Handler

    @property
    def text(self) -> str:
        """命中片段（原插件的 ``searched.group(0)``）。"""
        return self.matched.group(0)

    def group(self, name: str, default: str = "") -> str:
        """取命名分组，缺失 / 未参与匹配时给 ``default``。"""
        try:
            value = self.matched.group(name)
        except (IndexError, error_types()):
            return default
        return default if value is None else str(value)

    def groups_dict(self) -> dict[str, str]:
        """所有参与匹配的命名分组，``None`` 被丢掉。"""
        return {
            name: str(value)
            for name, value in self.matched.groupdict().items()
            if value is not None
        }


def error_types() -> type[BaseException]:
    """``re.error`` / ``IndexError`` 的统一元组用不上，这里只回 ``IndexError``。

    单独抽出来是为了让 ``Match.group`` 的 except 可读（``except (IndexError,
    re.error)`` 里 re.error 其实不会从 ``group`` 抛，但保留无妨）。
    """
    return IndexError


class Registry:
    """平台解析器注册表。"""

    def __init__(self) -> None:
        self._entries: dict[str, ParserEntry] = {}
        self._disabled: set[str] = set()
        self._ordered_cache: list[tuple[str, Handler]] | None = None

    # -- 注册 ------------------------------------------------------------

    def parser(
        self,
        platform: str,
        *,
        needs_cookie: bool = False,
        description: str = "",
        fallback: bool = False,
    ) -> ParserEntry:
        """取（或新建）一个平台条目。重复声明是合并，不是覆盖。"""
        entry = self._entries.get(platform)
        if entry is None:
            entry = ParserEntry(
                platform=platform,
                needs_cookie=needs_cookie,
                description=description,
                fallback=fallback,
            )
            self._entries[platform] = entry
        else:
            if needs_cookie:
                entry.needs_cookie = True
            if fallback:
                entry.fallback = True
            if description and not entry.description:
                entry.description = description
        self._ordered_cache = None
        return entry

    def handle(self, platform: str, keyword: str, pattern: str):
        """装饰器：``@reg.handle("bilibili", "BV", r"...")``。"""

        def decorator(func: Callable[..., ParseResult]) -> Callable[..., ParseResult]:
            self.parser(platform).add(keyword, pattern, func)
            self._ordered_cache = None
            return func

        return decorator

    # -- 开关 ------------------------------------------------------------

    def disable(self, *platforms: str) -> None:
        for name in platforms:
            self._disabled.add(name)
            self._ordered_cache = None

    def enable_all(self) -> None:
        self._disabled.clear()
        self._ordered_cache = None

    def is_enabled(self, platform: str) -> bool:
        return platform not in self._disabled

    # -- 查询 ------------------------------------------------------------

    def platforms(self) -> list[str]:
        return sorted(self._entries)

    def enabled_platforms(self) -> list[str]:
        return [p for p in self.platforms() if self.is_enabled(p)]

    def entry(self, platform: str) -> ParserEntry | None:
        return self._entries.get(platform)

    def ordered(self) -> list[tuple[str, Handler]]:
        """全局 ``(platform, handler)`` 列表，长关键词优先。

        ``fallback`` 平台**不进**这张表 —— 它们不参与常规匹配。
        """
        if self._ordered_cache is None:
            pairs: list[tuple[str, Handler]] = []
            for platform in sorted(self._entries):
                entry = self._entries[platform]
                if entry.fallback or not self.is_enabled(platform):
                    continue
                for handler in entry.ordered():
                    pairs.append((platform, handler))
            # 稳定排序：同长度时保持平台名字典序，跑多少遍都一样。
            pairs.sort(key=lambda item: -len(item[1].keyword))
            self._ordered_cache = pairs
        return list(self._ordered_cache)

    def keyword_table(self) -> list[str]:
        """按匹配顺序给出关键词（README / 诊断用）。"""
        return [handler.keyword for _, handler in self.ordered()]

    # -- 匹配 ------------------------------------------------------------

    def match(self, text: str) -> Match | None:
        """在 ``text`` 里找第一个命中的平台处理器。

        与 ``ParserPlugin.on_message`` 的循环逐行对齐：先 `in` 预筛，再 `search`，
        命中即停。
        """
        if not text:
            return None
        for platform, handler in self.ordered():
            if handler.keyword not in text:
                continue
            found = handler.pattern.search(text)
            if found is not None:
                return Match(
                    platform=platform,
                    keyword=handler.keyword,
                    matched=found,
                    handler=handler,
                )
        return None

    def match_all(self, text: str, *, limit: int = 0) -> list[Match]:
        """找**所有**命中的平台（一条消息里可能贴了多个链接）。"""
        out: list[Match] = []
        if not text:
            return out
        for platform, handler in self.ordered():
            if handler.keyword not in text:
                continue
            for found in handler.pattern.finditer(text):
                out.append(
                    Match(platform=platform, keyword=handler.keyword, matched=found, handler=handler)
                )
                if limit and len(out) >= limit:
                    return out
        return out

    def match_platform(self, platform: str, text: str) -> Match | None:
        """只在某个平台内部匹配。``parse_with_redirect`` 回跳、通用兜底都用它。

        ``fallback`` 平台**跳过关键词预筛** —— 它们的关键词是哨兵串，正常文本
        永远不含它，筛了就等于永远匹配不上。
        """
        entry = self._entries.get(platform)
        if entry is None or not text:
            return None
        for handler in entry.ordered():
            if not entry.fallback and handler.keyword not in text:
                continue
            found = handler.pattern.search(text)
            if found is not None:
                return Match(platform=platform, keyword=handler.keyword, matched=found, handler=handler)
        return None

    # -- 汇总 ------------------------------------------------------------

    def summary(self) -> list[dict[str, object]]:
        """每个平台一行：名称、启用状态、关键词数、是否要 Cookie。"""
        return [
            {
                "platform": entry.platform,
                "enabled": self.is_enabled(entry.platform),
                "handlers": len(entry.handlers),
                "keywords": [h.keyword for h in entry.ordered()],
                "needs_cookie": entry.needs_cookie,
                "description": entry.description,
            }
            for entry in sorted(self._entries.values(), key=lambda e: e.platform)
        ]


def compile_any(patterns: Iterable[str]) -> re.Pattern[str]:
    """把多个正则合成一条 ``(?:a)|(?:b)``。空列表抛 ``ValueError``（别静默成永假）。"""
    parts = [f"(?:{p})" for p in patterns if p]
    if not parts:
        raise ValueError("compile_any 至少需要一条非空正则")
    return re.compile("|".join(parts))


__all__ = ["Handler", "Match", "ParserEntry", "Registry", "compile_any"]
