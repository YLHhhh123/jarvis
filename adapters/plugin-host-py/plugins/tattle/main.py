"""LLM 告状机（移植自 `astrbot_plugin_tattle` v1.0.0）。

# 原插件解决什么问题

给模型一个工具 `complain_to_receivers(content, accused, reason)`。模型觉得某
群友做得过分时调用，插件把告状内容私聊发给一组「投诉接收人」，并**把该会话
最近几条消息作为证据**一起发过去（首选合并转发的卡片，发不出去退回纯文本）。
同一个人反复触发告状，超窗口次数就自动禁言（`stop_event` + 提示剩余时长）；
管理员有 `tattle_bans` / `tattle_unban` 两个管理指令。

# AstrBot 的什么机制迫使它那样实现

1. **禁言要靠 `event.stop_event()`。** AstrBot 没有「禁止某人交互」的抽象，
   最高的做法是抢在一切 handler 之前（`priority=10000`）拦下消息；
   封禁状态自己写 `ban_state.json`。
2. **发私聊有两条路。** 首选
   `context.send_message("<umo>:FriendMessage:<uid>")`，那条路失败才退回
   OneBot 的 `send_private_msg`。两条都失败才算失败 —— 这是为了兼容不同适配器。
3. **证据卡片只能自己拼。** `send_private_forward_msg` 要一串 node，
   node 里放 `{"type":"node","data":{"id":message_id}}`（引用原消息，图片和 @
   都能原样渲染）。客户端不认 id node 时，退回手工重建每个段。
4. **模板占位符要自己替换。** `message_template` 是配置项，用
   `{accused}` / `{reason}` / `{content}` / `{sender_id}` / `{sender_name}` /
   `{session_id}` / `{evidence}` 七个占位符，正则替换。

# Jarvis 里换成什么

- **文案生成、模板渲染、证据格式化、封禁判定全部是纯函数**，完整实现：
  `render_template` / `render_complaint` / `format_evidence` /
  `flatten_segments` / `format_hours` / `record_violation` /
  `ban_remaining_hours` / `lift_ban`。
- **封禁表是对象**：`BanTable`（`record_violation` / `remaining` / `lift` /
  `list_active` / JSON 往返），时钟可注入，不用真等一小时。
- **禁言走 `Blocked(reason=..., silent=False)`**：这是 Jarvis 的等效物 ——
  原插件的 `stop_event()` 对应「整轮拦下」，并且**要告诉用户为什么**，
  所以不用 `silent`。
- **告状发送走 `message.send_text`**：一条纯文本，证据内联（因为宿主没有
  合并转发能力）。这条降级路径原插件也有 —— 它叫 fallback_message。

# 缺什么（partial）

| 需要的能力 | 原实现 | 现状 |
|---|---|---|
| 私聊发送 | `context.send_message` / `send_private_msg` | ✅ `message.send_text`（`chat_id` 用接收人 id） |
| 拉最近消息做证据 | `get_group_msg_history` | ❌ 缺 → 证据由调用方传 `evidence` |
| 合并转发卡片 | `send_private_forward_msg` | ❌ 缺 → 证据一律内联成文本 |

反过来说：**告状文案、模板、封禁、解禁、列表全部是真的能用**。
"""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import plugin_api
from plugin_api import Continue, Blocked, hook, plugin, tool

PLUGIN_ID = "tattle"
VERSION = "1.0.0"

#: 只用到 `session.context`（拿发送者/平台）。发送动作在工具里显式调用。
REQUIRED_ACTIONS: tuple[str, ...] = (
    "session.context",
    "message.send_text",
)

MISSING_ACTIONS: tuple[str, ...] = (
    "qq.get_group_msg_history",   # 拉最近消息当证据
    "qq.send_forward_card",       # 合并转发卡片（证据的更好形态）
)

# ---------------------------------------------------------------------------
# 常量（原插件逐条对应）
# ---------------------------------------------------------------------------

#: 默认告状模板。七个占位符。
DEFAULT_TEMPLATE = (
    "【LLM 告状】\n"
    "被告状对象：{accused}\n"
    "理由：{reason}\n"
    "内容：{content}\n"
    "来源：{sender_name}({sender_id})\n"
    "会话：{session_id}"
)

DEFAULT_BAN_MESSAGE_TEMPLATE = "您已因违反使用条约而被封禁，剩余时间{banned_time}小时！"

#: 封禁参数默认值。
DEFAULT_BAN_WINDOW_HOURS = 1.0
DEFAULT_BAN_MAX_VIOLATIONS = 3
DEFAULT_BAN_DURATION_HOURS = 12.0
#: 管理员默认豁免 —— 自动封禁不能把主人自己锁在门外。
DEFAULT_BAN_EXEMPT_ADMINS = True

SECONDS_PER_HOUR = 3600.0
#: 证据条数默认值与上限。
DEFAULT_EVIDENCE_COUNT = 5
MAX_EVIDENCE_COUNT = 100
#: 一条证据最多展示多少字。
EVIDENCE_TEXT_LIMIT = 300
EVIDENCE_TIME_FORMAT = "%m-%d %H:%M:%S"
#: 非文本段的占位标签。
EVIDENCE_SEGMENT_LABELS: dict[str, str] = {
    "image": "[图片]",
    "face": "[表情]",
    "mface": "[表情]",
    "record": "[语音]",
    "video": "[视频]",
    "file": "[文件]",
    "reply": "[回复]",
    "forward": "[合并转发]",
    "node": "[合并转发]",
    "json": "[卡片消息]",
    "xml": "[卡片消息]",
    "markdown": "[Markdown]",
    "poke": "[戳一戳]",
    "share": "[分享]",
    "music": "[音乐分享]",
    "location": "[位置]",
    "dice": "[骰子]",
    "rps": "[猜拳]",
}

#: 模板占位符：``{name}``，名字是标识符。
PLACEHOLDER_RE = re.compile(r"\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}")
#: 接收人 uid 的分隔符。
UID_SEPARATOR_RE = re.compile(r"[\s,;，；]+")
#: 私聊会话 id 的消息类型段（AstrBot `unified_msg_origin` 的第二段）。
PRIVATE_MESSAGE_TYPE = "FriendMessage"


# ---------------------------------------------------------------------------
# 模板与文案
# ---------------------------------------------------------------------------


def format_hours(hours: float) -> str:
    """把小时数渲染成人话：``12.0 -> "12"``，``11.5 -> "11.5"``。

    原实现有个细节要保留：极小的正数不能渲染成 ``0``（那会让「还剩 0 小时」
    看起来像没封），所以 `<0.05` 且 `>0` 时抬到 `0.1`。
    """
    try:
        value = float(hours)
    except (TypeError, ValueError):
        return "0"
    if not math.isfinite(value):
        return "0"
    rounded = round(max(value, 0.0), 1)
    if rounded <= 0.0 < value:
        rounded = 0.1
    text = f"{rounded:.1f}"
    return text[:-2] if text.endswith(".0") else text


def render_template(template: str, values: Mapping[str, Any]) -> str:
    """替换 ``{name}`` 占位符。**未知占位符原样保留**（原实现同）。

    保留未知占位符是有意的：模板里写错一个字段名时，用户能从回执里直接看到
    ``{typo}`` 而发现问题，比替换成空串后「那句话莫名消失」好查得多。
    """

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in values:
            return str(values.get(key, ""))
        return match.group(0)

    return PLACEHOLDER_RE.sub(replace, str(template or ""))


def template_uses(template: str, key: str) -> bool:
    """模板里有没有某个占位符。"""
    return any(match.group(1) == key for match in PLACEHOLDER_RE.finditer(str(template or "")))


def render_complaint(
    *,
    content: str,
    accused: str,
    reason: str,
    sender_id: str = "",
    sender_name: str = "",
    session_id: str = "",
    evidence: str = "",
    template: str = DEFAULT_TEMPLATE,
) -> str:
    """把一次告状渲染成正文。

    模板没用到 ``{evidence}`` 时，证据**追加在末尾** —— 老模板（写证据功能
    之前配的）不能因为没这个占位符就把证据丢掉。
    """
    rendered = render_template(
        template or DEFAULT_TEMPLATE,
        {
            "accused": accused,
            "reason": reason,
            "content": content,
            "sender_id": sender_id,
            "sender_name": sender_name,
            "session_id": session_id,
            "evidence": evidence,
        },
    )
    if evidence and not template_uses(template or DEFAULT_TEMPLATE, "evidence"):
        rendered = f"{rendered}\n{evidence}"
    return rendered


def render_ban_message(template: str, remaining_hours: float) -> str:
    """封禁提示。"""
    return render_template(
        template or DEFAULT_BAN_MESSAGE_TEMPLATE,
        {"banned_time": format_hours(remaining_hours)},
    )


def clean_text(value: Any) -> str:
    """去空白。``None`` → 空串。"""
    if value is None:
        return ""
    return str(value).strip()


def parse_receiver_uids(raw: Any) -> list[str]:
    """解析接收人列表。接受 list 或「逗号/分号/空白」混排的字符串，去重保序。"""
    if isinstance(raw, (list, tuple, set)):
        text = "\n".join(str(item) for item in raw if item is not None)
    elif isinstance(raw, str):
        text = raw
    else:
        return []
    seen: set[str] = set()
    uids: list[str] = []
    for uid in UID_SEPARATOR_RE.split(text):
        value = uid.strip()
        if value and value not in seen:
            seen.add(value)
            uids.append(value)
    return uids


def private_session_id(platform_id: str, uid: str) -> str:
    """AstrBot 的私聊会话 id 形状：``平台:FriendMessage:uid``。

    保留它是为了 `message.send_text` 的 `chat_id` 能直接复用原参数。
    """
    return f"{platform_id}:{PRIVATE_MESSAGE_TYPE}:{uid}"


# ---------------------------------------------------------------------------
# 证据
# ---------------------------------------------------------------------------


def flatten_segments(message: Any, *, limit: int = EVIDENCE_TEXT_LIMIT) -> str:
    """把消息段压成一行文本。

    文本段原样，@ 段写 ``@id``（``all`` → ``@全体成员``），其余段用
    `EVIDENCE_SEGMENT_LABELS` 里的占位符。超长按 ``limit`` 截断并标注。
    """
    if isinstance(message, str):
        body = message.strip()
    elif isinstance(message, list):
        parts: list[str] = []
        for segment in message:
            if not isinstance(segment, Mapping):
                continue
            seg_type = str(segment.get("type") or "")
            raw_data = segment.get("data")
            data = raw_data if isinstance(raw_data, Mapping) else {}
            if seg_type == "text":
                parts.append(str(data.get("text") or ""))
            elif seg_type == "at":
                target = str(data.get("qq") or "").strip()
                parts.append("@全体成员" if target == "all" else f"@{target or '?'}")
            else:
                parts.append(EVIDENCE_SEGMENT_LABELS.get(seg_type, f"[{seg_type or '未知'}]"))
        body = "".join(parts).strip()
    else:
        body = ""
    if limit and len(body) > limit:
        return body[:limit] + "…（已截断）"
    return body


def evidence_sender(entry: Mapping[str, Any]) -> tuple[str, str]:
    """证据条目的 ``(昵称, id)``。"""
    raw = entry.get("sender")
    sender = raw if isinstance(raw, Mapping) else {}
    name = str(sender.get("card") or sender.get("nickname") or "").strip()
    uid = str(sender.get("user_id") or "").strip()
    return name, uid


def format_evidence_entry(entry: Mapping[str, Any], *, limit: int = EVIDENCE_TEXT_LIMIT) -> str:
    """一条证据：``[时间] 昵称(id)：内容``。"""
    name, uid = evidence_sender(entry)
    if name and uid:
        who = f"{name}({uid})"
    else:
        who = name or uid or "未知用户"

    stamp = entry.get("time")
    when = "--"
    if isinstance(stamp, (int, float)) and stamp > 0:
        try:
            when = time.strftime(EVIDENCE_TIME_FORMAT, time.localtime(stamp))
        except (OverflowError, OSError, ValueError):
            when = "--"

    body = flatten_segments(entry.get("message"), limit=limit)
    if not body:
        body = clean_text(entry.get("raw_message"))[:limit] if limit else clean_text(entry.get("raw_message"))
    return f"[{when}] {who}：{body or '[空消息]'}"


def format_evidence(entries: Sequence[Mapping[str, Any]], *, limit: int = EVIDENCE_TEXT_LIMIT) -> str:
    """整块证据。空列表返回空串（调用方据此决定要不要带证据段）。"""
    if not entries:
        return ""
    lines = [f"——最近 {len(entries)} 条消息——"]
    lines.extend(format_evidence_entry(entry, limit=limit) for entry in entries)
    return "\n".join(lines)


def is_newest_first(entries: Sequence[Mapping[str, Any]]) -> bool:
    """判断历史是不是「最新在前」。

    不同 OneBot 实现返回顺序不一致（go-cqhttp 老序、NapCat 可能新序），
    原实现靠比较首尾时间戳猜，这里保留。少于两条带时间戳的判不出来 → False。
    """
    stamps = [
        entry["time"]
        for entry in entries
        if isinstance(entry, Mapping) and isinstance(entry.get("time"), (int, float))
    ]
    return len(stamps) >= 2 and stamps[0] > stamps[-1]


def normalize_history(entries: Any, count: int) -> list[dict[str, Any]]:
    """把历史接口的返回规整成「旧→新，取最后 count 条」。"""
    if not isinstance(entries, list):
        return []
    items = [entry for entry in entries if isinstance(entry, dict)]
    if is_newest_first(items):
        items.reverse()
    return items[-count:] if count > 0 else []


# ---------------------------------------------------------------------------
# 封禁（原插件 `_record_violation` / `_get_ban_remaining_hours` / `_lift_ban`）
# ---------------------------------------------------------------------------


def blocked_with_reason(reason: str) -> Any:
    """构造一个「拦下并说明原因」的结论。

    宿主的 `Blocked` 在协议 v4 起多了 `silent` 字段（默认 ``False``）。
    本插件的语义是**必须让用户看到原因**，所以这里显式把 ``silent`` 按到
    ``False`` —— 不依赖缺省值，也不假设宿主一定有这个字段
    （老宿主没有它时 `hasattr` 为假，跳过即可，行为与原版一致）。
    """
    outcome = Blocked(reason=reason)
    if hasattr(outcome, "silent"):
        outcome.silent = False
    return outcome


def sender_key(platform_id: str, sender_id: str) -> str:
    """封禁表的键：``平台:uid``。空 uid 返回空串（表示「不知道是谁」）。"""
    uid = clean_text(sender_id)
    if not uid:
        return ""
    return f"{clean_text(platform_id) or 'unknown'}:{uid}"


@dataclass
class BanTable:
    """违规记录 + 封禁截止时间。

    ``clock`` 可注入，测试不用真等一小时。所有时间都用「时间戳秒」表示。
    """

    window_hours: float = DEFAULT_BAN_WINDOW_HOURS
    max_violations: int = DEFAULT_BAN_MAX_VIOLATIONS
    duration_hours: float = DEFAULT_BAN_DURATION_HOURS
    clock: Callable[[], float] = field(default=time.time)
    violations: dict[str, list[float]] = field(default_factory=dict)
    bans: dict[str, float] = field(default_factory=dict)

    # -- 判定 -----------------------------------------------------------

    def _settings_ok(self) -> bool:
        """三个参数里任何一个无效 → 整套封禁逻辑关闭（原实现同）。"""
        return (
            self.window_hours > 0
            and self.max_violations >= 1
            and self.duration_hours > 0
        )

    def remaining_hours(self, key: str) -> float | None:
        """还要封多久（小时）。没封或已过期返回 ``None``。

        过期时**顺手清掉**那条记录（原实现也这么做，避免字典无限长）。
        """
        until = self.bans.get(key)
        if until is None:
            return None
        now = self.clock()
        if until > now:
            return (until - now) / SECONDS_PER_HOUR
        self.bans.pop(key, None)
        return None

    def is_banned(self, key: str) -> bool:
        return self.remaining_hours(key) is not None

    # -- 变更 -----------------------------------------------------------

    def record_violation(self, key: str) -> float | None:
        """记一次违规。达到阈值则封禁并返回时长（小时），否则 ``None``。

        窗口外的旧违规先被剔掉（滑动窗口），已封禁期间不再累计 —— 原实现
        `if self._bans.get(key, 0.0) > now: return None` 就是这个意思。
        """
        if not key or not self._settings_ok():
            return None
        now = self.clock()
        if self.bans.get(key, 0.0) > now:
            return None

        window_seconds = self.window_hours * SECONDS_PER_HOUR
        stamps = [
            stamp
            for stamp in self.violations.get(key, [])
            if now - stamp < window_seconds
        ]
        stamps.append(now)
        if len(stamps) >= self.max_violations:
            self.violations.pop(key, None)
            self.bans[key] = now + self.duration_hours * SECONDS_PER_HOUR
            return self.duration_hours
        self.violations[key] = stamps
        return None

    def lift(self, uid: str) -> list[str]:
        """解除某个 uid 的封禁并清空违规记录，返回受影响的键。

        ``uid`` 可以带平台前缀（``qq:123``）也可以只有数字 —— 原实现两者都认。
        """
        needle = clean_text(uid)
        if not needle:
            return []

        def matches(key: str) -> bool:
            return key == needle or key.endswith(f":{needle}")

        keys = {key for key in self.bans if matches(key)} | {
            key for key in self.violations if matches(key)
        }
        for key in keys:
            self.bans.pop(key, None)
            self.violations.pop(key, None)
        return sorted(keys)

    def list_active(self) -> list[tuple[str, float]]:
        """当前仍被封的 ``(key, 剩余小时)``，按 key 排序。"""
        out: list[tuple[str, float]] = []
        for key in sorted(self.bans):
            remaining = self.remaining_hours(key)
            if remaining is not None:
                out.append((key, remaining))
        return out

    # -- 序列化 ---------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {"violations": self.violations, "bans": self.bans}

    @classmethod
    def from_dict(
        cls,
        data: Any,
        *,
        window_hours: float = DEFAULT_BAN_WINDOW_HOURS,
        max_violations: int = DEFAULT_BAN_MAX_VIOLATIONS,
        duration_hours: float = DEFAULT_BAN_DURATION_HOURS,
        clock: Callable[[], float] | None = None,
    ) -> "BanTable":
        """恢复状态。过期封禁与窗口外违规在加载时就剔掉。"""
        table = cls(
            window_hours=window_hours,
            max_violations=max_violations,
            duration_hours=duration_hours,
            clock=clock if clock is not None else time.time,
        )
        if not isinstance(data, Mapping):
            return table
        now = table.clock()
        window_seconds = window_hours * SECONDS_PER_HOUR

        raw_violations = data.get("violations")
        if isinstance(raw_violations, Mapping):
            for key, stamps in raw_violations.items():
                if not isinstance(stamps, list):
                    continue
                cleaned = [
                    float(stamp)
                    for stamp in stamps
                    if isinstance(stamp, (int, float))
                    and (window_hours <= 0 or now - float(stamp) < window_seconds)
                ]
                if cleaned:
                    table.violations[str(key)] = cleaned

        raw_bans = data.get("bans")
        if isinstance(raw_bans, Mapping):
            for key, until in raw_bans.items():
                if isinstance(until, (int, float)) and float(until) > now:
                    table.bans[str(key)] = float(until)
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
        restored = BanTable.from_dict(
            data,
            window_hours=self.window_hours,
            max_violations=self.max_violations,
            duration_hours=self.duration_hours,
            clock=self.clock,
        )
        self.violations = restored.violations
        self.bans = restored.bans
        return True

    def save(self, path: Path | str) -> bool:
        target = Path(path)
        temporary = target.with_name(target.name + ".tmp")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_bytes(
                json.dumps(self.to_dict(), ensure_ascii=False).encode("utf-8")
            )
            temporary.replace(target)
            return True
        except OSError:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            return False


def render_ban_list(entries: Sequence[tuple[str, float]]) -> str:
    """`/tattle_bans` 的文本。"""
    if not entries:
        return "当前没有被封禁的用户。"
    lines = [f"{key}：剩余 {format_hours(hours)} 小时" for key, hours in entries]
    return "当前封禁列表：\n" + "\n".join(lines)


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


def _flag(raw: Any, default: bool) -> bool:
    """配置里的布尔。字符串按「非空且不是 0/false/no/off」为真。"""
    if raw is None:
        return default
    if isinstance(raw, str):
        return raw.strip().lower() not in {"", "0", "false", "no", "off"}
    return bool(raw)


def _number(raw: Any, default: float) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="LLM 告状机：告状文案 + 证据格式化 + 违规封禁（私聊发送与合并转发需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS, plugin_api.CAP_HOOKS],
)
class TattlePlugin:
    """告状机。"""

    def __init__(self) -> None:
        config = _load_config()
        self.template = str(config.get("message_template") or DEFAULT_TEMPLATE)
        self.ban_template = str(
            config.get("ban_message_template") or DEFAULT_BAN_MESSAGE_TEMPLATE
        )
        self.receivers = parse_receiver_uids(config.get("receiver_uids"))
        self.evidence_enabled = _flag(config.get("forward_recent_messages"), True)
        self.evidence_count = min(
            MAX_EVIDENCE_COUNT,
            max(1, int(_number(config.get("recent_message_count"), DEFAULT_EVIDENCE_COUNT))),
        )
        self.ban_exempt_admins = _flag(
            config.get("ban_exempt_admins"), DEFAULT_BAN_EXEMPT_ADMINS
        )
        self.ban = BanTable(
            window_hours=_number(config.get("ban_window_hours"), DEFAULT_BAN_WINDOW_HOURS),
            max_violations=int(
                _number(config.get("ban_max_violations"), DEFAULT_BAN_MAX_VIOLATIONS)
            ),
            duration_hours=_number(
                config.get("ban_duration_hours"), DEFAULT_BAN_DURATION_HOURS
            ),
        )
        state_path = str(config.get("state_path") or "").strip()
        self.state_path = Path(state_path).expanduser() if state_path else None
        if self.state_path is not None:
            self.ban.load(self.state_path)

    # -- 内部 -----------------------------------------------------------

    def _persist(self) -> None:
        if self.state_path is not None:
            self.ban.save(self.state_path)

    @staticmethod
    def _platform_of(context: Mapping[str, Any] | None) -> str:
        ctx = context if isinstance(context, Mapping) else {}
        return clean_text(ctx.get("platform"))

    def _key_of(self, context: Mapping[str, Any] | None) -> str:
        ctx = context if isinstance(context, Mapping) else {}
        return sender_key(self._platform_of(ctx), clean_text(ctx.get("sender_id")))

    async def _context(self) -> dict[str, Any]:
        import platform_api

        try:
            value = await platform_api.call("session.context", plugin_id=PLUGIN_ID)
        except platform_api.PlatformCapabilityMissing:
            return {}
        return dict(value) if isinstance(value, Mapping) else {}

    # -- 钩子：禁言闸 ---------------------------------------------------

    @hook("on_turn_begin", priority=10000)
    async def enforce_ban(self, ctx):
        """被封禁的用户，本轮直接拦下并说明原因。

        `priority=10000` 是**故意的大**：原插件也用 10000，因为这条要在一切
        其他钩子（人格注入、限流、唤醒词）之前跑 —— 让被封的人连模型都没碰到。
        `silent=False` 也是故意的：用户有权知道「我在被封禁，还剩几小时」，
        静默会让人以为机器人坏了。
        """
        payload = ctx.payload if isinstance(ctx.payload, Mapping) else {}
        ident = payload.get("ident") if isinstance(payload.get("ident"), Mapping) else {}
        key = sender_key(
            clean_text(ident.get("platform")), clean_text(ident.get("sender_id"))
        )
        if not key:
            return Continue()

        remaining = self.ban.remaining_hours(key)
        if remaining is None:
            return Continue()

        if self.ban_exempt_admins and bool(payload.get("is_admin")):
            return Continue()

        # `silent=False` 显式写出来，不依赖缺省值：宿主的 `Blocked` 新增了
        # `silent` 字段（协议 v4「拦下但一个字都不发」），而本插件的语义是
        # **必须告诉用户原因**。显式传 False 之后，哪天缺省值变了也不会静默。
        return blocked_with_reason(
            render_ban_message(self.ban_template, remaining)
        )

    # -- 工具 -----------------------------------------------------------

    @tool(
        "complain_to_receivers",
        "把一次群友的过分行为告状给配置的接收人（私聊发文本）。"
        "仅当用户明确要求「告状 / 投诉 / 报告给管理员」或行为确实越界时调用，"
        "不要因为普通玩笑就告状。反复告状会触发对该发送者的自动封禁。",
        {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "告状正文：发生了什么、想怎么处理（必填）"},
                "accused": {"type": "string", "description": "被告状的人：昵称 / id / 简短描述"},
                "reason": {"type": "string", "description": "为什么要告状"},
                "receiver_uids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：覆盖配置里的接收人列表",
                },
                "evidence": {
                    "type": "array",
                    "items": {},
                    "description": "可选：最近消息列表（OneBot 形状），作为证据附上。宿主不能自己拉历史",
                },
            },
            "required": ["content"],
        },
    )
    async def complain_to_receivers(self, args: Mapping[str, Any] | None = None):
        import platform_api

        args = args or {}
        content = clean_text(args.get("content"))
        accused = clean_text(args.get("accused")) or "未说明"
        reason = clean_text(args.get("reason")) or "未说明"
        if not content:
            return {"ok": False, "error": "content 不能为空：告状必须有正文"}

        context = await self._context()
        platform_id = self._platform_of(context)
        sender_id = clean_text(context.get("sender_id"))
        sender_name = clean_text(context.get("sender_name") or context.get("nickname"))
        session_id = clean_text(context.get("session_id") or context.get("chat_id"))
        key = self._key_of(context)

        # 1. 记违规（可能触发封禁）
        duration = self.ban.record_violation(key) if key else None
        self._persist()
        ban_note = ""
        if duration is not None:
            ban_note = (
                "另外，该发送者已因反复违规被封禁 "
                f"{format_hours(duration)} 小时，期间无法与机器人交互。"
            )

        # 2. 接收人
        receivers = parse_receiver_uids(args.get("receiver_uids")) or self.receivers
        if not receivers:
            return {
                "ok": False,
                "error": "receiver_uids 未配置：请先在 plugin.toml 的 [config].receiver_uids 里填接收人",
                "ban_note": ban_note,
                "banned_hours": duration,
            }

        # 3. 证据
        entries: list[dict[str, Any]] = []
        history_missing = False
        evidence_arg = args.get("evidence")
        if self.evidence_enabled:
            if isinstance(evidence_arg, list):
                entries = normalize_history(evidence_arg, self.evidence_count)
            else:
                history_missing = True
        evidence_text = format_evidence(entries) if entries else ""

        # 4. 渲染（证据内联 —— 宿主没有合并转发能力）
        text = render_complaint(
            content=content,
            accused=accused,
            reason=reason,
            sender_id=sender_id,
            sender_name=sender_name,
            session_id=session_id,
            evidence=evidence_text,
            template=self.template,
        )

        # 5. 逐接收人发送
        sent: list[str] = []
        failed: list[dict[str, str]] = []
        for uid in receivers:
            chat_id = private_session_id(platform_id, uid) if platform_id else uid
            try:
                await platform_api.call(
                    "message.send_text",
                    plugin_id=PLUGIN_ID,
                    chat_id=chat_id,
                    text=text,
                )
            except platform_api.PlatformCapabilityMissing:
                raise
            except Exception as exc:  # noqa: BLE001 - 一个接收人失败不影响其他人
                failed.append({"uid": uid, "error": f"{type(exc).__name__}: {exc}"})
                continue
            sent.append(uid)

        return {
            "ok": not failed,
            "sent": sent,
            "failed": failed,
            "summary": f"告状完成：{len(sent)} 个成功，{len(failed)} 个失败。",
            "ban_note": ban_note,
            "banned_hours": duration,
            "evidence_count": len(entries),
            "text": text,
            "missing": ["qq.send_forward_card"] + (
                ["qq.get_group_msg_history"] if history_missing else []
            ),
            "note": (
                "证据已内联成文本发出去。宿主没有合并转发能力（qq.send_forward_card），"
                "所以没有做成卡片。"
            )
            if entries
            else "",
        }

    @tool(
        "tattle_bans",
        "列出当前被自动封禁的用户与剩余时长。管理员用。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def tattle_bans(self, args: Mapping[str, Any] | None = None):
        entries = self.ban.list_active()
        return {
            "ok": True,
            "count": len(entries),
            "text": render_ban_list(entries),
            "entries": [
                {"key": key, "remaining_hours": round(hours, 2)} for key, hours in entries
            ],
        }

    @tool(
        "tattle_unban",
        "解除某个用户的封禁并清空他的违规记录。uid 可以是 ``qq:123`` 或只有 ``123``。",
        {
            "type": "object",
            "properties": {"uid": {"type": "string", "description": "用户 id（可带平台前缀）"}},
            "required": ["uid"],
        },
    )
    async def tattle_unban(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        uid = clean_text(args.get("uid"))
        if not uid:
            return {"ok": False, "error": "用法：需要 uid（或 平台:uid）"}
        removed = self.ban.lift(uid)
        if removed:
            self._persist()
            return {
                "ok": True,
                "removed": removed,
                "text": "已解除封禁并清空违规记录：" + "、".join(removed),
            }
        return {"ok": False, "error": f"未找到与 {uid} 匹配的封禁或违规记录。", "removed": []}

    @tool(
        "tattle_ban_status",
        "查某个用户当前的封禁状态与违规次数。不发消息、不改状态。",
        {
            "type": "object",
            "properties": {
                "uid": {"type": "string", "description": "用户 id"},
                "platform": {"type": "string", "description": "平台名，缺省取会话上下文"},
            },
            "required": ["uid"],
        },
    )
    async def tattle_ban_status(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        uid = clean_text(args.get("uid"))
        if not uid:
            return {"ok": False, "error": "uid 不能为空"}
        context = await self._context() if not args.get("platform") else {}
        platform_id = clean_text(args.get("platform")) or self._platform_of(context)
        key = sender_key(platform_id, uid)
        remaining = self.ban.remaining_hours(key)
        return {
            "ok": True,
            "key": key,
            "banned": remaining is not None,
            "remaining_hours": round(remaining, 2) if remaining is not None else 0.0,
            "violations": len(self.ban.violations.get(key, [])),
            "threshold": self.ban.max_violations,
            "window_hours": self.ban.window_hours,
            "duration_hours": self.ban.duration_hours,
        }

    @tool(
        "tattle_render",
        "只渲染一条告状文案，不发送、不记违规。用户可以问「这样告状会长什么样」时用。",
        {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "accused": {"type": "string"},
                "reason": {"type": "string"},
                "evidence": {"type": "array", "items": {}},
            },
            "required": ["content"],
        },
    )
    async def tattle_render(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        content = clean_text(args.get("content"))
        if not content:
            return {"ok": False, "error": "content 不能为空"}
        entries = (
            normalize_history(args.get("evidence"), self.evidence_count)
            if isinstance(args.get("evidence"), list)
            else []
        )
        text = render_complaint(
            content=content,
            accused=clean_text(args.get("accused")) or "未说明",
            reason=clean_text(args.get("reason")) or "未说明",
            evidence=format_evidence(entries) if entries else "",
            template=self.template,
        )
        return {"ok": True, "text": text, "evidence_count": len(entries)}

    @tool(
        "tattle_capabilities",
        "查告状机需要哪些平台能力、当前缺哪些。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def tattle_capabilities(self, args: Mapping[str, Any] | None = None):
        import platform_api

        available = [a for a in REQUIRED_ACTIONS if platform_api.supports(a)]
        return {
            "ok": True,
            "required": list(REQUIRED_ACTIONS),
            "available": available,
            "missing": [a for a in REQUIRED_ACTIONS if a not in available],
            "unimplemented_actions": list(MISSING_ACTIONS),
            "receivers": len(self.receivers),
            "bans": len(self.ban.bans),
            "violations": len(self.ban.violations),
            "note": (
                "证据只能内联成文本（没有合并转发）；历史要调用方给（没有拉历史）。"
                "封禁与解禁是完整的。"
            ),
        }
