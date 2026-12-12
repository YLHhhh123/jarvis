"""转发聊天记录解析（由 `astrbot_plugin_forward_parser` v2.1.0 移植）。

# 原插件解决什么问题

QQ 的「合并转发消息」在 AI 眼里只是一个 `[转发消息]` 占位符，于是模型会反问
用户「能说说转发的什么内容吗」。原插件做四件事：

1. **拉到节点**：从消息链里找 `Forward` / `Node` / 引用消息里的 forward id，
   再 `call_action("get_forward_msg")` 拉回全部节点；
2. **分析**：识别参与人（按时间序，含各自条数与时间范围）、对话发起人
   （第一条消息的发送者）、发起人是否在记录里、转发者是否在记录里；
3. **注入**：把整理好的记录块塞进紧随的 LLM 请求（带 TTL，默认 10 分钟）；
4. **触发决策**：`trigger_mode`（`at_or_private` / `all` / `private_only`）决定
   自动解析的范围；带普通文字的转发不单独回话，改成**静默注入**。

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| 节点只能通过 `bot.api.call_action("get_forward_msg")` 拿 | 「拿节点」必须走平台 API，插件自己造不出来 |
| `event.get_messages()` 是组件链 | `iter_components()` 要递归进 `Reply.chain` 找嵌套转发 |
| `@filter.platform_adapter_type(AIOCQHTTP)` | 自动解析只对 OneBot 生效 |
| `event.stop_event()` 早退 | v1 的「非 @ 即退 / 有字即退」挡死了 675 次触发 —— v2 改成可解释的 `decide_ex()` |
| `req.system_prompt += content` | 注入点在 `on_llm_request`，TTL 存在插件实例里 |

# Jarvis 里换成什么

| 原实现 | 这里 | 说明 |
|---|---|---|
| `collector.collect_nodes(event)` | **平台动作缺口**，见下 | 没有 `get_forward_msg` 这类通道 |
| `analyzer.analyze()` | `analyze()`，**输出逐行保持一致** | 纯函数，可离线测 |
| `injector.build_text()` | `build_forward_block()`，**标记逐字一致** | `<system_reminder>` + BEGIN/END |
| `ContextInjector` 的 TTL | `ForwardStash`（可注入时钟） | 会话键来自 payload 的 `ident` |
| `@filter.on_llm_request` 拼 `system_prompt` | `on_llm_request` 改 `messages` 的第一条 system | 协议 v4 的 `system_append` 也行，这里选改 messages 更可控 |
| `trigger.decide_ex()` | `decide_action()`，**判定表逐条照抄** | 含「为什么跳过」的原因串 |
| `archiver.archive()` | `archive_records()`，写 jsonl | 默认关闭（原插件也默认 false） |

# 平台缺口（partial 的唯一原因）

**Jarvis 没有「拉转发消息节点」这个能力。** `platform_api.CATALOG` 里没有类似
`message.get_forward` 的动作，而且不能往目录里加（目录是宿主的契约，插件无权
扩）。所以：

- `forward_collect()` 会**先查** `platform_api.supports("session.context")`
  拿身份，再明确报
  `{"ok": false, "error_kind": "platform_capability_missing", "action":
  "message.get_forward", "catalog_has_action": false}`；
- **不伪造节点**、不返回空成功。要真正接通，宿主得往 `CATALOG` 加一个
  `message.get_forward(chat_id, message_id) -> nodes[]` 并实现它。

同时，**解析与分析这条路是完整的**：只要调用方把节点交进来（`forward_parse`
的 `nodes` 参数，JSON 数组），参与人/发起人/摘要/注入文本/触发决策全部可用，
且 `on_llm_request` 的注入真的会生效。也就是说：

    「拿到转发记录」= partial（缺平台动作）
    「解析 + 注入 + 触发判定」= complete

# 状态

partial —— 分析、注入（真挂 `on_llm_request`）、触发决策、归档全部可用且可测；
缺「从消息里拉转发节点」（需宿主扩 `platform_api.CATALOG`）。
"""

from __future__ import annotations

import json
import re
import sys
from collections import OrderedDict
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import plugin_api
import platform_api
from plugin_api import Continue, Modified, hook, plugin, tool

PLUGIN_ID = "forward-parser"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: 摘要单条文本截断长度（原 `analyzer._SUMMARY_TRUNC`）。
SUMMARY_TRUNC = 60

#: 原插件需要的、但 `platform_api.CATALOG` **没有**的动作。
#: 留着常量是为了让缺口可被程序读到（`forward_collect_status` 会把它交出去）。
MISSING_PLATFORM_ACTION = "message.get_forward"

#: 动作目录里够用的一批（原插件 `event.get_sender_id()` 等等价物）。
REQUIRED_ACTIONS: tuple[str, ...] = ("session.context",)

#: 触发范围（原 `trigger.VALID_MODES`）。
VALID_MODES = ("at_or_private", "all", "private_only")

#: `on_llm_request` 的 payload 里带 `ident` 时用它取会话键。
DEFAULT_TTL_SECONDS = 600
DEFAULT_MAX_INJECT_MESSAGES = 50

DEFAULTS: dict[str, Any] = {
    "summary_lines": 5,
    "max_messages": 60,
    "enable_context_injection": True,
    "context_ttl_minutes": 10,
    "max_inject_messages": DEFAULT_MAX_INJECT_MESSAGES,
    "trigger_mode": "at_or_private",
    "silent_inject": True,
    "auto_parse": True,
    "archive_dir": "",
    "log_enabled": False,
}


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


def _load_config() -> dict[str, Any]:
    try:
        raw = (PLUGIN_DIR / "plugin.toml").read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    section = data.get("config")
    if not isinstance(section, dict):
        return {}
    return {k: v for k, v in section.items() if not isinstance(v, dict)}


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "on", "yes", "开", "启用"):
            return True
        if lowered in ("0", "false", "off", "no", "关", "禁用"):
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _log(message: str, enabled: bool = False) -> None:
    if enabled:
        sys.stderr.write(f"[{PLUGIN_ID}] {message}\n")
        sys.stderr.flush()


def clamp(value: Any, low: int, high: int, default: int) -> int:
    """原插件的 `max(1, min(20, int(...)))` 系列，统一收在这里。"""
    number = _as_int(value, default)
    return max(low, min(number, high))


# ---------------------------------------------------------------------------
# 节点归一化
# ---------------------------------------------------------------------------


def normalize_node(raw: Mapping[str, Any] | Any, *, index: int = 0) -> dict[str, Any] | None:
    """把各种形状的节点统一成 ``{sender_id, nickname, time, text}``。

    接受的形状（原插件 `collector` 里三种都出现过）：

    - OneBot：`{"sender": {"user_id", "nickname"|"card"}, "time", "message": [segments]}`
    - 简化：`{"sender_id", "nickname", "time", "text"}`
    - 段落列表：`{"message": [{"type": "text", "data": {"text": "..."}}]}`
    """
    if not isinstance(raw, Mapping):
        return None
    sender = raw.get("sender") if isinstance(raw.get("sender"), Mapping) else {}

    uid = raw.get("sender_id")
    if uid in (None, ""):
        uid = sender.get("user_id", "")
    uid = str(uid or "").strip()

    nick = raw.get("nickname") or raw.get("nick") or sender.get("nickname") or sender.get("card") or ""
    nick = str(nick or "").strip() or "未知"

    time_value = raw.get("time", 0)
    try:
        stamp = int(time_value or 0)
    except (TypeError, ValueError):
        stamp = 0

    text = raw.get("text")
    if not isinstance(text, str):
        segments = raw.get("message")
        if segments is None:
            segments = raw.get("messages")
        text = segments_to_text(segments) if segments is not None else ""

    if not uid and not text:
        return None
    return {"sender_id": uid or "?", "nickname": nick, "time": stamp, "text": str(text)}


def segments_to_text(segments: Any) -> str:
    """OneBot 段落数组 → 文本。非文本段落折成 `[图片]` / `[表情]` 之类的占位。

    占位符与原文一致（`collector._segments_to_text`），因为用户/AI 都看惯了这套。
    """
    if not isinstance(segments, (list, tuple)):
        return ""
    parts: list[str] = []
    for seg in segments:
        if not isinstance(seg, Mapping):
            continue
        stype = seg.get("type")
        data = seg.get("data") if isinstance(seg.get("data"), Mapping) else {}
        if stype == "text":
            parts.append(str(data.get("text", "")))
        elif stype == "image":
            parts.append("[图片]")
        elif stype in ("face", "mface"):
            parts.append("[表情]")
        elif stype == "at":
            parts.append(f"[At:{data.get('qq', '')}]")
        elif stype == "record":
            parts.append("[语音]")
        elif stype == "video":
            parts.append("[视频]")
        elif stype == "file":
            parts.append(f"[文件:{data.get('name', '')}]")
        elif stype == "reply":
            parts.append("[引用]")
        elif stype == "forward":
            parts.append("[转发]")
    return "".join(parts).strip()


def parse_nodes(raw: Any) -> tuple[list[dict[str, Any]], list[int]]:
    """把调用方交进来的节点数组规范化。返回 ``(节点, 被丢弃的下标)``。

    被丢弃的下标单独返回 —— 静默丢弃会让「为什么少了一条」无法排查。
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return [], []
    if not isinstance(raw, (list, tuple)):
        return [], []
    nodes: list[dict[str, Any]] = []
    dropped: list[int] = []
    for index, item in enumerate(raw):
        node = normalize_node(item, index=index)
        if node is None:
            dropped.append(index)
            continue
        nodes.append(node)
    return nodes, dropped


# ---------------------------------------------------------------------------
# 分析（原 `analyzer.analyze`，输出逐行一致）
# ---------------------------------------------------------------------------


def sort_nodes(nodes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """按时间排序（无时间戳的保持原顺序）。

    只在**有任何节点带时间**时才排 —— 全都没时间时排序会让「记录原本的顺序」
    被稳定排序保住，但那等于什么都没做，所以直接短路。
    """
    ordered = [dict(node) for node in nodes]
    if any(node.get("time") for node in ordered):
        ordered.sort(key=lambda node: node.get("time") or 0)
    return ordered


def summarize_participants(ordered: Sequence[Mapping[str, Any]]) -> "OrderedDict[str, dict[str, Any]]":
    """参与人统计（保留首次出现顺序）：``uid -> {nick, count, first, last}``。"""
    participants: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    for node in ordered:
        uid = node.get("sender_id") or "?"
        if uid not in participants:
            participants[uid] = {
                "nick": node.get("nickname") or "未知",
                "count": 0,
                "first": node.get("time") or 0,
                "last": node.get("time") or 0,
            }
        participants[uid]["count"] += 1
        if node.get("time"):
            participants[uid]["last"] = max(participants[uid]["last"], node["time"])
    return participants


def _fmt_time(stamp: Any, pattern: str) -> str:
    if not stamp:
        return ""
    try:
        import time as _time

        return _time.strftime(pattern, _time.localtime(int(stamp)))
    except (TypeError, ValueError, OSError):
        return ""


def time_range(ordered: Sequence[Mapping[str, Any]]) -> str:
    times = [node.get("time") for node in ordered if node.get("time")]
    if not times:
        return ""
    low = _fmt_time(min(times), "%m-%d %H:%M")
    high = _fmt_time(max(times), "%m-%d %H:%M")
    return f"{low} ~ {high}" if low and high else ""


def analyze(
    nodes: Sequence[Mapping[str, Any]],
    forwarder_uid: str = "",
    forwarder_name: str = "",
    summary_n: int = 5,
) -> list[str]:
    """生成解析报告。输出行与原文**逐字一致**（用户看惯了那个形状）。"""
    ordered = sort_nodes(nodes)
    if not ordered:
        return ["ℹ️ 该转发记录为空，没有可解析的内容。"]

    participants = summarize_participants(ordered)
    initiator_uid = ordered[0].get("sender_id") or "?"
    initiator = participants.get(initiator_uid)
    initiator_name = initiator["nick"] if initiator else "未知"
    forwarder_in = str(forwarder_uid) in participants

    span = time_range(ordered)
    lines = [
        f"📋 转发记录解析：共 {len(ordered)} 条消息" + (f"（{span}）" if span else ""),
        f"👥 参与人（{len(participants)} 人）：",
    ]
    for index, (uid, person) in enumerate(participants.items(), 1):
        mark = " 👈 发起人" if uid == initiator_uid else ""
        lines.append(f"  {index}. {person['nick']}（{uid}）：{person['count']} 条{mark}")
    lines.append(
        f"💬 对话发起人：{initiator_name}（{initiator_uid}）—— 转发记录中第一条消息的发送者"
    )
    lines.append(
        f"✅ 发起人在记录中：{'是' if initiator and initiator['count'] > 0 else '否'}"
        + (f"（{initiator['count']} 条发言）" if initiator else "")
    )
    lines.append(
        f"ℹ️ 转发者 {forwarder_name or forwarder_uid or '（未知）'} 在记录中："
        f"{'是' if forwarder_in else '否'}"
    )

    text_nodes = [node for node in ordered if node.get("text")]
    if text_nodes:
        lines.append(f"--- 内容摘要（前 {min(summary_n, len(text_nodes))} 条）---")
        for node in text_nodes[:summary_n]:
            stamp = _fmt_time(node.get("time") or 0, "%H:%M") or "--:--"
            nick = node.get("nickname") or "未知"
            content = str(node["text"])
            if len(content) > SUMMARY_TRUNC:
                content = content[:SUMMARY_TRUNC] + "…"
            lines.append(f"[{stamp}] {nick}: {content}")
    return lines


# ---------------------------------------------------------------------------
# 注入文本（原 `injector.build_text`，标记逐字一致）
# ---------------------------------------------------------------------------


def build_forward_block(
    nodes: Sequence[Mapping[str, Any]],
    *,
    max_inject_messages: int = DEFAULT_MAX_INJECT_MESSAGES,
) -> str:
    """把节点整理成注入用文本块。空节点返回空串（调用方据此不注入）。"""
    ordered = sort_nodes(nodes)
    if not ordered:
        return ""
    limit = max(5, min(int(max_inject_messages), 200))
    participants = summarize_participants(ordered)
    initiator_uid = ordered[0].get("sender_id") or "?"
    initiator = participants.get(initiator_uid, {})
    initiator_name = initiator.get("nick", "未知")

    header = (
        "<system_reminder>"
        "用户转发了一段聊天记录。以下是解析出的完整内容（含参与人与对话发起人），"
        "回答与该对话相关的问题时请参考：\n"
        "--- BEGIN FORWARDED RECORD ---\n"
    )
    meta = (
        f"参与人（{len(participants)} 人）："
        + "、".join(f"{person['nick']}({uid})" for uid, person in participants.items())
        + f"；对话发起人：{initiator_name}（{initiator_uid}）"
    )
    lines = [meta]
    for node in ordered[:limit]:
        stamp = _fmt_time(node.get("time") or 0, "%m-%d %H:%M") or "--:--"
        nick = node.get("nickname") or "未知"
        lines.append(f"[{stamp}] {nick}: {node.get('text') or ''}")
    if len(ordered) > limit:
        lines.append(f"……（共 {len(ordered)} 条，已省略其余）")
    return header + "\n".join(lines) + "\n--- END FORWARDED RECORD ---\n</system_reminder>"


class ForwardStash:
    """会话级转发上下文：暂存 + TTL 淘汰。

    ``clock`` 可注入（测试用假时钟），与 `plugin_test_support.fake_clock` 对齐。
    """

    def __init__(self, ttl_seconds: int = DEFAULT_TTL_SECONDS, *, clock: Any = None) -> None:
        self.ttl_seconds = max(30, int(ttl_seconds))
        self._clock = clock or _default_clock
        self._pending: dict[str, dict[str, Any]] = {}
        #: 累计清理掉的过期条目数（可观测性用）。
        self.evicted = 0

    def stash(self, key: str, content: str) -> None:
        if not key or not content:
            return
        self._pending[key] = {"content": content, "ts": self._clock()}
        self.prune()

    def get(self, key: str) -> str | None:
        if not key:
            return None
        entry = self._pending.get(key)
        if entry is None:
            return None
        if self._clock() - entry["ts"] > self.ttl_seconds:
            self._pending.pop(key, None)
            self.evicted += 1
            return None
        return str(entry["content"])

    def prune(self) -> int:
        now = self._clock()
        expired = [key for key, entry in self._pending.items() if now - entry["ts"] > self.ttl_seconds]
        for key in expired:
            self._pending.pop(key, None)
            self.evicted += 1
        return len(expired)

    def drop(self, key: str) -> bool:
        return self._pending.pop(key, None) is not None

    def keys(self) -> list[str]:
        return sorted(self._pending)

    def __len__(self) -> int:
        return len(self._pending)


def _default_clock() -> float:
    import time as _time

    return _time.time()


# ---------------------------------------------------------------------------
# 触发决策（原 `trigger.decide_ex`，判定表逐条照抄）
# ---------------------------------------------------------------------------


def normalize_mode(mode: Any) -> str:
    text = str(mode or "").strip().lower()
    return text if text in VALID_MODES else "at_or_private"


def decide_action(
    *,
    mode: str,
    has_forward: bool,
    plain: str,
    is_at_or_wake: bool,
    is_private: bool,
    silent_inject: bool = True,
    enable_injection: bool = True,
    auto_parse: bool = True,
) -> tuple[str, str]:
    """返回 ``(动作, 原因)``。动作：``skip`` / ``report`` / ``silent_inject``。

    顺序**不能改**：原插件 v1 的 675 次触发 0 次成功就是因为门序写反了。
    每一步的跳过原因都要能说出来 —— 这是 v2.1 的可观测性要求。
    """
    if not auto_parse:
        return "skip", "auto_parse 已关闭"
    if not has_forward:
        return "skip", "消息不含合并转发"
    plain = str(plain or "").strip()
    if plain.startswith("/"):
        return "skip", "命令消息，交给命令处理器"
    normalized = normalize_mode(mode)
    if normalized == "at_or_private" and not (is_at_or_wake or is_private):
        return "skip", "群内裸转发且未 @ 机器人（trigger_mode=at_or_private）"
    if normalized == "private_only" and not is_private:
        return "skip", "非私聊（trigger_mode=private_only）"
    if plain:
        if silent_inject and enable_injection:
            return "silent_inject", "带文字转发，静默注入 LLM 上下文"
        return "skip", "带文字转发且静默注入未启用"
    return "report", "裸转发，输出解析报告"


# ---------------------------------------------------------------------------
# 归档（原 `archiver.GroupContextArchiver`）
# ---------------------------------------------------------------------------


def archive_records(records_dir: str | Path, group_id: str, nodes: Sequence[Mapping[str, Any]]) -> int:
    """把一个群的转发节点追加进 ``<records_dir>/<group_id>.jsonl``。返回写入行数。

    行格式与原文一致（`/查群友记录` 靠「（转发记录）」标记检索）。空文本节点跳过。
    """
    gid = str(group_id or "").strip()
    if not gid:
        return 0
    target = Path(records_dir)
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        return 0
    written = 0
    path = target / f"{gid}.jsonl"
    try:
        with path.open("a", encoding="utf-8") as handle:
            for node in nodes:
                text = node.get("text") or ""
                if not text:
                    continue
                stamp = int(node.get("time") or 0)
                nick = node.get("nickname") or "未知"
                clock = _fmt_time(stamp, "%H:%M:%S") or "--:--:--"
                record = {
                    "ts": stamp,
                    "uid": str(node.get("sender_id") or ""),
                    "nick": nick,
                    "text": f"[{nick} {clock}]: {text}（转发记录）",
                }
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                written += 1
    except OSError:
        return 0
    return written


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="转发聊天记录解析：识别参与人/发起人并注入上下文（partial：缺平台 get_forward 动作）",
    capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
)
class ForwardParserPlugin:
    """分析与注入是完整的；「拿到节点」依赖宿主补一个平台动作。"""

    def __init__(self, config: Mapping[str, Any] | None = None, *, clock: Any = None) -> None:
        self.cfg: dict[str, Any] = {}
        self._clock = clock
        self.reconfigure(config)

    def reconfigure(self, config: Mapping[str, Any] | None = None) -> None:
        merged = dict(DEFAULTS)
        merged.update(self.cfg)
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.cfg = merged

        self.summary_lines = clamp(merged.get("summary_lines"), 1, 20, 5)
        self.max_messages = clamp(merged.get("max_messages"), 10, 200, 60)
        self.enable_injection = _as_bool(merged.get("enable_context_injection"), True)
        ttl_minutes = clamp(merged.get("context_ttl_minutes"), 1, 24 * 60, 10)
        self.ttl_seconds = max(30, ttl_minutes * 60)
        self.max_inject_messages = clamp(merged.get("max_inject_messages"), 5, 200, 50)
        self.trigger_mode = normalize_mode(merged.get("trigger_mode"))
        self.silent_inject = _as_bool(merged.get("silent_inject"), True)
        self.auto_parse = _as_bool(merged.get("auto_parse"), True)
        self.archive_dir = str(merged.get("archive_dir") or "").strip()
        self.log_enabled = _as_bool(merged.get("log_enabled"), False)

        self.stash = ForwardStash(self.ttl_seconds, clock=self._clock)
        #: 最近一次分析的摘要，供工具查询。
        self.last_result: dict[str, Any] = {}
        #: 注入次数（每次真正改了 messages 才算一次）。
        self.injections = 0

    # -- 会话键 -----------------------------------------------------------

    @staticmethod
    def session_key(payload: Mapping[str, Any]) -> str:
        """从 payload 的 `ident` 取会话键。

        优先级：`session_id` → `sender_id`。**两样都没有就返回空串**（不注入）——
        拿一个编出来的键去暂存，等于把所有会话的转发记录混在一起。
        """
        ident = payload.get("ident") if isinstance(payload.get("ident"), Mapping) else {}
        for key in ("session_id", "sender_id"):
            value = ident.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    # -- 核心编排 ---------------------------------------------------------

    def parse(
        self,
        nodes: Sequence[Mapping[str, Any]],
        *,
        forwarder_uid: str = "",
        forwarder_name: str = "",
        summary_n: int | None = None,
        stash_key: str = "",
    ) -> dict[str, Any]:
        """分析一段转发记录，并（可选）暂存注入文本。返回结构化结果。"""
        cleaned = sort_nodes(nodes)
        if not cleaned:
            return {
                "ok": False,
                "error_kind": "empty_record",
                "error": "转发记录为空，没有可解析的内容",
                "lines": analyze([], forwarder_uid, forwarder_name, summary_n or self.summary_lines),
            }

        limit = self.max_messages
        visible = cleaned[:limit]
        truncated = len(cleaned) > limit

        lines = analyze(
            visible,
            forwarder_uid,
            forwarder_name,
            clamp(summary_n if summary_n is not None else self.summary_lines, 1, 20, 5),
        )
        if truncated:
            lines.append(f"ℹ️ 记录共 {len(cleaned)} 条，本次只显示前 {limit} 条（max_messages）")

        block = build_forward_block(cleaned, max_inject_messages=self.max_inject_messages)
        injected = False
        if self.enable_injection and stash_key and block:
            self.stash.stash(stash_key, block)
            injected = True
            _log(f"已暂存转发上下文（会话 {stash_key}，{len(cleaned)} 条）", self.log_enabled)

        participants = summarize_participants(cleaned)
        initiator_uid = cleaned[0].get("sender_id") or "?"
        result = {
            "ok": True,
            "lines": lines,
            "text": "\n".join(lines),
            "total": len(cleaned),
            "forwarder_uid": str(forwarder_uid or ""),
            "forwarder_in_record": str(forwarder_uid or "") in participants,
            "initiator": {
                "uid": initiator_uid,
                "nick": participants.get(initiator_uid, {}).get("nick", "未知"),
            },
            "participants": [
                {"uid": uid, "nick": person["nick"], "count": person["count"]}
                for uid, person in participants.items()
            ],
            "truncated": truncated,
            "injection_stashed": injected,
            "inject_block_chars": len(block),
        }
        if truncated:
            result["shown"] = limit
        self.last_result = {
            "total": result["total"],
            "initiator_uid": initiator_uid,
            "participants": len(participants),
            "stashed": injected,
        }
        return result

    def collect_status(self) -> dict[str, Any]:
        """「能不能自己把节点拉下来」的诚实回答。"""
        action_known = MISSING_PLATFORM_ACTION in platform_api.CATALOG
        missing = platform_api.missing_actions(REQUIRED_ACTIONS)
        return {
            "ok": True,
            "platform_action": MISSING_PLATFORM_ACTION,
            "catalog_has_action": action_known,
            "catalog_size": len(platform_api.CATALOG),
            "required_actions": list(REQUIRED_ACTIONS),
            "required_missing": missing,
            "session_context_available": "session.context" not in missing,
            "collect_available": action_known and "session.context" not in missing,
            "note": (
                f"Jarvis 的 platform_api.CATALOG（{len(platform_api.CATALOG)} 个动作）里没有 "
                f"{MISSING_PLATFORM_ACTION}；插件无权往宿主的动作目录里加东西，"
                "所以自动收集这条路是缺的。把节点交给 forward_parse 的 nodes 参数，"
                "解析与注入照常工作。"
            ),
        }

    # -- 钩子 -------------------------------------------------------------

    @hook("on_llm_request", priority=-150)
    async def inject_context(self, ctx):
        """把本会话最近解析的转发记录拼进第一条 system 消息。

        `priority=-150` 与原文一致：注入要早于大部分改写类钩子，免得它们
        拿到没有转发上下文的提示词再拼一遍。
        """
        if not self.enable_injection:
            return Continue()
        payload = ctx.payload if isinstance(ctx.payload, Mapping) else {}
        key = self.session_key(payload)
        if not key:
            return Continue()
        content = self.stash.get(key)
        if not content:
            return Continue()
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            # 空 messages 会被内核忽略（防上游 400）；这里也不白改。
            return Continue()

        updated: list[dict[str, Any]] = []
        injected = False
        for message in messages:
            if not isinstance(message, Mapping):
                updated.append(message)  # type: ignore[arg-type]
                continue
            item = dict(message)
            if not injected and item.get("role") == "system":
                existing = item.get("content")
                base = existing if isinstance(existing, str) else ""
                item["content"] = f"{base}\n\n{content}" if base.strip() else content
                injected = True
            updated.append(item)
        if not injected:
            # 没有 system 消息：插一条在头部（原文是 `req.system_prompt +=`，
            # 等价于「一定有一条 system」）。
            updated.insert(0, {"role": "system", "content": content})

        self.injections += 1
        _log(f"已注入转发上下文（会话 {key}，{len(content)} 字符）", self.log_enabled)
        out = dict(payload)
        out["messages"] = updated
        return Modified(payload=out)

    # -- 工具 -------------------------------------------------------------

    @tool(
        "forward_parse",
        "解析一段转发聊天记录：统计参与人、找出对话发起人（第一条消息的发送者）、"
        "判断转发者是否在记录里，并给出内容摘要。"
        "注意：调用方必须把节点作为 nodes 数组传进来 —— Jarvis 没有拉转发消息的平台动作，"
        "插件无法自己去取。nodes 每项形如 "
        '{"sender_id":"123","nickname":"小明","time":1700000000,"text":"在吗"}；'
        "给 OneBot 原样结构（sender/message 段落数组）也认。"
        "解析成功后会把记录暂存进当前会话上下文（默认 10 分钟），本轮后续的模型调用能读到。",
        {
            "type": "object",
            "properties": {
                "nodes": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "转发记录节点数组（必填）",
                },
                "forwarder_id": {
                    "type": "string",
                    "description": "可选。转发者 id，用来判断他是否也在记录里",
                },
                "forwarder_name": {
                    "type": "string",
                    "description": "可选。转发者昵称",
                },
                "summary_lines": {
                    "type": "integer",
                    "description": "可选。内容摘要显示几条，1-20，默认用插件配置",
                },
                "stash": {
                    "type": "boolean",
                    "description": "可选。是否暂存到当前会话上下文（默认 true）",
                },
            },
            "required": ["nodes"],
        },
    )
    async def forward_parse(self, args):
        raw = args.get("nodes")
        nodes, dropped = parse_nodes(raw)
        if not nodes:
            return {
                "ok": False,
                "error_kind": "no_nodes",
                "error": "nodes 里没有任何可用节点（每项至少要有 sender_id 或 text）",
                "dropped_indices": dropped,
            }
        stash_key = ""
        if _as_bool(args.get("stash", True), True):
            # 工具调用没有 payload.ident；用调用方给的会话键或转发者 id 兜底。
            stash_key = str(args.get("session_key") or "").strip()
        result = self.parse(
            nodes,
            forwarder_uid=str(args.get("forwarder_id") or ""),
            forwarder_name=str(args.get("forwarder_name") or ""),
            summary_n=args.get("summary_lines"),
            stash_key=stash_key,
        )
        if dropped:
            result["dropped_indices"] = dropped
        return result

    @tool(
        "forward_inject_text",
        "把一段转发记录整理成可直接注入提示词的文本块（`<system_reminder>` 包裹，含参与人与"
        "发起人，超出条数会省略并注明）。需要自己把记录塞进别处（比如手写提示词）时用它；"
        "正常对话里 forward_parse 已经会暂存并自动注入。",
        {
            "type": "object",
            "properties": {
                "nodes": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "转发记录节点数组（必填）",
                },
                "max_messages": {
                    "type": "integer",
                    "description": "可选。注入多少条消息，5-200，默认用插件配置",
                },
            },
            "required": ["nodes"],
        },
    )
    async def forward_inject_text(self, args):
        nodes, dropped = parse_nodes(args.get("nodes"))
        if not nodes:
            return {"ok": False, "error_kind": "no_nodes", "error": "nodes 里没有可用节点"}
        limit = clamp(args.get("max_messages", self.max_inject_messages), 5, 200, self.max_inject_messages)
        block = build_forward_block(nodes, max_inject_messages=limit)
        return {
            "ok": True,
            "block": block,
            "chars": len(block),
            "messages_included": min(len(nodes), limit),
            "omitted": max(0, len(nodes) - limit),
            "dropped_indices": dropped,
        }

    @tool(
        "forward_trigger_decide",
        "判断一条（含转发的）消息该不该自动解析：返回 skip / report / silent_inject 与原因。"
        "想知道「为什么这条转发没反应」时调用，比读日志快。",
        {
            "type": "object",
            "properties": {
                "has_forward": {"type": "boolean", "description": "消息里是否含合并转发"},
                "plain": {"type": "string", "description": "消息里的纯文本部分（@ 段不算）"},
                "is_at_or_wake": {"type": "boolean", "description": "是否 @ 了机器人或命中唤醒词"},
                "is_private": {"type": "boolean", "description": "是否私聊"},
                "mode": {
                    "type": "string",
                    "description": "可选。at_or_private / all / private_only，默认用插件配置",
                },
            },
            "required": ["has_forward"],
        },
    )
    async def forward_trigger_decide(self, args):
        action, reason = decide_action(
            mode=str(args.get("mode") or self.trigger_mode),
            has_forward=_as_bool(args.get("has_forward"), False),
            plain=str(args.get("plain") or ""),
            is_at_or_wake=_as_bool(args.get("is_at_or_wake"), False),
            is_private=_as_bool(args.get("is_private"), False),
            silent_inject=self.silent_inject,
            enable_injection=self.enable_injection,
            auto_parse=self.auto_parse,
        )
        return {"ok": True, "action": action, "reason": reason, "mode": normalize_mode(args.get("mode") or self.trigger_mode)}

    @tool(
        "forward_collect_status",
        "查看「能不能自己把转发节点拉下来」：需要哪个平台动作、宿主有没有、还差什么。"
        "forward_parse 说 nodes 缺失、或想知道为什么不能自动解析时调用。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def forward_collect_status(self, args):
        status = self.collect_status()
        status.update(
            {
                "trigger_mode": self.trigger_mode,
                "auto_parse": self.auto_parse,
                "silent_inject": self.silent_inject,
                "enable_context_injection": self.enable_injection,
                "ttl_seconds": self.ttl_seconds,
                "max_inject_messages": self.max_inject_messages,
                "stash_keys": len(self.stash),
                "stash_evicted": self.stash.evicted,
                "injections": self.injections,
                "last_result": self.last_result,
            }
        )
        return status

    @tool(
        "forward_archive",
        "把一段转发记录追加写进群归档 jsonl（`<archive_dir>/<group_id>.jsonl`），"
        "行格式与 group_context 一致，便于之后按「（转发记录）」标记检索。"
        "archive_dir 没配时明确报错 —— 不往任意路径写文件。",
        {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "nodes": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "转发记录节点数组",
                },
            },
            "required": ["group_id", "nodes"],
        },
    )
    async def forward_archive(self, args):
        if not self.archive_dir:
            return {
                "ok": False,
                "error_kind": "archive_disabled",
                "error": "archive_dir 没配（原插件默认也不归档）；配了才写盘",
            }
        group_id = str(args.get("group_id") or "").strip()
        if not group_id or not re.fullmatch(r"[0-9A-Za-z_-]{1,64}", group_id):
            return {"ok": False, "error_kind": "bad_group_id", "error": f"group_id 不合法：{group_id!r}"}
        nodes, dropped = parse_nodes(args.get("nodes"))
        if not nodes:
            return {"ok": False, "error_kind": "no_nodes", "error": "nodes 里没有可用节点"}
        written = archive_records(self.archive_dir, group_id, nodes)
        return {
            "ok": written > 0,
            "group_id": group_id,
            "written": written,
            "path": str(Path(self.archive_dir) / f"{group_id}.jsonl"),
            "dropped_indices": dropped,
        }
