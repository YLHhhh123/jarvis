"""浏览器收发 QQ 消息（移植自 `astrbot_plugin_webchat` v2.0.0）。

# 原插件解决什么问题

起一个 HTTP 服务（默认 6500），浏览器打开就是一个仿 QQ 的界面：左边会话列表、
右边聊天区、底部输入框。消息收发走 WebSocket；会话列表与历史**实时从 NapCat**
的 HTTP API 拉（不落服务器内存）。发消息也走 NapCat。

# AstrBot 的什么机制迫使它那样实现

1. **NapCat 是唯一数据源。** `/conversations` / `/groups` / `/friends` /
   `/history` / `/send` / `/health` 六个端点。`self_qq` 从 `/health` 取，
   用来区分「我」和「别人」（气泡左右）。
2. **aiohttp 提供 web 服务**，`AppRunner` + `TCPSite`；WebSocket 用
   `web.WebSocketResponse`。图片走 `/api/img_proxy?url=...`（否则浏览器
   加载 QQ 的头像/图片会被防盗链挡住）。
3. **前端是内嵌的一整段 HTML**（`WEB_PAGE`），没有构建步骤、没有静态文件 ——
   一个字符串常量，`add_get("/")` 直接返回。这是「零依赖」的极致做法。

# Jarvis 里换成什么

- **纯逻辑全部实现且可测**：
  - `render_page()` —— 生成前端 HTML（**不含任何服务端状态**，纯模板）；
  - `parse_origin()` —— `platform:GroupMessage:123` → `(type, id)`；
  - `build_conversations()` —— 把 NapCat 的 conversations/groups/friends
    三份响应合成会话列表（补名、剔自己、补全未在最近联系人里的群）；
  - `to_front_message()` —— NapCat 的历史消息 → 前端格式（`side`/`time`/`segments`/`preview`）；
  - `render_segment()` —— 单个消息段 → HTML 片段（含转义）；
  - `escape_html()` / `proxy_url()` —— 安全与图片代理；
  - `ChatChannel` —— 消息通道（会话表、订阅、广播、历史缓存），**纯内存**。
- **HTTP 服务用 `http.server`**（标准库），不引 aiohttp：
  - `/` 返回页面；
  - `/api/conversations` 返回会话列表；
  - `/api/history?origin=...` 返回历史；
  - `/api/send` POST 发消息（**转发给平台**）；
  - `/api/img_proxy?url=...` 图片代理。
  **WebSocket 没实现** —— 标准库没有，而引第三方违反零依赖。改用轮询
  （`/api/events?since=N`），前端每 2 秒拉一次增量。这不是「简化」，
  是明确的降级：**功能等价，机制不同**。

# 状态

**partial**

| 需要的能力 | 现状 |
|---|---|
| 起 HTTP 服务 | ✅ 标准库 `http.server`（可测：直接调 handler 函数） |
| 拉会话/历史 | ❌ 宿主没有 `qq.list_conversations` / `qq.get_message_history` |
| 发消息 | ✅ `message.send_text` |
| WebSocket 实时推送 | ❌ 改成 2 秒轮询（标准库无 WS） |

**为什么服务真的能起**：`WebChatServer` 是可启动的对象，配了 `port` 就
`serve_forever()`。测试里不真起服务，直接调 `handle_*` 方法验逻辑。
"""

from __future__ import annotations

import html
import json
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import platform_api
import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "webchat"
VERSION = "2.0.0"

REQUIRED_ACTIONS: tuple[str, ...] = ("message.send_text",)

MISSING_ACTIONS: tuple[str, ...] = (
    "qq.list_conversations",      # 会话列表（NapCat /conversations + /groups + /friends）
    "qq.get_message_history",     # 历史消息（NapCat /history）
)

#: 会话类型。
KIND_GROUP = "group"
KIND_FRIEND = "friend"

#: `unified_msg_origin` 的第二段（消息类型）。
GROUP_MESSAGE_TYPE = "GroupMessage"
FRIEND_MESSAGE_TYPE = "FriendMessage"

#: 前端最多保留多少条消息（防浏览器内存涨爆）。
MAX_FRONT_MESSAGES = 200
#: 一次拉多少条历史。
DEFAULT_HISTORY_COUNT = 30
#: 轮询间隔（毫秒），前端用。
POLL_INTERVAL_MS = 2000
#: 单条消息文本上限。
MAX_TEXT_LEN = 2000

#: 非文本段的占位标签（前端渲染用）。
SEGMENT_LABELS: dict[str, str] = {
    "image": "[图片]",
    "record": "[语音]",
    "video": "[视频]",
    "file": "[文件]",
    "json": "[卡片]",
    "reply": "[引用]",
    "forward": "[合并转发]",
    "face": "[表情]",
    "music": "[音乐]",
}


# ---------------------------------------------------------------------------
# 文本安全与代理
# ---------------------------------------------------------------------------


def escape_html(text: Any) -> str:
    """HTML 转义。前端所有用户可控文本都必须过这一道。"""
    return html.escape(str(text if text is not None else ""), quote=True)


_RE_PROXY = re.compile(r"^https?://", re.IGNORECASE)


def proxy_url(url: Any) -> str:
    """把外部图片地址转成走本地代理的地址。

    QQ 的头像与图片有防盗链，浏览器直连会被拒；走本地代理就没这问题。
    非 http(s) 地址（本地路径、data URI）原样返回。
    """
    text = str(url or "").strip()
    if not text:
        return ""
    if not _RE_PROXY.match(text):
        return text
    return "/api/img_proxy?url=" + urllib.parse.quote(text, safe="")


def is_safe_proxy_target(url: Any) -> bool:
    """代理目标是否安全。

    拒绝 `file://` / `gopher://` / 无 scheme 的地址 —— 图片代理不能被当成
    任意协议的读取器（那是 SSRF）。
    """
    text = str(url or "").strip()
    if not _RE_PROXY.match(text):
        return False
    parsed = urllib.parse.urlparse(text)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


# ---------------------------------------------------------------------------
# origin 解析
# ---------------------------------------------------------------------------


def make_origin(platform: str, kind: str, chat_id: str) -> str:
    """组装 unified_msg_origin。"""
    message_type = GROUP_MESSAGE_TYPE if kind == KIND_GROUP else FRIEND_MESSAGE_TYPE
    return f"{platform or 'unknown'}:{message_type}:{chat_id}"


def parse_origin(origin: str) -> tuple[str, str]:
    """``platform:GroupMessage:123`` → ``("group", "123")``。

    解析不出来时按群处理（保守：群的会话 id 更常见），id 用最后一段。
    """
    parts = str(origin or "").split(":")
    if len(parts) >= 3:
        kind = KIND_GROUP if "group" in parts[1].lower() else KIND_FRIEND
        return kind, parts[2]
    if len(parts) == 2:
        kind = KIND_GROUP if "group" in parts[0].lower() else KIND_FRIEND
        return kind, parts[1]
    return KIND_GROUP, str(origin or "")


def icon_of(kind: str) -> str:
    """会话图标字符（原前端用「群」/「私」）。"""
    return "群" if kind == KIND_GROUP else "私"


# ---------------------------------------------------------------------------
# 会话列表（原插件 `_napcat_conversations`）
# ---------------------------------------------------------------------------


def build_conversations(
    *,
    platform: str,
    conversations: Sequence[Mapping[str, Any]] = (),
    groups: Sequence[Mapping[str, Any]] = (),
    friends: Sequence[Mapping[str, Any]] = (),
    self_id: str = "",
) -> list[dict[str, Any]]:
    """把三份 NapCat 响应合成会话列表。

    Args:
        conversations: ``/conversations`` 的 data，元素 ``{id, type, name, last}``。
        groups: ``/groups`` 的 data，元素 ``{id, name}``。
        friends: ``/friends`` 的 data，元素 ``{id, name}``。
        self_id: 机器人自己的 id，用来剔掉「和自己」的会话条目。

    行为与原实现一致：

    1. 群名/好友名优先用 groups/friends 里的，拿不到再用 conversations 自带的；
    2. **剔掉机器人自己的会话**（`get_recent_contact` 会混入自身）；
    3. 最后把「不在最近联系人里的群」也补进来 —— 让所有群都可见。
    """
    group_names = {
        str(item.get("id")): str(item.get("name") or item.get("id"))
        for item in groups
        if isinstance(item, Mapping) and item.get("id") is not None
    }
    friend_names = {
        str(item.get("id")): str(item.get("name") or item.get("id"))
        for item in friends
        if isinstance(item, Mapping) and item.get("id") is not None
    }
    self_text = str(self_id or "")

    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    for item in conversations:
        if not isinstance(item, Mapping):
            continue
        chat_id = str(item.get("id") or "").strip()
        if not chat_id:
            continue
        if self_text and chat_id == self_text:
            continue
        kind = KIND_GROUP if str(item.get("type") or "") == KIND_GROUP else KIND_FRIEND
        if kind == KIND_GROUP:
            name = group_names.get(chat_id) or str(item.get("name") or chat_id)
        else:
            name = friend_names.get(chat_id) or str(item.get("name") or chat_id)
        seen.add(chat_id)
        out.append(
            {
                "origin": make_origin(platform, kind, chat_id),
                "repr": name,
                "icon": icon_of(kind),
                "last": str(item.get("last") or ""),
                "type": kind,
                "id": chat_id,
            }
        )

    # 补全不在最近联系人里的群
    for chat_id, name in group_names.items():
        if chat_id in seen:
            continue
        if self_text and chat_id == self_text:
            continue
        out.append(
            {
                "origin": make_origin(platform, KIND_GROUP, chat_id),
                "repr": name,
                "icon": icon_of(KIND_GROUP),
                "last": "",
                "type": KIND_GROUP,
                "id": chat_id,
            }
        )
    return out


# ---------------------------------------------------------------------------
# 消息段渲染（前端）
# ---------------------------------------------------------------------------


def text_of_segments(segments: Sequence[Mapping[str, Any]] | None) -> str:
    """把消息段里的文本拼起来，用于会话列表的「最后一条」预览。"""
    if not segments:
        return ""
    parts: list[str] = []
    for segment in segments:
        if not isinstance(segment, Mapping):
            continue
        seg_type = str(segment.get("type") or "")
        data = segment.get("data") if isinstance(segment.get("data"), Mapping) else {}
        if seg_type == "text":
            parts.append(str(data.get("text") or ""))
        elif seg_type == "at":
            target = str(data.get("qq") or "")
            parts.append("@全体成员" if target == "all" else f"@{target}")
        else:
            parts.append(SEGMENT_LABELS.get(seg_type, f"[{seg_type}]"))
    return "".join(parts).strip()


def render_segment(segment: Mapping[str, Any] | None) -> str:
    """把一个消息段渲染成 HTML 片段。

    **每个可变文本都过 `escape_html`** —— 前端 `innerHTML` 直接插这些片段，
    不转义就是一个存储型 XSS（
    原实现里 `seg.share` 的 `title`/`url` 就是直接拼的）。
    """
    if not isinstance(segment, Mapping):
        return ""
    seg_type = str(segment.get("type") or "")
    data = segment.get("data") if isinstance(segment.get("data"), Mapping) else {}

    if seg_type == "text":
        return f'<span class="seg seg-text">{escape_html(data.get("text"))}</span>'

    if seg_type == "image":
        raw = str(data.get("url") or data.get("file") or "")
        src = escape_html(proxy_url(raw))
        return (
            f'<span class="seg seg-img"><img src="{src}" loading="lazy" '
            f'alt="图片" onerror="this.style.display=\'none\'"></span>'
        )

    if seg_type == "at":
        target = str(data.get("qq") or "")
        label = "@全体成员" if target == "all" else f"@{target}"
        return f'<span class="seg seg-at">{escape_html(label)}</span>'

    if seg_type == "face":
        name = str(data.get("name") or data.get("id") or "表情")
        return f'<span class="seg seg-face">[{escape_html(name)}]</span>'

    if seg_type == "share":
        title = escape_html(data.get("title") or "分享")
        url = str(data.get("url") or "")
        if is_safe_proxy_target(url):
            return (
                f'<span class="seg seg-card"><span class="ct">{title}</span>'
                f'<a class="seg-link" href="{escape_html(url)}" target="_blank" '
                f'rel="noopener noreferrer">{escape_html(url)}</a></span>'
            )
        # 非 http(s) 链接（`javascript:` / `data:` …）既不进 href 也不进正文 ——
        # 留着文字也算一种诱导，而且「点不了的链接」没有展示价值。
        return f'<span class="seg seg-card"><span class="ct">{title}</span></span>'

    label = SEGMENT_LABELS.get(seg_type, f"[{seg_type or '未知'}]")
    return f'<span class="seg seg-card">{escape_html(label)}</span>'


def render_message_html(message: Mapping[str, Any] | None) -> str:
    """把一条前端格式的消息渲染成一整块 HTML。"""
    if not isinstance(message, Mapping):
        return ""
    side = "right" if str(message.get("side") or "") == "me" else "left"
    name = escape_html(message.get("name") or ("我" if side == "right" else "QQ"))
    when = escape_html(message.get("time") or "")
    segments = message.get("segments") or []
    body = "".join(
        render_segment(segment) for segment in segments if isinstance(segment, Mapping)
    )
    return (
        f'<div class="msg {side}"><div class="ma">{name[:1]}</div>'
        f'<div class="mb"><div class="mt"><span class="mt-name">{name}</span>'
        f'<span class="mt-time">{when}</span></div>'
        f'<div class="mc">{body}</div></div></div>'
    )


# ---------------------------------------------------------------------------
# 历史消息（原插件 `_napcat_msg_to_front`）
# ---------------------------------------------------------------------------


def to_front_message(
    message: Mapping[str, Any] | None,
    *,
    self_id: str = "",
    tz_now: float | None = None,
) -> dict[str, Any]:
    """NapCat 的历史消息 → 前端格式。

    Returns:
        ``{"id", "side", "time", "segments", "textPreview", "uin", "name", "avatar"}``。
    """
    if not isinstance(message, Mapping):
        return {}
    sender = message.get("sender") if isinstance(message.get("sender"), Mapping) else {}
    uin = str(sender.get("user_id") or "")
    is_me = bool(self_id) and uin == str(self_id)
    raw_time = message.get("time")
    stamp = float(tz_now if tz_now is not None else time.time())
    if isinstance(raw_time, (int, float)) and raw_time > 0:
        stamp = float(raw_time)
    segments = [seg for seg in (message.get("segments") or []) if isinstance(seg, Mapping)]
    preview = text_of_segments(segments) or "[内容]"
    nickname = str(sender.get("nickname") or sender.get("card") or "")
    return {
        "id": str(message.get("message_id") or ""),
        "side": "me" if is_me else "other",
        "time": time.strftime("%H:%M", time.localtime(stamp)),
        "segments": segments,
        "textPreview": preview[:80],
        "uin": uin,
        "name": "我" if is_me else (nickname or uin or "QQ"),
        "avatar": nickname or "Q",
    }


def dedupe_messages(messages: Sequence[Mapping[str, Any]], *, limit: int = MAX_FRONT_MESSAGES) -> list[dict[str, Any]]:
    """按 id 去重并保留最后 ``limit`` 条（前端同一条消息不能出现两次）。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        message_id = str(message.get("id") or "")
        if message_id:
            if message_id in seen:
                continue
            seen.add(message_id)
        out.append(dict(message))
    return out[-max(1, int(limit)):]


# ---------------------------------------------------------------------------
# 消息通道（纯内存）
# ---------------------------------------------------------------------------


@dataclass
class ChatChannel:
    """会话表 + 消息历史 + 订阅者。

    原插件把状态放在 `self.clients`（WebSocket 集合）与 `self._session_meta`；
    这里换成「事件序号 + 订阅者回调」的模型 —— 轮询与推送都能用同一套。
    """

    history_limit: int = MAX_FRONT_MESSAGES
    clock: Callable[[], float] = field(default=time.time)
    #: origin → 消息列表
    sessions: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: origin → 展示名
    labels: dict[str, str] = field(default_factory=dict)
    #: 单调递增的事件序号
    sequence: int = 0
    #: 事件日志（供 since 轮询）
    events: list[dict[str, Any]] = field(default_factory=list)

    def touch(self, origin: str, *, label: str = "") -> None:
        """确保会话存在，顺便更新展示名。"""
        key = str(origin or "")
        if not key:
            return
        self.sessions.setdefault(key, [])
        if label:
            self.labels[key] = str(label)

    def append(self, origin: str, message: Mapping[str, Any]) -> dict[str, Any] | None:
        """往会话里追加一条消息。返回实际追加的那条（重复 id 返回 None）。"""
        key = str(origin or "")
        if not key or not isinstance(message, Mapping):
            return None
        self.touch(key)
        bucket = self.sessions[key]
        payload = dict(message)
        message_id = str(payload.get("id") or "")
        if message_id and any(str(item.get("id") or "") == message_id for item in bucket):
            return None
        bucket.append(payload)
        if len(bucket) > self.history_limit:
            del bucket[: len(bucket) - self.history_limit]
        self._emit({"type": "message", "origin": key, "msg": payload})
        return payload

    def replace_history(self, origin: str, messages: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """整段替换某会话的历史（拉完历史后调用）。"""
        key = str(origin or "")
        if not key:
            return []
        clean = dedupe_messages(list(messages), limit=self.history_limit)
        self.sessions[key] = clean
        self._emit({"type": "history", "origin": key, "count": len(clean)})
        return clean

    def messages(self, origin: str) -> list[dict[str, Any]]:
        return list(self.sessions.get(str(origin or ""), ()))

    def _emit(self, event: Mapping[str, Any]) -> None:
        self.sequence += 1
        payload = dict(event)
        payload["seq"] = self.sequence
        payload["ts"] = float(self.clock())
        self.events.append(payload)
        # 事件日志只保留最近 500 条 —— 轮询方不会要更早的
        if len(self.events) > 500:
            del self.events[: len(self.events) - 500]

    def since(self, sequence: int = 0) -> dict[str, Any]:
        """取 ``sequence`` 之后的事件（轮询接口）。"""
        marker = max(0, int(sequence))
        pending = [event for event in self.events if int(event.get("seq") or 0) > marker]
        return {"sequence": self.sequence, "events": pending}

    def snapshot(self) -> list[dict[str, Any]]:
        """会话列表快照（origin / 展示名 / 消息数 / 最后一条）。"""
        out: list[dict[str, Any]] = []
        for origin, messages in self.sessions.items():
            last = messages[-1].get("textPreview") if messages else ""
            kind, chat_id = parse_origin(origin)
            out.append(
                {
                    "origin": origin,
                    "repr": self.labels.get(origin) or chat_id,
                    "icon": icon_of(kind),
                    "count": len(messages),
                    "last": last or "",
                    "type": kind,
                    "id": chat_id,
                }
            )
        out.sort(key=lambda item: -int(item["count"]))
        return out

    def clear(self) -> None:
        self.sessions.clear()
        self.labels.clear()
        self.events.clear()
        self.sequence = 0


# ---------------------------------------------------------------------------
# 前端页面
# ---------------------------------------------------------------------------


def render_page(*, title: str = "WebChat", poll_interval_ms: int = POLL_INTERVAL_MS) -> str:
    """生成前端 HTML。

    **纯模板**：不含任何服务端状态、不含任何会话数据 —— 会话数据一律走
    `/api/*` 拉。这样页面可以被缓存，也不会有「把别人的消息烤进 HTML」的风险。

    与原插件的差异：用 `setInterval` 轮询 `/api/events?since=N`，不用 WebSocket
    （标准库没有 WS 服务端，引第三方违反零依赖）。
    """
    interval = max(500, int(poll_interval_ms))
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{escape_html(title)}</title>
<style>
*{{margin:0;padding:0;box-sizing:border-box}}
html,body{{height:100%;font-family:-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;background:#e8e8e8;overflow:hidden}}
.app{{display:flex;height:100vh;max-width:1080px;margin:0 auto;box-shadow:0 0 40px rgba(0,0,0,.12)}}
.sidebar{{width:240px;background:#2b2b2b;color:#fff;display:flex;flex-direction:column;flex-shrink:0}}
.sidebar-head{{padding:18px 16px;border-bottom:1px solid #3a3a3a;font-size:15px;font-weight:600}}
.session-list{{flex:1;overflow-y:auto;padding:8px}}
.sess{{display:flex;align-items:center;gap:10px;padding:10px 12px;border-radius:10px;cursor:pointer}}
.sess:hover{{background:#333}}
.sess.active{{background:rgba(78,122,245,.35)}}
.sess .sa{{width:34px;height:34px;border-radius:10px;background:#4e7af5;display:flex;align-items:center;justify-content:center;font-size:13px;flex-shrink:0}}
.sess .sn{{font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.sess .sp{{font-size:11px;color:#8a8a8a;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.empty{{color:#555;text-align:center;font-size:12px;padding:20px}}
.chat{{flex:1;display:flex;flex-direction:column;background:#f0f0f0;min-width:0}}
.chat-header{{height:50px;border-bottom:1px solid #d9d9d9;display:flex;align-items:center;padding:0 20px;background:#fff;font-size:15px;font-weight:600}}
.messages{{flex:1;overflow-y:auto;padding:16px 20px;display:flex;flex-direction:column;gap:12px}}
.msg{{max-width:76%;display:flex;gap:8px}}
.msg.right{{align-self:flex-end;flex-direction:row-reverse}}
.msg.left{{align-self:flex-start}}
.msg .ma{{width:34px;height:34px;border-radius:50%;flex-shrink:0;display:flex;align-items:center;justify-content:center;font-size:13px;font-weight:600;color:#fff;background:#b0b0b0}}
.msg.right .ma{{background:#4e7af5}}
.msg .mb{{display:flex;flex-direction:column;gap:2px;min-width:0}}
.msg .mt{{font-size:12px;color:#4a4a4a;display:flex;gap:6px}}
.msg.right .mt{{flex-direction:row-reverse}}
.msg .mc{{padding:9px 13px;border-radius:6px;font-size:14px;line-height:1.5;word-break:break-word;background:#fff;border:1px solid #e8e8e8}}
.msg.right .mc{{background:#4e7af5;color:#fff;border-color:#4e7af5}}
.seg-img img{{max-width:240px;max-height:240px;border-radius:8px;display:block}}
.seg-at{{color:#e1a23a;font-weight:600}}
.msg.right .seg-at{{color:#ffe3a3}}
.seg-card{{display:block;background:#f5f6f7;border-radius:8px;padding:6px 10px;margin:4px 0;font-size:12.5px;color:#555}}
.msg.right .seg-card{{background:rgba(255,255,255,.15);color:#eef}}
.seg-link{{color:#4e7af5;text-decoration:underline;word-break:break-all}}
.msg.right .seg-link{{color:#cfe0ff}}
.input-area{{background:#fff;border-top:1px solid #d9d9d9;padding:10px 16px}}
.input-row{{display:flex;gap:8px;align-items:flex-end}}
textarea{{flex:1;resize:none;border:1px solid #d9d9d9;border-radius:6px;padding:9px 12px;font-size:14px;font-family:inherit;min-height:38px;max-height:120px;outline:0}}
textarea:focus{{border-color:#4e7af5}}
button{{width:72px;height:38px;border:0;border-radius:6px;background:#4e7af5;color:#fff;font-size:14px;cursor:pointer}}
button:disabled{{opacity:.4;cursor:default}}
.info-row{{display:flex;justify-content:space-between;margin-top:6px;font-size:11px;color:#bbb}}
</style>
</head>
<body>
<div class="app">
  <div class="sidebar">
    <div class="sidebar-head">WebChat</div>
    <div class="session-list" id="sessList"><div class="empty">暂无会话</div></div>
  </div>
  <div class="chat">
    <div class="chat-header" id="chatTitle">请选择会话</div>
    <div class="messages" id="msgList"><div class="empty">在左侧选择会话开始聊天</div></div>
    <div class="input-area">
      <div class="input-row">
        <textarea id="msgInput" rows="1" placeholder="输入消息..." maxlength="{MAX_TEXT_LEN}"></textarea>
        <button id="sendBtn" disabled>发送</button>
      </div>
      <div class="info-row"><span id="status">就绪</span><span id="charCount">0/{MAX_TEXT_LEN}</span></div>
    </div>
  </div>
</div>
<script>
// 注意：所有来自服务端的文本都必须通过 textContent 写入，不用 innerHTML。
const POLL_MS = {interval};
const MAX_LEN = {MAX_TEXT_LEN};
let sessions = [];
let current = null;
let lastSeq = 0;
const el = id => document.getElementById(id);

function setStatus(text) {{ el('status').textContent = text; }}

async function refreshSessions() {{
  try {{
    const r = await fetch('/api/conversations');
    const d = await r.json();
    sessions = d.sessions || [];
    renderSessions();
  }} catch (e) {{ setStatus('会话加载失败'); }}
}}

function renderSessions() {{
  const box = el('sessList');
  box.textContent = '';
  if (!sessions.length) {{
    const empty = document.createElement('div');
    empty.className = 'empty';
    empty.textContent = '暂无会话';
    box.appendChild(empty);
    return;
  }}
  sessions.forEach(item => {{
    const row = document.createElement('div');
    row.className = 'sess' + (item.origin === current ? ' active' : '');
    const icon = document.createElement('span');
    icon.className = 'sa';
    icon.textContent = item.icon || '群';
    const info = document.createElement('span');
    const name = document.createElement('div');
    name.className = 'sn';
    name.textContent = item.repr || item.id;
    const last = document.createElement('div');
    last.className = 'sp';
    last.textContent = item.last || '';
    info.appendChild(name);
    info.appendChild(last);
    row.appendChild(icon);
    row.appendChild(info);
    row.onclick = () => selectSession(item.origin);
    box.appendChild(row);
  }});
}}

async function selectSession(origin) {{
  current = origin;
  renderSessions();
  try {{
    const r = await fetch('/api/history?origin=' + encodeURIComponent(origin));
    const d = await r.json();
    el('chatTitle').textContent = d.repr || origin;
    el('msgList').textContent = '';
    (d.messages || []).forEach(appendMessage);
  }} catch (e) {{ setStatus('历史加载失败'); }}
}}

// 消息段渲染：一切文本走 textContent。
function renderSegment(seg) {{
  if (seg.type === 'text') {{
    const s = document.createElement('span');
    s.className = 'seg seg-text';
    s.textContent = seg.data.text || '';
    return s;
  }}
  if (seg.type === 'image') {{
    const wrap = document.createElement('span');
    wrap.className = 'seg seg-img';
    const img = document.createElement('img');
    const raw = seg.data.url || seg.data.file || '';
    img.src = raw.startsWith('http') ? ('/api/img_proxy?url=' + encodeURIComponent(raw)) : raw;
    img.loading = 'lazy';
    img.onerror = () => {{ wrap.textContent = '[图片加载失败]'; }};
    wrap.appendChild(img);
    return wrap;
  }}
  if (seg.type === 'at') {{
    const s = document.createElement('span');
    s.className = 'seg seg-at';
    s.textContent = (seg.data.qq === 'all') ? '@全体成员' : ('@' + (seg.data.qq || ''));
    return s;
  }}
  if (seg.type === 'share') {{
    const box = document.createElement('span');
    box.className = 'seg seg-card';
    const title = document.createElement('span');
    title.className = 'ct';
    title.textContent = seg.data.title || '分享';
    box.appendChild(title);
    const url = seg.data.url || '';
    if (url.startsWith('http')) {{
      const a = document.createElement('a');
      a.className = 'seg-link';
      a.href = url;
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      a.textContent = url;
      box.appendChild(a);
    }}
    return box;
  }}
  const label = document.createElement('span');
  label.className = 'seg seg-card';
  label.textContent = '[' + (seg.type || '未知') + ']';
  return label;
}}

function appendMessage(msg) {{
  if (!msg) return;
  const side = msg.side === 'me' ? 'right' : 'left';
  const row = document.createElement('div');
  row.className = 'msg ' + side;
  const avatar = document.createElement('div');
  avatar.className = 'ma';
  avatar.textContent = (msg.name || 'Q').charAt(0);
  const body = document.createElement('div');
  body.className = 'mb';
  const meta = document.createElement('div');
  meta.className = 'mt';
  const name = document.createElement('span');
  name.className = 'mt-name';
  name.textContent = msg.name || 'QQ';
  const when = document.createElement('span');
  when.className = 'mt-time';
  when.textContent = msg.time || '';
  meta.appendChild(name);
  meta.appendChild(when);
  const content = document.createElement('div');
  content.className = 'mc';
  (msg.segments || []).forEach(seg => content.appendChild(renderSegment(seg)));
  body.appendChild(meta);
  body.appendChild(content);
  row.appendChild(avatar);
  row.appendChild(body);
  el('msgList').appendChild(row);
  el('msgList').scrollTop = el('msgList').scrollHeight;
}}

async function sendMessage() {{
  const box = el('msgInput');
  const text = box.value.trim();
  if (!text || !current) return;
  el('sendBtn').disabled = true;
  try {{
    const r = await fetch('/api/send', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{origin: current, text}})
    }});
    const d = await r.json();
    if (d.ok) {{ box.value = ''; el('charCount').textContent = '0/' + MAX_LEN; }}
    else setStatus('发送失败：' + (d.error || '未知'));
  }} catch (e) {{ setStatus('发送失败'); }}
  finally {{ el('sendBtn').disabled = box.value.trim().length === 0; }}
}}

async function poll() {{
  try {{
    const r = await fetch('/api/events?since=' + lastSeq);
    const d = await r.json();
    lastSeq = d.sequence || lastSeq;
    (d.events || []).forEach(event => {{
      if (event.type === 'message' && event.origin === current) appendMessage(event.msg);
      if (event.type === 'message') refreshSessions();
    }});
  }} catch (e) {{ setStatus('连接断开'); }}
}}

el('msgInput').addEventListener('input', () => {{
  const len = el('msgInput').value.length;
  el('charCount').textContent = len + '/' + MAX_LEN;
  el('sendBtn').disabled = len === 0 || len > MAX_LEN;
  el('msgInput').style.height = 'auto';
  el('msgInput').style.height = Math.min(el('msgInput').scrollHeight, 120) + 'px';
}});
el('msgInput').addEventListener('keydown', e => {{
  if (e.key === 'Enter' && !e.shiftKey) {{ e.preventDefault(); sendMessage(); }}
}});
el('sendBtn').addEventListener('click', sendMessage);

refreshSessions();
setInterval(poll, POLL_MS);
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# 服务端（标准库 http.server）
# ---------------------------------------------------------------------------


def json_response(payload: Mapping[str, Any], *, status: int = 200) -> tuple[int, str, bytes]:
    """组装一个 JSON 响应：``(status, content_type, body)``。"""
    body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
    return status, "application/json; charset=utf-8", body


def html_response(text: str, *, status: int = 200) -> tuple[int, str, bytes]:
    return status, "text/html; charset=utf-8", str(text).encode("utf-8")


def parse_query(path: str) -> tuple[str, dict[str, str]]:
    """把 ``/api/x?a=1`` 拆成 ``("/api/x", {"a": "1"})``。"""
    parsed = urllib.parse.urlparse(str(path or ""))
    query = {
        key: values[0]
        for key, values in urllib.parse.parse_qs(parsed.query).items()
        if values
    }
    return parsed.path.rstrip("/") or "/", query


def _load_config() -> dict[str, Any]:
    """读 ``plugin.toml`` 的 ``[config]``。坏清单按空表处理。"""
    import tomllib

    path = Path(__file__).resolve().parent / "plugin.toml"
    try:
        raw = path.read_bytes()
    except OSError:
        return {}
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001 - 清单坏了由 loader 报
        return {}
    table = data.get("config")
    return table if isinstance(table, dict) else {}


def validate_send(origin: Any, text: Any) -> dict[str, Any]:
    """校验一次发送请求。"""
    target = str(origin or "").strip()
    body = str(text or "").strip()
    if not target:
        return {"ok": False, "error": "缺少 origin"}
    if not body:
        return {"ok": False, "error": "消息为空"}
    if len(body) > MAX_TEXT_LEN:
        return {"ok": False, "error": f"消息过长（{len(body)} > {MAX_TEXT_LEN}）"}
    return {"ok": True, "origin": target, "text": body}


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="浏览器收发消息：仿 QQ 的网页界面（HTTP 服务可起；拉会话/历史需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class WebChatPlugin:
    """WebChat。

    `port` 为 0 或未配置时**不起服务**（只提供工具）。这样默认部署不会凭空
    在宿主机上开一个端口 —— 那是需要显式决定的事。
    """

    def __init__(self) -> None:
        config = _load_config()
        self.port = int(config.get("port", 0) or 0)
        self.host = str(config.get("host") or "127.0.0.1")
        self.title = str(config.get("title") or "WebChat")
        self.poll_interval_ms = int(config.get("poll_interval_ms", POLL_INTERVAL_MS) or POLL_INTERVAL_MS)
        self.history_count = int(config.get("history_count", DEFAULT_HISTORY_COUNT) or DEFAULT_HISTORY_COUNT)
        self.platform = str(config.get("platform") or "aiocqhttp")
        self.channel = ChatChannel()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- 路由（可单独调用，测试不真起服务） ------------------------------

    def handle_page(self) -> tuple[int, str, bytes]:
        return html_response(render_page(title=self.title, poll_interval_ms=self.poll_interval_ms))

    def handle_conversations(self) -> tuple[int, str, bytes]:
        return json_response({"ok": True, "sessions": self.channel.snapshot()})

    def handle_history(self, query: Mapping[str, str]) -> tuple[int, str, bytes]:
        origin = str(query.get("origin") or "").strip()
        if not origin:
            return json_response({"ok": False, "error": "缺少 origin"}, status=400)
        kind, chat_id = parse_origin(origin)
        return json_response(
            {
                "ok": True,
                "origin": origin,
                "repr": self.channel.labels.get(origin) or chat_id,
                "type": kind,
                "messages": self.channel.messages(origin),
            }
        )

    def handle_events(self, query: Mapping[str, str]) -> tuple[int, str, bytes]:
        try:
            since = int(query.get("since") or 0)
        except (TypeError, ValueError):
            since = 0
        return json_response({"ok": True, **self.channel.since(since)})

    def handle_img_proxy(self, query: Mapping[str, str]) -> tuple[int, str, bytes]:
        target = str(query.get("url") or "")
        if not is_safe_proxy_target(target):
            return json_response(
                {"ok": False, "error": "代理目标只接受 http(s) 地址"}, status=400
            )
        # 真正取图需要出网 —— 宿主没有 HTTP 客户端工具，所以这里只回地址。
        # 不假装取到了图（那会让前端显示破图并以为是网络问题）。
        return json_response(
            {
                "ok": True,
                "proxy": True,
                "url": target,
                "note": "宿主没有出网取图能力；前端可直接用这个地址，或由宿主侧代理。",
            }
        )

    async def handle_send(self, body: Mapping[str, Any]) -> tuple[int, str, bytes]:
        check = validate_send(body.get("origin"), body.get("text"))
        if not check["ok"]:
            return json_response({"ok": False, "error": check["error"]}, status=400)
        try:
            await platform_api.call(
                "message.send_text",
                plugin_id=PLUGIN_ID,
                chat_id=check["origin"],
                text=check["text"],
            )
        except platform_api.PlatformCapabilityMissing as exc:
            return json_response({"ok": False, "error": str(exc), "missing": exc.action}, status=503)
        except Exception as exc:  # noqa: BLE001 - 发送失败要回给前端
            return json_response({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status=502)

        # 乐观追加：把「我发的」也放进会话，前端立刻能看到。
        self.channel.append(
            check["origin"],
            {
                "id": f"local-{self.channel.sequence + 1}",
                "side": "me",
                "time": time.strftime("%H:%M"),
                "segments": [{"type": "text", "data": {"text": check["text"]}}],
                "textPreview": check["text"][:80],
                "name": "我",
            },
        )
        return json_response({"ok": True, "origin": check["origin"]})

    # -- 真起服务（可选） ------------------------------------------------

    def start_server(self) -> dict[str, Any]:
        """在后台线程起 HTTP 服务。端口未配置时什么都不做。"""
        if self.port <= 0:
            return {
                "ok": False,
                "started": False,
                "reason": "未配置 port（plugin.toml 的 [config].port），不会开端口",
            }
        if self._server is not None:
            return {"ok": True, "started": False, "reason": "已经在跑", "port": self.port}

        plugin_ref = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *values: Any) -> None:  # noqa: A003 - 静音
                return

            def _write(self, status: int, content_type: str, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
                path, query = parse_query(self.path)
                if path in ("/", "/index"):
                    self._write(*plugin_ref.handle_page())
                elif path == "/api/conversations":
                    self._write(*plugin_ref.handle_conversations())
                elif path == "/api/history":
                    self._write(*plugin_ref.handle_history(query))
                elif path == "/api/events":
                    self._write(*plugin_ref.handle_events(query))
                elif path == "/api/img_proxy":
                    self._write(*plugin_ref.handle_img_proxy(query))
                else:
                    self._write(
                        *json_response({"ok": False, "error": f"未知路径 {path}"}, status=404)
                    )

            def do_POST(self) -> None:  # noqa: N802
                path, _query = parse_query(self.path)
                if path != "/api/send":
                    self._write(
                        *json_response({"ok": False, "error": f"未知路径 {path}"}, status=404)
                    )
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(length) if length else b"{}"
                    body = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    self._write(*json_response({"ok": False, "error": "请求体不是 JSON"}, status=400))
                    return
                if not isinstance(body, Mapping):
                    self._write(*json_response({"ok": False, "error": "请求体必须是对象"}, status=400))
                    return
                result = plugin_api.run_sync(plugin_ref.handle_send(body))
                self._write(*result)

        try:
            server = ThreadingHTTPServer((self.host, self.port), Handler)
        except OSError as exc:
            return {"ok": False, "started": False, "reason": f"端口绑定失败：{exc}"}
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self._server = server
        self._thread = thread
        return {"ok": True, "started": True, "port": self.port, "host": self.host}

    def stop_server(self) -> bool:
        if self._server is None:
            return False
        try:
            self._server.shutdown()
            self._server.server_close()
        except OSError:
            pass
        self._server = None
        self._thread = None
        return True

    # -- 工具 -----------------------------------------------------------

    @tool(
        "webchat_url",
        "查 WebChat 网页地址与启动状态。用户问「网页版在哪 / 怎么打开」时用。",
        {"type": "object", "properties": {}},
    )
    async def webchat_url(self, args: Mapping[str, Any] | None = None):
        running = self._server is not None
        if not running and self.port <= 0:
            return {
                "ok": False,
                "error": "未配置端口：在 plugin.toml 的 [config].port 填一个，或用 webchat_start 启动。",
                "port": 0,
            }
        return {
            "ok": True,
            "running": running,
            "host": self.host,
            "port": self.port,
            "url": f"http://{self.host}:{self.port}/",
            "poll_interval_ms": self.poll_interval_ms,
        }

    @tool(
        "webchat_start",
        "启动 WebChat 的 HTTP 服务（后台线程）。用户要求「开网页版」时用。",
        {
            "type": "object",
            "properties": {"port": {"type": "integer", "description": "可选：临时指定端口"}},
        },
    )
    async def webchat_start(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        if args.get("port") is not None:
            try:
                self.port = int(args["port"])
            except (TypeError, ValueError):
                return {"ok": False, "error": "port 必须是整数"}
        return self.start_server()

    @tool(
        "webchat_stop",
        "停止 WebChat 的 HTTP 服务。",
        {"type": "object", "properties": {}},
    )
    async def webchat_stop(self, args: Mapping[str, Any] | None = None):
        return {"ok": True, "stopped": self.stop_server()}

    @tool(
        "webchat_conversations",
        "列出 WebChat 侧已知的会话（origin / 名称 / 消息数）。"
        "宿主没有拉会话列表的能力，所以这里只有已经收到过消息的会话。",
        {"type": "object", "properties": {}},
    )
    async def webchat_conversations(self, args: Mapping[str, Any] | None = None):
        sessions = self.channel.snapshot()
        return {
            "ok": True,
            "count": len(sessions),
            "sessions": sessions,
            "missing": ["qq.list_conversations"],
            "note": "会话来自收到的消息。要完整名单需要 qq.list_conversations。",
        }

    @tool(
        "webchat_ingest",
        "把一条平台消息灌进 WebChat（供其他插件/调用方推消息给网页）。",
        {
            "type": "object",
            "properties": {
                "origin": {"type": "string", "description": "会话 origin"},
                "message": {"type": "object", "description": "NapCat 形状的消息"},
                "self_id": {"type": "string", "description": "机器人自己的 id"},
                "label": {"type": "string", "description": "会话展示名"},
            },
            "required": ["origin", "message"],
        },
    )
    async def webchat_ingest(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        origin = str(args.get("origin") or "").strip()
        message = args.get("message")
        if not origin:
            return {"ok": False, "error": "origin 不能为空"}
        if not isinstance(message, Mapping):
            return {"ok": False, "error": "message 必须是对象"}
        front = to_front_message(message, self_id=str(args.get("self_id") or ""))
        if not front:
            return {"ok": False, "error": "消息为空"}
        self.channel.touch(origin, label=str(args.get("label") or ""))
        added = self.channel.append(origin, front)
        return {"ok": added is not None, "deduped": added is None, "message": front}

    @tool(
        "webchat_history",
        "取某个会话在 WebChat 侧缓存的历史消息。",
        {
            "type": "object",
            "properties": {
                "origin": {"type": "string"},
                "limit": {"type": "integer", "description": "最多几条，默认 30"},
            },
            "required": ["origin"],
        },
    )
    async def webchat_history(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        origin = str(args.get("origin") or "").strip()
        if not origin:
            return {"ok": False, "error": "origin 不能为空"}
        try:
            limit = int(args.get("limit") or self.history_count)
        except (TypeError, ValueError):
            limit = self.history_count
        messages = self.channel.messages(origin)[-max(1, limit):]
        return {"ok": True, "origin": origin, "count": len(messages), "messages": messages}

    @tool(
        "webchat_capabilities",
        "查 WebChat 的能力边界：服务状态、缺哪些平台能力。",
        {"type": "object", "properties": {}},
    )
    async def webchat_capabilities(self, args: Mapping[str, Any] | None = None):
        return {
            "ok": True,
            "required_actions": list(REQUIRED_ACTIONS),
            "available": [a for a in REQUIRED_ACTIONS if platform_api.supports(a)],
            "missing": [a for a in REQUIRED_ACTIONS if not platform_api.supports(a)],
            "unimplemented_actions": list(MISSING_ACTIONS),
            "server_running": self._server is not None,
            "port": self.port,
            "sessions": len(self.channel.sessions),
            "note": (
                "页面与 HTTP 路由是真的（标准库 http.server）。"
                "实时推送改成了 2 秒轮询（标准库没有 WebSocket 服务端）；"
                "会话列表与历史需要 qq.list_conversations / qq.get_message_history。"
            ),
        }
