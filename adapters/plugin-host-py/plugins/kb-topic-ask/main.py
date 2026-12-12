"""新对话时提示「你有这些话题记录」+ `recall_topic_memory` 工具
（由 `astrbot_plugin_kb_topic_ask` 2.0.0 移植，500 行）。

# 原插件解决什么问题

用户隔了很久又来聊天，机器人在知识库里可能有他过去的**话题记录**
（由 `chat_memory_kb` 每日归档）。原插件在**新对话**开场时做两件事：

1. 往 system prompt 里追加一段**轻量提示**：只列「日期 + 标题」，
   不含正文，并告诉模型「相关就调 `recall_topic_memory` 拿正文，无关就忽略」。
2. 提供 `recall_topic_memory(keyword)` 工具，按关键词匹配**该用户的**文档名，
   返回命中文档正文。

关键设计：**不问用户「要不要参考」**。上一版会回「是/否」，用户烦；
这一版让模型自己判断 —— 提示里明写「无关则忽略，不要向用户提及本提示」。

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| `event.get_extra("activated_handlers")` 遍历过滤器类名 | 判「这条消息是不是命令触发的 LLM 请求」只能反查处理器对象上的 `CommandFilter` / `CommandGroupFilter` |
| `kb.list_documents(offset, limit, search)` | 与 `chat_memory_kb` 同一个坑：默认 `limit=100` 静默截断，要翻 10 页 × 200 |
| `kb.get_chunks_by_doc_id(doc_id, limit=50)` | 「取文档正文」只能拼分块 |
| `doc.created_at.timestamp()` | 「新→旧」排序要读文档的创建时间 |
| `sp`（会话级状态）+ 自己的 `state.json` | 「距上次互动多久」要持久化 |
| `_docs_cache` 300 秒 TTL + 64 条上限 | 每次新对话都全量列一遍知识库太贵 |
| `@filter.llm_tool` | 工具注册 |

`_has_command_handler()` 那段最典型：插件**拿不到**「这条消息命中了哪些命令」
这个事实，只能遍历被激活的处理器、再看它们的 `event_filters` 里有没有
命令过滤器 —— **而且要比类名字符串**，因为过滤器类的 import 路径不稳定。

# 在 Jarvis 里换成什么做法

| 原实现 | Jarvis | 差异 |
|---|---|---|
| `activated_handlers` 反查命令过滤器 | 文本判据：以指令前缀开头 → 视为命令触发的请求 | 与 `cmd-guard` 同一口径；**近似但方向一致**（见「缺什么 1」） |
| `event.unified_msg_origin` + `sender_id` 组键 | `ident.session_id` + `ident.sender_id` | 协议 v4 的 `ident` 原生给这两个 |
| `event.get_sender_name()` | `ident` 里**没有** sender_name | 见「缺什么 2」 |
| `kb.get_kb_by_name`（多库） | 单库，`kb_name` 删掉 | `/v1/kb/*` 只有一个库 |
| 翻页 `list_documents` | 一次给全部 | 不分页 |
| `get_chunks_by_doc_id` 拼正文 | `search(doc_id=...)` 拿片段 | 语义不同（见「缺什么 3」） |
| `req.system_prompt += hint` | `Modified(payload={"system_append": hint})` | 原生支持 |
| `_docs_cache` 300 秒 TTL | 同左，注入 `clock` | 测试不 sleep |
| `/话题记录`、`/话题开关` | 两个工具 | 内核 v3 只有 `ToolCall` |

## 完整保留的纯逻辑（原 `core/gate.py` 全部）

| 函数 | 作用 |
|---|---|
| `safe_name` | 与 `chat_memory_kb.safe_name` **逐字一致**（同一个正则、同一个默认截断 20） |
| `match_user_docs` | 按命名约定找某人的文档：档案精确匹配 + 其它按子串；名字短于 `min_name_len` 时关掉子串匹配（防单字名误伤） |
| `build_hint_lines` | 档案排最前 + 其余按名倒序（名里有日期前缀，倒序即新→旧）+ 上限 |
| `build_hint_block` | 拼提示块，**只列日期+标题，不含正文** |
| `build_inject_block` | 工具返回值：`[(doc_name, text)]` 按总长截断，剩余不足 80 字就停 |
| `extract_latest_day` | 从 `yyyymmdd_` 前缀取最新日期 |
| `_title_from_doc_name` / `_date_from_doc_name` | 从文档名反解标题与日期 |
| `parse_keywords` / `match_decision` | `/话题开关` 的应答词解析（整句精确匹配，不劫持长句） |
| `GateState` | `last_active` 持久化 + 31 天陈旧条目清理 + `is_new_conversation` |

「新对话」判定 `is_new_conversation(prev, now, idle_seconds)` 是核心：
`prev <= 0 or (now - prev) >= idle_seconds`。**每条消息都要 `note_activity`**，
否则「上次活动时间」永远停在第一次。

# 状态

`partial`：

- **文档名匹配、提示块、注入块、新对话判定、缓存、关键词解析** —— complete
- **注入** —— `system_append` 原生支持，complete
- **取文档正文** —— 降级为检索片段（知识库没有取全文 API）
- **拿不到用户名** —— `ident` 里没有 `sender_name`，退用 `sender_id`
  （见「缺什么 2」）

# ⚠️ 缺什么（三条）

## 1. 「命令触发的请求」只能按文本近似

原实现遍历 `activated_handlers`，看有没有 `CommandFilter` / `CommandGroupFilter`。
Jarvis 的 payload 不带这个信息，所以退成「文本以指令前缀开头」。

差别：`@机器人 /话题记录` 这种「艾特 + 指令」在 AstrBot 里能被
`activated_handlers` 认出来，这里认不出（文本以 `@` 开头）。方向是
**多注入一次提示**（而不是少注入），影响可控 —— 提示里明写「无关则忽略」。

`topic_status` 的 `command_gate_supported=false` 如实报。

## 2. `ident` 里没有用户名

协议 v4 的 `ident` 只有 `sender_id` / `group_id` / `session_id` / `platform`。
原插件用 `event.get_sender_name()` 拿展示名（`张三`），而文档名是按**展示名**
建的（`20261212_用户_张三.md`）。

降级：优先用工具参数里显式传的 `user_name`；没有就用 `sender_id`。
**用 id 去匹配「张三」必然失败** —— 所以「按用户召回」在只给 id 时是空的。

这是协议缺口，不是本插件的设计选择：`topic_status` 的
`user_name_available` 会报 `false`，`hint` 也就不出现。要修只能让适配器
在 payload 里带上名字（或由内核在 `ident` 加 `sender_name`）。

## 3. 知识库没有「取文档全文」的 API

`GET /v1/kb/documents/{id}` 只给前 5 块预览。原实现靠
`get_chunks_by_doc_id(limit=50)` 拼正文；这里只能用 `search(doc_id=..., query=...)`
拿命中片段。

后果：`recall_topic_memory` 返回的正文是**检索片段**而不是全文。
`tool_max_chars` 仍然生效（按片段累计截断）。`topic_status` 的
`full_doc_read_supported=false` 与工具返回的 `partial=true` 如实报。
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

_PLUGIN_DIR = Path(__file__).resolve().parent
_SHARED = _PLUGIN_DIR.parent / "_shared"
for _p in (str(_PLUGIN_DIR), str(_SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import kb_client  # noqa: E402
import plugin_config  # noqa: E402
from plugin_api import Continue, Modified, hook, plugin, tool  # noqa: E402

PLUGIN_ID = "kb-topic-ask"
VERSION = "2.0.0"
_MAIN_FILE = __file__

#: 长期档案的后缀。与 `chat_memory_kb` 逐字一致。
PROFILE_SUFFIX = "_记忆档案"
PROFILE_SUFFIX_MD = f"{PROFILE_SUFFIX}.md"

#: 日期前缀：`yyyymmdd_`。**必须在最前** —— 用 `^` 锚定。
_DATE_PREFIX = re.compile(r"^(\d{8})_")

#: 话题文档名：`{yyyymmdd}_话题_{标题}_{用户1_用户2}.md`。
_TOPIC_NAME = re.compile(r"^\d{8}_话题_(.+?)(?:_(.+))?$")

#: 日总结 / 其它：`{yyyymmdd}_{什么}_{...}`。
_OTHER_NAME = re.compile(r"^\d{8}_(.+?)_(?:日总结|.+)$")

#: 与 `chat_memory_kb.safe_name` 逐字一致（同一个正则）。
_SAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t ]+')

#: 指令前缀（与 `cmd-guard` / `bot-guard` 同一口径）。
COMMAND_PREFIXES: tuple[str, ...] = ("/", "!", "#", "／", "！", "＃")

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "hint_enabled": True,
    "tool_enabled": True,
    "idle_minutes": 60,
    "hint_max_items": 5,
    "min_name_len": 2,
    "tool_max_chars": 3000,
    "cache_ttl_seconds": 300,
    "cache_max_entries": 64,
    "yes_keywords": "开,启用,1,y,yes,on",
    "no_keywords": "关,关闭,0,n,no,off",
    "prefer_user_name_arg": True,
    "state_path": "var/state.json",
    "kb_base_url": kb_client.DEFAULT_BASE_URL,
    "kb_api_key": "",
    "request_timeout": 15.0,
}


def _log(message: str, enabled: bool = True) -> None:
    if enabled:
        sys.stderr.write(f"[{PLUGIN_ID}] {message}\n")
        sys.stderr.flush()


# ---------------------------------------------------------------------------
# 命名（与 chat_memory_kb 的契约）
# ---------------------------------------------------------------------------


def safe_name(text: Any, max_len: int = 20) -> str:
    """与 `chat_memory_kb.safe_name` **完全一致**。

    改任何一个字符（正则、`strip("._ ")`、默认 20）都会让「按名字找文档」
    失配 —— 表现为「有记录但召不回」，而且查起来极难：两边代码各自都对，
    只是不匹配。
    """
    cleaned = _SAFE_NAME_RE.sub("_", str(text or "")).strip("._ ")
    return (cleaned or "未知")[:max_len]


def match_user_docs(
    doc_names: Sequence[str],
    uname: str,
    min_name_len: int = 2,
) -> tuple[str | None, list[str]]:
    """找出属于某用户的文档名。返回 ``(档案名 | None, 其它文档名列表)``。

    两条判据分开：

    - **档案**：`f"{uname}_记忆档案.md"` **精确匹配**。档案一定带全名，
      精确匹配就不会误伤。
    - **其它**（话题 / 日总结 / 用户当天）：**子串匹配**。话题文档名里
      参与用户是拼接的（`_张三_李四`），只能靠子串。

    `min_name_len` 是防误伤的闸：名字短于它时**关掉子串匹配** ——
    单字名（`张`）会把所有文档都匹上，那比召回不到更糟。
    """
    if not uname:
        return None, []
    want = f"{uname}{PROFILE_SUFFIX_MD}"
    exact_only = len(uname) < max(1, int(min_name_len))
    profile: str | None = None
    others: list[str] = []
    for name in doc_names:
        text = str(name or "")
        if not text:
            continue
        if text == want:
            profile = text
        elif not exact_only and uname in text:
            others.append(text)
    return profile, others


def extract_latest_day(doc_names: Iterable[str]) -> str:
    """从 `yyyymmdd_` 前缀取最新日期，格式化成 `yyyy-mm-dd`；没有则空串。"""
    days: list[str] = []
    for name in doc_names or ():
        match = _DATE_PREFIX.match(str(name or ""))
        if match:
            days.append(match.group(1))
    if not days:
        return ""
    latest = max(days)
    return f"{latest[:4]}-{latest[4:6]}-{latest[6:]}"


def date_from_doc_name(doc_name: str) -> str:
    """从文档名前缀取 `mm-dd`；无日期前缀返回空串。"""
    match = _DATE_PREFIX.match(str(doc_name or ""))
    if not match:
        return ""
    stamp = match.group(1)
    return f"{stamp[4:6]}-{stamp[6:]}"


def title_from_doc_name(doc_name: str) -> str:
    """从话题文档名里提标题；非话题文档回退到「去日期前缀去后缀」。

    两个正则都从原实现搬过来，顺序也不能换：先试话题形态（它有可选的
    参与用户尾巴），再试通用形态。
    """
    name = str(doc_name or "").removesuffix(".md")
    match = _TOPIC_NAME.match(name)
    if match:
        return match.group(1)
    match = _OTHER_NAME.match(name)
    if match:
        return match.group(1)
    return name


# ---------------------------------------------------------------------------
# 提示块
# ---------------------------------------------------------------------------


def build_hint_lines(doc_names: Sequence[str], max_items: int) -> list[str]:
    """把文档名格式化成「日期 标题」短行。

    排序是刻意的：**档案排最前**（它是「这个人是谁」的总览），其余按
    文档名**倒序**（名以 `yyyymmdd_` 开头，倒序就是新→旧）。
    """
    if not doc_names:
        return []
    names = [str(n) for n in doc_names if str(n or "")]
    profile_first = [n for n in names if n.endswith(PROFILE_SUFFIX_MD)]
    others = sorted(
        (n for n in names if not n.endswith(PROFILE_SUFFIX_MD)),
        reverse=True,
    )
    ordered = profile_first + others
    lines: list[str] = []
    for name in ordered[: max(1, int(max_items))]:
        date = date_from_doc_name(name)
        title = title_from_doc_name(name)
        prefix = f"{date} " if date else ""
        lines.append(f"{prefix}{title}")
    return lines


def build_hint_block(name: str, doc_names: Sequence[str], max_items: int = 5) -> str:
    """拼注入 system prompt 的轻量提示块。**只列日期+标题，不含正文。**

    为什么不含正文：正文可能几千字，塞进每次请求的 system prompt 会让
    每一轮都贵 10 倍。提示的作用是「告诉模型有哪些东西可查」，
    真正要正文时它自己调工具。
    """
    lines = build_hint_lines(doc_names, max_items)
    if not lines:
        return ""
    header = (
        f"【话题记录 · 可用清单】用户「{name}」的知识库中有以下话题记录，"
        "若与当前对话相关，可调用 recall_topic_memory 工具（传入关键词或日期）"
        "获取具体内容；无关则忽略，不要向用户提及本提示：\n"
    )
    return header + "\n".join(f"- {line}" for line in lines)


def build_inject_block(name: str, entries: Sequence[tuple[str, str]], max_total_chars: int = 3000) -> str:
    """把 `[(doc_name, text)]` 拼成工具返回值。

    截断策略（原实现）：按总长累加，剩余不足 80 字就停 —— 留一个 `< 80`
    的残块给模型没有意义，反而会诱导它编造。
    """
    if not entries:
        return ""
    lines = [f"【话题记录 · {name}】以下是命中的话题记录内容："]
    used = 0
    rendered = 0
    for doc_name, text in entries:
        body = str(text or "").strip()
        if not body:
            continue
        block = f"【{doc_name}】\n{body}"
        if used + len(block) > max_total_chars:
            remain = max_total_chars - used
            if remain < 80:
                break
            block = block[:remain] + "…"
        lines.append(block)
        used += len(block)
        rendered += 1
        if used >= max_total_chars:
            break
    if rendered == 0:
        # 全是空正文：一块都没拼出来时不返回「空壳」——
        # 「【话题记录】…【话题记录结束】」中间什么都没有，会让模型以为有内容。
        return ""
    lines.append("【话题记录结束】")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 关键词与应答词
# ---------------------------------------------------------------------------


def parse_keywords(raw: Any) -> list[str]:
    """把 list 或「逗号/换行/顿号分隔的文本」解析成小写关键词，保序去重。"""
    if isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
    else:
        items = re.split(r"[\n,，、;；|]+", str(raw or ""))
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = item.strip().lower()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def match_decision(text: Any, yes_kw: Sequence[str], no_kw: Sequence[str]) -> str | None:
    """应答判定。返回 `'yes'` / `'no'` / `None`。

    **整句精确匹配**（去首尾空白、忽略大小写）—— 不这样会把
    「关了吧，今天不聊这个」这种长句误判成「关」。
    """
    marker = str(text or "").strip().lower()
    if not marker:
        return None
    if marker in set(yes_kw):
        return "yes"
    if marker in set(no_kw):
        return "no"
    return None


# ---------------------------------------------------------------------------
# 新对话判定
# ---------------------------------------------------------------------------


def is_new_conversation(prev: float, now: float, idle_seconds: float) -> bool:
    """距上次活动超过 `idle_seconds` 就是新对话。从未活动过（`prev <= 0`）也算。"""
    if prev <= 0:
        return True
    return (now - prev) >= float(idle_seconds)


def is_command_text(text: str, prefixes: Iterable[str] = COMMAND_PREFIXES) -> bool:
    """文本是不是「命令触发的请求」。

    原实现靠 `activated_handlers` 反查命令过滤器。降级成文本判据 ——
    与 `cmd-guard` 同一口径，`/话题记录` 这类能认出来。
    """
    raw = str(text or "").strip()
    return any(raw.startswith(p) for p in prefixes)


class GateState:
    """``{last_active: {key: ts}}``，原子写，31 天陈旧条目清理。

    ``clock`` 必须与写入侧**同一个时间轴**：清理判据是「31 天前的条目」，
    如果用真实时间判、而写入用的是注入时钟，两边一错位就会把刚写进去的条目
    当成古董清掉 —— 症状是「每次都被判成新对话」，而日志里一切正常。
    """

    #: 陈旧阈值（秒）：31 天。
    STALE_SECONDS = 31 * 86400

    def __init__(self, path: Path, *, clock: Any = None) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self.last_active: dict[str, float] = {}
        self.load_error = ""
        self.clock = clock or time.time

    def load(self) -> "GateState":
        with self._lock:
            if not self.path.is_file():
                return self
            try:
                raw = json.loads(self.path.read_bytes().decode("utf-8"))
            except (OSError, ValueError) as exc:
                self.load_error = f"状态读不出来（按空状态处理）：{exc}"
                return self
            if not isinstance(raw, dict):
                self.load_error = "状态结构异常（期望对象）"
                return self
            entries = raw.get("last_active")
            if isinstance(entries, dict):
                cleaned: dict[str, float] = {}
                for key, value in entries.items():
                    try:
                        cleaned[str(key)] = float(value)
                    except (TypeError, ValueError):
                        continue
                self.last_active = cleaned
            return self

    def save(self) -> None:
        with self._lock:
            self._prune_locked()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_bytes(
                json.dumps({"last_active": self.last_active}, ensure_ascii=False, sort_keys=True).encode(
                    "utf-8"
                )
            )
            tmp.replace(self.path)

    def _prune_locked(self) -> None:
        cutoff = self.clock() - self.STALE_SECONDS
        stale = [k for k, v in self.last_active.items() if float(v) < cutoff]
        for key in stale:
            self.last_active.pop(key, None)

    @staticmethod
    def key(session_id: str, user_id: str) -> str:
        """状态键。**会话 + 用户**两段都要 —— 同一个人在不同会话里是
        两段独立对话，「新对话」也该各自判。"""
        return f"{session_id}|{user_id}"

    def note_activity(self, key: str, now: float) -> float:
        """记一次活动，返回**之前**的时间（0 表示从未活动）。"""
        with self._lock:
            prev = float(self.last_active.get(key, 0.0))
            self.last_active[key] = float(now)
        return prev


# ---------------------------------------------------------------------------
# 缓存
# ---------------------------------------------------------------------------


class DocCache:
    """文档名列表的短 TTL 缓存。

    为什么需要：每次「新对话」都全量列一遍知识库太贵（文档多了以后一次
    几 MB）。300 秒 TTL 足够新，又不会把请求打爆。

    淘汰策略是「按时间最旧的一个」—— 原实现同。不做 LRU 是因为命中率本来
    就很低（每个用户每 300 秒最多一次）。
    """

    def __init__(self, *, ttl: float = 300.0, max_entries: int = 64, clock: Any = None) -> None:
        self.ttl = float(ttl)
        self.max_entries = max(1, int(max_entries))
        self._clock = clock or time.time
        self._data: dict[str, tuple[float, str, list[str]]] = {}
        self._lock = threading.Lock()

    def get(self, key: str, uname: str) -> list[str] | None:
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            stamp, cached_name, names = entry
            if cached_name != uname:
                return None
            if self._clock() - stamp >= self.ttl:
                self._data.pop(key, None)
                return None
            return list(names)

    def put(self, key: str, uname: str, names: Sequence[str]) -> None:
        with self._lock:
            self._data[key] = (self._clock(), uname, [str(n) for n in names])
            overflow = len(self._data) - self.max_entries
            if overflow > 0:
                oldest = sorted(self._data, key=lambda k: self._data[k][0])[:overflow]
                for key_old in oldest:
                    self._data.pop(key_old, None)

    def drop(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="新对话时向模型提示该用户可用的话题记录，并提供 recall_topic_memory 工具"
    "（匹配与提示 complete，取正文降级为检索片段，用户名需适配器提供）",
    capabilities=["hooks", "tools"],
)
class KbTopicAskPlugin:
    """一个钩子（注入清单）+ 四个工具。"""

    def __init__(self) -> None:
        self.cfg = plugin_config.load_config(
            PLUGIN_ID,
            DEFAULTS,
            manifest_path=plugin_config.default_manifest_path(_MAIN_FILE),
        )
        state_path = Path(str(self.cfg.get("state_path") or "var/state.json"))
        if not state_path.is_absolute():
            state_path = _PLUGIN_DIR / state_path
        self.clock = time.time
        self.state = GateState(state_path, clock=lambda: self.clock()).load()
        self.cache = DocCache(
            ttl=float(self.cfg.get("cache_ttl_seconds") or 300),
            max_entries=int(self.cfg.get("cache_max_entries") or 64),
            clock=lambda: self.clock(),
        )
        self.yes_kw = parse_keywords(self.cfg.get("yes_keywords"))
        self.no_kw = parse_keywords(self.cfg.get("no_keywords"))

    # -- 配置 ---------------------------------------------------------------

    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled", True))

    def hint_enabled(self) -> bool:
        return bool(self.cfg.get("hint_enabled", True))

    def tool_enabled(self) -> bool:
        return bool(self.cfg.get("tool_enabled", True))

    def idle_seconds(self) -> float:
        return max(1, int(self.cfg.get("idle_minutes") or 60)) * 60

    def tool_max_chars(self) -> int:
        return max(100, int(self.cfg.get("tool_max_chars") or 3000))

    def client(self) -> kb_client.KbClient:
        return kb_client.KbClient(
            str(self.cfg.get("kb_base_url") or kb_client.DEFAULT_BASE_URL),
            api_key=str(self.cfg.get("kb_api_key") or ""),
            timeout=float(self.cfg.get("request_timeout") or 15.0),
        )

    # -- 身份 ---------------------------------------------------------------

    @staticmethod
    def identity(payload: Any, data: Mapping[str, Any] | None = None) -> dict[str, str]:
        """取 `(session_id, sender_id, user_name)`。

        `user_name` 优先用显式参数 —— 协议 v4 的 `ident` **没有** sender_name，
        而文档名是按展示名建的。拿不到名字就只能用 id，那样子串匹配必然失败
        （所以 `topic_status` 会报 `user_name_available=false`）。
        """
        out = {"session_id": "", "sender_id": "", "user_name": "", "source": "none"}
        if isinstance(payload, Mapping):
            raw = payload.get("ident")
            if isinstance(raw, Mapping):
                out["session_id"] = str(raw.get("session_id") or "").strip()
                out["sender_id"] = str(raw.get("sender_id") or "").strip()
        if data:
            explicit_session = str(data.get("session_id") or "").strip()
            explicit_sender = str(data.get("sender_id") or "").strip()
            explicit_name = str(data.get("user_name") or "").strip()
            if explicit_session:
                out["session_id"] = explicit_session
            if explicit_sender:
                out["sender_id"] = explicit_sender
            if explicit_name:
                out["user_name"] = explicit_name
                out["source"] = "arg"
        if not out["user_name"]:
            out["user_name"] = safe_name(out["sender_id"], 20) if out["sender_id"] else ""
            if out["user_name"]:
                out["source"] = "sender_id"
        return out

    # -- 知识库 -------------------------------------------------------------

    def list_doc_names(self) -> list[str]:
        """列出知识库里的全部文档标题。**一次给全，不分页**。"""
        return sorted(
            str(d.get("title") or "")
            for d in self.client().list_documents()
            if str(d.get("title") or "").strip()
        )

    def user_doc_names(self, key: str, uname: str) -> list[str]:
        """某用户的可用文档名（档案在前）。带缓存。

        KB 不可用返回 `[]` —— 不抛：调用方（钩子）需要「拿不到就当没有」，
        而不是把一轮对话搞崩。
        """
        cached = self.cache.get(key, uname)
        if cached is not None:
            return cached
        if not uname:
            return []
        try:
            names = self.list_doc_names()
        except kb_client.KbError:
            return []
        profile, others = match_user_docs(names, uname, int(self.cfg.get("min_name_len") or 2))
        result = ([profile] if profile else []) + others
        self.cache.put(key, uname, result)
        return result

    def doc_text(self, doc_id: str, title: str, max_chars: int) -> str:
        """尽力取一份文档的正文。

        **这是本插件最大的降级点**：知识库没有「取全文」的 API
        （`GET /v1/kb/documents/{id}` 只给前 5 块预览）。所以：
        用 `search(doc_id=..., query=<标题词>)` 拿命中片段，拼起来。

        拿不到时返回空串 —— 调用方要能区分「没这段」与「取不到」。
        """
        if not doc_id:
            return ""
        keyword = title.rsplit(".", 1)[0].replace("_", " ").strip()
        if not keyword:
            return ""
        try:
            hits = self.client().search(keyword, top_k=20, doc_id=doc_id)
        except kb_client.KbError:
            return ""
        buf: list[str] = []
        total = 0
        for hit in hits:
            body = str(hit.get("text") or "")
            buf.append(body)
            total += len(body)
            if total >= max_chars:
                break
        return "\n".join(buf)[:max_chars]

    # -- 钩子 ---------------------------------------------------------------

    @hook("on_llm_request", priority=40)
    def gate(self, ctx: Any) -> Any:
        """新对话开场：把「可用记录清单」追加进 system prompt。

        **每一条请求都要 `note_activity`**，不管最后注不注入 —— 否则
        「上次活动时间」永远停在第一次，每次都会被判成新对话。
        """
        payload = getattr(ctx, "payload", None)
        if not isinstance(payload, Mapping):
            return Continue()
        if not self.enabled() or not self.hint_enabled():
            return Continue()

        ident = self.identity(payload)
        uname = ident["user_name"]
        if not uname:
            return Continue()

        key = GateState.key(ident["session_id"] or "_", ident["sender_id"] or uname)
        now = self.clock()
        prev = self.state.note_activity(key, now)
        try:
            self.state.save()
        except OSError:
            pass
        if not is_new_conversation(prev, now, self.idle_seconds()):
            return Continue()

        text = str(payload.get("user_text") or "")
        if not text:
            messages = payload.get("messages")
            if isinstance(messages, list):
                for message in reversed(messages):
                    if isinstance(message, Mapping) and message.get("role") == "user":
                        text = str(message.get("content") or "")
                        break
        if is_command_text(text):
            return Continue()

        # 新对话清缓存：要拿最新记录
        self.cache.drop(key)
        doc_names = self.user_doc_names(key, uname)
        if not doc_names:
            return Continue()

        hint = build_hint_block(uname, doc_names, int(self.cfg.get("hint_max_items") or 5))
        if not hint:
            return Continue()
        return Modified(payload={"system_append": hint})

    # -- 工具：召回 ---------------------------------------------------------

    @tool(
        "recall_topic_memory",
        "按关键词或日期召回当前用户在知识库里的话题记录正文。"
        "只在 system prompt 里出现「话题记录 · 可用清单」时才该调用。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "关键词或日期（如「原神」「10-28」）"},
                "session_id": {"type": "string", "description": "会话 id（缺省从上下文取）"},
                "sender_id": {"type": "string", "description": "用户 id（缺省从上下文取）"},
                "user_name": {"type": "string", "description": "用户展示名（文档名按它建）"},
            },
            "required": ["keyword"],
        },
    )
    def tool_recall(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        if not self.enabled() or not self.tool_enabled():
            return {"ok": False, "reason": "disabled", "message": "话题记录召回当前不可用。"}

        ident = self.identity({}, data)
        uname = ident["user_name"]
        if not uname:
            return {"ok": False, "reason": "no_identity", "message": "无法识别当前用户。"}

        keyword = str(data.get("keyword") or "").strip()
        if not keyword:
            return {"ok": False, "reason": "bad_keyword", "message": "请提供关键词或日期。"}

        key = GateState.key(ident["session_id"] or "_", ident["sender_id"] or uname)
        try:
            documents = self.client().list_documents()
        except kb_client.KbDisabled as exc:
            return {"ok": False, "reason": "kb_disabled", "message": explain_kb_error(exc)}
        except kb_client.KbError as exc:
            return {"ok": False, "reason": "kb_error", "message": explain_kb_error(exc)}

        by_title: dict[str, str] = {}
        for doc in documents:
            title = str(doc.get("title") or "")
            if title:
                by_title[title] = str(doc.get("id") or "")

        profile, others = match_user_docs(
            list(by_title), uname, int(self.cfg.get("min_name_len") or 2)
        )
        candidates = ([profile] if profile else []) + others
        matched = [n for n in candidates if keyword in n]
        if not matched:
            return {
                "ok": True,
                "count": 0,
                "entries": [],
                "message": f"没有找到与「{keyword}」相关的话题记录。",
            }

        max_chars = self.tool_max_chars()
        entries: list[tuple[str, str]] = []
        for name in matched[:5]:
            text = self.doc_text(by_title.get(name, ""), name, max_chars)
            if text:
                entries.append((name, text))
        if not entries:
            return {
                "ok": True,
                "count": len(matched),
                "entries": [],
                "partial": True,
                "message": f"匹配到 {len(matched)} 份记录，但取不到正文（知识库没有取全文 API）。",
            }

        block = build_inject_block(uname, entries, max_chars)
        return {
            "ok": True,
            "count": len(matched),
            "returned": len(entries),
            "partial": True,
            "entries": [{"title": n, "chars": len(t)} for n, t in entries],
            "block": block,
            "message": block or "话题记录内容为空。",
            "_key": key,
        }

    # -- 工具：清单 ---------------------------------------------------------

    @tool(
        "topic_list",
        "查看当前用户在知识库里的话题记录清单（长期档案 + 话题/日总结，新→旧）。"
        "用户问「你有哪些关于我的记录」时用它。",
        {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "会话 id"},
                "sender_id": {"type": "string", "description": "用户 id"},
                "user_name": {"type": "string", "description": "用户展示名"},
                "limit": {"type": "integer", "description": "最多显示几条，缺省 10"},
            },
        },
    )
    def tool_list(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        ident = self.identity({}, data)
        uname = ident["user_name"]
        if not uname:
            return {"ok": False, "reason": "no_identity", "message": "无法识别当前用户。"}
        limit = max(1, min(50, int(data.get("limit") or 10)))

        try:
            names = self.list_doc_names()
        except kb_client.KbDisabled as exc:
            return {"ok": False, "reason": "kb_disabled", "message": explain_kb_error(exc)}
        except kb_client.KbError as exc:
            return {"ok": False, "reason": "kb_error", "message": explain_kb_error(exc)}

        profile, others = match_user_docs(names, uname, int(self.cfg.get("min_name_len") or 2))
        others_sorted = sorted(others, reverse=True)
        lines = [f"匹配用户名：{uname}"]
        if profile:
            lines.append(f"长期档案：{profile}")
        if others_sorted:
            lines.append(f"相关话题/日总结 {len(others_sorted)} 份（新→旧，最多 {limit}）：")
            lines += [f"  - {n}" for n in others_sorted[:limit]]
        if not profile and not others_sorted:
            lines.append("未找到与你相关的话题记录（由 chat-memory-kb 每日归档生成）")
        lines.append(
            f"提示注入：{'开启' if self.hint_enabled() else '关闭'} ｜ "
            f"召回工具：{'开启' if self.tool_enabled() else '关闭'}"
        )
        return {
            "ok": True,
            "user_name": uname,
            "name_source": ident["source"],
            "profile": profile,
            "others": others_sorted[:limit],
            "others_total": len(others_sorted),
            "latest_day": extract_latest_day([p for p in [profile] if p] + others_sorted),
            "message": "\n".join(lines),
        }

    # -- 工具：开关 ---------------------------------------------------------

    @tool(
        "topic_toggle",
        "查看或切换话题记录的提示注入与召回工具。参数 action 取 status / on / off / 开 / 关。",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "status / on / off / 开 / 关"},
            },
        },
    )
    def tool_toggle(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        action = str(dict(args or {}).get("action") or "").strip()
        if action in ("状态", "status", ""):
            return {
                "ok": True,
                "hint_enabled": self.hint_enabled(),
                "tool_enabled": self.tool_enabled(),
                "message": (
                    f"提示注入：{'开启' if self.hint_enabled() else '关闭'} ｜ "
                    f"召回工具：{'开启' if self.tool_enabled() else '关闭'}"
                ),
            }
        decision = match_decision(action, self.yes_kw, self.no_kw)
        if decision is None:
            return {
                "ok": False,
                "reason": "bad_action",
                "message": "用法：topic_toggle(action=开|关|status)",
            }
        on = decision == "yes"
        self.cfg["hint_enabled"] = on
        self.cfg["tool_enabled"] = on
        return {
            "ok": True,
            "hint_enabled": on,
            "tool_enabled": on,
            "persisted": False,
            "message": (
                "已开启：新对话时提示可用记录并允许模型自主召回"
                if on
                else "已关闭：不再提示或召回话题记录"
            )
            + "\n（本次进程内生效；要长期生效请改 plugin.toml 后重启宿主）",
        }

    # -- 工具：状态 ---------------------------------------------------------

    @tool(
        "topic_status",
        "话题记录插件的自身状态：开关、新对话阈值、缓存条数、已跟踪会话数、"
        "以及当前有哪些能力降级。排查「有记录但没提示」时用它。",
        {"type": "object", "properties": {}},
    )
    def tool_status(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        info: dict[str, Any] = {
            "ok": True,
            "enabled": self.enabled(),
            "hint_enabled": self.hint_enabled(),
            "tool_enabled": self.tool_enabled(),
            "idle_minutes": int(self.cfg.get("idle_minutes") or 60),
            "hint_max_items": int(self.cfg.get("hint_max_items") or 5),
            "min_name_len": int(self.cfg.get("min_name_len") or 2),
            "tool_max_chars": self.tool_max_chars(),
            "cache_entries": len(self.cache),
            "cache_ttl_seconds": self.cache.ttl,
            "tracked_sessions": len(self.state.last_active),
            "yes_keywords": list(self.yes_kw),
            "no_keywords": list(self.no_kw),
            # -- 降级项，如实报
            "command_gate_supported": False,
            "user_name_available": False,
            "full_doc_read_supported": False,
        }
        if self.state.load_error:
            info["state_error"] = self.state.load_error
        notes: list[str] = []
        notes.append(
            "「这条消息是不是命令」退化为文本前缀判据（原实现读 activated_handlers），"
            "艾特+指令的组合认不出"
        )
        notes.append(
            "ident 里没有 sender_name：不传 user_name 时只能用 sender_id，"
            "而文档名按展示名建 —— 按用户召回会空"
        )
        notes.append("知识库没有取全文 API：召回返回的是检索片段（partial=true）")
        try:
            stats = self.client().stats()
            info["kb"] = stats
            info["kb_available"] = True
        except kb_client.KbDisabled as exc:
            info["kb_available"] = False
            info["kb_note"] = explain_kb_error(exc)
            notes.insert(0, "知识库未启用：不会提示也不会召回")
        except kb_client.KbError as exc:
            info["kb_available"] = False
            info["kb_note"] = explain_kb_error(exc)
            notes.insert(0, "知识库调用失败：不会提示也不会召回")
        info["notes"] = notes
        info["message"] = "\n".join(
            [
                f"话题记录 {'已启用' if info['enabled'] else '已停用'}",
                f"新对话阈值 {info['idle_minutes']} 分钟，提示最多 {info['hint_max_items']} 条",
                f"缓存 {info['cache_entries']} 条，已跟踪 {info['tracked_sessions']} 个会话",
                f"知识库：{'可用' if info['kb_available'] else '不可用'}",
            ]
            + [f"· {n}" for n in notes]
        )
        return info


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
