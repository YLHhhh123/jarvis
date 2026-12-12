"""万能链接解析器（由 `astrbot_plugin_parser` v1.5.x 移植）。

# 原插件解决什么问题

群里贴一条 B站/抖音/小红书链接，机器人自动把它变成「标题 + 作者 + 图/视频」。
它做四件事：

1. **识别**：77 条 ``@handle(keyword, regex)`` 组成的「关键词 → 正则」表，
   按关键词长度降序排，命中即停；
2. **解析**：每个平台一个 Parser 子类，调对应 API / 抓页面，产出 ``ParseResult``；
3. **渲染**：``core/render.py``（46KB）用 PIL 把结果画成一张卡片图；
4. **发送**：``core/sender.py``（16KB）按内容类型决定发文本 / 图 / 视频 / 合并转发。

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
| --- | --- |
| 插件是 ``Star`` 子类，靠 ``@filter.event_message_type(ALL)`` 收消息 | 解析入口挂在「每条消息」上，用 ``if kw not in text`` 做廉价预筛 |
| ``BaseParser.__init_subclass__`` 自动登记子类 | 77 条正则变成类属性，启动时汇成一张全局表 |
| 结果里存的是 ``Task[Path]``（下载已起跑） | 结果对象不可序列化，只能在本进程里直接渲染 |
| ``event.call_action("send_group_forward_msg")`` | 合并转发是平台专属动作，必须走平台 API |
| 多 bot 同群会重复解析 | 专门写了 ``EmojiLikeArbiter``（靠抢表情回应的时序判谁赢） |

# Jarvis 里换成什么

| 原实现 | 这里 | 说明 |
| --- | --- | --- |
| ``on_message`` + 关键词预筛 | `parse_text(text)` / `parse_url(url)` | **纯函数**：给文本，返回结构 |
| ``BaseParser._registry`` 类级全局 | `pcore.registry.Registry` 实例 | 测试要干净现场 |
| 各 parser 的 ``self.session`` | `pcore.net.Http` + CookieJar | 零依赖、跨平台共享 Cookie |
| ``Debouncer`` / ``LimitedSizeDict`` | `pcore.cache.Debouncer` / `TTLCache` | 可注入时钟 |
| ``Downloader``（aiohttp + ffmpeg） | **不下载** | 媒体只给 URL |
| ``Renderer``（PIL 排版） | **不做** | 只出结构化数据 + 文本摘要 |
| ``MessageSender``（合并转发/卡片） | `message.send_text` / `message.send_image` | 缺动作时抛 `PlatformCapabilityMissing` |
| ``EmojiLikeArbiter`` | **不搬** | 见 README「明确放弃」 |

# 状态

**complete**（平台解析 + 注册表 + 缓存 + 去重 + 摘要格式化）
**partial**（媒体下载、卡片渲染、合并转发 —— 见 README 三层表）

也就是说：`parse_text` 对**全部 12 个平台**都能给出结构化结果；「把结果发出去」
这条链路只能发文本与单图，视频/文件/合并转发缺平台动作，会**如实报缺口**。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

import plugin_api  # noqa: E402
import platform_api  # noqa: E402
from plugin_api import plugin, tool  # noqa: E402

from pcore import runtime as _runtime  # noqa: E402
from pcore.cache import Debouncer, TTLCache  # noqa: E402
from pcore.context import ParseContext, ParserConfig, load_config  # noqa: E402
from pcore.models import (  # noqa: E402
    KIND_AUDIO,
    KIND_DYNAMIC,
    KIND_FILE,
    KIND_GRAPHICS,
    KIND_IMAGE,
    KIND_TEXT,
    KIND_VIDEO,
    ParseResult,
    display_name,
)
from pcore.registry import Registry  # noqa: E402
from pcore.textutil import find_urls, format_duration, format_timestamp, normalise_scheme  # noqa: E402

PLUGIN_ID = "parser"
VERSION = "1.0.0"
PLUGIN_DIR = _PLUGIN_DIR

#: 这个插件要用的平台动作。缺哪个，对应能力就报 ``PlatformCapabilityMissing``。
REQUIRED_ACTIONS: tuple[str, ...] = (
    "message.send_text",
    "message.send_image",
    "message.send_file",
)

#: 明确缺的动作（**不在** ``platform_api.CATALOG`` 里）。写在这里供 README 与工具核对。
#:
#: 注意：``message.send_file`` 已由宿主补上（收 URL / 本地路径 / 原始字节），
#: 所以它从这张表移到了 ``REQUIRED_ACTIONS``。剩下这三个仍然没有 ——
#: 视频与音频需要转码/流式传输，合并转发需要平台专属的多节点消息。
MISSING_ACTIONS: tuple[str, ...] = (
    "message.send_video",
    "message.send_audio",
    "message.send_forward",
)

#: 平台注册顺序。决定「同长度关键词」时的先后（实测没有冲突，但顺序要稳定）。
PLATFORM_MODULES: tuple[str, ...] = (
    "bilibili",
    "weibo",
    "douyin",
    "tiktok",
    "xhs",
    "kuaishou",
    "youtube",
    "zhihu",
    "acfun",
    "ncm",
    "generic",
)

#: 摘要里每种媒体类型显示成什么
KIND_LABELS = {
    KIND_VIDEO: "视频",
    KIND_IMAGE: "图片",
    KIND_AUDIO: "音频",
    KIND_FILE: "文件",
    KIND_DYNAMIC: "动图",
    KIND_GRAPHICS: "图文",
    KIND_TEXT: "文本",
}

# 模块级预加载：宿主的 loader 与 plugin_test_support 都只在 exec_module 期间
# 把插件目录放进 sys.path，退出即删。平台模块必须在**导入期**就 import 完，
# 否则运行时 ``import platforms.xhs`` 会 ModuleNotFoundError。
# 真正的调用在 ``_preload_platforms`` 定义之后（见下方 ``_PLATFORM_MODULES``）。


# ---------------------------------------------------------------------------
# 注册表构建
# ---------------------------------------------------------------------------


def _ensure_path() -> None:
    """保证插件目录在 ``sys.path`` 里。

    宿主的 loader（以及 ``plugin_test_support.load_plugin_module``）只在
    ``exec_module`` 期间把插件目录塞进 ``sys.path``，**退出就删**。所以：

    - 兄弟模块必须在**模块级**导入完（否则调用时才解析，路径已经没了）；
    - 任何**运行期**还要 import 的入口（比如这个 ``build_registry``）要自己
      再确认一次路径。
    """
    here = str(PLUGIN_DIR)
    if here not in sys.path:
        sys.path.insert(0, here)


#: ``平台名 -> 已导入的模块``。模块级预加载，见 ``_ensure_path`` 的说明。
_PLATFORM_MODULES: dict[str, Any] = {}


def _preload_platforms() -> None:
    """把全部平台模块导入一次。模块级调用，所以导入期路径一定在。"""
    _ensure_path()
    import importlib

    for name in PLATFORM_MODULES:
        if name in _PLATFORM_MODULES:
            continue
        _PLATFORM_MODULES[name] = importlib.import_module(f"platforms.{name}")


def build_registry(config: ParserConfig | None = None) -> Registry:
    """建一个新注册表并挂上所有平台模块。

    ``config`` 里关掉的平台不会被跳过注册（注册是静态的），而是在
    ``Registry.disable()`` 里被标记 —— 这样 ``parser_platforms`` 工具仍然能
    看到「有这个平台，但被关了」。
    """
    _preload_platforms()
    reg = Registry()

    for name in PLATFORM_MODULES:
        _PLATFORM_MODULES[name].register(reg)

    if config is not None:
        disabled = [
            name
            for name in PLATFORM_MODULES
            if name != "generic" and not config.platform(name).enabled
        ]
        if disabled:
            reg.disable(*disabled)
        if not config.generic_fallback and "generic" in PLATFORM_MODULES:
            reg.disable("generic")

    _runtime.set_registry(reg)
    return reg


# 导入期的最后一步：把平台模块全部装进来。放在这里是因为 ``_preload_platforms``
# 已经定义好了，而 ``build_registry`` 之后马上要用 ``_PLATFORM_MODULES``。
_preload_platforms()


# ---------------------------------------------------------------------------
# 摘要格式化
# ---------------------------------------------------------------------------


def summarize(result: ParseResult, *, with_url: bool = True) -> str:
    """把结果格式化成一段人可读的文本。

    格式借原插件 ``core/sender.py`` 的 ``header`` 思路（``平台 @作者 | 标题``），
    但**不照抄渲染器的排版** —— 那是给图片用的。
    """
    lines: list[str] = []
    header = display_name(result.platform)
    if result.author and result.author.name:
        header += f" @{result.author.name}"
    if result.title:
        header += f" | {result.title}"
    lines.append(header)

    if result.timestamp:
        stamp = format_timestamp(result.timestamp)
        if stamp:
            lines.append(f"时间：{stamp}")

    if result.text:
        lines.append(result.text)

    counts: dict[str, int] = {}
    for item in result.media:
        counts[item.kind] = counts.get(item.kind, 0) + 1
    if counts:
        parts = [f"{KIND_LABELS.get(kind, kind)}×{count}" for kind, count in counts.items()]
        lines.append("媒体：" + "，".join(parts))

    videos = [m for m in result.media if m.kind == KIND_VIDEO and m.duration]
    if videos:
        lines.append(videos[0].display_duration)

    if result.repost:
        lines.append(f"转发：{display_name(result.repost.platform)}")
        if result.repost.title:
            lines.append(f"  原帖 | {result.repost.title}")

    if with_url and result.url:
        lines.append(f"链接：{result.url}")

    if result.notes:
        lines.append("备注：" + "；".join(result.notes))
    return "\n".join(lines)


def media_plan(result: ParseResult, *, max_images: int = 9) -> list[dict[str, Any]]:
    """把媒体列表翻成「该怎么发」的动作计划。

    每个条目：``{"action": ..., "params": {...}, "kind": ...}`` 或
    ``{"action": "", "kind": ..., "missing": "动作名"}``。**缺动作不隐藏**。
    """
    plan: list[dict[str, Any]] = []
    images = 0
    for item in result.media:
        if item.kind in (KIND_IMAGE, KIND_GRAPHICS) and item.url:
            if images >= max_images:
                plan.append({"kind": item.kind, "missing": "message.send_image", "reason": "超出单次张数上限"})
                continue
            images += 1
            plan.append(
                {
                    "action": "message.send_image",
                    "kind": item.kind,
                    "params": {"image": item.url},
                }
            )
        elif item.kind == KIND_VIDEO:
            plan.append({"kind": KIND_VIDEO, "missing": "message.send_video", "url": item.url})
        elif item.kind == KIND_AUDIO:
            plan.append({"kind": KIND_AUDIO, "missing": "message.send_audio", "url": item.url})
        elif item.kind == KIND_FILE:
            # ``message.send_file`` 已在 CATALOG 里（收 URL / 本地路径 / 原始字节）
            plan.append(
                {
                    "action": "message.send_file",
                    "kind": KIND_FILE,
                    "params": {"file": item.url, "name": item.name or ""},
                }
            )
    return plan


# ---------------------------------------------------------------------------
# 插件本体
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="万能链接解析器：B站/微博/抖音/TikTok/小红书/快手/油管/知乎/A站/网易云/通用网页",
    capabilities=("tools",),
)
class ParserPlugin:
    """链接解析插件。

    **没有钩子**：原插件挂在「每条消息」上自动解析，而 Jarvis 的钩子不是消息级
    事件（见 ``PLUGIN-HOOKS.md``）。所以这里只暴露工具，由宿主/模型决定何时调。
    理由与 ``points_shop`` 把「行为积分」改成显式调用一致。
    """

    def __init__(self, config: Mapping[str, Any] | None = None, *, clock: Any = None) -> None:
        table = dict(config or {})
        self.config = load_config(table)
        self._clock = clock or time.time
        self.registry = build_registry(self.config)
        self.ctx = ParseContext(config=self.config, clock=self._clock)
        #: 会话级防抖（原来是 Debouncer）
        self.debounce: Debouncer = self.ctx.debounce
        #: 结果缓存（原插件没有）
        self.cache: TTLCache[ParseResult] = self.ctx.cache
        #: 平台 → 上次错误（``parser_stats`` 用）
        self.last_errors: dict[str, str] = {}

    def parse_text(self, text: str, *, session: str = "", use_cache: bool = True) -> dict[str, Any]:
        """从一段文本里找链接并解析。这是本插件的主入口。

        与原 ``on_message`` 的差别：**不再静默 return**。找不到链接返回
        ``{"ok": False, "error_kind": "no_link"}``，让模型知道"我看过了，没有链接"。
        """
        raw = (text or "").strip()
        if not raw:
            return {"ok": False, "error_kind": "empty_text", "message": "文本为空"}
        if not self.config.enabled:
            return {"ok": False, "error_kind": "plugin_disabled", "message": "插件总开关关着"}
        if session and not self.config.session_allowed(session):
            return {
                "ok": False,
                "error_kind": "session_blocked",
                "message": f"会话 {session} 不在白名单里（或被黑名单排除）",
            }

        matched = self.registry.match(raw)
        if matched is None:
            # 通用兜底：只在没有任何平台认领时跑。走 ``match_platform`` 显式触发，
            # 因为 generic 的关键词是哨兵串，常规匹配永远不会命中它。
            if self.config.generic_fallback and self.registry.is_enabled("generic"):
                for url in find_urls(raw):
                    candidate = self.registry.match_platform("generic", url)
                    if candidate is not None:
                        matched = candidate
                        break
            if matched is None:
                return {
                    "ok": False,
                    "error_kind": "no_link",
                    "message": "文本里没有认得出的链接",
                    "urls": find_urls(raw),
                }

        # 防抖：同一会话里同一条链接在窗口内只解析一次
        link_key = matched.text
        if session and self.debounce.hit_link(session, link_key):
            return {
                "ok": False,
                "error_kind": "debounced",
                "message": f"链接在 {self.config.debounce_seconds:.0f} 秒防抖窗口内已经解析过",
                "platform": matched.platform,
                "keyword": matched.keyword,
            }

        cache_key = f"{matched.platform}:{link_key}"
        if use_cache:
            cached = self.cache.get(cache_key)
            if cached is not None:
                return self._ok(cached, cached_hit=True)

        return self._run(matched, cache_key=cache_key, session=session)

    def parse_url(self, url: str, *, session: str = "") -> dict[str, Any]:
        """直接给 URL 解析（跳过「从文本里挖链接」）。"""
        return self.parse_text(normalise_scheme(url), session=session)

    def parse_platform(self, platform: str, url: str, *, session: str = "") -> dict[str, Any]:
        """指定平台解析。用于「同一个 URL 有多个平台都认」时的强制指定。"""
        matched = self.registry.match_platform(platform, normalise_scheme(url))
        if matched is None:
            return {
                "ok": False,
                "error_kind": "no_match_for_platform",
                "platform": platform,
                "message": f"{platform} 的处理器认不出这条链接",
                "known_platforms": self.registry.enabled_platforms(),
            }
        return self._run(matched, cache_key=f"{platform}:{url}", session=session)

    # -- 内部 ------------------------------------------------------------

    def _run(self, matched, *, cache_key: str, session: str) -> dict[str, Any]:
        self.ctx.reset_notes()
        started = self._clock()
        try:
            result = matched.handler.func(matched, self.ctx)
        except platform_api.PlatformCapabilityMissing as exc:
            self.last_errors[matched.platform] = str(exc)
            return {"ok": False, "error_kind": "platform_capability_missing", **exc.to_dict()}
        except Exception as exc:  # noqa: BLE001 - 解析失败要回结构化错误，不是堆栈
            self.last_errors[matched.platform] = f"{type(exc).__name__}: {exc}"
            return {
                "ok": False,
                "error_kind": "parse_failed",
                "platform": matched.platform,
                "platform_name": display_name(matched.platform),
                "keyword": matched.keyword,
                "message": str(exc),
                "error_type": type(exc).__name__,
                "elapsed_ms": round((self._clock() - started) * 1000, 1),
            }

        if result.notes != self.ctx.notes:
            # 处理器自己追加过 note；确保 ctx 里没被吃掉
            for note in self.ctx.take_notes():
                if note not in result.notes:
                    result.notes.append(note)
        self.ctx.reset_notes()

        # 注意：**资源级防抖放在发送侧**（``parser_send``），不在这里。
        #
        # 原插件把 link 防抖放在解析前、resource 防抖放在解析后发送前，两个都在
        # 一条 ``on_message`` 流程里。这里解析与发送是两次独立调用（解析还可能
        # 命中缓存），把 resource 防抖塞在解析里会造成「读一次也算读过」——
        # 调用方只是想看看内容，却被判成「重复发送」。所以：
        #   link 防抖 = 省网络请求（解析侧）
        #   resource 防抖 = 省一次消息（发送侧）

        self.cache.put(cache_key, result)
        self.last_errors.pop(matched.platform, None)
        payload = self._ok(result)
        payload["elapsed_ms"] = round((self._clock() - started) * 1000, 1)
        return payload

    @staticmethod
    def _ok(result: ParseResult, *, cached_hit: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": True,
            "result": result.to_dict(),
            "summary": summarize(result),
            "media_plan": media_plan(result),
        }
        if cached_hit:
            payload["cached"] = True
        return payload

    # -- 工具 ------------------------------------------------------------

    @tool(
        "parse_link",
        "解析一条链接（B站/微博/抖音/TikTok/小红书/快手/油管/知乎/A站/网易云/通用网页）。"
        "用户贴了链接并想知道内容时用它。参数 text 可以是一整段话，会自动找出里面的链接。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "含链接的文本，或链接本身"},
                "session": {"type": "string", "description": "会话 id（用于防抖与白/黑名单）"},
                "use_cache": {"type": "boolean", "description": "是否用结果缓存，默认 true"},
            },
            "required": ["text"],
        },
    )
    async def parse_link(self, args: Mapping[str, Any]) -> dict[str, Any]:
        return self.parse_text(
            str(args.get("text") or ""),
            session=str(args.get("session") or ""),
            use_cache=bool(args.get("use_cache", True)),
        )

    @tool(
        "parse_platform",
        "强制用指定平台解析一条链接。当同一条链接被多个平台都认（比如短链）"
        "或用户明确说「这是B站的」时用它。",
        {
            "type": "object",
            "properties": {
                "platform": {"type": "string", "description": "平台名，如 bilibili / douyin"},
                "url": {"type": "string", "description": "链接"},
            },
            "required": ["platform", "url"],
        },
    )
    async def parse_platform_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        return self.parse_platform(
            str(args.get("platform") or ""), str(args.get("url") or "")
        )

    @tool(
        "parser_platforms",
        "列出解析器支持的平台、每个平台的关键词数量、是否启用、是否要 Cookie。"
        "想知道「这个机器人能解析哪些站」时用它。",
        {"type": "object", "properties": {}},
    )
    async def parser_platforms(self, args: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "count": len(self.registry.platforms()),
            "enabled": self.registry.enabled_platforms(),
            "disabled": [p for p in self.registry.platforms() if not self.registry.is_enabled(p)],
            "platforms": self.registry.summary(),
        }

    @tool(
        "parser_stats",
        "解析器的运行状态：缓存命中率、防抖记录数、各平台最近一次错误、缺哪些平台动作。",
        {"type": "object", "properties": {}},
    )
    async def parser_stats(self, args: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "version": VERSION,
            "cache": self.cache.stats(),
            "debounce": self.debounce.stats(),
            "last_errors": dict(sorted(self.last_errors.items())),
            "actions": {
                "available": [
                    action for action in REQUIRED_ACTIONS if platform_api.supports(action)
                ],
                "missing": platform_api.missing_actions(REQUIRED_ACTIONS),
                "not_in_catalog": list(MISSING_ACTIONS),
            },
            "platforms": {
                "total": len(self.registry.platforms()),
                "enabled": len(self.registry.enabled_platforms()),
            },
        }

    @tool(
        "parser_send",
        "把解析结果发到会话。能发文本与单图；视频/音频/文件/合并转发缺平台动作，"
        "会如实返回缺哪个动作。同一份内容在防抖窗口内只发一次。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "含链接的文本"},
                "chat_id": {"type": "string", "description": "目标会话 id"},
                "session": {
                    "type": "string",
                    "description": "会话 id（用于防抖）。省略则用 chat_id",
                },
                "max_images": {"type": "integer", "description": "最多发几张图，默认 4"},
            },
            "required": ["text", "chat_id"],
        },
    )
    async def parser_send(self, args: Mapping[str, Any]) -> dict[str, Any]:
        text = str(args.get("text") or "")
        chat_id = str(args.get("chat_id") or "")
        session = str(args.get("session") or chat_id)
        max_images = int(args.get("max_images") or 4)
        if not chat_id:
            return {"ok": False, "error_kind": "bad_args", "message": "chat_id 不能为空"}

        parsed = self.parse_text(text, session=session)
        if not parsed.get("ok"):
            return parsed

        result = ParseResult.from_dict(parsed["result"])

        # 资源级防抖：同一份内容（指纹相同）在窗口内只发一次。
        # 放在发送侧而不是解析侧 —— 见 ``_run`` 结尾的注释。
        resource = result.resource_id()
        if self.debounce.hit_resource(session, resource):
            return {
                "ok": False,
                "error_kind": "debounced",
                "message": "同一份内容在防抖窗口内已经发送过",
                "platform": result.platform,
                "resource_id": resource,
            }

        summary = parsed["summary"]
        sent: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []

        # 1) 文本
        try:
            await platform_api.call(
                "message.send_text", plugin_id=PLUGIN_ID, chat_id=chat_id, text=summary
            )
            sent.append({"action": "message.send_text"})
        except platform_api.PlatformCapabilityMissing as exc:
            missing.append(exc.to_dict())

        # 2) 图片（只处理 image/graphics；file/audio/video 由各自分支负责）
        images = 0
        plan = media_plan(result, max_images=max_images)
        for item in plan:
            if item.get("kind") not in (KIND_IMAGE, KIND_GRAPHICS):
                continue
            if item.get("missing"):
                missing.append(
                    {
                        "ok": False,
                        "error": "platform_capability_missing",
                        "action": item["missing"],
                        "kind": item.get("kind"),
                        "url": item.get("url", ""),
                        "message": f"宿主没有实现 {item['missing']}，这条 {item.get('kind')} 发不出去",
                    }
                )
                continue
            if images >= max_images:
                missing.append(
                    {
                        "ok": False,
                        "error": "image_limit",
                        "kind": item.get("kind"),
                        "message": f"超过单次 {max_images} 张图的上限",
                    }
                )
                continue
            try:
                await platform_api.call(
                    "message.send_image",
                    plugin_id=PLUGIN_ID,
                    chat_id=chat_id,
                    image=item["params"]["image"],
                )
                images += 1
                sent.append({"action": "message.send_image", "image": item["params"]["image"]})
            except platform_api.PlatformCapabilityMissing as exc:
                missing.append(exc.to_dict())
                break

        # 3) 视频 / 音频：动作不在 CATALOG 里，逐条如实报
        for item in plan:
            if item.get("kind") not in (KIND_VIDEO, KIND_AUDIO) or not item.get("missing"):
                continue
            missing.append(
                {
                    "ok": False,
                    "error": "platform_capability_missing",
                    "action": item["missing"],
                    "kind": item.get("kind"),
                    "url": item.get("url", ""),
                    "message": (
                        f"宿主没有实现 {item['missing']}（不在 platform_api.CATALOG 里），"
                        f"这条 {item.get('kind')} 发不出去"
                    ),
                }
            )

        # 4) 文件（``message.send_file`` 在 CATALOG 里，参数是 chat_id + file）
        for item in plan:
            if item.get("kind") != KIND_FILE or item.get("missing"):
                continue
            try:
                await platform_api.call(
                    "message.send_file",
                    plugin_id=PLUGIN_ID,
                    chat_id=chat_id,
                    file=item["params"]["file"],
                )
                sent.append({"action": "message.send_file", "file": item["params"]["file"]})
            except platform_api.PlatformCapabilityMissing as exc:
                missing.append(exc.to_dict())
                break

        return {
            "ok": bool(sent),
            "sent": sent,
            "missing": missing,
            "summary": summary,
        }

    @tool(
        "parser_cache_clear",
        "清空解析结果缓存并清掉防抖记录。怀疑「解析结果过时」时用它。",
        {"type": "object", "properties": {}},
    )
    async def parser_cache_clear(self, args: Mapping[str, Any]) -> dict[str, Any]:
        cleared = self.cache.clear()
        sessions = list(self.debounce.sessions())
        forgotten = sum(self.debounce.forget(name) for name in sessions)
        return {"ok": True, "cache_cleared": cleared, "debounce_cleared": forgotten}


__all__ = [
    "MISSING_ACTIONS",
    "PLATFORM_MODULES",
    "PLUGIN_ID",
    "ParserPlugin",
    "REQUIRED_ACTIONS",
    "VERSION",
    "build_registry",
    "media_plan",
    "summarize",
]
