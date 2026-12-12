"""引用定时转发（移植自 `astrbot_plugin_quote_timer` v1.5.0）。

# 原插件解决什么问题

引用一条消息，发 `/定时 <目标群号> <时间>`（或只写时间，发回当前会话），
到点把被引用的那条消息（文本/图片/语音/视频/文件/卡片/分享/表情/合并转发/
音乐）转发到目标群，然后清掉图片缓存。另有 `/定时列表` 与 `/取消定时 <ID>`。

时间支持五种写法：相对（`30分钟` / `2小时` / `3天`）、`今天|明天|后天 HH:MM`、
`YYYY-MM-DD HH:MM`、`MM-DD HH:MM`、精确到分钟，最远 30 天，至少提前 1 分钟。

# AstrBot 的什么机制迫使它那样实现

1. **没有可用的调度器**。原实现起一个 `asyncio` 循环，每 30 秒扫一次任务表，
   用 `_sending` 集合防同一任务并发重入，`initialize()` 里先 cancel 旧循环
   （防热重载出两个循环）。这是手搓调度器，不是框架能力。
2. **被引用消息要自己快照**。`Reply.chain` 只在这一刻存在，消息本体稍后可能
   被撤回/过期，媒体 URL 会失效。所以创建任务时就把 11 类组件抽成 dict，
   媒体下载到 `cache/<task_id>/`，并把路径写进任务。
3. **qq_official 的出站只认 Plain/单 Image/单 Record/单 Video/单 File**，
   At/Json/Share/Face/Forward/Music 全被丢弃，「图 + 文件」同链时 File 会
   覆盖图片。于是 `build_chains()` 在官方通道降级为「最多 4 条消息，每条只带
   一个媒体段，落不下的折成文本占位」。
4. **`\\s+` 被内核压成单空格**，所以命令参数里换行进不来，更新项只能用 `|`。

# Jarvis 里换成什么

- **时间解析完整移植且是纯函数**：`parse_time(spec, now=)` 覆盖五种写法，
  返回 `(datetime|None, error|None)`；`validate_time()` 单独可测。
- **调度表是纯数据结构**：`TaskTable`（增删查、到期筛选、去重发送集、
  历史归档裁剪）+ `next_due()` / `due_tasks()`。
- **快照是纯函数**：`snapshot_segments()` 吃「已经归一成 dict 的消息段」，
  产出原插件那 11 个键的结构；`has_content()` / `summarize_snapshot()`。
  媒体落盘由 `MediaCache` 负责（可注入下载函数，测试不联网）。
- **重建消息链**：`build_chains()` 保留两条路（`rich` / `degraded`），
  输出**纯 dict**（`{"kind": "text", ...}`），由平台层翻译成真实组件。
- **cron 复用**：内核有 `cron.rs`，但**宿主没有调度器转发通道**，
  所以本插件自己算到期时间，逐次由调用方驱动 `task_run_due`。

# 缺什么（partial）

- 转发需要平台动作，宿主只有 `message.send_text`。图片/文件/语音发不出去，
  所以重建后的链里只有文本段能真发；其余段如实列在 `unsupported` 里。
- 媒体下载：`MediaCache` 默认用标准库 `urllib`（可被 mock），不引第三方。
- `cron.rs` 未被复用 —— 宿主没有把定时任务交给内核的通道，见 README。
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, ClassVar, Iterable, Mapping, Sequence

import platform_api
import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "quote-timer"
VERSION = "1.5.0"

#: 真正会调的平台动作。
REQUIRED_ACTIONS: tuple[str, ...] = (
    "session.context",
    "message.send_text",
    "message.send_image",
)

#: 需要但 CATALOG 里没有的（见 README）。
MISSING_ACTIONS: tuple[str, ...] = (
    "message.send_file",
    "message.send_record",
    "message.send_video",
    "media.download_local",  # 把 media.download 的结果直接落盘到指定目录
)

#: 调度检查间隔（原实现 30 秒）。
DEFAULT_INTERVAL = 30
#: 最远预约天数。
DEFAULT_MAX_DAYS = 30
#: 平台：出站支持富消息段。
PLATFORMS_WITH_RICH_SEGMENTS = frozenset({"aiocqhttp", "onebot", "napcat"})
#: 平台：群标识是数字群号（能跨群预约）。
PLATFORMS_WITH_NUMERIC_GROUP_ID = frozenset({"aiocqhttp", "onebot", "napcat"})
#: 平台：入站带可信群角色。
PLATFORMS_WITH_TRUSTED_ROLE = frozenset({"aiocqhttp", "onebot", "napcat"})

#: 快照的 11 个键（原插件 `_SNAPSHOT_KEYS`）。
SNAPSHOT_KEYS: tuple[str, ...] = (
    "text",
    "images",
    "records",
    "videos",
    "ats",
    "files",
    "jsons",
    "shares",
    "faces",
    "forwards",
    "musics",
)

#: 段类型 → 中文名（用于摘要与降级说明）。
SEGMENT_LABELS = {
    "text": "文本",
    "image": "图片",
    "record": "语音",
    "video": "视频",
    "at": "@成员",
    "file": "文件",
    "json": "小程序卡片",
    "share": "分享链接",
    "face": "表情",
    "forward": "合并转发",
    "music": "音乐",
}

# ---------------------------------------------------------------------------
# 时间解析（原插件 `_parse_time` / `_validate_time`）
# ---------------------------------------------------------------------------

#: 相对时间：`30分钟` / `2 小时` / `3天` / `30min后`。
_RE_RELATIVE = re.compile(r"(\d+)\s*(分钟|分|m|min|小时|时|h|hour|天|d|day)\s*(后)?")
#: `今天 18:30` / `明天9:00` / `后天 12:00`。
_RE_DAY_WORD = re.compile(r"(今天|明天|后天)\s*([0-2]?\d)[:：]([0-5]\d)")
#: `2026-09-01 14:30` / `2026/9/1T14:30`。
_RE_FULL_DATE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})[ Tt]?([0-2]?\d)[:：]([0-5]\d)")
#: `09-01 14:30`（当年）。
_RE_MONTH_DAY = re.compile(r"(\d{1,2})[-/](\d{1,2})[ Tt]?([0-2]?\d)[:：]([0-5]\d)")

_MINUTE_UNITS = frozenset({"分钟", "分", "m", "min"})
_HOUR_UNITS = frozenset({"小时", "时", "h", "hour"})

TIME_HELP = (
    "无法识别时间格式。支持：\n"
    "相对：30分钟 / 2小时 / 3天\n"
    "绝对：今天 18:30 / 明天 09:00 / 2026-09-01 14:30"
)


def validate_time(
    moment: datetime, *, now: datetime | None = None, max_days: int = DEFAULT_MAX_DAYS
) -> tuple[datetime | None, str | None]:
    """检查时间是否可用：至少提前 1 分钟、最远 ``max_days`` 天。"""
    base = now if now is not None else datetime.now()
    if moment < base + timedelta(minutes=1):
        return None, "时间需至少提前 1 分钟"
    if moment > base + timedelta(days=max_days):
        return None, f"最多预约 {max_days} 天内的任务"
    return moment, None


def parse_time(
    spec: str,
    *,
    now: datetime | None = None,
    max_days: int = DEFAULT_MAX_DAYS,
) -> tuple[datetime | None, str | None]:
    """把时间描述解析成 ``datetime``。

    Returns:
        ``(datetime, None)`` 成功；``(None, 原因)`` 失败。

    五种写法（与原插件逐条对应）：

    1. 相对：``30分钟`` / ``2小时`` / ``3天``（可带「后」）
    2. ``今天|明天|后天 HH:MM``
    3. ``YYYY-MM-DD HH:MM``
    4. ``MM-DD HH:MM``（当年）
    5. 其余 → 报错

    ``now`` 可注入，测试不用依赖真实时钟。
    """
    base = now if now is not None else datetime.now()
    text = str(spec or "").strip().lower()
    if not text:
        return None, TIME_HELP

    match = _RE_RELATIVE.fullmatch(text)
    if match:
        amount = int(match.group(1))
        unit = match.group(2)
        if unit in _MINUTE_UNITS:
            moment = base + timedelta(minutes=amount)
        elif unit in _HOUR_UNITS:
            moment = base + timedelta(hours=amount)
        else:
            moment = base + timedelta(days=amount)
        return validate_time(moment, now=base, max_days=max_days)

    match = _RE_DAY_WORD.fullmatch(text)
    if match:
        offset = {"今天": 0, "明天": 1, "后天": 2}[match.group(1)]
        day = base + timedelta(days=offset)
        try:
            moment = day.replace(
                hour=int(match.group(2)), minute=int(match.group(3)), second=0, microsecond=0
            )
        except ValueError:
            return None, "时间不合法"
        return validate_time(moment, now=base, max_days=max_days)

    match = _RE_FULL_DATE.fullmatch(text)
    if match:
        try:
            moment = datetime(
                int(match.group(1)),
                int(match.group(2)),
                int(match.group(3)),
                int(match.group(4)),
                int(match.group(5)),
            )
        except ValueError:
            return None, "时间不合法"
        return validate_time(moment, now=base, max_days=max_days)

    match = _RE_MONTH_DAY.fullmatch(text)
    if match:
        try:
            moment = datetime(
                base.year, int(match.group(1)), int(match.group(2)),
                int(match.group(3)), int(match.group(4)),
            )
        except ValueError:
            return None, "时间不合法"
        return validate_time(moment, now=base, max_days=max_days)

    return None, TIME_HELP


# ---------------------------------------------------------------------------
# 快照（原插件 core/snapshot.py）
# ---------------------------------------------------------------------------


def text_of_segments(segments: Sequence[Mapping[str, Any]]) -> str:
    """把消息段里的文本拼起来（只取 text 段，保持原顺序）。"""
    parts = [
        str(seg.get("data", {}).get("text") or "")
        for seg in segments
        if isinstance(seg, Mapping) and str(seg.get("type") or "") == "text"
    ]
    return "".join(parts).strip()


def snapshot_segments(segments: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """把归一成 dict 的消息段快照成 11 个键的结构。

    输入形状就是 OneBot 的消息段：``{"type": "text", "data": {...}}``。
    原插件在 AstrBot 组件对象上做 `isinstance` 分派，这里改成按 `type` 分派，
    **每个分支的取值字段与原实现一致**：

    | type | 取什么 |
    |---|---|
    | text | `data.text`（去掉与整体 `message_str` 重复的部分由调用方决定） |
    | image / record / video | `data.url` 或 `data.file` |
    | at | `data.qq` |
    | file | `data.url`（没有则看 `data.file` 是否 http 开头）、`data.name` |
    | json | `data`（必须是可 JSON 序列化的 dict） |
    | share | `data.url/title/content/image` |
    | face | `data.id`（转 int） |
    | forward | `data.id` |
    | music | `data.url/audio/title/content/image` |
    | 其他 | 折成 ``[类型名]`` 文本占位 |
    """
    text_parts: list[str] = []
    images: list[str] = []
    records: list[str] = []
    videos: list[str] = []
    ats: list[str] = []
    files: list[dict[str, Any]] = []
    jsons: list[dict[str, Any]] = []
    shares: list[dict[str, Any]] = []
    faces: list[int] = []
    forwards: list[str] = []
    musics: list[dict[str, Any]] = []

    for segment in segments:
        if not isinstance(segment, Mapping):
            continue
        seg_type = str(segment.get("type") or "")
        raw_data = segment.get("data")
        data = raw_data if isinstance(raw_data, Mapping) else {}

        if seg_type == "text":
            body = str(data.get("text") or "").strip()
            if body:
                text_parts.append(body)
        elif seg_type in ("image", "record", "video"):
            source = str(data.get("url") or data.get("file") or "")
            if not source:
                continue
            if seg_type == "image":
                images.append(source)
            elif seg_type == "record":
                records.append(source)
            else:
                videos.append(source)
        elif seg_type == "at":
            target = str(data.get("qq") or "").strip()
            if target:
                ats.append(target)
        elif seg_type == "file":
            url = str(data.get("url") or "")
            if not url:
                raw_file = str(data.get("file") or "")
                if raw_file.startswith("http"):
                    url = raw_file
            files.append({"name": str(data.get("name") or "file"), "url": url})
        elif seg_type == "json":
            payload = data.get("data", data)
            if isinstance(payload, Mapping):
                try:
                    json.dumps(dict(payload), ensure_ascii=False)
                    jsons.append({"data": dict(payload)})
                except (TypeError, ValueError):
                    pass
        elif seg_type == "share":
            shares.append(
                {
                    "url": str(data.get("url") or ""),
                    "title": str(data.get("title") or ""),
                    "content": str(data.get("content") or ""),
                    "image": str(data.get("image") or ""),
                }
            )
        elif seg_type == "face":
            try:
                faces.append(int(data.get("id")))
            except (TypeError, ValueError):
                pass
        elif seg_type == "forward":
            forwards.append(str(data.get("id") or ""))
        elif seg_type == "music":
            musics.append(
                {
                    "url": str(data.get("url") or ""),
                    "audio": str(data.get("audio") or ""),
                    "title": str(data.get("title") or "") or str(data.get("url") or ""),
                    "content": str(data.get("content") or ""),
                    "image": str(data.get("image") or ""),
                }
            )
        else:
            text_parts.append(f"[{seg_type or 'unknown'}]")

    return {
        "text": "\n".join(text_parts),
        "images": images,
        "records": records,
        "videos": videos,
        "ats": ats,
        "files": files,
        "jsons": jsons,
        "shares": shares,
        "faces": faces,
        "forwards": forwards,
        "musics": musics,
    }


def has_content(snapshot: Mapping[str, Any]) -> bool:
    """快照里有没有任何可发的东西。"""
    return any(snapshot.get(key) for key in SNAPSHOT_KEYS)


def summarize_snapshot(snapshot: Mapping[str, Any]) -> str:
    """一行摘要，原插件 `/定时` 成功回执里的「内容」段。"""
    parts: list[str] = []
    text = str(snapshot.get("text") or "")
    if text:
        parts.append(text[:30] + ("…" if len(text) > 30 else ""))
    for key, unit in (
        ("images", "张图片"),
        ("records", "条语音"),
        ("videos", "个视频"),
        ("files", "个文件"),
        ("jsons", "个小程序卡片"),
        ("shares", "个分享链接"),
        ("faces", "个表情"),
        ("forwards", "个合并转发"),
        ("musics", "首音乐"),
    ):
        items = snapshot.get(key) or []
        if items:
            parts.append(f"{len(items)}{unit}")
    return "、".join(parts)


def degraded_note(snapshot: Mapping[str, Any], platform: str) -> str:
    """非富段平台的降级提示（原插件那段 `note`）。"""
    if str(platform or "").lower() in PLATFORMS_WITH_RICH_SEGMENTS:
        return ""
    lost: list[str] = []
    for key, label in (
        ("ats", "@成员"),
        ("jsons", "小程序卡片"),
        ("shares", "分享链接"),
        ("faces", "表情"),
        ("forwards", "合并转发"),
        ("musics", "音乐卡片"),
    ):
        if snapshot.get(key):
            lost.append(label)
    extra_media = any(
        len(snapshot.get(key) or []) > 1 for key in ("images", "files", "records", "videos")
    )
    if not lost and not extra_media:
        return ""
    tips: list[str] = []
    if lost:
        tips.append(f"「{'、'.join(lost)}」会以文本占位形式发出（该平台无对应消息段）")
    if extra_media:
        tips.append("同类媒体每条消息只能带 1 个，超出部分会拆成多条消息发送")
    return "\n⚠️ qq_official 降级提示：" + "；".join(tips) + "。"


# ---------------------------------------------------------------------------
# 消息链重建（原插件 core/replay.py）
# ---------------------------------------------------------------------------


def _card_hint(data: Any) -> str:
    """从小程序卡片 JSON 里抠一句最像标题的文本。"""
    if not isinstance(data, Mapping):
        return "卡片"
    for key in ("prompt", "desc", "title", "app", "app_name"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:40]
    meta = data.get("meta")
    if isinstance(meta, Mapping):
        for value in meta.values():
            if isinstance(value, Mapping):
                for key in ("title", "desc", "prompt"):
                    text = value.get(key)
                    if isinstance(text, str) and text.strip():
                        return text.strip()[:40]
    try:
        return "卡片 " + json.dumps(dict(data), ensure_ascii=False)[:60]
    except (TypeError, ValueError):
        return "卡片"


def missing_media(task: Mapping[str, Any]) -> list[str]:
    """快照引用但本地已不存在的媒体路径。"""
    missing: list[str] = []
    for key in ("images", "records", "videos"):
        for path in task.get(key) or []:
            if path and not Path(str(path)).exists():
                missing.append(f"{key[:-1]}:{path}")
    return missing


def build_chain_rich(task: Mapping[str, Any], send_prefix: str = "") -> list[dict[str, Any]]:
    """富段平台（aiocqhttp）的重建：一条链按原顺序排全部段。

    输出是纯 dict，``kind`` 是对平台层的指令。媒体路径不存在的段直接跳过
    （原实现也是 `if Path(p).exists()`）。
    """
    chain: list[dict[str, Any]] = []
    if send_prefix:
        chain.append({"kind": "text", "text": str(send_prefix)})
    if task.get("text"):
        chain.append({"kind": "text", "text": str(task["text"])})
    for path in task.get("images") or []:
        if path and Path(str(path)).exists():
            chain.append({"kind": "image", "path": str(path)})
    for at in task.get("ats") or []:
        chain.append({"kind": "at", "qq": str(at)})
    for entry in task.get("files") or []:
        if isinstance(entry, Mapping) and entry.get("url"):
            chain.append(
                {"kind": "file", "name": str(entry.get("name") or "file"), "url": str(entry["url"])}
            )
    for entry in task.get("jsons") or []:
        if isinstance(entry, Mapping) and isinstance(entry.get("data"), Mapping):
            chain.append({"kind": "json", "data": dict(entry["data"])})
    for entry in task.get("shares") or []:
        if not isinstance(entry, Mapping):
            continue
        chain.append(
            {
                "kind": "share",
                "url": str(entry.get("url") or ""),
                "title": str(entry.get("title") or ""),
                "content": str(entry.get("content") or ""),
                "image": str(entry.get("image") or ""),
            }
        )
    for path in task.get("records") or []:
        if path and Path(str(path)).exists():
            chain.append({"kind": "record", "path": str(path)})
    for path in task.get("videos") or []:
        if path and Path(str(path)).exists():
            chain.append({"kind": "video", "path": str(path)})
    for face in task.get("faces") or []:
        try:
            chain.append({"kind": "face", "id": int(face)})
        except (TypeError, ValueError):
            continue
    for forward in task.get("forwards") or []:
        chain.append({"kind": "forward", "id": str(forward)})
    for entry in task.get("musics") or []:
        if not isinstance(entry, Mapping):
            continue
        url = str(entry.get("url") or entry.get("audio") or "")
        if not url:
            continue
        chain.append(
            {
                "kind": "share",
                "url": url,
                "title": str(entry.get("title") or "音乐"),
                "content": str(entry.get("content") or ""),
                "image": str(entry.get("image") or ""),
            }
        )
    return chain


def build_chains_degraded(
    task: Mapping[str, Any], send_prefix: str = ""
) -> list[list[dict[str, Any]]]:
    """单媒体平台（qq_official）的重建：最多 4 条链，每条只带一个媒体段。

    落不进媒体位的段（@/卡片/分享/表情/合并转发/音乐，以及第 2 个起的同类媒体）
    **折成文本占位**写进第 ① 条 —— 宁可让人看到「[图片×2 已省略]」，
    也不能让内容凭空消失。
    """
    text_lines: list[str] = []
    if send_prefix:
        text_lines.append(str(send_prefix))
    if task.get("text"):
        text_lines.append(str(task["text"]))

    ats = [str(a) for a in task.get("ats") or [] if str(a)]
    if ats:
        text_lines.append(" ".join(f"@{a}" for a in ats))
    for entry in task.get("jsons") or []:
        if isinstance(entry, Mapping):
            text_lines.append(f"[小程序卡片] {_card_hint(entry.get('data'))}")
    for entry in task.get("shares") or []:
        if not isinstance(entry, Mapping):
            continue
        title = str(entry.get("title") or "").strip()
        url = str(entry.get("url") or "").strip()
        content = str(entry.get("content") or "").strip()
        piece = " ".join(x for x in (title, content) if x) or "分享链接"
        text_lines.append(f"[分享] {piece}" + (f" {url}" if url else ""))
    for entry in task.get("musics") or []:
        if not isinstance(entry, Mapping):
            continue
        title = str(entry.get("title") or "音乐").strip()
        url = str(entry.get("url") or entry.get("audio") or "").strip()
        text_lines.append(f"[音乐] {title}" + (f" {url}" if url else ""))
    faces = [str(f) for f in task.get("faces") or []]
    if faces:
        text_lines.append(f"[表情×{len(faces)}]")
    forwards = [str(f) for f in task.get("forwards") or []]
    if forwards:
        text_lines.append(f"[合并转发×{len(forwards)}] 该平台不支持合并转发，内容无法呈现")

    images = [p for p in task.get("images") or [] if p and Path(str(p)).exists()]
    records = [p for p in task.get("records") or [] if p and Path(str(p)).exists()]
    videos = [p for p in task.get("videos") or [] if p and Path(str(p)).exists()]

    files: list[dict[str, Any]] = []
    dead_files: list[str] = []
    for entry in task.get("files") or []:
        if isinstance(entry, Mapping) and entry.get("url"):
            files.append(
                {"kind": "file", "name": str(entry.get("name") or "file"), "url": str(entry["url"])}
            )
        else:
            name = str((entry or {}).get("name") or "file") if isinstance(entry, Mapping) else str(entry)
            dead_files.append(name)

    if len(images) > 1:
        text_lines.append(f"[其余 {len(images) - 1} 张图片] 每条消息只能带 1 张图，已省略")
    if len(files) > 1:
        text_lines.append(f"[其余 {len(files) - 1} 个文件] 每条消息只能带 1 个文件，已省略")
    if dead_files:
        text_lines.append(f"[文件 {'、'.join(dead_files)}] 原始链接已失效，无法转发")
    if len(records) > 1:
        text_lines.append(f"[其余 {len(records) - 1} 条语音] 每条消息只能带 1 条语音，已省略")
    if len(videos) > 1:
        text_lines.append(f"[其余 {len(videos) - 1} 个视频] 每条消息只能带 1 个视频，已省略")

    chains: list[list[dict[str, Any]]] = []
    first: list[dict[str, Any]] = []
    body = "\n".join(line for line in text_lines if line)
    if body:
        first.append({"kind": "text", "text": body})
    if images:
        first.append({"kind": "image", "path": str(images[0])})
    if first:
        chains.append(first)
    if files:
        chains.append([files[0]])
    if records:
        chains.append([{"kind": "record", "path": str(records[0])}])
    if videos:
        chains.append([{"kind": "video", "path": str(videos[0])}])
    return chains


def build_chains(
    task: Mapping[str, Any], send_prefix: str = "", *, platform: str = ""
) -> list[list[dict[str, Any]]]:
    """按平台返回若干条待发消息链。富段平台恒为 1 条。"""
    if str(platform or "").lower() in PLATFORMS_WITH_RICH_SEGMENTS:
        chain = build_chain_rich(task, send_prefix)
        return [chain] if chain else []
    return build_chains_degraded(task, send_prefix)


# ---------------------------------------------------------------------------
# 媒体缓存（原插件 `Snapshotter.cache_media`）
# ---------------------------------------------------------------------------


@dataclass
class MediaCache:
    """把媒体源落到 ``cache/<task_id>/``。

    ``fetch`` 可注入：签名 ``(url) -> bytes``。默认实现用标准库 urllib，
    但**只在真的要抓远程媒体时才会被调用**。测试里传一个假实现即可，
    完全不联网。
    """

    cache_dir: Path
    max_media_mb: int = 30
    fetch: Callable[[str], bytes] | None = None

    #: content-type 关键词 → 扩展名。顺序有意义（先具体的再兜底）。
    #: 声明成 ClassVar 才不会变成 dataclass 字段（否则会挤进 __init__ 签名）。
    CONTENT_TYPE_EXT: ClassVar[tuple[tuple[str, str], ...]] = (
        ("png", ".png"),
        ("gif", ".gif"),
        ("webp", ".webp"),
        ("mp4", ".mp4"),
        ("video", ".mp4"),
        ("amr", ".silk"),
        ("silk", ".silk"),
        ("audio", ".silk"),
    )

    def _max_bytes(self) -> int:
        return max(0, int(self.max_media_mb)) * 1024 * 1024

    def _fetch_default(self, url: str) -> bytes:
        with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310 - 仅 http(s)
            return response.read()

    def store_bytes(
        self, payload: bytes, task_id: str, prefix: str, extension: str
    ) -> str | None:
        """把字节写进缓存目录。超限返回 ``None``。"""
        limit = self._max_bytes()
        if limit and len(payload) > limit:
            return None
        directory = Path(self.cache_dir) / str(task_id)
        try:
            directory.mkdir(parents=True, exist_ok=True)
            suffix = extension if extension.startswith(".") else f".{extension}"
            digest = hashlib.sha1(payload).hexdigest()[:8]
            path = directory / f"{prefix}_{digest}{suffix}"
            path.write_bytes(payload)
        except OSError:
            return None
        return str(path)

    def cache_source(
        self, source: str, task_id: str, *, prefix: str, default_ext: str = ".bin"
    ) -> str | None:
        """按源类型缓存：http(s) / ``base64://`` / 本地路径。"""
        text = str(source or "").strip()
        if not text:
            return None

        if text.startswith(("http://", "https://")):
            fetcher = self.fetch or self._fetch_default
            try:
                payload = fetcher(text)
            except Exception:  # noqa: BLE001 - 下载失败只影响这一个媒体
                return None
            return self.store_bytes(payload, task_id, prefix, default_ext)

        if text.startswith("base64://"):
            try:
                # validate=True：默认模式下非法字符被**静默丢弃**，
                # "base64://!!!" 会解出空字节并被当成合法媒体。必须显式校验。
                payload = base64.b64decode(text[len("base64://"):], validate=True)
            except (ValueError, TypeError):
                return None
            if not payload:
                return None
            return self.store_bytes(payload, task_id, prefix, default_ext)

        local = text[len("file://"):] if text.startswith("file://") else text
        path = Path(local)
        if not path.is_file():
            return None
        limit = self._max_bytes()
        try:
            if limit and path.stat().st_size > limit:
                return None
            payload = path.read_bytes()
        except OSError:
            return None
        suffix = path.suffix.lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,5}", suffix):
            suffix = default_ext
        return self.store_bytes(payload, task_id, prefix, suffix)

    def snapshot(self, segments: Sequence[Mapping[str, Any]], task_id: str) -> dict[str, Any]:
        """快照 + 把媒体落到本地，返回可直接持久化的结构。"""
        snapshot = snapshot_segments(segments)
        for key, prefix, extension in (
            ("images", "img", ".jpg"),
            ("records", "rec", ".silk"),
            ("videos", "vid", ".mp4"),
        ):
            cached: list[str] = []
            for source in snapshot.get(key) or []:
                stored = self.cache_source(source, task_id, prefix=prefix, default_ext=extension)
                if stored:
                    cached.append(stored)
            snapshot[key] = cached
        return snapshot

    def cleanup(self, task_id: str) -> None:
        """删掉一个任务的缓存目录（原实现 `_cleanup_cache`）。"""
        import shutil

        directory = Path(self.cache_dir) / str(task_id)
        try:
            if directory.exists():
                shutil.rmtree(directory, ignore_errors=True)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 任务表（原插件 `_tasks` dict + `_scheduler_loop`）
# ---------------------------------------------------------------------------


def new_task_id(existing: Iterable[str] = (), *, now: datetime | None = None) -> str:
    """生成 ``T202608301430_001`` 形状的任务 id。"""
    base = (now if now is not None else datetime.now()).strftime("%Y%m%d%H%M%S")
    used = set(existing)
    counter = 1
    while f"T{base}_{counter:03d}" in used:
        counter += 1
    return f"T{base}_{counter:03d}"


def parse_target_group(token: str) -> str:
    """判断首个参数是不是目标群号（5~12 位、不以 0 开头）。"""
    value = str(token or "").strip()
    return value if re.fullmatch(r"[1-9]\d{4,11}", value) else ""


def split_target_and_time(args: str) -> tuple[str, str]:
    """把 `/定时` 的参数拆成 ``(目标群号, 时间描述)``。没有群号时第一个是空串。"""
    text = str(args or "").strip()
    tokens = text.split()
    if tokens:
        group = parse_target_group(tokens[0])
        if group:
            return group, " ".join(tokens[1:]).strip()
    return "", text


def task_status(task: Mapping[str, Any], *, now: float) -> str:
    """任务状态文案：已发送 / 失败 / 发送中 / 等待中。"""
    if task.get("executed"):
        return "✅已发送"
    if task.get("error"):
        return "❌失败"
    try:
        execute_at = float(task.get("execute_at") or 0)
    except (TypeError, ValueError):
        execute_at = 0.0
    if execute_at <= now:
        return "⏳发送中"
    return "⏳等待中"


def render_task_list(tasks: Iterable[Mapping[str, Any]], *, now: float) -> str:
    """`/定时列表` 的文本。"""
    items = sorted(
        (task for task in tasks if isinstance(task, Mapping)),
        key=lambda task: float(task.get("execute_at") or 0),
    )
    if not items:
        return "📭 暂无定时任务。"
    lines = ["📋 定时任务列表："]
    for task in items:
        lines.append(
            f"🆔 {task.get('id')} {task_status(task, now=now)}\n"
            f"   ⏰ {task.get('execute_time_str')} → 群 {task.get('target_group')}"
        )
    return "\n".join(lines)


@dataclass
class TaskTable:
    """任务表 + 到期筛选 + 发送去重 + 历史裁剪。

    原实现把这些摊在插件类里（``_tasks`` / ``_sending`` / ``_last_prune_day``），
    这里收成一个可独立测的对象。``clock`` 可注入。
    """

    tasks: dict[str, dict[str, Any]] = field(default_factory=dict)
    sending: set[str] = field(default_factory=set)
    history_keep_days: int = 3
    clock: Callable[[], float] = field(default=time.time)

    # -- 增删查 ---------------------------------------------------------

    def add(self, task: Mapping[str, Any]) -> str:
        task_id = str(task.get("id") or "") or new_task_id(self.tasks)
        payload = dict(task)
        payload["id"] = task_id
        payload.setdefault("executed", False)
        payload.setdefault("error", "")
        self.tasks[task_id] = payload
        return task_id

    def get(self, task_id: str) -> dict[str, Any] | None:
        return self.tasks.get(str(task_id))

    def remove(self, task_id: str) -> bool:
        return self.tasks.pop(str(task_id), None) is not None

    def mine(self, uid: str, *, is_admin: bool = False) -> list[dict[str, Any]]:
        """某人的任务（管理员看全部）。"""
        owner = str(uid)
        return [
            task
            for task in self.tasks.values()
            if is_admin or str(task.get("creator") or "") == owner
        ]

    # -- 到期 -----------------------------------------------------------

    def due(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """到点且没有失败、没有正在发送的任务。"""
        moment = self.clock() if now is None else float(now)
        out: list[dict[str, Any]] = []
        for task in self.tasks.values():
            if task.get("executed") or task.get("error"):
                continue
            if str(task.get("id")) in self.sending:
                continue
            try:
                execute_at = float(task.get("execute_at") or 0)
            except (TypeError, ValueError):
                continue
            if execute_at <= moment:
                out.append(task)
        return out

    def claim(self, task_id: str) -> bool:
        """占住一个任务防并发重入。已在发送中返回 ``False``。"""
        key = str(task_id)
        if key in self.sending:
            return False
        self.sending.add(key)
        return True

    def release(self, task_id: str) -> None:
        self.sending.discard(str(task_id))

    def mark_sent(self, task_id: str, *, now: float | None = None) -> None:
        task = self.tasks.get(str(task_id))
        if task is None:
            return
        task["executed"] = True
        task["executed_at"] = self.clock() if now is None else float(now)

    def mark_error(self, task_id: str, reason: str) -> None:
        task = self.tasks.get(str(task_id))
        if task is None:
            return
        task["error"] = str(reason)[:200]

    def reschedule(self, task_id: str, *, delay_seconds: float = 60.0) -> None:
        """平台未就绪时延后重试（原实现 60 秒后重试，最多 3 次）。"""
        task = self.tasks.get(str(task_id))
        if task is None:
            return
        task["execute_at"] = self.clock() + float(delay_seconds)
        task["attempts"] = int(task.get("attempts", 0) or 0) + 1

    # -- 历史裁剪 -------------------------------------------------------

    def prune_candidates(self, *, now: float | None = None) -> list[str]:
        """已发送/已失败且超过保留天数的任务 id。

        已发送按 ``executed_at`` 计；已失败按 ``execute_at`` 计（失败必然发生在
        到点之后）。**待发送任务永不自动清理** —— 原实现这条守得很稳。
        """
        moment = self.clock() if now is None else float(now)
        keep_seconds = float(self.history_keep_days) * 86400
        out: list[str] = []
        for task_id, task in self.tasks.items():
            if task.get("executed"):
                anchor = float(task.get("executed_at") or task.get("created") or 0)
            elif task.get("error"):
                anchor = float(task.get("execute_at") or task.get("created") or 0)
            else:
                continue
            if anchor and moment - anchor >= keep_seconds:
                out.append(task_id)
        return out

    def to_dict(self) -> dict[str, Any]:
        return {"version": 1, "tasks": self.tasks}

    @classmethod
    def from_dict(
        cls, data: Any, *, history_keep_days: int = 3, clock: Callable[[], float] | None = None
    ) -> "TaskTable":
        table = cls(
            history_keep_days=history_keep_days,
            clock=clock if clock is not None else time.time,
        )
        if not isinstance(data, Mapping):
            return table
        raw = data.get("tasks")
        if not isinstance(raw, Mapping):
            return table
        for key, task in raw.items():
            if isinstance(task, Mapping):
                table.tasks[str(key)] = dict(task)
        return table

    def load(self, path: Path | str) -> bool:
        target = Path(path)
        try:
            raw = target.read_bytes()
        except OSError:
            return False
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return False
        restored = TaskTable.from_dict(
            data, history_keep_days=self.history_keep_days, clock=self.clock
        )
        self.tasks = restored.tasks
        return True

    def save(self, path: Path | str) -> bool:
        target = Path(path)
        temporary = target.with_suffix(".tmp")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_bytes(
                json.dumps(self.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")
            )
            temporary.replace(target)
            return True
        except OSError:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            return False


def build_task(
    *,
    task_id: str,
    creator: str,
    target_group: str,
    target_chat: str,
    execute_at: float,
    snapshot: Mapping[str, Any],
    now: float | None = None,
) -> dict[str, Any]:
    """组装一条任务记录。字段名与原实现一致（`execute_time_str` 等）。"""
    created = time.time() if now is None else float(now)
    moment = datetime.fromtimestamp(float(execute_at))
    task: dict[str, Any] = {
        "id": task_id,
        "creator": str(creator),
        "created": created,
        "target_group": str(target_group),
        "target_chat": str(target_chat),
        "execute_at": float(execute_at),
        "execute_time_str": moment.strftime("%Y-%m-%d %H:%M"),
        "executed": False,
        "error": "",
    }
    for key in SNAPSHOT_KEYS:
        task[key] = snapshot.get(key)
    return task


def render_created(task: Mapping[str, Any], *, platform: str) -> str:
    """`/定时` 成功回执。"""
    snapshot = {key: task.get(key) for key in SNAPSHOT_KEYS}
    note = degraded_note(snapshot, platform)
    return (
        f"✅ 定时转发已预约\n"
        f"🆔 {task.get('id')}\n"
        f"📤 目标群：{task.get('target_group')}\n"
        f"⏰ 时间：{task.get('execute_time_str')}\n"
        f"📄 内容：{summarize_snapshot(snapshot) or '空'}{note}"
    )


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


def _load_config() -> dict[str, Any]:
    import tomllib

    path = Path(__file__).resolve().parent / "plugin.toml"
    try:
        raw = path.read_bytes()
    except OSError:
        return {}
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    table = data.get("config")
    return table if isinstance(table, dict) else {}


def check_admin(
    context: Mapping[str, Any] | None, *, admin_ids: Sequence[str] = ()
) -> tuple[bool, str]:
    """管理员判定，按平台分流。

    - 平台有可信角色 → 认 ``role`` / ``is_admin``；
    - 否则只认 ``admin_ids`` 白名单，并**把用户自己的 id 回显**（否则他不知道
      该往白名单里填什么）。
    """
    ctx = context if isinstance(context, Mapping) else {}
    platform = str(ctx.get("platform") or "").lower()
    role = str(ctx.get("role") or "").lower()
    sender = str(ctx.get("sender_id") or "")
    denied = "❌ 仅管理员可创建定时转发任务。"

    if platform in PLATFORMS_WITH_TRUSTED_ROLE:
        flag = ctx.get("is_admin")
        if isinstance(flag, bool):
            return (True, "") if flag else (False, denied)
        if role in ("owner", "admin"):
            return True, ""
        return False, denied

    if sender and sender in set(str(x) for x in admin_ids):
        return True, ""
    if not admin_ids:
        return False, (
            f"{denied}\n"
            f"⚠️ 平台 {platform or '未知'} 拿不到群角色，"
            f"需要在 admin_ids 白名单里加入你的 id 后再试。\n"
            f"你当前的 id：{sender or '读取失败'}"
        )
    return False, f"{denied}\n⚠️ 你的 id（{sender or '读取失败'}）不在 admin_ids 白名单里。"


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="引用消息定时转发：时间解析/调度表/快照/消息链重建（转发需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class QuoteTimerPlugin:
    """引用定时转发。"""

    def __init__(self) -> None:
        config = _load_config()
        self.require_admin = bool(config.get("require_admin", True))
        self.admin_ids = [str(x) for x in (config.get("admin_ids") or [])]
        self.max_days = int(config.get("max_days", DEFAULT_MAX_DAYS) or DEFAULT_MAX_DAYS)
        self.send_prefix = str(config.get("send_prefix", "📌 定时转发") or "")
        self.scheduler_interval = int(
            config.get("scheduler_interval", DEFAULT_INTERVAL) or DEFAULT_INTERVAL
        )
        self.max_media_mb = int(config.get("max_media_mb", 30) or 30)
        self.history_keep_days = int(config.get("history_keep_days", 3) or 3)

        data_dir = str(config.get("data_dir") or "").strip()
        self.data_dir = Path(data_dir).expanduser() if data_dir else None
        cache_root = self.data_dir / "cache" if self.data_dir else Path(__file__).resolve().parent / "var" / "cache"
        self.cache = MediaCache(cache_root, max_media_mb=self.max_media_mb)
        self.table = TaskTable(history_keep_days=self.history_keep_days)
        self.tasks_file = (self.data_dir / "tasks.json") if self.data_dir else None
        if self.tasks_file is not None:
            self.table.load(self.tasks_file)

    # -- 内部 -----------------------------------------------------------

    def _persist(self) -> bool:
        if self.tasks_file is None:
            return False
        return self.table.save(self.tasks_file)

    async def _context(self) -> dict[str, Any]:
        try:
            context = await platform_api.call("session.context", plugin_id=PLUGIN_ID)
        except platform_api.PlatformCapabilityMissing:
            return {}
        return dict(context) if isinstance(context, Mapping) else {}

    # -- 工具 -----------------------------------------------------------

    @tool(
        "timer_create",
        "创建一条「到点把被引用消息转发到目标会话」的定时任务。"
        "用户说「30 分钟后把这条发到 X 群 / 明天 9 点转发」时先调 timer_parse_time 确认时间，再调本工具。"
        "segments 是被引用消息的消息段（OneBot 形状）；不给就创建空任务会被拒绝。",
        {
            "type": "object",
            "properties": {
                "time_spec": {"type": "string", "description": "时间描述：30分钟 / 2小时 / 3天 / 明天 09:00 / 2026-09-01 14:30"},
                "segments": {"type": "array", "description": "被引用消息的消息段列表", "items": {}},
                "target_group": {"type": "string", "description": "目标群号；留空表示发回当前会话"},
                "creator": {"type": "string", "description": "创建者 id"},
                "platform": {"type": "string", "description": "平台名，缺省从会话上下文取"},
                "cache_media": {"type": "boolean", "description": "是否把媒体落到本地（默认 true）"},
            },
            "required": ["time_spec", "segments"],
        },
    )
    async def timer_create(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        context = await self._context()
        platform = str(args.get("platform") or context.get("platform") or "")
        creator = str(args.get("creator") or context.get("sender_id") or "")

        if self.require_admin:
            ok, reason = check_admin(context, admin_ids=self.admin_ids)
            if not ok:
                return {"ok": False, "error": reason}

        moment, error = parse_time(str(args.get("time_spec") or ""), max_days=self.max_days)
        if error:
            return {"ok": False, "error": f"⚠️ {error}"}

        segments = args.get("segments")
        if not isinstance(segments, (list, tuple)) or not segments:
            return {"ok": False, "error": "⚠️ 需要被引用的消息内容（segments 不能为空）"}

        target_group = str(args.get("target_group") or "").strip()
        if target_group and platform and platform.lower() not in PLATFORMS_WITH_NUMERIC_GROUP_ID:
            return {
                "ok": False,
                "error": (
                    f"⚠️ 当前平台（{platform}）不支持用群号跨群预约。\n"
                    f"该平台的群标识不是 QQ 群号，请改为在目标群里直接创建任务。"
                ),
            }

        task_id = new_task_id(self.table.tasks)
        cache_media = bool(args.get("cache_media", True))
        if cache_media:
            snapshot = self.cache.snapshot(segments, task_id)
        else:
            snapshot = snapshot_segments(segments)
        if not has_content(snapshot):
            self.cache.cleanup(task_id)
            return {
                "ok": False,
                "error": "⚠️ 被引用的消息没有可转发的内容（文本/图片/语音/视频/文件/卡片/分享/表情/合并转发/音乐）。",
            }

        target_chat = target_group or str(
            context.get("chat_id") or context.get("group_id") or context.get("session_id") or ""
        )
        task = build_task(
            task_id=task_id,
            creator=creator,
            target_group=target_group or "当前会话",
            target_chat=target_chat,
            execute_at=moment.timestamp(),
            snapshot=snapshot,
        )
        self.table.add(task)
        self._persist()
        return {
            "ok": True,
            "task": task,
            "text": render_created(task, platform=platform),
            "summary": summarize_snapshot(snapshot),
            "degraded": not bool(
                platform.lower() in PLATFORMS_WITH_RICH_SEGMENTS
            ),
        }

    @tool(
        "timer_parse_time",
        "只解析时间，不创建任务。返回绝对时间与是否有问题。用户问「明天9点是几点」时用。",
        {
            "type": "object",
            "properties": {
                "time_spec": {"type": "string", "description": "时间描述"},
            },
            "required": ["time_spec"],
        },
    )
    async def timer_parse_time(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        moment, error = parse_time(str(args.get("time_spec") or ""), max_days=self.max_days)
        if error:
            return {"ok": False, "error": error, "spec": args.get("time_spec")}
        return {
            "ok": True,
            "timestamp": moment.timestamp(),
            "execute_time_str": moment.strftime("%Y-%m-%d %H:%M"),
        }

    @tool(
        "timer_list",
        "列出定时任务（普通用户只看自己的，管理员看全部）。",
        {
            "type": "object",
            "properties": {
                "creator": {"type": "string", "description": "用户 id"},
                "is_admin": {"type": "boolean", "description": "是否按管理员看全部"},
            },
        },
    )
    async def timer_list(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        context = await self._context()
        creator = str(args.get("creator") or context.get("sender_id") or "")
        is_admin = bool(args.get("is_admin", False))
        if not is_admin and self.require_admin:
            is_admin, _ = check_admin(context, admin_ids=self.admin_ids)
        tasks = self.table.mine(creator, is_admin=is_admin)
        return {
            "ok": True,
            "count": len(tasks),
            "text": render_task_list(tasks, now=time.time()),
            "tasks": tasks,
        }

    @tool(
        "timer_cancel",
        "取消一条定时任务。只能取消自己的（管理员可取消任何）。",
        {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务 id，形如 T202608301430_001"},
                "creator": {"type": "string"},
            },
            "required": ["task_id"],
        },
    )
    async def timer_cancel(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        task_id = str(args.get("task_id") or "").strip()
        if not task_id:
            return {"ok": False, "error": "用法：需要 task_id"}
        task = self.table.get(task_id)
        if task is None:
            return {"ok": False, "error": f"❌ 未找到任务 {task_id}"}

        context = await self._context()
        creator = str(args.get("creator") or context.get("sender_id") or "")
        is_admin, _ = check_admin(context, admin_ids=self.admin_ids)
        if str(task.get("creator") or "") != creator and not is_admin:
            return {"ok": False, "error": "❌ 只能取消自己创建的任务。"}

        self.table.remove(task_id)
        self._persist()
        self.cache.cleanup(task_id)
        return {"ok": True, "text": f"🗑️ 已取消任务 {task_id}"}

    @tool(
        "timer_run_due",
        "把到点的任务真正转发出去：逐条重建消息链并发送。"
        "宿主没有调度器转发通道，所以由调用方定期触发本工具（原插件是 30 秒一次）。"
        "dry_run=true 只返回到期清单不发送。",
        {
            "type": "object",
            "properties": {
                "dry_run": {"type": "boolean", "description": "只算不发的预览模式"},
                "platform": {"type": "string", "description": "平台名，决定消息链是富段还是降级"},
                "now": {"type": "number", "description": "可选：当前时间戳，测试用"},
            },
        },
    )
    async def timer_run_due(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        now = args.get("now")
        due = self.table.due(now=float(now) if now is not None else None)
        platform = str(args.get("platform") or "")
        dry_run = bool(args.get("dry_run", False))
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "due": [
                    {
                        "id": task.get("id"),
                        "target_chat": task.get("target_chat"),
                        "chains": build_chains(task, self.send_prefix, platform=platform),
                    }
                    for task in due
                ],
            }

        sent: list[str] = []
        failed: list[dict[str, Any]] = []
        for task in due:
            task_id = str(task.get("id"))
            if not self.table.claim(task_id):
                continue
            try:
                # 媒体缺失时**不发**：发一条只有前缀/正文的消息等于静默丢掉图片。
                # 原实现的 `if not chains` 分支因为链里总有前缀而走不到，这里显式检查。
                missing = missing_media(task)
                if missing:
                    reason = "媒体文件缺失或已过期"
                    self.table.mark_error(task_id, reason)
                    failed.append({"id": task_id, "error": reason, "missing": missing})
                    continue
                chains = build_chains(task, self.send_prefix, platform=platform)
                if not chains:
                    self.table.mark_error(task_id, "无内容")
                    failed.append({"id": task_id, "error": "无内容"})
                    continue
                unsupported = await self._send_chains(task, chains)
                self.table.mark_sent(task_id)
                sent.append(task_id)
                if unsupported:
                    failed.append({"id": task_id, "unsupported": unsupported})
            except platform_api.PlatformCapabilityMissing:
                raise
            except Exception as exc:  # noqa: BLE001 - 单任务失败不影响其他任务
                self.table.mark_error(task_id, str(exc))
                failed.append({"id": task_id, "error": str(exc)[:200]})
            finally:
                self.table.release(task_id)
                self.cache.cleanup(task_id)
        self._persist()
        return {"ok": True, "sent": sent, "failed": failed, "due_count": len(due)}

    async def _send_chains(
        self, task: Mapping[str, Any], chains: Sequence[Sequence[Mapping[str, Any]]]
    ) -> list[str]:
        """按链发送。一条链 = 一条消息。

        `text` 与 `image` 能发（`message.send_text` / `message.send_image`）。
        相邻的 text 段**合并成一条**再发 —— 否则「前缀 + 正文」会变成两条消息，
        与原插件「一条链一次发」的语义不符。其余段类型如实返回、不假装发出去。
        """
        chat_id = str(task.get("target_chat") or "")
        unsupported: list[str] = []
        for chain in chains:
            pending_text: list[str] = []

            async def flush() -> None:
                if not pending_text:
                    return
                body = "\n".join(pending_text)
                pending_text.clear()
                await platform_api.call(
                    "message.send_text",
                    plugin_id=PLUGIN_ID,
                    chat_id=chat_id,
                    text=body,
                )

            for segment in chain:
                kind = str(segment.get("kind") or "")
                if kind == "text":
                    pending_text.append(str(segment.get("text") or ""))
                    continue
                await flush()
                if kind == "image":
                    await platform_api.call(
                        "message.send_image",
                        plugin_id=PLUGIN_ID,
                        chat_id=chat_id,
                        image=str(segment.get("path") or ""),
                    )
                else:
                    unsupported.append(kind)
            await flush()
        return sorted(set(unsupported))

    @tool(
        "timer_prune_history",
        "归档并清理超过保留天数的已发送/已失败任务。待发送任务永不清理。",
        {
            "type": "object",
            "properties": {
                "now": {"type": "number", "description": "可选：当前时间戳"},
                "dry_run": {"type": "boolean", "description": "只算不删"},
            },
        },
    )
    async def timer_prune_history(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        now = args.get("now")
        candidates = self.table.prune_candidates(
            now=float(now) if now is not None else None
        )
        if bool(args.get("dry_run", False)):
            return {"ok": True, "dry_run": True, "candidates": candidates}
        for task_id in candidates:
            self.table.remove(task_id)
            self.cache.cleanup(task_id)
        if candidates:
            self._persist()
        return {"ok": True, "removed": candidates, "count": len(candidates)}

    @tool(
        "timer_capabilities",
        "查定时转发需要哪些平台能力、当前缺哪些、哪些段类型发不出去。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def timer_capabilities(self, args: Mapping[str, Any] | None = None):
        available = [a for a in REQUIRED_ACTIONS if platform_api.supports(a)]
        return {
            "ok": True,
            "required": list(REQUIRED_ACTIONS),
            "available": available,
            "missing": [a for a in REQUIRED_ACTIONS if a not in available],
            "unimplemented_actions": list(MISSING_ACTIONS),
            "sendable_segment_kinds": ["text", "image"],
            "unsendable_segment_kinds": ["record", "video", "file", "at", "json", "share", "face", "forward"],
            "tasks": len(self.table.tasks),
            "note": (
                "宿主没有调度器转发通道：内核有 cron.rs，但 Python 宿主拿不到"
                "「把这个任务交给内核定时」的接口，所以到点检查要由调用方驱动 "
                "timer_run_due。"
            ),
        }
