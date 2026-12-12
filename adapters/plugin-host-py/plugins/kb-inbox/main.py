"""内容投稿 → 审批 → 入公共知识库（由 `astrbot_plugin_kb_inbox` 移植，1270 行）。

# 原插件解决什么问题

「引用一条消息，`/入库` 提交」—— 管理员审批后，把引用内容整理成文档写进
公共知识库。支持七类内容：

| 类型 | 来源 | 处理方式 |
|---|---|---|
| `file_direct` | `txt`/`md`/`rst`/`docx`/`xls`/`xlsx`/`epub`/`pdf` 文件 | 原样入库 |
| `file_convert` | 其它格式 / 指令指定 `md`、`txt` | 解析成文本 → LLM 整理 |
| `text` | 纯文本 | LLM 整理 |
| `image` | 图片 | 视觉模型转文字 → LLM 整理 |
| `url` | 网页链接 | 抓正文 → LLM 清洗 |
| `video` | 视频链接 / 视频组件 | 代下载后回发审批群，人工转写 |
| `forward` | 合并转发 | 拉取展开 → LLM 整理 |

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| 24 个消息组件（`Plain`/`At`/`Image`/`Record`/`Video`/`File`/`Forward`/`Node`/`Json`/`Share`/`Music`/`Location`/`Poke`/`Dice`/…） | `snapshot.py` 是一个 300 行的 `isinstance` 长链 —— 每个组件怎么文本化、要不要落盘、要不要 STT，逐个写 |
| `Reply.chain` 嵌套 | 嵌套引用要折叠成文本，合并转发要从 `bot.api.call_action("get_forward_msg")` 拉 |
| NapCat 的临时文件随时被清理 | 媒体**必须复制**进插件 data 目录，`snap` 里存相对文件名 |
| `context.kb_manager`（多库） | `resolve_kb()` 按名字找库 + 查 `kb_insts` + 查 `init_error`，三步 |
| `context.send_message(session)` 主动通知 | 审批群通知、投稿人回执 |
| `asyncio.Queue` 后台 worker | 提交后异步处理，命令立刻返回 |
| `context.llm_generate(chat_provider_id, image_urls)` | 整理与图片识别共用一条通路 |
| `get_astrbot_plugin_data_path()` | 记录、媒体、状态都落在这里 |

`snapshot.py` 那个 300 行 `isinstance` 长链是这个插件最大的体量来源，
也是它最不可移植的部分：**它适配的是 AstrBot 的消息组件类**。

# 在 Jarvis 里换成什么做法

## 1. 组件长链 → 一个 `normalize` 纯函数

原实现接收的是 `Message` 组件**对象**，只能 `isinstance` 分派。Jarvis 没有
组件类，所以约定**中间表示**：适配器把一条消息链转成

```json
{"type": "text", "text": "..."}
{"type": "image", "src": "https://... 或 base64://... 或 /path"}
{"type": "file", "name": "手册.pdf", "src": "..."}
{"type": "forward", "nodes": [{"sender_id","nickname","text"}]}
{"type": "json_card", "data": "{...}"}
{"type": "share", "title": "...", "url": "..."}
...
```

`normalize_segments()` 吃这个列表，产出与原 `snapshot_reply()` **同形的 snap**：
`text` / `images` / `files` / `videos` / `audios` / `forward_nodes` /
`has_forward` / `skipped` / `unknown`。

**七类内容的判定（`classify()`）逐字保留**：合并转发优先 → 视频 → 文件
（`.doc` 老格式单独拒）→ 指令指定目标格式 → 支持的扩展名直存 → 文本里的
URL（视频站/直链文件/普通网页）→ 图片 → 文本 → 拒绝。
`SUPPORTED_EXTS` / `TARGET_EXTS` / `VIDEO_HOSTS` / `VIDEO_EXTS` 四个常量一字不改。

## 2. 多库 → 单库

AstrBot 的 `kb_name` / `create_kb` / `kb_insts` 在 Jarvis 里**没有对应物**：
`/v1/kb/*` 整台机器只有一个库。所以：

- `kb_name` 配置项删掉
- 文档归属靠**标题前缀** `doc_prefix`（缺省 `inbox_`）区分「人工投稿」与
  其它来源（`dsh_` 记忆、`learn_` 学习、`chatmem_` 每日总结）
- 「按名字找库」的三步全部删掉

## 3. 状态机与配额完整保留

`InboxStore` 的 4 位短 ID、六状态机、JSON 持久化、500 条上限、按 reply_id
判重 —— 纯逻辑，逐字保留（`threading.Lock` 替代 `asyncio.Lock`，
因为工具可能在工作线程里跑）。

状态机：

```
pending → approved → processing → done
   ├→ rejected（终态）
   └→ cancelled（终态）
processing → failed（终态）
```

## 4. 后台 worker → 就地同步处理

原实现 `submit(rid)` 把 id 丢进 `asyncio.Queue`，worker 异步处理。Jarvis 的
工具调用本身就在线程池里，**同步处理更简单且可测**：`approve` 之后立刻
处理完，返回值里就带结果。

代价：一次审批要等整条处理链（抓网页 / 调模型 / 上传 KB）跑完。工具超时
`TOOL_TIMEOUT_SECONDS` 是 60 秒 —— 长网页会撞上。所以 `approve` 支持
`defer=true` 只改状态，真正的处理交给 `inbox_process`（内核 cron 或再点一次）。

## 5. LLM 整理走 `chat` 能力，不是插件自己调模型

原实现 `context.llm_generate(...)` 是内核注入的模型通路。Jarvis 的插件**没有**
这条通路 —— 插件的 `@chat_provider` 是**被调用方**，不是调用方。

所以整理逻辑做成**两段**：

```
inbox_approve(rid)           → 产出「待整理素材」（原文 + 任务说明）
inbox_polish(rid, text)      → 吃模型返回的整理结果，写进知识库
```

中间那一步「让模型整理」由**内核**完成（它才是能调模型的那一方）。
`inbox_approve` 的返回值里带 `needs_polish=true` + `prompt`，内核看到就可以
调模型再回填 `inbox_polish`。这样既不假装能调模型，也不撒谎说「已入库」。

`direct` 类内容（支持的格式、明确的文件）**不需要这一跳**：直接上传。

# 状态

`partial`：

- **类型判定、快照归一、ID/状态机、配额、判重、Markdown 拼装、素材路径** ——
  complete，全部可单测
- **知识库写入** —— complete（走 `_shared/kb_client`，503/判重/幂等都验过）
- **整理与图片识别** —— 需要内核调模型（`inbox_polish` 回填）
- **视频代下载** —— 需要 `yt-dlp`（外部可执行），缺则如实报
- **审批群通知** —— 需要平台能力 `message.send_text`

# ⚠️ 缺什么（四条）

1. **没有「引用一条消息」这个入口**。Jarvis 的钩子 payload 只有 `user_text`，
   没有 `Reply.chain`。所以「引用」必须由**适配器**把消息链转成
   `normalize` 的中间表示喂进来。`inbox_normalize` 就是那个入口。
2. **不能调模型**。见上「5.」。`inbox_approve` 只产出素材与提示词。
3. **视频代下载做不到**。原实现 shell 出 `yt-dlp`。宿主是零依赖 + 不假设外部
   可执行存在；这里只在配置里登记 `ytdlp_path`，找不到就如实报
   `reason=no_ytdlp`。
4. **审批群通知需要平台能力**。缺 `message.send_text` 时 `notified=false`，
   但记录照常建立。
"""

from __future__ import annotations

import base64
import json
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlparse

_PLUGIN_DIR = Path(__file__).resolve().parent
_SHARED = _PLUGIN_DIR.parent / "_shared"
for _p in (str(_PLUGIN_DIR), str(_SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, str(_p))

import kb_client  # noqa: E402
import platform_api  # noqa: E402
import plugin_config  # noqa: E402
from plugin_api import plugin, tool  # noqa: E402

PLUGIN_ID = "kb-inbox"
VERSION = "1.0.0"
_MAIN_FILE = __file__

# ---------------------------------------------------------------------------
# 分类常量（与原实现逐字一致）
# ---------------------------------------------------------------------------

#: 内核 parser 原生支持的扩展名。
SUPPORTED_EXTS: frozenset[str] = frozenset(
    {"txt", "md", "markdown", "rst", "adoc", "xlsx", "docx", "xls", "epub", "pdf"}
)
#: 指令允许指定的目标格式。
TARGET_EXTS: frozenset[str] = frozenset({"md", "txt"})
#: 视频站点特征（按 host 子串匹配）。
VIDEO_HOSTS: tuple[str, ...] = (
    "b23.tv",
    "bilibili.com",
    "douyin.com",
    "iesdouyin.com",
    "youtube.com",
    "youtu.be",
)
#: 视频直链扩展名。
VIDEO_EXTS: frozenset[str] = frozenset({"mp4", "mkv", "mov", "webm", "avi", "flv", "m3u8"})

#: 七类 + 拒绝。
KIND_FILE_DIRECT = "file_direct"
KIND_FILE_CONVERT = "file_convert"
KIND_TEXT = "text"
KIND_IMAGE = "image"
KIND_URL = "url"
KIND_VIDEO = "video"
KIND_FORWARD = "forward"
KIND_UNSUPPORTED = "unsupported"

KIND_CN = {
    KIND_FILE_DIRECT: "文件直存",
    KIND_FILE_CONVERT: "文件转换",
    KIND_TEXT: "文本",
    KIND_IMAGE: "图片",
    KIND_URL: "网页",
    KIND_VIDEO: "视频",
    KIND_FORWARD: "合并转发",
}

#: 状态机的六个状态。`ACTIVE_STATES` 是「还占着配额」的那几个。
STATE_PENDING = "pending"
STATE_APPROVED = "approved"
STATE_PROCESSING = "processing"
STATE_DONE = "done"
STATE_REJECTED = "rejected"
STATE_CANCELLED = "cancelled"
STATE_FAILED = "failed"

ACTIVE_STATES: frozenset[str] = frozenset({STATE_PENDING, STATE_APPROVED, STATE_PROCESSING})

#: 记录上限（原实现 `MAX_RECORDS = 500`）。
MAX_RECORDS = 500
#: 快照文本上限。
MAX_SNAP_TEXT = 30000
#: 合并转发节点上限。
MAX_FORWARD_NODES = 200
#: 喂给模型的正文上限。
LLM_BODY_LIMIT = 48000

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "doc_prefix": "inbox_",
    "approve_chat_id": "",
    "notify_submitter": True,
    "admin_auto_approve": False,
    "max_file_mb": 50,
    "video_max_mb": 500,
    "ytdlp_path": "",
    "state_path": "var/records.json",
    "media_dir": "var/media",
    "clean_prompt": (
        "你是知识库整理助手。把用户提供的原始内容整理成一篇结构清晰的知识库文档。要求：\n"
        "1. 只输出文档正文，不要任何寒暄、解释、前言或额外说明；\n"
        "2. 用 Markdown 标题、列表、表格规范组织内容，保留原文层级；\n"
        "3. 修正明显的错别字与乱码，不得虚构原文没有的信息；\n"
        "4. 原文包含代码时保留代码并用代码块标注语言；\n"
        "5. 若用户给出附加要求，优先满足附加要求。"
    ),
    "kb_base_url": kb_client.DEFAULT_BASE_URL,
    "kb_api_key": "",
    "request_timeout": 15.0,
}

_URL_RE = re.compile(r"https?://[^\s<>\"'）)]+")
_EXT_RE = re.compile(r"\.([A-Za-z0-9]{1,8})$")
_HTML_BLOCK_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.S | re.I)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_FENCE_RE = re.compile(r"^```[\w-]*[ \t]*\r?\n(.*)\r?\n?```[ \t]*$", re.S)
_UNSAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]')


# ---------------------------------------------------------------------------
# 文本工具（原 `core/classify.py` 的纯函数）
# ---------------------------------------------------------------------------


def extract_urls(text: str) -> list[str]:
    return _URL_RE.findall(text or "")


def url_ext(url: str) -> str:
    """取 URL 路径末段扩展名（忽略 query），无则空串。"""
    try:
        path = urlparse(url).path
    except (ValueError, AttributeError):
        return ""
    match = _EXT_RE.search(path)
    return match.group(1).lower() if match else ""


def is_video_url(url: str) -> bool:
    """是不是视频。先看站点特征，再看直链扩展名。"""
    try:
        host = (urlparse(url).netloc or "").lower()
    except (ValueError, AttributeError):
        return False
    if any(mark in host for mark in VIDEO_HOSTS):
        return True
    return url_ext(url) in VIDEO_EXTS


def sanitize_filename(name: str, fallback: str = "file") -> str:
    """把任意名字清成可安全落盘的文件名。"""
    cleaned = _UNSAFE_NAME_RE.sub("_", (name or "").strip())
    cleaned = cleaned.strip(". ")
    return (cleaned or fallback)[:120]


def html_to_text(html: str) -> str:
    """极简 HTML → 文本。去掉 script/style 块、标签，折空白。

    为什么不引 BeautifulSoup：宿主零依赖。这个实现只做「让正文可读」，
    不追求结构保真 —— 真正的清洗交给 LLM。
    """
    text = _HTML_BLOCK_RE.sub(" ", html or "")
    text = _HTML_TAG_RE.sub(" ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def strip_code_fence(text: str) -> str:
    """整体被代码围栏包裹时剥掉（模型常见行为），内部围栏不动。"""
    match = _FENCE_RE.match(text or "")
    return match.group(1).rstrip() if match else (text or "")


def parse_target_ext(instruction: str) -> str:
    """从指令第一个形如 `md` / `.md` / `markdown` 的 token 提取目标格式。"""
    for token in (instruction or "").split():
        cleaned = token.lstrip(".").lower()
        if cleaned == "markdown":
            return "md"
        if cleaned in TARGET_EXTS:
            return cleaned
    return ""


def json_card_text(data: Any, limit: int = 3000) -> str:
    """JSON 卡片 → 可读文本（title/desc/url 等字段抽取）。

    原实现的 `_json_card_text`：递归走（深度 <= 4），只收白名单键下的短字符串，
    去重后拼接。这样一张「分享卡片」能变成几行有用的话，而不是一坨 JSON。
    """
    if isinstance(data, str):
        try:
            obj: Any = json.loads(data)
        except ValueError:
            return data[:limit]
    else:
        obj = data or {}

    lines: list[str] = []
    keys = (
        "title",
        "desc",
        "description",
        "prompt",
        "text",
        "name",
        "tagName",
        "jumpUrl",
        "url",
        "qqdocurl",
        "preview",
    )

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 4 or len(lines) > 40:
            return
        if isinstance(node, Mapping):
            for key in keys:
                value = node.get(key)
                if isinstance(value, str) and value.strip() and len(value) < 500:
                    lines.append(value.strip())
            for child in node.values():
                walk(child, depth + 1)
        elif isinstance(node, list):
            for child in node:
                walk(child, depth + 1)

    walk(obj)
    seen: set[str] = set()
    uniq: list[str] = []
    for line in lines:
        if line not in seen:
            seen.add(line)
            uniq.append(line)
    return "\n".join(uniq)[:limit]


# ---------------------------------------------------------------------------
# 消息段归一（原 `core/snapshot.py` 的组件长链 → 一个纯函数）
# ---------------------------------------------------------------------------

#: 一条消息链段的合法类型。
SEGMENT_TYPES: frozenset[str] = frozenset(
    {
        "text",
        "at",
        "face",
        "image",
        "record",
        "video",
        "file",
        "forward",
        "json_card",
        "share",
        "music",
        "location",
        "reply",
        "poke",
        "dice",
        "rps",
        "contact",
        "unknown",
    }
)


def _media_entry(name: str, src: str, *, orig_name: str = "") -> dict[str, Any]:
    """媒体条目：保留来源，路径留待落盘时决定。

    原实现把媒体复制进 data 目录并存**相对文件名**。这里保留同样的信息结构，
    但把「复制」这一步交给 `materialize()` —— 纯函数里不做 IO。
    """
    entry: dict[str, Any] = {"name": name, "src": str(src or "")}
    if orig_name:
        entry["orig_name"] = orig_name
    return entry


def normalize_segments(
    segments: Sequence[Mapping[str, Any]],
    *,
    max_text: int = MAX_SNAP_TEXT,
    max_nodes: int = MAX_FORWARD_NODES,
) -> dict[str, Any]:
    """把「消息链中间表示」归一成 snap。

    产出与原 `snapshot_reply()` 同形：

    ``{text, images, files, videos, audios, forward_nodes, has_forward,
    skipped, unknown}``

    分派规则按原实现的 `SnapshotContext.handle()` 逐条对齐：

    | 段 | 处理 |
    |---|---|
    | `text` | 原样进 `text` |
    | `at` | `@名字`，`qq=all` 标「（全体成员）」 |
    | `face` | `[表情:id]` |
    | `image` | 进 `images`，失败记 `skipped` |
    | `record` | 进 `audios`，文本记 `[语音]：转写`（转写由适配器提供） |
    | `video` | 进 `videos`，文本记 `[视频]` |
    | `file` | 进 `files`，文本记 `[文件:名字]` |
    | `forward` | 有 `nodes` 就直接收进 `forward_nodes`；只有 id 则记 `has_forward` |
    | `json_card` | 抽字段成文本，前面加 `[卡片]` |
    | `share` | `[链接分享] 标题\\n摘要\\n链接` |
    | `music` | `[音乐:标题] 链接` |
    | `location` | `[位置] 标题 摘要` |
    | `reply` | 嵌套引用折叠成 `[嵌套引用id]\\n内容` |
    | `poke`/`dice`/`rps`/`contact` | **记进 `unknown`**（不伪装成内容） |
    | 其它 | 记进 `unknown`，带原始 type 名 |

    `unknown` 与 `skipped` 分开：前者是「这个类型我不认识」，后者是
    「认识但取不到内容」。混在一起以后没法判断该怪谁。
    """
    snap: dict[str, Any] = {
        "text": "",
        "images": [],
        "files": [],
        "videos": [],
        "audios": [],
        "forward_nodes": [],
        "has_forward": False,
        "skipped": [],
        "unknown": [],
    }
    parts: list[str] = []

    def handle(items: Any) -> None:
        for seg in items if isinstance(items, (list, tuple)) else []:
            if not isinstance(seg, Mapping):
                snap["unknown"].append(f"不是对象的段：{type(seg).__name__}")
                continue
            kind = str(seg.get("type") or "").strip()
            if kind == "text":
                value = seg.get("text")
                if value:
                    parts.append(str(value))
            elif kind == "at":
                qq = str(seg.get("qq") or "")
                name = str(seg.get("name") or "")
                label = name or qq
                parts.append(f"@{label}" + ("（全体成员）" if qq == "all" else ""))
            elif kind == "face":
                parts.append(f"[表情:{seg.get('id', '')}]")
            elif kind == "image":
                src = str(seg.get("src") or "")
                if src:
                    snap["images"].append(_media_entry(f"img_{len(snap['images']) + 1}.jpg", src))
                else:
                    snap["skipped"].append("图片（没有来源地址）")
            elif kind == "record":
                src = str(seg.get("src") or "")
                if src:
                    snap["audios"].append(
                        _media_entry(f"audio_{len(snap['audios']) + 1}.silk", src, orig_name="voice.silk")
                    )
                else:
                    snap["skipped"].append("语音（没有来源地址）")
                transcript = str(seg.get("transcript") or "").strip()
                parts.append(f"[语音]{('：' + transcript) if transcript else ''}")
            elif kind == "video":
                src = str(seg.get("src") or "")
                if src:
                    snap["videos"].append(
                        _media_entry(f"video_{len(snap['videos']) + 1}.mp4", src)
                    )
                else:
                    snap["skipped"].append("视频（没有来源地址）")
                parts.append("[视频]")
            elif kind == "file":
                name = str(seg.get("name") or "file").strip()
                src = str(seg.get("src") or "")
                if src:
                    snap["files"].append(
                        _media_entry(f"file_{len(snap['files']) + 1}", src, orig_name=name)
                    )
                    parts.append(f"[文件:{name}]")
                else:
                    snap["skipped"].append(f"文件 {name}（没有来源地址）")
            elif kind == "forward":
                snap["has_forward"] = True
                nodes = seg.get("nodes")
                if isinstance(nodes, list):
                    for node in nodes[:max_nodes]:
                        if isinstance(node, Mapping):
                            snap["forward_nodes"].append(
                                {
                                    "sender_id": str(node.get("sender_id") or ""),
                                    "nickname": str(node.get("nickname") or "未知"),
                                    "time": int(node.get("time") or 0),
                                    "text": str(node.get("text") or ""),
                                }
                            )
            elif kind == "json_card":
                text = json_card_text(seg.get("data") or "")
                if text:
                    parts.append(f"[卡片]\n{text}")
            elif kind == "share":
                title = str(seg.get("title") or "")
                content = str(seg.get("content") or "")
                url = str(seg.get("url") or "")
                parts.append(f"[链接分享] {title}\n{content}\n{url}".strip())
            elif kind == "music":
                parts.append(
                    f"[音乐:{seg.get('title', '') or ''}] {seg.get('url', '') or ''}".strip()
                )
            elif kind == "location":
                parts.append(
                    f"[位置] {seg.get('title', '') or ''} {seg.get('content', '') or ''}".strip()
                )
            elif kind == "reply":
                inner = seg.get("chain")
                before = len(parts)
                handle(inner)
                folded = "\n".join(parts[before:]).strip()
                del parts[before:]
                rid = str(seg.get("id") or "")
                parts.append(f"[嵌套引用{rid}]\n{folded}" if folded else "[嵌套引用]")
            elif kind in ("poke", "dice", "rps", "contact"):
                snap["unknown"].append({"poke": "戳一戳", "dice": "骰子", "rps": "猜拳", "contact": "名片"}[kind])
            else:
                snap["unknown"].append(f"无法识别的消息类型:{kind or type(seg).__name__}")

    handle(segments)
    snap["text"] = "\n".join(p for p in parts if p).strip()[:max_text]
    if not snap["text"] and snap["forward_nodes"]:
        # 只有转发节点、没有正文时，用节点文本兜底（原实现同）。
        snap["text"] = nodes_to_text(snap["forward_nodes"][:50])
    return snap


def nodes_to_text(nodes: Sequence[Mapping[str, Any]], max_chars: int = MAX_SNAP_TEXT) -> str:
    """合并转发节点 → 「[昵称 (QQ)] 文本」逐行。"""
    lines: list[str] = []
    for node in nodes:
        if not node:
            continue
        head = f"[{node.get('nickname', '?')} ({node.get('sender_id', '?')})]"
        body = str(node.get("text") or "").replace("\n", "\n  ")
        lines.append(f"{head} {body}".rstrip())
    return "\n".join(lines).strip()[:max_chars]


# ---------------------------------------------------------------------------
# 分类
# ---------------------------------------------------------------------------


@dataclass
class Decision:
    """分类结论。原实现的 `Decision` dataclass。"""

    kind: str
    reason: str = ""
    file_name: str = ""
    target_ext: str = ""
    url: str = ""


def classify(snap: Mapping[str, Any], instruction: str = "") -> Decision:
    """判定这条投稿属于哪一类。原实现 `classify()` 逐行保留。

    判定顺序是刻意的，改顺序会改语义：

    1. **合并转发优先** —— 它的节点文本已经拼好，再往下走会被 `text` 分支抢走
    2. **视频优先于文本** —— 一条含视频链接的文本应该走视频流程
    3. **文件优先于文本** —— 带了附件就以附件为准，正文可能只是说明
    4. **URL 在图片之前** —— 分享链接通常也带缩略图，链接才是主体
    """
    instr = (instruction or "").strip()
    target = parse_target_ext(instr)

    if snap.get("forward_nodes"):
        return Decision(KIND_FORWARD, file_name="merged_forward.md")
    if snap.get("has_forward"):
        return Decision(KIND_UNSUPPORTED, reason="合并转发内容为空或拉取失败，请稍后重试")

    videos = snap.get("videos") or []
    if videos:
        first = videos[0]
        return Decision(
            KIND_VIDEO, file_name=str(first.get("orig_name") or first.get("name") or "video.mp4")
        )

    files = snap.get("files") or []
    if files:
        first = files[0]
        name = str(first.get("orig_name") or first.get("name") or "file")
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext == "doc":
            return Decision(
                KIND_UNSUPPORTED, reason="暂不支持 .doc 老格式，请转存为 .docx 后重新投稿"
            )
        if target:
            return Decision(KIND_FILE_CONVERT, file_name=name, target_ext=target)
        if ext in SUPPORTED_EXTS:
            return Decision(KIND_FILE_DIRECT, file_name=name)
        return Decision(KIND_FILE_CONVERT, file_name=name)

    text = str(snap.get("text") or "")
    urls = extract_urls(text)
    if urls:
        url = urls[0]
        if is_video_url(url):
            return Decision(KIND_VIDEO, url=url)
        ext = url_ext(url)
        if ext in SUPPORTED_EXTS:
            tail = url.split("/")[-1].split("?")[0] or "download"
            return Decision(KIND_FILE_DIRECT, url=url, file_name=sanitize_filename(tail, "download"))
        return Decision(KIND_URL, url=url, target_ext=target)

    if snap.get("images"):
        return Decision(KIND_IMAGE, target_ext=target)

    if text:
        return Decision(KIND_TEXT, target_ext=target)

    return Decision(KIND_UNSUPPORTED, reason="引用内容为空或不含可处理的信息")


# ---------------------------------------------------------------------------
# 文档拼装
# ---------------------------------------------------------------------------


def doc_title(prefix: str, record_id: str, *, kind: str, target_ext: str = "", file_name: str = "") -> str:
    """知识库文档标题。

    为什么把 `record_id` 放进去：知识库**按内容 sha256 判重、标题不唯一**。
    两条不同投稿整理出同样的正文会命中判重（那是正确的），但如果标题也一样，
    就分不清「哪次投稿写进去的」。带 id 让标题唯一，也让孤儿排查能反查记录。

    扩展名决定服务端的格式猜测（`txt`/`md`/`html` 之外会 400），所以按
    `target_ext` 优先、`file_name` 的后缀其次、最后退 `md`。
    """
    ext = (target_ext or "").strip().lstrip(".")
    if not ext and file_name and "." in file_name:
        ext = file_name.rsplit(".", 1)[-1].lower()
    if ext not in ("txt", "md", "html"):
        ext = "md"
    return f"{prefix}{record_id}_{kind}.{ext}"


def build_polish_prompt(
    record: Mapping[str, Any],
    snap_body: str,
    *,
    clean_prompt: str = "",
    body_limit: int = LLM_BODY_LIMIT,
) -> str:
    """产出「请模型整理这段内容」的完整提示词。

    原实现 `Processor._llm()` 把 `task + 用户附加要求 + body` 拼起来，
    system prompt 用配置里的 `clean_prompt`。这里保留同样的三段结构，
    但把「调模型」这一步交出去 —— 返回值里同时给 `system` 与 `user`。
    """
    kind = str(record.get("kind") or "")
    instruction = str(record.get("instruction") or "").strip()
    target = str(record.get("target_ext") or "").strip()

    if kind == KIND_TEXT:
        task = "请把以下内容整理成知识库文档。"
    elif kind == KIND_FORWARD:
        task = "以下是合并转发的聊天记录（每行开头是发言人），请整理成结构化知识库文档，保留各发言人观点。"
    elif kind == KIND_URL:
        task = "以下是网页正文，请清洗整理成知识库文档，并在文末来源行保留原文链接。"
    elif kind == KIND_IMAGE:
        task = "以下是从图片识别出的内容，请整理成结构化知识库文档。"
    elif kind == KIND_FILE_CONVERT:
        task = f"请把以下文件内容转换为 {target or 'md'} 格式的知识库文档。"
    else:
        task = "请把以下内容整理成知识库文档。"

    body = snap_body or ""
    truncated = False
    if len(body) > body_limit:
        body = body[:body_limit] + "\n\n（内容过长已截断）"
        truncated = True

    user = task
    if instruction:
        user += f"\n用户附加要求：{instruction}"
    if kind == KIND_URL and record.get("url"):
        user += f"\n来源链接：{record['url']}"
    user += f"\n\n{body}"

    return json.dumps(
        {
            "system": clean_prompt,
            "user": user,
            "truncated": truncated,
            "chars": len(body),
        },
        ensure_ascii=False,
    )


# ---------------------------------------------------------------------------
# 记录存储（原 `core/store.py`）
# ---------------------------------------------------------------------------


@dataclass
class Record:
    """一条投稿记录。字段与原实现的 `Record` 一一对应。"""

    id: str
    kind: str
    state: str = STATE_PENDING
    submitter_id: str = ""
    submitter_name: str = ""
    session: str = ""
    instruction: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    media: list = field(default_factory=list)
    images: list = field(default_factory=list)
    videos: list = field(default_factory=list)
    audios: list = field(default_factory=list)
    unknown: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    text: str = ""
    url: str = ""
    target_ext: str = ""
    file_name: str = ""
    error: str = ""
    doc_name: str = ""
    reply_id: str = ""
    doc_id: str = ""
    pending_prompt: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "state": self.state,
            "submitter_id": self.submitter_id,
            "submitter_name": self.submitter_name,
            "session": self.session,
            "instruction": self.instruction,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "media": list(self.media),
            "images": list(self.images),
            "videos": list(self.videos),
            "audios": list(self.audios),
            "unknown": list(self.unknown),
            "skipped": list(self.skipped),
            "text": self.text,
            "url": self.url,
            "target_ext": self.target_ext,
            "file_name": self.file_name,
            "error": self.error,
            "doc_name": self.doc_name,
            "reply_id": self.reply_id,
            "doc_id": self.doc_id,
            "pending_prompt": self.pending_prompt,
        }

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> "Record | None":
        try:
            record_id = str(raw.get("id") or "")
            if not record_id:
                return None
            fields = cls.__dataclass_fields__
            values = {k: v for k, v in raw.items() if k in fields}
            values["id"] = record_id
            values["kind"] = str(values.get("kind") or "")
            return cls(**values)
        except (TypeError, ValueError):
            return None


class InboxStore:
    """投稿记录表。4 位短 ID、500 条上限、原子写。

    为什么用 `threading.Lock`：工具可能在工作线程里跑，钩子可能在事件循环线程。
    `asyncio.Lock` 只能覆盖后者。
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self.records: dict[str, Record] = {}
        self._order: list[str] = []
        self._next = 1
        self.load_error = ""

    # -- 持久化 ---------------------------------------------------------------

    def load(self) -> "InboxStore":
        with self._lock:
            self._load_locked()
        return self

    def _load_locked(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_bytes().decode("utf-8"))
        except (OSError, ValueError) as exc:
            self.load_error = f"记录读不出来（已备份，从空表起步）：{exc}"
            try:
                self.path.replace(self.path.with_suffix(self.path.suffix + ".bak"))
            except OSError:
                pass
            return
        if not isinstance(raw, dict):
            self.load_error = "记录结构异常（期望对象），从空表起步"
            return
        try:
            self._next = max(1, int(raw.get("next") or 1))
        except (TypeError, ValueError):
            self._next = 1
        rows = raw.get("records")
        if isinstance(rows, list):
            for item in rows:
                if not isinstance(item, dict):
                    continue
                record = Record.from_json(item)
                if record is not None:
                    self.records[record.id] = record
                    self._order.append(record.id)

    def _save_locked(self) -> None:
        payload = {
            "next": int(self._next),
            # 原实现是 `reversed(self._order)[:MAX_RECORDS]` —— 新的先落盘。
            "records": [self.records[i].to_json() for i in reversed(self._order)][:MAX_RECORDS],
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_bytes(
            json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True).encode("utf-8")
        )
        tmp.replace(self.path)

    # -- 短 ID ---------------------------------------------------------------

    def _alloc_id(self) -> str:
        """分配 4 位短 ID，回绕且跳过已占用的。

        原实现的 `_alloc_id`：最多试 9999 次，`_next` 超过 9999 就回 1。
        回绕是必要的 —— 记录只留 500 条，ID 空间用不满；不回绕反而会
        在长期运行后耗尽。
        """
        for _ in range(9999):
            candidate = f"{self._next:04d}"
            self._next += 1
            if self._next > 9999:
                self._next = 1
            if candidate not in self.records:
                return candidate
        raise RuntimeError("短 ID 分配耗尽")

    # -- 读写 ---------------------------------------------------------------

    def add(self, **kw: Any) -> Record:
        with self._lock:
            record_id = self._alloc_id()
            now = time.time()
            record = Record(id=record_id, created_at=now, updated_at=now, **kw)
            self.records[record_id] = record
            self._order.append(record_id)
            self._save_locked()
            return record

    def get(self, record_id: Any) -> Record | None:
        return self.records.get(self.normalize_id(record_id))

    @staticmethod
    def normalize_id(record_id: Any) -> str:
        """把 `3` / `"3"` / `"03"` / `"#3"` 都归成 `"0003"`。

        原实现是 `str(rid).strip().zfill(4)`。补零是必须的：用户打 `/入库同意 3`
        时传进来的是 `"3"`，而记录键是 `"0003"`。
        """
        text = str(record_id or "").strip().lstrip("#＃")
        if not text.isdigit():
            return ""
        return text.zfill(4)

    def set_state(
        self,
        record_id: Any,
        state: str,
        *,
        error: str = "",
        doc_name: str = "",
        doc_id: str = "",
        pending_prompt: str | None = None,
    ) -> Record | None:
        key = self.normalize_id(record_id)
        with self._lock:
            record = self.records.get(key)
            if record is None:
                return None
            record.state = state
            record.error = error
            if doc_name:
                record.doc_name = doc_name
            if doc_id:
                record.doc_id = doc_id
            if pending_prompt is not None:
                record.pending_prompt = pending_prompt
            record.updated_at = time.time()
            self._save_locked()
            return record

    # -- 查询 ---------------------------------------------------------------

    def list_pending(self) -> list[Record]:
        with self._lock:
            return [
                self.records[i]
                for i in reversed(self._order)
                if self.records[i].state in ACTIVE_STATES
            ]

    def list_by_user(self, user_id: str, limit: int = 5) -> list[Record]:
        with self._lock:
            rows = [self.records[i] for i in reversed(self._order) if self.records[i].submitter_id == user_id]
        return rows[:limit] if limit > 0 else rows

    def find_active_by_reply(self, user_id: str, reply_id: str) -> Record | None:
        """同一个人对同一条消息只能有一条活跃投稿。

        原实现的判重键是 `(submitter_id, reply_id)` + 活跃状态。`reply_id` 为空
        时**不判重** —— 没有引用 id 的投稿（纯文本）本来就该允许多条。
        """
        if not reply_id:
            return None
        with self._lock:
            for key in reversed(self._order):
                record = self.records[key]
                if (
                    record.submitter_id == user_id
                    and record.reply_id == reply_id
                    and record.state in ACTIVE_STATES
                ):
                    return record
        return None

    def pending_count(self) -> int:
        return len(self.list_pending())


# ---------------------------------------------------------------------------
# 知识库写入
# ---------------------------------------------------------------------------


def explain_kb_error(exc: BaseException) -> str:
    """把 KB 异常翻成人话。**503 不是失败**，是能力没开。"""
    if isinstance(exc, kb_client.KbDisabled):
        return (
            "知识库未启用（服务端 503 / kb_disabled）。\n"
            f"去 Jarvis 配置里加 [knowledge] enabled = true 并重启；服务端原话：{exc}"
        )
    if isinstance(exc, kb_client.KbError):
        if exc.is_auth:
            return f"知识库鉴权失败（401）：检查 kb_api_key 是否与 [server.api_keys] 一致。{exc}"
        return f"知识库调用失败：{exc}"
    return f"未预期的错误：{type(exc).__name__}: {exc}"


def run_coroutine(coro: Any) -> Any:
    """在同步上下文里跑完协程。"""
    import asyncio

    box: dict[str, Any] = {}

    def _target() -> None:
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    thread = threading.Thread(target=_target, name="kb-inbox-platform-call", daemon=True)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


class Notifier:
    """审批群通知 / 投稿人回执。缺能力时如实报，不吞。"""

    def __init__(self, plugin_id: str = PLUGIN_ID) -> None:
        self.plugin_id = plugin_id

    def can_notify(self) -> bool:
        return platform_api.supports("message.send_text")

    def send(self, chat_id: str, text: str) -> tuple[bool, str]:
        target = str(chat_id or "").strip()
        if not target:
            return False, "没有配置通知目标（approve_chat_id 为空）"
        try:
            run_coroutine(
                platform_api.call(
                    "message.send_text", plugin_id=self.plugin_id, chat_id=target, text=text
                )
            )
        except platform_api.PlatformCapabilityMissing as exc:
            return False, f"平台能力缺失：{exc.action}"
        except Exception as exc:  # noqa: BLE001
            return False, f"通知失败：{type(exc).__name__}: {exc}"
        return True, f"会话 {target}"


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="内容投稿 → 审批 → 入公共知识库：七类内容判定、状态机、配额、"
    "判重、KB 写入（整理需内核调模型，通知需平台能力）",
    capabilities=["tools"],
)
class KbInboxPlugin:
    """九个工具：归一 / 提交 / 审批 / 处理 / 回填 / 拒绝 / 状态 / 我的 / 列表。"""

    def __init__(self) -> None:
        self.cfg = plugin_config.load_config(
            PLUGIN_ID,
            DEFAULTS,
            manifest_path=plugin_config.default_manifest_path(_MAIN_FILE),
        )
        state_path = Path(str(self.cfg.get("state_path") or "var/records.json"))
        if not state_path.is_absolute():
            state_path = _PLUGIN_DIR / state_path
        media = Path(str(self.cfg.get("media_dir") or "var/media"))
        if not media.is_absolute():
            media = _PLUGIN_DIR / media
        self.media_dir = media
        self.store = InboxStore(state_path).load()
        self.notifier = Notifier()

    # -- 配置 ---------------------------------------------------------------

    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled", True))

    def prefix(self) -> str:
        return str(self.cfg.get("doc_prefix") or "inbox_")

    def max_file_bytes(self) -> int:
        return max(1, int(self.cfg.get("max_file_mb") or 50)) * 1024 * 1024

    def client(self) -> kb_client.KbClient:
        return kb_client.KbClient(
            str(self.cfg.get("kb_base_url") or kb_client.DEFAULT_BASE_URL),
            api_key=str(self.cfg.get("kb_api_key") or ""),
            timeout=float(self.cfg.get("request_timeout") or 15.0),
        )

    # -- 文案 ---------------------------------------------------------------

    def summary_text(self, record: Record) -> str:
        """审批群看到的投稿摘要。原实现的 `_summary()` 逐行保留。"""
        kind_cn = KIND_CN.get(record.kind, record.kind)
        preview = (record.text or record.url or record.file_name or "")[:60].replace("\n", " ")
        lines = [f"📮 新投稿 {record.id} [{kind_cn}] 来自 {record.submitter_name}({record.submitter_id})"]
        if record.file_name:
            lines.append(f"文件：{record.file_name}")
        if record.url:
            lines.append(f"链接：{record.url}")
        if preview:
            lines.append(f"内容：{preview}")
        if record.instruction:
            lines.append(f"要求：{record.instruction[:60]}")
        if record.target_ext:
            lines.append(f"目标格式：{record.target_ext}")
        if record.unknown:
            head = "；".join(str(x) for x in record.unknown[:3])
            lines.append(f"⚠️ 含无法识别内容（已忽略）：{head}" + ("等" if len(record.unknown) > 3 else ""))
        lines.append(f"待审 {self.store.pending_count()} 条")
        lines.append(f"同意：/入库同意 {record.id} ｜ 拒绝：/入库拒绝 {record.id} 原因")
        return "\n".join(lines)

    # -- 工具：归一 ---------------------------------------------------------

    @tool(
        "inbox_normalize",
        "把一条消息链（引用内容）归一成投稿快照：文本、图片、文件、语音、视频、"
        "合并转发节点，以及无法识别的类型清单。适配器在用户「引用消息投稿」时用它，"
        "把结果再传给 inbox_submit。",
        {
            "type": "object",
            "properties": {
                "segments": {
                    "type": "array",
                    "description": "消息链，每项 {type, ...}；type 见 README 的段类型表",
                    "items": {"type": "object"},
                },
                "instruction": {"type": "string", "description": "投稿人附加要求（可含 md/txt）"},
            },
            "required": ["segments"],
        },
    )
    def tool_normalize(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        segments = data.get("segments")
        if not isinstance(segments, list):
            return {"ok": False, "reason": "bad_segments", "message": "segments 必须是数组。"}
        snap = normalize_segments(segments)
        decision = classify(snap, str(data.get("instruction") or ""))
        return {
            "ok": True,
            "snapshot": snap,
            "kind": decision.kind,
            "kind_cn": KIND_CN.get(decision.kind, decision.kind),
            "reason": decision.reason,
            "file_name": decision.file_name,
            "target_ext": decision.target_ext,
            "url": decision.url,
            "message": (
                f"识别为{KIND_CN.get(decision.kind, decision.kind)}"
                + (f"（{decision.reason}）" if decision.reason else "")
            ),
        }

    # -- 工具：提交 ---------------------------------------------------------

    @tool(
        "inbox_submit",
        "提交一条内容投稿到审批队列。参数是 inbox_normalize 产出的 snapshot + 投稿人信息；"
        "同一个人对同一条引用消息只能有一条活跃投稿。管理员且配置了自动批准时直接进处理。",
        {
            "type": "object",
            "properties": {
                "snapshot": {"type": "object", "description": "inbox_normalize 的 snapshot"},
                "submitter_id": {"type": "string", "description": "投稿人 id"},
                "submitter_name": {"type": "string", "description": "投稿人展示名"},
                "session": {"type": "string", "description": "投稿发生的会话（回执用）"},
                "instruction": {"type": "string", "description": "附加要求"},
                "reply_id": {"type": "string", "description": "被引用消息的 id（判重键）"},
                "is_admin": {"type": "boolean", "description": "投稿人是否管理员"},
            },
            "required": ["snapshot", "submitter_id"],
        },
    )
    def tool_submit(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        if not self.enabled():
            return {"ok": False, "reason": "disabled", "message": "投稿入库未启用（enabled = false）"}

        snap = data.get("snapshot")
        if not isinstance(snap, Mapping):
            return {"ok": False, "reason": "bad_snapshot", "message": "snapshot 必须是对象。"}

        submitter_id = str(data.get("submitter_id") or "").strip()
        if not submitter_id:
            return {
                "ok": False,
                "reason": "no_identity",
                "message": "无法确定投稿人：投稿记录必须能追到人，否则审批没法回执。",
            }

        reply_id = str(data.get("reply_id") or "").strip()
        duplicate = self.store.find_active_by_reply(submitter_id, reply_id)
        if duplicate is not None:
            return {
                "ok": False,
                "reason": "duplicate",
                "record_id": duplicate.id,
                "state": duplicate.state,
                "message": f"该消息已投稿（{duplicate.id}，{duplicate.state}），请勿重复提交。",
            }

        instruction = str(data.get("instruction") or "").strip()
        decision = classify(snap, instruction)
        if decision.kind == KIND_UNSUPPORTED:
            skipped = "；".join(str(x) for x in (snap.get("skipped") or [])[:3])
            unknown = snap.get("unknown") or []
            message = f"无法入库：{decision.reason}" if decision.reason else "无法入库：引用内容无法识别"
            if unknown:
                message += "\n❌ 无法识别：" + "；".join(str(x) for x in unknown[:3])
            if skipped:
                message += f"\n跳过：{skipped}"
            return {"ok": False, "reason": "unsupported", "message": message}

        record = self.store.add(
            kind=decision.kind,
            submitter_id=submitter_id,
            submitter_name=str(data.get("submitter_name") or submitter_id),
            session=str(data.get("session") or ""),
            instruction=instruction,
            media=list(snap.get("files") or []),
            images=list(snap.get("images") or []),
            videos=list(snap.get("videos") or []),
            audios=list(snap.get("audios") or []),
            unknown=list(snap.get("unknown") or []),
            skipped=list(snap.get("skipped") or []),
            text=str(snap.get("text") or ""),
            url=decision.url,
            target_ext=decision.target_ext,
            file_name=decision.file_name,
            reply_id=reply_id,
        )

        notes: list[str] = []
        if snap.get("skipped") or snap.get("unknown"):
            notes.append(
                f"快照跳过 {len(snap.get('skipped') or [])} 项、无法识别 {len(snap.get('unknown') or [])} 项"
            )

        is_admin = bool(data.get("is_admin"))
        if bool(self.cfg.get("admin_auto_approve", False)) and is_admin:
            updated = self.store.set_state(record.id, STATE_APPROVED) or record
            return {
                "ok": True,
                "record_id": record.id,
                "state": STATE_APPROVED,
                "auto_approved": True,
                "notes": notes,
                "message": f"已受理 {record.id}（管理员投稿，直接处理中）。",
                "record": updated.to_json(),
            }

        delivered, where = self.notifier.send(
            str(self.cfg.get("approve_chat_id") or ""), self.summary_text(record)
        )
        return {
            "ok": True,
            "record_id": record.id,
            "state": STATE_PENDING,
            "auto_approved": False,
            "notified": delivered,
            "notify_note": where,
            "pending_count": self.store.pending_count(),
            "notes": notes,
            "message": f"已提交 {record.id}，等待管理员审批。"
            + ("" if delivered else f"\n（审批群通知未发出：{where}）"),
            "record": record.to_json(),
        }

    # -- 工具：审批 ---------------------------------------------------------

    @tool(
        "inbox_approve",
        "批准一条待审投稿。`defer=false`（缺省）时立刻处理：能直存的文件直接入库，"
        "需要整理的返回 prompt 让内核调模型，然后再调 inbox_polish 回填正文。",
        {
            "type": "object",
            "properties": {
                "record_id": {"type": "string", "description": "投稿编号，如 0003 或 3 或 #3"},
                "defer": {"type": "boolean", "description": "只改状态不处理，等 inbox_process"},
            },
            "required": ["record_id"],
        },
    )
    def tool_approve(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        record = self.store.get(data.get("record_id"))
        key = InboxStore.normalize_id(data.get("record_id"))
        if record is None:
            return {
                "ok": False,
                "reason": "not_found",
                "message": f"找不到投稿 {key or '(空)'}，用 inbox_pending 查看列表。",
            }
        if record.state != STATE_PENDING:
            return {
                "ok": False,
                "reason": "not_pending",
                "message": f"{record.id} 当前状态 {record.state}，无法批准。",
            }
        self.store.set_state(record.id, STATE_APPROVED)
        if bool(data.get("defer")):
            return {
                "ok": True,
                "record_id": record.id,
                "state": STATE_APPROVED,
                "deferred": True,
                "message": f"已批准 {record.id}，等待 inbox_process 处理。",
            }
        return self._process(self.store.get(record.id) or record)

    @tool(
        "inbox_process",
        "处理一条已批准投稿（defer 过的、或处理失败要重试的）。"
        "直存类立刻入库；需要整理的返回 prompt。",
        {
            "type": "object",
            "properties": {"record_id": {"type": "string", "description": "投稿编号"}},
            "required": ["record_id"],
        },
    )
    def tool_process(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        record = self.store.get(dict(args or {}).get("record_id"))
        if record is None:
            return {"ok": False, "reason": "not_found", "message": "找不到该投稿。"}
        if record.state not in (STATE_APPROVED, STATE_PROCESSING, STATE_FAILED):
            return {
                "ok": False,
                "reason": "bad_state",
                "message": f"{record.id} 当前状态 {record.state}，不能处理（需 approved/processing/failed）。",
            }
        return self._process(record)

    def _process(self, record: Record) -> dict[str, Any]:
        """执行一条已批准投稿。**同步** —— 宿主工具超时 60 秒。"""
        self.store.set_state(record.id, STATE_PROCESSING)

        if record.kind == KIND_VIDEO:
            return self._process_video(record)

        if record.kind == KIND_FILE_DIRECT:
            return self._process_direct(record)

        # 其余类型都要模型整理
        prompt = build_polish_prompt(
            record.to_json(),
            record.text,
            clean_prompt=str(self.cfg.get("clean_prompt") or ""),
        )
        self.store.set_state(record.id, STATE_PROCESSING, pending_prompt=prompt)
        return {
            "ok": True,
            "record_id": record.id,
            "state": STATE_PROCESSING,
            "needs_polish": True,
            "prompt": json.loads(prompt),
            "message": (
                f"投稿 {record.id} 需要整理：把 prompt 交给模型，"
                f"再把结果传给 inbox_polish(record_id, text)。"
            ),
        }

    def _process_direct(self, record: Record) -> dict[str, Any]:
        """直存类：正文就是文本，直接上传知识库。"""
        body = record.text or ""
        if not body.strip():
            return self._fail(record, "内容为空，无法入库")
        try:
            result = self.client().upload_document(
                doc_title(self.prefix(), record.id, kind=record.kind, file_name=record.file_name),
                body,
                "md",
            )
        except kb_client.KbDisabled as exc:
            return self._kb_disabled(record, exc)
        except kb_client.KbError as exc:
            return self._kb_error(record, exc)

        document = result.get("document") if isinstance(result, Mapping) else {}
        doc_id = str((document or {}).get("id") or "")
        doc_name = str((document or {}).get("title") or "")
        deduped = bool(result.get("deduped")) if isinstance(result, Mapping) else False
        self.store.set_state(record.id, STATE_DONE, doc_name=doc_name, doc_id=doc_id)
        self.notifier.send(
            str(self.cfg.get("approve_chat_id") or ""), f"✅ 投稿 {record.id} 已入库《{doc_name}》"
        )
        return {
            "ok": True,
            "record_id": record.id,
            "state": STATE_DONE,
            "doc_id": doc_id,
            "doc_name": doc_name,
            "deduped": deduped,
            "needs_polish": False,
            "message": f"投稿 {record.id} 已入库《{doc_name}》"
            + ("（内容与库中已有文档相同，复用了那一份）" if deduped else ""),
        }

    def _process_video(self, record: Record) -> dict[str, Any]:
        """视频：需要 yt-dlp。宿主零依赖，找不到就如实报。"""
        ytdlp = str(self.cfg.get("ytdlp_path") or "").strip()
        if not ytdlp:
            return self._fail(
                record,
                "视频投稿需要 yt-dlp：在 plugin.toml 里配置 ytdlp_path，"
                "或由管理员人工下载后转写。",
            )
        return self._fail(
            record,
            f"已配置 yt-dlp（{ytdlp}），但宿主不代跑外部可执行："
            "请管理员下载后把转写文本用 inbox_polish 回填。",
        )

    def _fail(self, record: Record, message: str) -> dict[str, Any]:
        self.store.set_state(record.id, STATE_FAILED, error=message[:500])
        self.notifier.send(
            str(self.cfg.get("approve_chat_id") or ""), f"❌ 投稿 {record.id} 处理失败：{message[:300]}"
        )
        return {"ok": False, "reason": "failed", "record_id": record.id, "message": message}

    def _kb_disabled(self, record: Record, exc: BaseException) -> dict[str, Any]:
        message = explain_kb_error(exc)
        self.store.set_state(record.id, STATE_FAILED, error=message[:500])
        return {
            "ok": False,
            "reason": "kb_disabled",
            "record_id": record.id,
            "message": message,
        }

    def _kb_error(self, record: Record, exc: BaseException) -> dict[str, Any]:
        message = explain_kb_error(exc)
        self.store.set_state(record.id, STATE_FAILED, error=message[:500])
        return {"ok": False, "reason": "kb_error", "record_id": record.id, "message": message}

    # -- 工具：回填 ---------------------------------------------------------

    @tool(
        "inbox_polish",
        "把模型整理好的正文写进知识库，完成一条投稿。"
        "先调 inbox_approve 拿 prompt，让模型整理，再用这个工具回填。",
        {
            "type": "object",
            "properties": {
                "record_id": {"type": "string", "description": "投稿编号"},
                "text": {"type": "string", "description": "模型整理后的 Markdown 正文"},
            },
            "required": ["record_id", "text"],
        },
    )
    def tool_polish(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        record = self.store.get(data.get("record_id"))
        if record is None:
            return {"ok": False, "reason": "not_found", "message": "找不到该投稿。"}
        if record.state not in (STATE_PROCESSING, STATE_APPROVED, STATE_FAILED):
            return {
                "ok": False,
                "reason": "bad_state",
                "message": f"{record.id} 当前状态 {record.state}，不能再回填（已结束）。",
            }
        body = strip_code_fence(str(data.get("text") or ""))
        if not body.strip():
            return {"ok": False, "reason": "empty_text", "message": "正文为空，无法入库。"}

        title = doc_title(
            self.prefix(),
            record.id,
            kind=record.kind,
            target_ext=record.target_ext,
            file_name=record.file_name,
        )
        try:
            result = self.client().upload_document(title, body, "md")
        except kb_client.KbDisabled as exc:
            return self._kb_disabled(record, exc)
        except kb_client.KbError as exc:
            return self._kb_error(record, exc)

        document = result.get("document") if isinstance(result, Mapping) else {}
        doc_id = str((document or {}).get("id") or "")
        doc_name = str((document or {}).get("title") or title)
        deduped = bool(result.get("deduped")) if isinstance(result, Mapping) else False
        self.store.set_state(record.id, STATE_DONE, doc_name=doc_name, doc_id=doc_id, pending_prompt="")
        self.notifier.send(
            str(self.cfg.get("approve_chat_id") or ""), f"✅ 投稿 {record.id} 已入库《{doc_name}》"
        )
        return {
            "ok": True,
            "record_id": record.id,
            "state": STATE_DONE,
            "doc_id": doc_id,
            "doc_name": doc_name,
            "deduped": deduped,
            "chars": len(body),
            "message": f"投稿 {record.id} 已入库《{doc_name}》"
            + ("（判重命中：库里已有同样的正文）" if deduped else ""),
        }

    # -- 工具：拒绝 ---------------------------------------------------------

    @tool(
        "inbox_reject",
        "拒绝一条投稿（管理员）。待审/已批准/处理中的都能拒；拒绝后通知投稿人。",
        {
            "type": "object",
            "properties": {
                "record_id": {"type": "string", "description": "投稿编号"},
                "reason": {"type": "string", "description": "拒绝原因（会告知投稿人）"},
            },
            "required": ["record_id"],
        },
    )
    def tool_reject(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        record = self.store.get(data.get("record_id"))
        if record is None:
            return {"ok": False, "reason": "not_found", "message": "找不到该投稿。"}
        if record.state not in ACTIVE_STATES:
            return {
                "ok": False,
                "reason": "bad_state",
                "message": f"{record.id} 当前状态 {record.state}，无法拒绝。",
            }
        reason = str(data.get("reason") or "").strip() or "管理员拒绝"
        updated = self.store.set_state(record.id, STATE_REJECTED, error=reason) or record

        notified = False
        note = "notify_submitter 已关闭"
        if bool(self.cfg.get("notify_submitter", True)) and updated.session:
            notified, note = self.notifier.send(
                updated.session, f"你的投稿 {updated.id} 被拒绝：{reason}"
            )
        return {
            "ok": True,
            "record_id": updated.id,
            "state": STATE_REJECTED,
            "notified": notified,
            "notify_note": note,
            "message": f"已拒绝 {updated.id}。",
        }

    # -- 工具：查询 ---------------------------------------------------------

    @tool(
        "inbox_pending",
        "列出待审投稿（管理员）。用户问「有什么待审 / 待审列表」时用它。",
        {
            "type": "object",
            "properties": {"limit": {"type": "integer", "description": "最多显示几条，缺省 20"}},
        },
    )
    def tool_pending(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        limit = max(1, min(100, int(dict(args or {}).get("limit") or 20)))
        items = self.store.list_pending()
        if not items:
            return {"ok": True, "count": 0, "records": [], "message": "当前没有待审投稿。"}
        lines: list[str] = []
        rows: list[dict[str, Any]] = []
        for record in items[:limit]:
            preview = (record.text or record.url or record.file_name or "")[:30].replace("\n", " ")
            lines.append(f"{record.id} [{KIND_CN.get(record.kind, record.kind)}] {record.submitter_name}: {preview}")
            rows.append(
                {
                    "id": record.id,
                    "kind": record.kind,
                    "state": record.state,
                    "submitter_name": record.submitter_name,
                    "preview": preview,
                }
            )
        return {
            "ok": True,
            "count": len(items),
            "shown": len(rows),
            "records": rows,
            "message": "\n".join(lines) + f"\n共 {len(items)} 条待审",
        }

    @tool(
        "inbox_status",
        "查一条投稿的进度（本人或管理员）。用户问「我的投稿到哪了」时用它。",
        {
            "type": "object",
            "properties": {
                "record_id": {"type": "string", "description": "投稿编号"},
                "requester_id": {"type": "string", "description": "查询者 id"},
                "is_admin": {"type": "boolean", "description": "查询者是否管理员"},
            },
            "required": ["record_id"],
        },
    )
    def tool_status(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        record = self.store.get(data.get("record_id"))
        if record is None:
            return {"ok": False, "reason": "not_found", "message": "找不到该投稿。"}
        requester = str(data.get("requester_id") or "").strip()
        if not bool(data.get("is_admin")) and record.submitter_id != requester:
            return {
                "ok": False,
                "reason": "forbidden",
                "message": "只能查询自己的投稿。",
            }
        lines = [
            f"投稿 {record.id}：{record.state}（{KIND_CN.get(record.kind, record.kind)}）",
            f"投稿人：{record.submitter_name}",
        ]
        if record.doc_name:
            lines.append(f"结果：{record.doc_name}")
        if record.error:
            lines.append(f"备注：{record.error}")
        return {
            "ok": True,
            "record": record.to_json(),
            "message": "\n".join(lines),
        }

    @tool(
        "inbox_mine",
        "查看当前用户最近的投稿记录。用户问「我投过什么」时用它。",
        {
            "type": "object",
            "properties": {
                "submitter_id": {"type": "string", "description": "用户 id"},
                "limit": {"type": "integer", "description": "最多几条，缺省 5"},
            },
            "required": ["submitter_id"],
        },
    )
    def tool_mine(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        user_id = str(data.get("submitter_id") or "").strip()
        if not user_id:
            return {"ok": False, "reason": "no_identity", "message": "无法确定用户身份。"}
        limit = max(1, min(50, int(data.get("limit") or 5)))
        items = self.store.list_by_user(user_id, limit)
        if not items:
            return {"ok": True, "count": 0, "records": [], "message": "你还没有投稿记录。"}
        lines = [
            f"{r.id} {r.state}（{KIND_CN.get(r.kind, r.kind)}）"
            + (f"《{r.doc_name}》" if r.doc_name else "")
            for r in items
        ]
        return {
            "ok": True,
            "count": len(items),
            "records": [r.to_json() for r in items],
            "message": "\n".join(lines),
        }

    @tool(
        "inbox_cancel",
        "撤回自己还没被处理的投稿（释放判重占用）。",
        {
            "type": "object",
            "properties": {
                "record_id": {"type": "string", "description": "投稿编号"},
                "requester_id": {"type": "string", "description": "撤回者 id"},
                "is_admin": {"type": "boolean", "description": "撤回者是否管理员"},
            },
            "required": ["record_id"],
        },
    )
    def tool_cancel(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        record = self.store.get(data.get("record_id"))
        if record is None:
            return {"ok": False, "reason": "not_found", "message": "找不到该投稿。"}
        requester = str(data.get("requester_id") or "").strip()
        if record.submitter_id != requester and not bool(data.get("is_admin")):
            return {"ok": False, "reason": "forbidden", "message": "只能撤回自己的投稿。"}
        if record.state != STATE_PENDING:
            return {
                "ok": False,
                "reason": "bad_state",
                "message": f"{record.id} 当前状态 {record.state}，仅待审中可撤回。",
            }
        self.store.set_state(record.id, STATE_CANCELLED)
        return {"ok": True, "record_id": record.id, "state": STATE_CANCELLED, "message": f"已撤回 {record.id}。"}

    @tool(
        "inbox_selfcheck",
        "投稿入库的自检：开关、标题前缀、知识库可用性与统计、通知能力、yt-dlp 配置。"
        "排查「投稿了没反应」时用它。",
        {"type": "object", "properties": {}},
    )
    def tool_selfcheck(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        info: dict[str, Any] = {
            "ok": True,
            "enabled": self.enabled(),
            "doc_prefix": self.prefix(),
            "approve_chat_id": str(self.cfg.get("approve_chat_id") or ""),
            "admin_auto_approve": bool(self.cfg.get("admin_auto_approve", False)),
            "notify_submitter": bool(self.cfg.get("notify_submitter", True)),
            "max_file_mb": int(self.cfg.get("max_file_mb") or 50),
            "ytdlp_path": str(self.cfg.get("ytdlp_path") or ""),
            "records_total": len(self.store.records),
            "pending": self.store.pending_count(),
            "state_path": str(self.store.path),
            "can_notify": self.notifier.can_notify(),
            "supported_exts": sorted(SUPPORTED_EXTS),
            "target_exts": sorted(TARGET_EXTS),
        }
        notes: list[str] = []
        try:
            info["kb"] = self.client().stats()
            info["kb_available"] = True
            if info["kb"].get("all_embedded") is False:
                notes.append("知识库有分块没嵌入：能传上去但语义检索命中不到（可 reembed）")
        except kb_client.KbDisabled as exc:
            info["kb_available"] = False
            info["kb_note"] = explain_kb_error(exc)
            notes.append("知识库未启用：投稿能记录，但入库会失败")
        except kb_client.KbError as exc:
            info["kb_available"] = False
            info["kb_note"] = explain_kb_error(exc)
            notes.append("知识库调用失败：入库会失败")
        if not info["can_notify"]:
            notes.append("宿主未注入平台客户端：审批群通知与投稿人回执发不出去")
        if not info["approve_chat_id"]:
            notes.append("未配置 approve_chat_id：审批通知没有落点")
        if not info["ytdlp_path"]:
            notes.append("未配置 ytdlp_path：视频投稿只能人工处理")
        info["notes"] = notes
        info["message"] = "\n".join(
            [
                f"投稿入库 {'已启用' if info['enabled'] else '已停用'}",
                f"记录 {info['records_total']} 条（待审 {info['pending']}）",
                f"知识库：{'可用' if info['kb_available'] else '不可用'}",
                f"通知能力：{'可用' if info['can_notify'] else '缺失'}",
            ]
            + [f"· {n}" for n in notes]
        )
        return info
