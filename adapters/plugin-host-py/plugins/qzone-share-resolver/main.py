"""解析 QQ 空间分享动态卡片，提取正文与媒体清单。

# 原插件解决什么问题

QQ 空间分享到群里的动态卡片，点开要跳 QQ，还经常要求登录。
`astrbot_plugin_qzone_share_resolver`（309 行）做的是：

1. 用户**引用**那张卡片消息；
2. 插件取被引用消息的原始 JSON，从中抠出**发布者 uin + 动态 cellid**；
3. 用这两个值去问 qzone 客户端要动态详情；
4. 把正文 + 图片/视频以**合并转发**发回群。

# 卡片里到底有什么（这是本插件最有价值的部分）

分享卡片是一个 `type == "json"` 的消息段，`data.data` 是**HTML 转义的 JSON 字符串**。
里面藏着两种形态的定位信息：

**形态 A：base64 编码的 schema**

```
mqqapi://qzoneschema/?schema=<base64>
  └─ 解码后 → mqzone://arouse/detail?...&uin=<uin>&cellid=<hex>
```

**形态 B：普通链接**

```
https://qzone.qq.com/l?...&u=<uin>&i=<cellid>
```

原插件两种都试（先 A 后 B，缺哪个补哪个），还做了一层兜底：把整个原始消息
`json.dumps` 后再全文匹配 —— 因为不同 NapCat 版本把卡片塞在不同的层级里。

这套解析逻辑**与平台无关**，是本插件真正要保留的东西。

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 | 在 Jarvis 里 |
|---|---|---|
| `event.get_messages()` 找 `Reply` 段 | 要求用户**引用**消息，不能直接发链接 | **没有引用段**，也没有"被引用的消息"这个概念 |
| `bot.call_action("get_msg", message_id=...)` | 拿被引用消息的完整 JSON 段 | **没有这个能力** |
| `context.get_registered_star("astrbot_plugin_qzone_ultra")` | 跨插件取 `controller`（含登录态） | **没有插件间直接调用**，也没有登录态 |
| `from data.plugins.astrbot_plugin_qzone_ultra.qzone_bridge.social import extract_post_media` | 直接 import 另一个插件的模块 | 宿主不给插件互相 import |
| `Node` / `Nodes` 合并转发 + 四级降级 | 媒体表达（Image/Video）失败就退成链接，最后只发文本 | **没有转发节点** |
| `@filter.platform_adapter_type(AIOCQHTTP)` | 只有 aiocqhttp 平台注册这个命令 | 平台维度不存在 |

# 在 Jarvis 里换成什么做法

| 原实现 | Jarvis | 状态 |
|---|---|---|
| 从被引用消息里抠卡片 | **接受原始卡片 JSON 文本**（用户或上游把 `data.data` 贴进来） | 可用 |
| `bot.call_action("get_msg")` | 无 | **缺** |
| `qzone_ultra.controller.detail_feed()` | 抽象成 `QzoneDetailSource` 接口 + HTTP 实现（`qzone_api_base`） | 可用（需外部服务） |
| 复用 qzone_ultra 的 `extract_post_media` | 内置递归扫 URL（原插件的 `_builtin_extract_media` 完整搬过来） | 可用 |
| Node 合并转发 | 返回结构化媒体清单 + 纯文本摘要 | **降级** |
| 四级降级发送 | 不需要 —— 不发送就没有发送失败 | — |

## 三个纯函数是核心

这三个函数与平台无关、可单测，也是这个插件真正交付的东西：

1. **`parse_share_card(raw)`** —— 从任意形状的卡片数据里抠 `(uin, cellid)`。
   支持 base64 schema、普通链接、整段 JSON 全文兜底。
2. **`extract_media(raw, ...)`** —— 递归扫动态 JSON，按 key 名与扩展名判定
   图片/视频，去重，保序。
3. **`build_forward_plan(...)`** —— 生成"如果要转发，该发什么"的结构化清单
   （替代原来的 Node 组装）。它只是个计划，不发。

## 状态

`partial`。**解析能力完整可用**（这才是插件的价值），缺的是两端：

- **入口端**：没有"引用消息"与 `get_msg`，用户得把卡片 JSON 贴进来
- **出口端**：没有合并转发，只能返回结构化清单 + 文本

中间那段（`detail_feed`）改成了可插拔的 `QzoneDetailSource`：
配了 `qzone_api_base` 就走 HTTP，没配就明确告诉用户"缺登录态"。
"""

from __future__ import annotations

import base64
import html
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

_PLUGIN_DIR = Path(__file__).resolve().parent
_SHARED = _PLUGIN_DIR.parent / "_shared"
if str(_SHARED) not in sys.path:
    sys.path.insert(0, str(_SHARED))

import http_json  # noqa: E402
import plugin_config  # noqa: E402
from plugin_api import plugin, tool  # noqa: E402

PLUGIN_ID = "qzone-share-resolver"
VERSION = "1.0.0"
_MAIN_FILE = __file__

DEFAULTS: dict[str, Any] = {
    "max_media": 9,
    "include_video": True,
    "qzone_api_base": "",
    "request_timeout": 20.0,
}

#: 分享动态的业务标识。命中它就能确认这是 QQ 空间分享（而不是别的 json 卡片）。
QZONE_SHARE_BIZ = "qzone.shuoshuosharepicture"

#: ``mqqapi://qzoneschema/?schema=<base64>``
QZONE_SCHEMA_RE = re.compile(r"qzoneschema/?\?schema=([A-Za-z0-9+/=]+)")

#: 视频 URL 的 key 名（小写比对）
VIDEO_KEYS = frozenset(
    {
        "play_url", "playurl", "video_url", "videourl", "url2", "url3",
        "download_url", "downloadurl", "origin_url", "originurl",
    }
)

#: 图片 URL 的 key 名（小写比对）
IMAGE_KEYS = frozenset(
    {"url", "origin_url", "originurl", "big_url", "bigurl", "download_url", "downloadurl"}
)

VIDEO_SUFFIX = re.compile(r"\.(?:mp4|m4v|mov|webm|m3u8)(?:$|[?#])", re.I)
IMAGE_SUFFIX = re.compile(r"\.(?:jpg|jpeg|png|gif|webp|bmp)(?:$|[?#])", re.I)


# ---------------------------------------------------------------------------
# 卡片解析（纯函数）
# ---------------------------------------------------------------------------


def unescape_segment_text(value: Any) -> str:
    """CQ json 段的 data 是 HTML 转义的字符串，且斜杠被转成 ``\\/``。"""
    text = html.unescape(str(value or ""))
    return text.replace("\\/", "/")


def _collect_texts(raw: Any) -> list[str]:
    """把一份原始消息里所有可能藏卡片的地方拉平成字符串列表。

    三层来源（原插件的做法，一层都不能少）：

    1. ``type == "json"`` 段的 ``data.data`` / ``data.json``
    2. ``type == "json"`` 段的 ``data``（如果 data 本身是字符串）
    3. **整个原始消息的 JSON 全文** —— 兜底。不同 NapCat 版本把卡片塞在
       不同层级，全文匹配能盖住那些没预料到的形状。
    """
    texts: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            seg_type = str(node.get("type") or "")
            data = node.get("data")
            if seg_type == "json":
                if isinstance(data, str):
                    texts.append(unescape_segment_text(data))
                elif isinstance(data, dict):
                    for key in ("data", "json", "content"):
                        if key in data:
                            texts.append(unescape_segment_text(data[key]))
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(raw)
    # 全文兜底放最后：前面几条更精确，命中率高的先试
    try:
        texts.append(unescape_segment_text(json.dumps(raw, ensure_ascii=False)))
    except (TypeError, ValueError):
        pass
    return [text for text in texts if text]


def parse_share_card(raw: Any) -> dict[str, Any] | None:
    """从原始消息（dict / list / 字符串）里抠出 ``{uin, cellid, via, biz}``。

    返回 ``None`` 表示"这不是 QQ 空间分享卡片"。

    ``via`` 说明命中的是哪条路径（``schema`` / ``link`` / ``mixed``），
    排查"为什么没认出来"时有用。
    """
    texts = _collect_texts(raw) if not isinstance(raw, str) else [unescape_segment_text(raw)]

    for text in texts:
        if not text:
            continue
        # 先确认是 QQ 空间的东西，避免把别的 json 卡片也解析了
        if QZONE_SHARE_BIZ not in text and "qzone" not in text:
            continue

        uin: str | None = None
        cellid: str | None = None
        via = ""

        # 形态 A：base64 schema
        m = QZONE_SCHEMA_RE.search(text)
        if m:
            try:
                decoded = base64.b64decode(m.group(1)).decode("utf-8", "replace")
            except (ValueError, TypeError):
                decoded = ""
            if decoded:
                mu = re.search(r"[?&]uin=(\d+)", decoded)
                mi = re.search(r"[?&]cellid=([0-9a-fA-F]+)", decoded)
                if mu:
                    uin = mu.group(1)
                if mi:
                    cellid = mi.group(1)
                if uin or cellid:
                    via = "schema"

        # 形态 A'：裸 `mqzone://arouse/detail?uin=..&cellid=..`
        # 不是所有卡片都把 schema 编成 base64；有的直接明文带出来。
        # 没有这一条，全文兜底就漏掉这一类（实测踩过）。
        if not uin or not cellid:
            mu = re.search(r"mqzone://[^\s\"']*?[?&]uin=(\d+)", text)
            mi = re.search(r"mqzone://[^\s\"']*?[?&]cellid=([0-9a-fA-F]+)", text)
            if mu and not uin:
                uin = mu.group(1)
                via = via or "mqzone"
            if mi and not cellid:
                cellid = mi.group(1)
                via = via or "mqzone"

        # 形态 B：qzone.qq.com/l? ... u=... i=...
        if not uin or not cellid:
            mu = re.search(r"[?&]u=(\d+)", text)
            mi = re.search(r"[?&]i=([0-9a-fA-F]+)", text)
            if mu and not uin:
                uin = mu.group(1)
                via = "mixed" if via else "link"
            if mi and not cellid:
                cellid = mi.group(1)
                via = "mixed" if via else "link"

        if uin and cellid:
            return {"uin": uin, "cellid": cellid, "via": via, "biz": QZONE_SHARE_BIZ}

    return None


# ---------------------------------------------------------------------------
# 媒体提取（纯函数）
# ---------------------------------------------------------------------------


def _is_url(value: Any) -> bool:
    text = str(value or "").strip().strip("\"'").replace("\\/", "/")
    if text.startswith("//"):
        text = "https:" + text
    try:
        parsed = urlparse(text)
    except (ValueError, TypeError):
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _normalize_url(value: Any) -> str:
    text = str(value or "").strip().strip("\"'").replace("\\/", "/")
    return "https:" + text if text.startswith("//") else text


def extract_media(raw: Any, *, include_video: bool = True, max_items: int = 9) -> list[dict[str, str]]:
    """递归扫动态 JSON，抽出 ``[{kind, source}]``。

    判定优先级（与旧实现一致）：

    1. key 名在 ``VIDEO_KEYS`` 里，或 URL 扩展名是视频 → ``video``
    2. key 名在 ``IMAGE_KEYS`` 里，或扩展名是图片，或 key 含 ``feedphoto`` /
       ``feed_pic`` → ``image``
    3. 其余 URL 一律忽略（动态里混着大量头像/图标/统计上报 URL，
       全收进来会得到一堆噪音）

    去重按 URL，**保序**：动态里的第一张图就该是第一张。
    """
    result: list[dict[str, str]] = []
    seen: set[str] = set()

    def walk(node: Any, key_hint: str = "") -> None:
        if len(result) >= max_items and max_items > 0:
            return
        if isinstance(node, dict):
            for key, value in node.items():
                walk(value, key_hint=str(key))
            return
        if isinstance(node, list):
            for value in node:
                walk(value, key_hint=key_hint)
            return
        if not isinstance(node, str) or not _is_url(node):
            return

        key = key_hint.lower()
        url = _normalize_url(node)
        if url in seen:
            return

        if key in VIDEO_KEYS or VIDEO_SUFFIX.search(url):
            kind = "video"
        elif (
            key in IMAGE_KEYS
            or IMAGE_SUFFIX.search(url)
            or "feedphoto" in key
            or "feed_pic" in key
        ):
            kind = "image"
        else:
            return

        if kind == "video" and not include_video:
            return
        seen.add(url)
        result.append({"kind": kind, "source": url})

    walk(raw)
    return result[:max_items] if max_items > 0 else result


# ---------------------------------------------------------------------------
# 转发计划（替代 Node 组装）
# ---------------------------------------------------------------------------


def build_forward_plan(
    *,
    uin: str,
    name: str = "",
    summary: str = "",
    media: Sequence[Mapping[str, str]] = (),
    max_media: int = 9,
    include_video: bool = True,
) -> dict[str, Any]:
    """算"如果要转发，内容是什么"。**不发**。

    原插件的四级降级（全量媒体 → 视频退链接 → 全退链接 → 仅文本）本质上是在
    试探"这个平台的转发节点能表达什么"。Jarvis 里没有转发节点，所以降级问题
    消失了，但**清单本身**仍然有用：调用方可以自己决定怎么渲染。
    """
    picked: list[dict[str, str]] = []
    for item in media:
        kind = str(item.get("kind") or "file")
        source = str(item.get("source") or "")
        if not source:
            continue
        if kind == "video" and not include_video:
            continue
        picked.append({"kind": kind, "source": source})
        if max_media > 0 and len(picked) >= max_media:
            break

    blocks: list[dict[str, str]] = []
    if summary:
        blocks.append({"type": "text", "value": summary})
    for item in picked:
        blocks.append({"type": item["kind"], "value": item["source"]})

    return {
        "uin": str(uin),
        "name": name or str(uin),
        "summary": summary,
        "media": picked,
        "media_count": len(picked),
        "blocks": blocks,
        "empty": not blocks,
        "note": "这是转发计划（不是转发动作）：宿主没有合并转发能力，请由调用方渲染。",
    }


def format_summary(plan: Mapping[str, Any]) -> str:
    """纯文本摘要。图片/视频退化成链接（对应原插件降级链的第 2/3 级）。"""
    lines = [f"📱 {plan.get('name') or plan.get('uin')} 的动态"]
    summary = str(plan.get("summary") or "").strip()
    if summary:
        lines.append(summary)
    media = plan.get("media") or []
    if not media:
        lines.append("（没有媒体）")
    images = sum(1 for m in media if m.get("kind") == "image")
    videos = sum(1 for m in media if m.get("kind") == "video")
    if media:
        lines.append(f"媒体：{images} 张图 / {videos} 个视频")
        for item in media[:9]:
            tag = "🖼" if item.get("kind") == "image" else "🎬"
            lines.append(f"{tag} {item.get('source')}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 动态详情来源（可插拔）
# ---------------------------------------------------------------------------


class DetailUnavailable(RuntimeError):
    """没有可用的动态详情来源（没配 qzone 客户端 / 没有登录态）。"""


@dataclass
class DetailEntry:
    """一条动态详情。字段名对齐原插件用到的 ``entry`` 结构。"""

    summary: str = ""
    nickname: str = ""
    hostuin: str = ""
    #: 动态原始数据。``dict`` 或 ``list`` —— 不同客户端版本形状不同。
    raw: Any = field(default_factory=dict)


class QzoneDetailSource:
    """动态详情来源的抽象。

    原插件直接抓 ``astrbot_plugin_qzone_ultra`` 的 ``controller`` —— 那里面有
    登录态。Jarvis 里没有插件间调用，所以这里改成**接口 + HTTP 实现**：
    配了 ``qzone_api_base`` 就走 HTTP，没配就抛 ``DetailUnavailable``，
    由上层说清"缺登录态"而不是回一个空动态。
    """

    def __init__(self, base_url: str = "", *, timeout: float = 20.0) -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        self.timeout = float(timeout) if timeout else 20.0

    @property
    def available(self) -> bool:
        return bool(self.base_url)

    def fetch(self, *, uin: str, cellid: str, appid: int = 311) -> DetailEntry:
        if not self.available:
            raise DetailUnavailable(
                "没有可用的 QQ 空间客户端：原实现复用 astrbot_plugin_qzone_ultra 的"
                "登录态，Jarvis 里没有插件间调用，也没有登录态。"
                "配 qzone_api_base 指向一个实现了 /detail 的 qzone 客户端后才能取详情。"
            )
        path = (
            f"/detail?uin={http_json.quote_path(uin)}"
            f"&cellid={http_json.quote_path(cellid)}&appid={int(appid)}"
        )
        try:
            _status, payload = http_json.request_json(
                self.base_url, "GET", path, timeout=self.timeout
            )
        except http_json.HttpTransportError as exc:
            raise DetailUnavailable(f"连不上 qzone 客户端 {self.base_url}：{exc}") from None
        except http_json.HttpStatusError as exc:
            detail = exc.args[0] if exc.args else f"HTTP {exc.status}"
            raise DetailUnavailable(f"qzone 客户端返回 HTTP {exc.status}：{detail}") from None

        if not isinstance(payload, dict):
            raise DetailUnavailable("qzone 客户端返回的不是对象")
        entry = payload.get("entry") if isinstance(payload.get("entry"), dict) else payload
        raw = entry.get("raw")
        # ``raw`` 可能是对象也可能是数组（不同客户端版本的形状不同）。
        # 只认 dict 会把数组形态的整段媒体丢掉 —— extract_media 两种都能扫。
        if not isinstance(raw, (dict, list)):
            raw = {}
        return DetailEntry(
            summary=str(entry.get("summary") or ""),
            nickname=str(entry.get("nickname") or ""),
            hostuin=str(entry.get("hostuin") or uin),
            raw=raw,
        )


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="解析 QQ 空间分享动态卡片（uin + cellid），提取正文与媒体清单（不发送）",
    capabilities=["tools"],
)
class QzoneShareResolver:
    """三个工具：解析卡片、取详情、报告能力缺口。"""

    def __init__(self) -> None:
        self.cfg = plugin_config.load_config(
            PLUGIN_ID,
            DEFAULTS,
            manifest_path=plugin_config.default_manifest_path(_MAIN_FILE),
        )

    def source(self) -> QzoneDetailSource:
        return QzoneDetailSource(
            str(self.cfg.get("qzone_api_base") or ""),
            timeout=float(self.cfg.get("request_timeout") or 20.0),
        )

    def _limits(self) -> tuple[int, bool]:
        try:
            max_media = int(self.cfg.get("max_media") or 9)
        except (TypeError, ValueError):
            max_media = 9
        return max(1, min(max_media, 20)), bool(self.cfg.get("include_video"))

    # -- 能力报告 --------------------------------------------------------

    def capability_report(self) -> dict[str, Any]:
        return {
            "status": "partial",
            "available": [
                "从卡片 JSON 里抠 uin + cellid（base64 schema / qzone 链接 / 全文兜底三种路径）",
                "递归提取动态里的图片与视频 URL（按 key 名与扩展名判定、去重、保序）",
                "生成结构化转发计划（文本 + 媒体块），不发",
                "配了 qzone_api_base 时经 HTTP 取动态详情",
            ],
            "missing": [
                "引用消息转发入口 —— 宿主没有 Reply 段，也没有「被引用的消息」概念",
                "get_msg —— 拿不到被引用消息的原始 JSON 段",
                "qzone_ultra 的登录态 —— 没有插件间调用，也没有 cookie 管理",
                "合并转发（Nodes）—— 只能返回清单，不能以转发聊天记录发送",
            ],
            "why": (
                "原实现三段都绑在 AstrBot 上：入口靠 Reply 段 + bot.call_action('get_msg')，"
                "中段靠 get_registered_star 拿另一个插件的 controller，出口靠 Comp.Node。"
                "解析逻辑本身与平台无关，已经完整保留。"
            ),
            "inputs": {
                "card": "把卡片的 data.data（HTML 转义的 JSON 字符串）贴进来即可",
                "detail": "qzone_api_base 是否已配：" + ("是" if self.source().available else "否"),
            },
        }

    # -- 解析 ------------------------------------------------------------

    def parse(self, card: Any) -> dict[str, Any]:
        parsed = parse_share_card(card)
        if parsed is None:
            return {
                "ok": False,
                "reason": "not_qzone_card",
                "error": (
                    "没从这段数据里认出 QQ 空间分享卡片。"
                    "需要卡片消息里 type=json 段的 data（含 qzoneschema 或 qzone.qq.com/l 链接）。"
                ),
            }
        return {"ok": True, **parsed}

    def resolve(self, card: Any) -> dict[str, Any]:
        """解析卡片 → 取详情 → 出转发计划。任一步失败都带原因。"""
        parsed = self.parse(card)
        if not parsed.get("ok"):
            return parsed

        max_media, include_video = self._limits()
        try:
            entry = self.source().fetch(uin=parsed["uin"], cellid=parsed["cellid"])
        except DetailUnavailable as exc:
            return {
                "ok": False,
                "reason": "detail_unavailable",
                "error": str(exc),
                "parsed": {k: v for k, v in parsed.items() if k != "ok"},
                "note": "卡片本身解析成功了 —— 缺的是取详情这一步。",
            }

        media = extract_media(
            entry.raw, include_video=include_video, max_items=max_media
        )
        plan = build_forward_plan(
            uin=entry.hostuin or parsed["uin"],
            name=entry.nickname,
            summary=entry.summary,
            media=media,
            max_media=max_media,
            include_video=include_video,
        )
        return {
            "ok": True,
            "parsed": {k: v for k, v in parsed.items() if k != "ok"},
            "plan": plan,
            "text": format_summary(plan),
        }

    # -- 工具 ------------------------------------------------------------

    @tool(
        "qzone_parse_card",
        "从一段 QQ 空间分享卡片数据里解析出发布者 uin 与动态 cellid。"
        "输入是卡片的 data.data（HTML 转义的 JSON 字符串），或整条原始消息 JSON。"
        "用户贴了一张空间动态卡片说「解析这个」时用它。",
        {
            "type": "object",
            "properties": {
                "card": {
                    "type": "string",
                    "description": "卡片 JSON 文本（可以是 data.data 原文，也可以是整条消息）",
                }
            },
            "required": ["card"],
        },
    )
    def tool_parse(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        card = (args or {}).get("card")
        if not isinstance(card, str) or not card.strip():
            return {"ok": False, "error": "card 不能为空"}
        return self.parse(card)

    @tool(
        "qzone_resolve_share",
        "解析空间分享卡片并取回动态内容：正文 + 图片/视频清单 + 纯文本摘要。"
        "**不会真正转发**（宿主没有合并转发能力），返回的是可渲染的清单。",
        {
            "type": "object",
            "properties": {"card": {"type": "string", "description": "卡片 JSON 文本"}},
            "required": ["card"],
        },
    )
    def tool_resolve(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        card = (args or {}).get("card")
        if not isinstance(card, str) or not card.strip():
            return {"ok": False, "error": "card 不能为空"}
        return self.resolve(card)

    @tool(
        "qzone_capability",
        "报告 QQ 空间解析能力现状：能解析什么、缺什么。"
        "用户问「能不能转发空间动态」「为什么解析不了」时用它，它会如实说明缺口。",
        {"type": "object", "properties": {}},
    )
    def tool_capability(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.capability_report()

    @tool(
        "qzone_extract_media",
        "从一段动态 JSON 里递归提取图片与视频 URL（按 key 名与扩展名判定、去重、保序）。"
        "已有动态原始数据、只想要媒体清单时用它。",
        {
            "type": "object",
            "properties": {
                "raw": {"type": "string", "description": "动态 JSON 文本"},
                "include_video": {"type": "boolean", "description": "是否包含视频（缺省 true）"},
                "max_items": {"type": "integer", "description": "最多几项（缺省 9）"},
            },
            "required": ["raw"],
        },
    )
    def tool_extract(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        spec = args or {}
        raw = spec.get("raw")
        if not isinstance(raw, str) or not raw.strip():
            return {"ok": False, "error": "raw 不能为空"}
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            return {"ok": False, "error": f"raw 不是合法 JSON：{exc}"}
        try:
            max_items = int(spec.get("max_items") or 9)
        except (TypeError, ValueError):
            max_items = 9
        include_video = spec.get("include_video")
        media = extract_media(
            payload,
            include_video=True if include_video is None else bool(include_video),
            max_items=max(1, min(max_items, 50)),
        )
        return {"ok": True, "media": media, "count": len(media)}
