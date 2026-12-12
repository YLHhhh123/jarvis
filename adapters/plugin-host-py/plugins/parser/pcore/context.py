"""``ParseContext``：一次解析的现场。

原插件的 ``BaseParser`` 把环境塞在实例上（``self.session`` / ``self.cfg`` /
``self.downloader`` / ``self.headers``），处理器是实例方法。那套写法有两个后果：

1. 处理器**不能脱离插件实例测试** —— 想测一个正则提取，得先造半个插件；
2. 会话状态（Cookie / 缓存 / 防抖）与平台逻辑混在一起，cookie 一失效所有
   平台一起挂。

这里把环境抽成 ``ParseContext``，处理器签名变成 ``(match, ctx)``：

- ``ctx.http`` —— 共享的 ``Http``（Cookie 自动累积）
- ``ctx.config`` —— 只读配置（平台开关、超时、Cookie 串）
- ``ctx.cache`` —— 结果缓存
- ``ctx.debounce`` —— 防抖
- ``ctx.clock`` —— 可注入时钟（测试拨表用）
- ``ctx.notes`` —— 本次解析的降级说明，最后并进结果的 ``notes``

# 为什么 ``ctx`` 是**可变**对象

处理器往里记 ``note``（"缺 Cookie，只拿到标题"），这比让每个处理器返回
``(result, notes)`` 好：原实现大量处理器只有一半字段，调用方根本不知道
是"这平台就这样"还是"这次降级了"。``notes`` 让降级显式。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from .cache import Debouncer, TTLCache
from .net import Http


@dataclass(slots=True)
class PlatformConfig:
    """单个平台的配置。原插件 ``parser.<name>`` 段。"""

    enabled: bool = True
    use_proxy: bool = False
    cookies: str = ""
    #: 平台特定选项（原插件里各平台自己的字段，比如 B站 ``video_quality``）
    options: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ParserConfig:
    """整份配置。字段与原插件 ``_conf_schema.json`` 对齐，能对上的同名。"""

    enabled: bool = True
    #: 解析白名单（会话 id）。非空时只解析这些会话。
    whitelist: tuple[str, ...] = ()
    #: 解析黑名单（会话 id）。优先于白名单判定的**排除**。
    blacklist: tuple[str, ...] = ()
    #: 防抖秒数。0 = 关闭。原 ``debounce_interval``。
    debounce_seconds: float = 60.0
    #: 下载请求超时秒数。原 ``common_timeout``。
    timeout: float = 20.0
    #: 代理地址。原 ``proxy``。
    proxy: str = ""
    #: 结果缓存条数上限（原插件没有这个，是这里为跨进程调用加的）
    cache_capacity: int = 256
    #: 结果缓存 TTL 秒
    cache_ttl: float = 300.0
    #: 单个结果最多带多少条媒体（防止一条动态带 200 张图）
    max_media: int = 30
    #: 正文最长字符数（超了截断，原插件靠渲染器的排版限制）
    max_text_chars: int = 2000
    #: 缺 Cookie 时是否仍然尝试（False = 直接报"需要登录"）
    allow_without_cookie: bool = True
    #: 平台级配置
    platforms: dict[str, PlatformConfig] = field(default_factory=dict)
    #: 泛化网页兜底（拿 og: / title）
    generic_fallback: bool = True

    def platform(self, name: str) -> PlatformConfig:
        entry = self.platforms.get(name)
        if entry is None:
            entry = PlatformConfig()
            self.platforms[name] = entry
        return entry

    def session_allowed(self, session: str) -> bool:
        """白/黑名单判定。与原 ``on_message`` 里的两段一致：先白后黑。"""
        if self.whitelist and session not in self.whitelist:
            return False
        if self.blacklist and session in self.blacklist:
            return False
        return True


class ParseContext:
    """一次解析的现场。可以复用到多次（缓存/防抖/Cookie 都在这里累积）。"""

    def __init__(
        self,
        *,
        config: ParserConfig | None = None,
        http: Http | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.config = config or ParserConfig()
        self.clock = clock or time.time
        self.http = http or Http(
            timeout=self.config.timeout,
            proxy=self.config.proxy,
        )
        self.cache: TTLCache[Any] = TTLCache(
            capacity=self.config.cache_capacity,
            ttl=self.config.cache_ttl,
            clock=self.clock,
        )
        self.debounce = Debouncer(self.config.debounce_seconds, clock=self.clock)
        #: 本次解析的降级说明。``reset_notes()`` 由调用方在每次新解析前调。
        self.notes: list[str] = []
        #: 平台级别的 Cookie 注入计数（诊断用）
        self.cookie_sources: dict[str, str] = {}

    # -- 现场维护 --------------------------------------------------------

    def reset_notes(self) -> None:
        self.notes = []

    def note(self, message: str) -> None:
        """记一条降级说明。空串忽略。"""
        if message and message not in self.notes:
            self.notes.append(message)

    def take_notes(self) -> list[str]:
        out = list(self.notes)
        self.notes = []
        return out

    # -- 平台级便捷 ------------------------------------------------------

    def platform_config(self, platform: str) -> PlatformConfig:
        entry = self.config.platform(platform)
        if entry.cookies and platform not in self.cookie_sources:
            count = self.http.load_cookie_string(entry.cookies, domain=_cookie_domain(platform))
            self.cookie_sources[platform] = f"config:{count}"
        return entry

    def platform_enabled(self, platform: str) -> bool:
        return self.config.platform(platform).enabled

    def has_cookies(self, platform: str) -> bool:
        entry = self.platform_config(platform)
        if entry.cookies:
            return True
        domain = _cookie_domain(platform)
        return bool(self.http.cookie_header(domain)) if domain else False

    # -- 限制 ------------------------------------------------------------

    def clip_media(self, items: list[Any]) -> list[Any]:
        """截到 ``max_media``，截断时记一条 note（不静默丢）。"""
        limit = self.config.max_media
        if limit > 0 and len(items) > limit:
            self.note(f"媒体条数超过上限 {limit}，已截断（原 {len(items)} 条）")
            return items[:limit]
        return items

    def clip_text(self, text: str) -> str:
        limit = self.config.max_text_chars
        if limit > 0 and len(text) > limit:
            self.note(f"正文超过 {limit} 字，已截断（原 {len(text)} 字）")
            return text[:limit]
        return text


#: 平台 → Cookie 域。原插件每个 parser 自己写 ``domain="xxx.com"``。
_COOKIE_DOMAINS: dict[str, str] = {
    "bilibili": "bilibili.com",
    "weibo": "weibo.com",
    "douyin": "douyin.com",
    "tiktok": "tiktok.com",
    "xhs": "xiaohongshu.com",
    "kuaishou": "kuaishou.com",
    "youtube": "youtube.com",
    "zhihu": "zhihu.com",
    "acfun": "acfun.cn",
    "ncm": "music.163.com",
}


def _cookie_domain(platform: str) -> str:
    return _COOKIE_DOMAINS.get(platform, "")


def load_config(table: Mapping[str, Any]) -> ParserConfig:
    """从 ``plugin.toml`` 的 ``[config]`` 表读配置。

    兼容两种平台开关写法，**平铺优先**（与 ``context-pipeline`` 的约定一致）：

        platform_bilibili = true            # 平铺（推荐）
        [config.platforms.bilibili]
        enabled = false
    """
    def pick(key: str, default: Any) -> Any:
        raw = table.get(key, default)
        if isinstance(default, bool):
            if isinstance(raw, bool):
                return raw
            if isinstance(raw, (int, float)):
                return bool(raw)
            if isinstance(raw, str):
                return raw.strip().lower() in {"1", "true", "yes", "on"}
            return default
        if isinstance(default, (int, float)) and not isinstance(default, bool):
            try:
                return type(default)(raw)
            except (TypeError, ValueError):
                return default
        if isinstance(default, str):
            return "" if raw is None else str(raw)
        return default

    def as_tuple(value: Any) -> tuple[str, ...]:
        if isinstance(value, str):
            return tuple(part.strip() for part in value.split(",") if part.strip())
        if isinstance(value, (list, tuple)):
            return tuple(str(v).strip() for v in value if str(v).strip())
        return ()

    cfg = ParserConfig(
        enabled=pick("enabled", True),
        whitelist=as_tuple(table.get("whitelist")),
        blacklist=as_tuple(table.get("blacklist")),
        debounce_seconds=float(pick("debounce_seconds", 60.0)),
        timeout=float(pick("timeout", 20.0)),
        proxy=pick("proxy", ""),
        cache_capacity=int(pick("cache_capacity", 256)),
        cache_ttl=float(pick("cache_ttl", 300.0)),
        max_media=int(pick("max_media", 30)),
        max_text_chars=int(pick("max_text_chars", 2000)),
        allow_without_cookie=pick("allow_without_cookie", True),
        generic_fallback=pick("generic_fallback", True),
    )

    nested = table.get("platforms")
    if isinstance(nested, dict):
        for name, raw in nested.items():
            if not isinstance(raw, dict):
                continue
            entry = cfg.platform(str(name))
            entry.enabled = bool(raw.get("enabled", entry.enabled))
            entry.use_proxy = bool(raw.get("use_proxy", entry.use_proxy))
            entry.cookies = str(raw.get("cookies", entry.cookies) or "")
            extra = {k: v for k, v in raw.items() if k not in {"enabled", "use_proxy", "cookies"}}
            entry.options.update(extra)

    # 平铺写法覆盖嵌套写法
    for key, value in table.items():
        if not isinstance(key, str) or not key.startswith("platform_"):
            continue
        name = key[len("platform_") :]
        if not name:
            continue
        entry = cfg.platform(name)
        if isinstance(value, bool):
            entry.enabled = value
        elif isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
            entry.enabled = value.strip().lower() in {"1", "true", "yes", "on"}

    for key, value in table.items():
        if isinstance(key, str) and key.endswith("_cookies") and key.startswith("cookies_"):
            cfg.platform(key[len("cookies_") :]).cookies = str(value or "")

    return cfg


__all__ = ["ParseContext", "ParserConfig", "PlatformConfig", "load_config"]
