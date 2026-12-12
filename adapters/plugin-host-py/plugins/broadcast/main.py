"""广播助手（移植自 `astrbot_plugin_broadcast` v1.0.0）。

# 原插件解决什么问题

管理员引用一条消息，`/广播 <群聊|私聊|全部> <true|false>` 把它同时发到一批
「开了广播」的群/好友；发送时逐目标加随机延迟（防风控）、检查该目标最近十条
消息里有没有上一次广播（有则跳过，避免刷屏）、记下每个目标发出的消息 id，
以便过后 `/撤回广播` 按源消息批量撤回。另有 `/开启广播`、`/关闭广播`、
`/广播列表` 三个目标开关指令。

# AstrBot 的什么机制迫使它那样实现

1. **「发出去」和「查回来」都在平台适配器里。** `forward_group_single_msg`
   / `forward_friend_single_msg` / `delete_msg` / `get_group_msg_history`
   全是 OneBot action，插件只是拼参数。
2. **转发拿不到 message_id。** `forward_*_single_msg` 的返回值不带 id，原实现
   只能「发之前抓一次历史 → 发之后再抓一次 → 差集 + 发送者是自己 + 时间戳
   不早于 sent_at-2 → 再用消息指纹确认唯一」。这一整套取证逻辑是本插件最重
   的部分，也是 `BroadcastState` 要持久化的原因。
3. **「定时广播」其实是「异步跑 + 回报」。** `asyncio.create_task` 起后台任务，
   另起一个 task 等它跑完再发汇总；`terminate()` 里取消。AstrBot 没有比这更
   轻的定时通道。
4. **配置即状态。** `disable_gids` / `disable_uids` 直接存在插件配置里，
   每次开关都 `save_config()`。

# Jarvis 里换成什么

- **判定与状态全部保留，且是可测的纯函数**：`parse_scope` /
  `parse_target_and_index` / `message_fingerprint` / `message_sort_key` /
  `BroadcastState`（记录、批次、裁剪、持久化）/ `decide_duplicate`
  / `plan_broadcast` / `render_summary`。
- **随机延迟变成计划里的显式字段**：`plan_broadcast()` 给每个目标算出
  `delay` 与 `action`，调度由宿主或调用方执行。`rng` 可注入，测试不用等。
- **平台调用走 `platform_api`**：`session.context`（拿发送者/群）+
  `message.send_text`（文本广播）。**转发原消息与撤回需要的动作宿主还没有**，
  见下面「缺什么」。

# 缺什么（partial）

`platform_api.CATALOG` 里没有这几个动作，而 `platform_api.py` 属于宿主契约
文件，本插件不去改它。所以：

| 需要的能力 | 原实现用的 OneBot action | 现状 |
|---|---|---|
| 列群 / 列好友 | `get_group_list` / `get_friend_list` | 缺 → 目标清单必须由调用方给（工具参数 `targets`） |
| 转发原消息 | `forward_group_single_msg` | 缺 → 降级为 `message.send_text` 发文本，`forwarded=false` |
| 撤回 | `delete_msg` | 缺 → `broadcast_recall` 只返回「要撤哪些」，不真撤 |
| 拉历史（查重） | `get_group_msg_history` | 缺 → 查重退化为「按上次记录判断」，`history_checked=false` |

这些缺口都**显式写进返回值的 `missing` 里**，不假装成功。
"""

from __future__ import annotations

import hashlib
import json
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import platform_api
import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "broadcast"
VERSION = "1.0.0"

#: 真正会调用的平台动作（必须在 CATALOG 里，测试会核）。
REQUIRED_ACTIONS: tuple[str, ...] = (
    "session.context",
    "message.send_text",
)

#: 本插件需要、但 `platform_api.CATALOG` 里**没有**的动作。
#: 写在这里是为了让缺口可核对：宿主补上这些动作后，本文件另需接上调用点。
MISSING_ACTIONS: tuple[str, ...] = (
    "qq.list_targets",       # get_group_list + get_friend_list
    "qq.forward_message",    # forward_group_single_msg / forward_friend_single_msg
    "qq.delete_message",     # delete_msg
    "qq.get_message_history",  # get_group_msg_history / get_friend_msg_history
)

# ---------------------------------------------------------------------------
# 范围与目标
# ---------------------------------------------------------------------------

SCOPE_GROUP = "group"
SCOPE_FRIEND = "friend"
SCOPE_ALL = "all"

#: 范围别名表，顺序即文档顺序。原插件是 `BroadcastScope` 枚举的 aliases。
SCOPE_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (SCOPE_GROUP, ("群", "群聊", "g", "group")),
    (SCOPE_FRIEND, ("好友", "私聊", "f", "friend")),
    (SCOPE_ALL, ("全部", "a", "all")),
)

SCOPE_DISPLAY = {SCOPE_GROUP: "群聊", SCOPE_FRIEND: "私聊", SCOPE_ALL: "全部"}

TARGET_GROUP = "group"
TARGET_FRIEND = "friend"


def parse_scope(text: str = "") -> str:
    """解析 `/广播` 的范围参数。空文本默认群聊（原插件行为）。

    Raises:
        ValueError: 参数无法识别。
    """
    value = str(text or "").strip().lower()
    if not value:
        return SCOPE_GROUP
    for scope, aliases in SCOPE_ALIASES:
        if value in aliases:
            return scope
    raise ValueError(f"未知的广播范围: {text!r}（可用：群聊 / 私聊 / 全部）")


def scope_target_types(scope: str) -> tuple[str, ...]:
    """范围包含哪些目标类型。"""
    if scope == SCOPE_GROUP:
        return (TARGET_GROUP,)
    if scope == SCOPE_FRIEND:
        return (TARGET_FRIEND,)
    return (TARGET_GROUP, TARGET_FRIEND)


def parse_target_type(
    text: str = "", *, strict: bool = False, default: str = TARGET_GROUP
) -> str | None:
    """解析「群 / 好友」。`strict=True` 时不认识的返回 ``None``。"""
    value = str(text or "").strip().lower()
    if value in ("好友", "私聊", "friend", "f"):
        return TARGET_FRIEND
    if value in ("群聊", "群", "group", "g"):
        return TARGET_GROUP
    if strict and value:
        return None
    return default


def parse_target_and_index(
    first_argument: str = "", second_argument: str = ""
) -> tuple[str, int | None, str | None]:
    """解析 `/开启广播` `/关闭广播` 的两个参数。

    Returns:
        ``(目标类型, 序号或 None, 错误文案或 None)``。原实现逐字保留，包括
        「只给一个数字时按群聊序号」这条隐式规则。
    """
    first = str(first_argument or "").strip()
    second = str(second_argument or "").strip()
    if first.isdigit() and not second:
        index = int(first)
        if index <= 0:
            return TARGET_GROUP, None, "序号必须大于 0"
        return TARGET_GROUP, index, None
    if not first:
        return TARGET_GROUP, None, None

    target_type = parse_target_type(first, strict=True)
    if target_type is None:
        return TARGET_GROUP, None, "参数错误，格式：[群聊|私聊] [序号]"
    if not second:
        return target_type, None, None
    if not second.isdigit() or int(second) <= 0:
        return target_type, None, "序号必须是正整数"
    return target_type, int(second), None


def normalize_target(raw: Any) -> dict[str, Any] | None:
    """把一个目标写法归一成 ``{type, id, name}``。坏输入返回 ``None``。"""
    if isinstance(raw, Mapping):
        target_type = str(raw.get("type") or raw.get("target_type") or "").strip().lower()
        target_id = str(raw.get("id") or raw.get("target_id") or "").strip()
        name = str(raw.get("name") or "").strip()
    elif isinstance(raw, str):
        target_type, target_id, name = "", raw.strip(), ""
    else:
        return None
    if target_type not in (TARGET_GROUP, TARGET_FRIEND):
        target_type = TARGET_GROUP
    if not target_id:
        return None
    return {"type": target_type, "id": target_id, "name": name or target_id}


def normalize_targets(raw: Any) -> list[dict[str, Any]]:
    """批量归一 + 去重（保持顺序）。"""
    if isinstance(raw, str):
        raw = [item for item in raw.replace("\n", ",").split(",")]
    if not isinstance(raw, (list, tuple, set)):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        target = normalize_target(item)
        if target is None:
            continue
        key = target_key(target)
        if key in seen:
            continue
        seen.add(key)
        out.append(target)
    return out


def target_key(target: Mapping[str, Any]) -> str:
    """稳定 key：``group:123``。原插件 `BroadcastTarget.key` 同形。"""
    return f"{target.get('type') or TARGET_GROUP}:{target.get('id') or ''}"


def target_label(target: Mapping[str, Any]) -> str:
    name = str(target.get("name") or "").strip()
    target_id = str(target.get("id") or "").strip()
    return f"{name}（{target_id}）" if name and name != target_id else target_id or name


# ---------------------------------------------------------------------------
# 消息指纹（原实现 `_message_fingerprint`）
# ---------------------------------------------------------------------------

#: 指纹要忽略的字段：`cache`/`proxy`/`timeout` 每次都变，
#: `reply` 段的 `id` 指向另一条消息，与内容无关。
FINGERPRINT_DROP_KEYS = frozenset({"cache", "proxy", "timeout"})


def message_fingerprint(segments: Any) -> str | None:
    """把消息段列表规范化后取 SHA-256。

    原实现就是这么做的：同一段内容在「发之前查历史」与「发之后查历史」里
    `cache`/`proxy`/`timeout` 字段会不同，不剔掉就永远匹配不上。
    空/非法输入返回 ``None``（表示「不知道」，不是「空指纹」）。
    """
    if not isinstance(segments, (list, tuple)):
        return None
    normalized: list[dict[str, Any]] = []
    for segment in segments:
        if not isinstance(segment, Mapping):
            continue
        segment_type = str(segment.get("type") or "")
        raw_data = segment.get("data")
        data: dict[str, Any] = {}
        if isinstance(raw_data, Mapping):
            for key, value in raw_data.items():
                text_key = str(key)
                if text_key in FINGERPRINT_DROP_KEYS:
                    continue
                if segment_type == "reply" and text_key == "id":
                    continue
                data[text_key] = value
        normalized.append({"type": segment_type, "data": data})
    if not normalized:
        return None
    serialized = json.dumps(
        normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def message_sort_key(message: Mapping[str, Any]) -> tuple[int, int, int]:
    """按 ``time`` / ``message_seq`` / ``message_id`` 三级排序。

    原实现一模一样：某些 OneBot 实现只填其中一两个，缺的按 0 处理。
    """
    values: list[int] = []
    for key in ("time", "message_seq", "message_id"):
        try:
            values.append(int(message.get(key, 0)))
        except (TypeError, ValueError):
            values.append(0)
    return values[0], values[1], values[2]


def recent_message_ids(messages: Iterable[Mapping[str, Any]], count: int) -> list[str]:
    """取最近 ``count`` 条消息的 id（按时间倒序后取尾部窗口）。

    `count<=0` 返回空列表 —— 调用方据此关闭查重。
    """
    if count <= 0:
        return []
    items = [m for m in messages if isinstance(m, Mapping)]
    ordered = sorted(items, key=message_sort_key, reverse=True)[:count]
    return [str(m.get("message_id")) for m in ordered if m.get("message_id") is not None]


# ---------------------------------------------------------------------------
# 状态：记录 / 批次 / 裁剪 / 持久化
# ---------------------------------------------------------------------------

STATE_VERSION = 1


@dataclass
class BroadcastRecord:
    """一次成功广播的取证结果。"""

    self_id: str
    target_type: str
    target_id: str
    source_message_id: str
    broadcast_message_id: str
    sent_at: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "self_id": self.self_id,
            "target_type": self.target_type,
            "target_id": self.target_id,
            "source_message_id": self.source_message_id,
            "broadcast_message_id": self.broadcast_message_id,
            "sent_at": int(self.sent_at),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "BroadcastRecord | None":
        """反序列化。字段缺失/类型不对返回 ``None``（原实现同）。"""
        if not isinstance(data, Mapping):
            return None
        target_type = data.get("target_type")
        if target_type not in (TARGET_GROUP, TARGET_FRIEND):
            return None
        for key in ("self_id", "target_id", "source_message_id", "broadcast_message_id", "sent_at"):
            if data.get(key) is None:
                return None
        try:
            sent_at = int(data["sent_at"])
        except (TypeError, ValueError):
            return None
        return cls(
            self_id=str(data["self_id"]),
            target_type=str(target_type),
            target_id=str(data["target_id"]),
            source_message_id=str(data["source_message_id"]),
            broadcast_message_id=str(data["broadcast_message_id"]),
            sent_at=sent_at,
        )


def _target_state_key(self_id: str, target_type: str, target_id: str) -> str:
    return f"{self_id}:{target_type}:{target_id}"


def _campaign_key(self_id: str, source_message_id: Any) -> str:
    return f"{self_id}:{source_message_id}"


@dataclass
class BroadcastState:
    """最近记录 + 批次 + 裁剪。可持久化成 JSON。

    原实现把状态摊在 `BroadcastState` 类里直接读写文件；这里把「纯数据结构」
    与「磁盘 I/O」分开：`to_dict` / `from_dict` 是纯的，`load` / `save` 才碰盘。
    这样测试可以完全不落文件。
    """

    retention_count: int = 100
    last_records: dict[str, BroadcastRecord] = field(default_factory=dict)
    campaigns: dict[str, list[BroadcastRecord]] = field(default_factory=dict)

    # -- 查询 -----------------------------------------------------------

    def get_last_record(
        self, self_id: str, target_type: str, target_id: str
    ) -> BroadcastRecord | None:
        return self.last_records.get(_target_state_key(self_id, target_type, target_id))

    def get_campaign_records(self, self_id: str, source_message_id: Any) -> list[BroadcastRecord]:
        return list(self.campaigns.get(_campaign_key(self_id, source_message_id), ()))

    # -- 变更 -----------------------------------------------------------

    def add_record(self, record: BroadcastRecord) -> None:
        self.last_records[
            _target_state_key(record.self_id, record.target_type, record.target_id)
        ] = record
        campaign = self.campaigns.setdefault(
            _campaign_key(record.self_id, record.source_message_id), []
        )
        duplicate = any(
            item.target_type == record.target_type
            and item.target_id == record.target_id
            and item.broadcast_message_id == record.broadcast_message_id
            for item in campaign
        )
        if not duplicate:
            campaign.append(record)
        self.trim()

    def remove_record(self, record: BroadcastRecord) -> None:
        key = _target_state_key(record.self_id, record.target_type, record.target_id)
        latest = self.last_records.get(key)
        if latest and latest.broadcast_message_id == record.broadcast_message_id:
            self.last_records.pop(key, None)

        campaign_key = _campaign_key(record.self_id, record.source_message_id)
        remaining = [
            item
            for item in self.campaigns.get(campaign_key, [])
            if not (
                item.target_type == record.target_type
                and item.target_id == record.target_id
                and item.broadcast_message_id == record.broadcast_message_id
            )
        ]
        if remaining:
            self.campaigns[campaign_key] = remaining
        else:
            self.campaigns.pop(campaign_key, None)

    def trim(self) -> list[str]:
        """按批次最晚时间裁掉最早的多余批次，返回被丢掉的 key。"""
        excess = len(self.campaigns) - max(1, int(self.retention_count))
        if excess <= 0:
            return []
        ordered = sorted(
            self.campaigns,
            key=lambda key: max((r.sent_at for r in self.campaigns[key]), default=0),
        )
        dropped = ordered[:excess]
        for key in dropped:
            self.campaigns.pop(key, None)
        return dropped

    # -- 序列化 ---------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "last_records": {k: v.to_dict() for k, v in self.last_records.items()},
            "campaigns": {
                k: [r.to_dict() for r in records] for k, records in self.campaigns.items()
            },
        }

    @classmethod
    def from_dict(cls, data: Any, *, retention_count: int = 100) -> "BroadcastState":
        """从 JSON 结构恢复。坏结构按空状态处理 —— 状态坏了不该让插件加载失败。"""
        state = cls(retention_count=retention_count)
        if not isinstance(data, Mapping):
            return state
        raw_last = data.get("last_records")
        if isinstance(raw_last, Mapping):
            for key, raw in raw_last.items():
                record = BroadcastRecord.from_dict(raw)
                if record is not None:
                    state.last_records[str(key)] = record
        raw_campaigns = data.get("campaigns")
        if isinstance(raw_campaigns, Mapping):
            for key, raw_list in raw_campaigns.items():
                if not isinstance(raw_list, list):
                    continue
                records = [
                    r for r in (BroadcastRecord.from_dict(item) for item in raw_list) if r
                ]
                if records:
                    state.campaigns[str(key)] = records
        state.trim()
        return state

    def load(self, path: Path | str) -> bool:
        """从磁盘读。返回是否读到了有效状态。"""
        target = Path(path)
        try:
            raw = target.read_bytes()
        except OSError:
            return False
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return False
        restored = BroadcastState.from_dict(data, retention_count=self.retention_count)
        self.last_records = restored.last_records
        self.campaigns = restored.campaigns
        return True

    def save(self, path: Path | str) -> bool:
        """原子写盘（先写 .tmp 再 replace）。返回是否成功。"""
        target = Path(path)
        temporary = target.with_suffix(f"{target.suffix}.tmp")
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


# ---------------------------------------------------------------------------
# 目标开关（原插件把它塞在配置里，这里做成显式对象）
# ---------------------------------------------------------------------------


class DisabledTargets:
    """被关掉广播的目标集合。原实现是配置里的 `disable_gids` / `disable_uids`。"""

    def __init__(self, groups: Iterable[Any] = (), friends: Iterable[Any] = ()) -> None:
        self.groups: list[str] = []
        self.friends: list[str] = []
        for item in groups:
            self.disable(TARGET_GROUP, item)
        for item in friends:
            self.disable(TARGET_FRIEND, item)

    def _bucket(self, target_type: str) -> list[str]:
        return self.groups if target_type == TARGET_GROUP else self.friends

    def is_disabled(self, target_type: str, target_id: Any) -> bool:
        return str(target_id) in self._bucket(target_type)

    def disable(self, target_type: str, target_id: Any) -> bool:
        """关掉一个目标。已关掉返回 ``False``（原插件的 changed 语义）。"""
        bucket = self._bucket(target_type)
        value = str(target_id)
        if value in bucket:
            return False
        bucket.append(value)
        return True

    def enable(self, target_type: str, target_id: Any) -> bool:
        """打开一个目标。本来就没关返回 ``False``。"""
        bucket = self._bucket(target_type)
        value = str(target_id)
        if value not in bucket:
            return False
        bucket.remove(value)
        return True

    def to_dict(self) -> dict[str, list[str]]:
        return {"disable_gids": list(self.groups), "disable_uids": list(self.friends)}


# ---------------------------------------------------------------------------
# 计划：把「一次广播」拆成可执行的步骤
# ---------------------------------------------------------------------------


@dataclass
class BroadcastStep:
    """一个目标的发送计划。"""

    target: dict[str, Any]
    action: str
    params: dict[str, Any]
    delay: float
    skipped: bool = False
    skip_reason: str = ""
    forwarded: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": dict(self.target),
            "action": self.action,
            "params": dict(self.params),
            "delay": round(self.delay, 4),
            "skipped": self.skipped,
            "skip_reason": self.skip_reason,
            "forwarded": self.forwarded,
        }


def decide_duplicate(
    *,
    state: BroadcastState,
    self_id: str,
    target: Mapping[str, Any],
    history: Sequence[Mapping[str, Any]] | None,
    history_count: int,
    skip_recent: bool,
) -> tuple[bool, str]:
    """判断该目标是否要因「上次广播还在最近消息里」而跳过。

    Returns:
        ``(是否跳过, 原因)``。判定顺序与原实现一致：

        1. `skip_recent=False` → 不跳过；
        2. `history_count<=0` → 不跳过（用户关掉了查重）；
        3. 没有上一次记录 → 不跳过；
        4. 历史拿不到（``history is None``）→ 不跳过，但原因里说明没查；
        5. 上次的 broadcast_message_id 出现在最近 N 条里 → 跳过。
    """
    if not skip_recent:
        return False, ""
    if history_count <= 0:
        return False, ""
    previous = state.get_last_record(
        self_id, str(target.get("type") or TARGET_GROUP), str(target.get("id") or "")
    )
    if previous is None:
        return False, ""
    if history is None:
        return False, "history_unavailable"
    recent = recent_message_ids(history, history_count)
    if previous.broadcast_message_id in recent:
        return True, "previous_broadcast_in_recent_history"
    return False, ""


def plan_broadcast(
    *,
    targets: Sequence[Mapping[str, Any]],
    text: str,
    scope: str = SCOPE_GROUP,
    disabled: DisabledTargets | None = None,
    state: BroadcastState | None = None,
    history_by_target: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    history_count: int = 10,
    skip_source: bool = True,
    skip_recent: bool = True,
    source_target: Mapping[str, Any] | None = None,
    self_id: str = "",
    max_delay: float = 1.1,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """算出「发给谁、发什么、隔多久」。

    这是原 `BroadcastService.broadcast()` 的**纯逻辑前半段**：遍历、
    过滤、查重全在这里，真正的平台调用留给 `execute_broadcast()`。

    Returns:
        ``{"steps": [...], "skipped": [...], "stats": {...}}``。
    """
    generator = rng or random.Random()
    dis = disabled or DisabledTargets()
    st = state or BroadcastState()
    include = scope_target_types(scope)
    focus_key = target_key(source_target) if source_target else ""

    steps: list[BroadcastStep] = []
    for target in targets:
        normalized = normalize_target(target)
        if normalized is None:
            continue
        if normalized["type"] not in include:
            continue
        key = target_key(normalized)
        if dis.is_disabled(normalized["type"], normalized["id"]):
            steps.append(
                BroadcastStep(
                    target=normalized,
                    action="",
                    params={},
                    delay=0.0,
                    skipped=True,
                    skip_reason="target_disabled",
                )
            )
            continue
        if skip_source and focus_key and key == focus_key:
            steps.append(
                BroadcastStep(
                    target=normalized,
                    action="",
                    params={},
                    delay=0.0,
                    skipped=True,
                    skip_reason="source_conversation",
                )
            )
            continue
        history = (history_by_target or {}).get(key)
        duplicate, reason = decide_duplicate(
            state=st,
            self_id=self_id,
            target=normalized,
            history=history,
            history_count=history_count,
            skip_recent=skip_recent,
        )
        if duplicate:
            steps.append(
                BroadcastStep(
                    target=normalized,
                    action="",
                    params={},
                    delay=0.0,
                    skipped=True,
                    skip_reason=reason,
                )
            )
            continue

        delay = generator.uniform(0.0, max(0.0, float(max_delay)))
        steps.append(
            BroadcastStep(
                target=normalized,
                action="message.send_text",
                params={"chat_id": normalized["id"], "text": str(text)},
                delay=delay,
                skip_reason=reason,  # 非空表示「查重没查成」，不是跳过
            )
        )

    pending = [step for step in steps if not step.skipped]
    return {
        # 对外一律给 dict：工具返回值要过 JSON，dataclass 到那儿会变成字符串。
        "steps": [step.to_dict() for step in steps],
        "send_count": len(pending),
        "skipped_count": len(steps) - len(pending),
        "stats": {
            "total": len(steps),
            "planned": len(pending),
            "skipped": len(steps) - len(pending),
            "scope": scope,
            "history_checked": history_by_target is not None and bool(pending),
        },
        "missing": list(MISSING_ACTIONS),
    }


def render_summary(result: Mapping[str, Any]) -> str:
    """把执行结果渲染成一句人话。原实现 `report_result()` 的文案。"""
    sent = int(result.get("sent", 0))
    skipped = int(result.get("skipped", 0))
    failed = int(result.get("failed", 0))
    unresolved = int(result.get("unresolved", 0))
    text = f"广播完成：成功 {sent}，跳过 {skipped}，失败 {failed}，未记录 {unresolved}"
    if result.get("cancelled"):
        text += "（中途取消）"
    return text


def render_target_list(
    targets: Sequence[Mapping[str, Any]], disabled: DisabledTargets | None = None
) -> str:
    """`/广播列表` 的文本：开启广播 / 关闭广播两段。"""
    dis = disabled or DisabledTargets()
    enabled: list[str] = []
    closed: list[str] = []
    for index, raw in enumerate(targets, 1):
        target = normalize_target(raw)
        if target is None:
            continue
        line = f"{index}. {target_label(target)}"
        if dis.is_disabled(target["type"], target["id"]):
            closed.append(line)
        else:
            enabled.append(line)
    scope_text = "群聊" if all(
        (normalize_target(t) or {}).get("type") == TARGET_GROUP for t in targets
    ) else "会话"
    body = f"【{scope_text}开启广播】\n" + ("\n".join(enabled) or "无")
    body += f"\n\n【{scope_text}关闭广播】\n" + ("\n".join(closed) or "无")
    return body


# ---------------------------------------------------------------------------
# 执行（唯一碰平台的地方）
# ---------------------------------------------------------------------------


async def execute_broadcast(
    plan: Mapping[str, Any],
    *,
    self_id: str,
    source_message_id: str,
    state: BroadcastState,
    platform_call: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """按计划逐个发送，并记下取证结果。

    每个目标发一条 `message.send_text`。平台返回值里若带 ``message_id``
    就记进状态（这样 `/撤回广播` 有 id 可用）；不带就记「未记录」——
    **不编造 id**，那是原实现踩过的坑（`unresolved_targets`）。
    """
    call = platform_call or platform_api.call
    sent = 0
    failed = 0
    unresolved = 0
    failures: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []

    for step in plan.get("steps", []):
        if step.get("skipped"):
            continue
        target = step["target"]
        try:
            response = await call(
                step["action"], plugin_id=PLUGIN_ID, **step["params"]
            )
        except platform_api.PlatformCapabilityMissing:
            raise
        except Exception as exc:  # noqa: BLE001 - 单个目标失败不影响其他目标
            failed += 1
            failures.append({"target": target, "reason": f"{type(exc).__name__}: {exc}"})
            continue

        message_id = ""
        if isinstance(response, Mapping):
            message_id = str(response.get("message_id") or "").strip()
        if message_id:
            record = BroadcastRecord(
                self_id=str(self_id),
                target_type=str(target["type"]),
                target_id=str(target["id"]),
                source_message_id=str(source_message_id),
                broadcast_message_id=message_id,
                sent_at=int(time.time()),
            )
            state.add_record(record)
            records.append(record.to_dict())
            sent += 1
        else:
            unresolved += 1

    return {
        "sent": sent,
        "unresolved": unresolved,
        "failed": failed,
        "skipped": int(plan.get("skipped_count", 0)),
        "failures": failures,
        "records": records,
        "forwarded": False,
        "missing": list(MISSING_ACTIONS),
    }


def plan_recall(state: BroadcastState, *, self_id: str, source_message_id: str) -> dict[str, Any]:
    """算出「要撤哪些消息」。

    真正撤回需要 `qq.delete_message`（宿主没有），所以这里只产出清单 +
    每个目标的 `action` 名，**不发任何请求**，也不从状态里删记录
    （删了就等于假装撤回了）。
    """
    records = state.get_campaign_records(self_id, source_message_id)
    if not records:
        return {
            "ok": False,
            "reason": "未找到该源消息的可撤回广播记录",
            "recalls": [],
            "missing": ["qq.delete_message"],
        }
    recalls = [
        {
            "target": {"type": r.target_type, "id": r.target_id},
            "action": "qq.delete_message",
            "params": {"chat_id": r.target_id, "message_id": r.broadcast_message_id},
            "record": r.to_dict(),
        }
        for r in records
    ]
    return {
        "ok": True,
        "count": len(recalls),
        "recalls": recalls,
        "executed": False,
        "missing": ["qq.delete_message"],
    }


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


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


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="广播助手：群发清单/查重/冷却/取证/撤回计划（实际投递需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class BroadcastPlugin:
    """广播助手。"""

    def __init__(self) -> None:
        config = _load_config()
        self.max_delay = float(config.get("broadcast_max_delay", 1.1) or 1.1)
        self.history_check_count = int(config.get("history_check_count", 10) or 10)
        self.retention_count = int(config.get("record_retention_count", 100) or 100)
        self.skip_source = bool(config.get("skip_source", True))
        self.state = BroadcastState(retention_count=self.retention_count)
        self.disabled = DisabledTargets(
            config.get("disable_gids") or (), config.get("disable_uids") or ()
        )
        state_path = str(config.get("state_path") or "").strip()
        if state_path:
            self.state.load(Path(state_path).expanduser())
            self._state_path: Path | None = Path(state_path).expanduser()
        else:
            self._state_path = None

    # -- 内部 -----------------------------------------------------------

    def _persist(self) -> None:
        if self._state_path is not None:
            self.state.save(self._state_path)

    @staticmethod
    def _context_self_id(context: Mapping[str, Any] | None) -> str:
        ctx = context if isinstance(context, Mapping) else {}
        for key in ("self_id", "bot_id", "sender_id"):
            value = ctx.get(key)
            if value:
                return str(value)
        return ""

    @staticmethod
    def _context_target(context: Mapping[str, Any] | None) -> dict[str, Any] | None:
        ctx = context if isinstance(context, Mapping) else {}
        group_id = ctx.get("group_id") or ctx.get("chat_id")
        if group_id and not ctx.get("is_private"):
            return {"type": TARGET_GROUP, "id": str(group_id), "name": str(group_id)}
        sender = ctx.get("sender_id")
        if sender:
            return {"type": TARGET_FRIEND, "id": str(sender), "name": str(sender)}
        return None

    # -- 工具 -----------------------------------------------------------

    @tool(
        "broadcast_plan",
        "算一次群发广播：给哪些会话发、每个隔多久、哪些因为关停/源头/上次已发而被跳过。"
        "不发送任何消息。用户说「广播这条 / 群发 / 通知所有群」时，先调它出计划。"
        "targets 必须由调用方给出（宿主没有列群能力）。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要广播的文本正文"},
                "targets": {
                    "type": "array",
                    "description": "目标列表，元素形如 {\"type\":\"group\",\"id\":\"123\",\"name\":\"xx群\"} 或直接写 id",
                    "items": {},
                },
                "scope": {"type": "string", "description": "群聊 / 私聊 / 全部，缺省群聊"},
                "skip_recent": {"type": "boolean", "description": "是否跳过「上次广播还在最近消息里」的目标，缺省 true"},
                "self_id": {"type": "string", "description": "机器人账号 id，用于记录取证"},
                "history": {
                    "type": "object",
                    "description": "可选：{目标key: [最近消息...]}，用于查重。没有就跳过查重",
                },
            },
            "required": ["text", "targets"],
        },
    )
    async def broadcast_plan(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        text = str(args.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "text 不能为空：广播必须有正文"}
        try:
            scope = parse_scope(str(args.get("scope") or ""))
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        targets = normalize_targets(args.get("targets"))
        if not targets:
            return {
                "ok": False,
                "error": "targets 为空：宿主没有列群/列好友的动作，请显式给出目标清单",
                "missing": ["qq.list_targets"],
            }

        context: Mapping[str, Any] = {}
        try:
            context = await platform_api.call("session.context", plugin_id=PLUGIN_ID) or {}
        except platform_api.PlatformCapabilityMissing:
            context = {}

        plan = plan_broadcast(
            targets=targets,
            text=text,
            scope=scope,
            disabled=self.disabled,
            state=self.state,
            history_by_target=args.get("history") if isinstance(args.get("history"), Mapping) else None,
            history_count=self.history_check_count,
            skip_source=self.skip_source,
            skip_recent=bool(args.get("skip_recent", True)),
            source_target=self._context_target(context),
            self_id=str(args.get("self_id") or self._context_self_id(context)),
            max_delay=self.max_delay,
        )
        plan["ok"] = True
        plan["scope_display"] = SCOPE_DISPLAY.get(scope, scope)
        return plan

    @tool(
        "broadcast_send",
        "按广播计划真正发送（内部先算计划再逐目标发文本）。"
        "仅当用户明确要求「现在发出去」时才用；只是问问「能发哪些」请用 broadcast_plan。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要广播的文本正文"},
                "targets": {"type": "array", "items": {}},
                "scope": {"type": "string"},
                "skip_recent": {"type": "boolean"},
                "self_id": {"type": "string"},
                "source_message_id": {"type": "string", "description": "源消息 id，用于事后撤回"},
            },
            "required": ["text", "targets"],
        },
    )
    async def broadcast_send(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        plan = await self.broadcast_plan(args)
        if not plan.get("ok"):
            return plan
        result = await execute_broadcast(
            plan,
            self_id=str(args.get("self_id") or ""),
            source_message_id=str(args.get("source_message_id") or ""),
            state=self.state,
        )
        self._persist()
        result["ok"] = result["failed"] == 0
        result["summary"] = render_summary(result)
        result["note"] = (
            "宿主没有 forward_message / delete_message / list_targets 动作："
            "本轮发的是文本，不是原消息转发；撤回只能出计划。"
        )
        return result

    @tool(
        "broadcast_toggle_target",
        "开启或关闭某个群/好友的广播。用户说「这个群别广播了 / 恢复广播」时用。",
        {
            "type": "object",
            "properties": {
                "target_type": {"type": "string", "description": "group 或 friend"},
                "target_id": {"type": "string", "description": "群号或用户 id"},
                "enable": {"type": "boolean", "description": "true=开启广播，false=关闭"},
            },
            "required": ["target_type", "target_id", "enable"],
        },
    )
    async def broadcast_toggle_target(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        target_type = parse_target_type(str(args.get("target_type") or ""), default=TARGET_GROUP)
        target_id = str(args.get("target_id") or "").strip()
        if not target_id:
            return {"ok": False, "error": "target_id 不能为空"}
        enable = bool(args.get("enable", True))
        changed = (
            self.disabled.enable(target_type, target_id)
            if enable
            else self.disabled.disable(target_type, target_id)
        )
        return {
            "ok": True,
            "changed": changed,
            "status": ("已开启" if enable else "已关闭") if changed else (
                "已处于开启状态" if enable else "已处于关闭状态"
            ),
            "target": {"type": target_type, "id": target_id},
            "disabled": self.disabled.to_dict(),
        }

    @tool(
        "broadcast_list_targets",
        "列出广播目标及开关状态（开启广播 / 关闭广播两段）。",
        {
            "type": "object",
            "properties": {"targets": {"type": "array", "items": {}}},
            "required": ["targets"],
        },
    )
    async def broadcast_list_targets(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        targets = normalize_targets(args.get("targets"))
        return {
            "ok": True,
            "text": render_target_list(targets, self.disabled),
            "count": len(targets),
            "disabled": self.disabled.to_dict(),
        }

    @tool(
        "broadcast_recall_plan",
        "列出某条源消息广播出去的全部消息，准备撤回。"
        "宿主没有 delete_message 动作，所以只产出清单、不真撤。",
        {
            "type": "object",
            "properties": {
                "source_message_id": {"type": "string", "description": "原始源消息 id"},
                "self_id": {"type": "string"},
            },
            "required": ["source_message_id"],
        },
    )
    async def broadcast_recall_plan(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        source_message_id = str(args.get("source_message_id") or "").strip()
        if not source_message_id:
            return {"ok": False, "error": "source_message_id 不能为空"}
        self_id = str(args.get("self_id") or "")
        plan = plan_recall(self.state, self_id=self_id, source_message_id=source_message_id)
        plan["note"] = "清单已给出；真正撤回需要宿主提供 qq.delete_message 动作。"
        return plan

    @tool(
        "broadcast_capabilities",
        "查广播插件需要哪些平台能力、当前缺哪些。用户问「广播能用吗 / 缺什么」时用。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def broadcast_capabilities(self, args: Mapping[str, Any] | None = None):
        available = [a for a in REQUIRED_ACTIONS if platform_api.supports(a)]
        return {
            "ok": True,
            "required": list(REQUIRED_ACTIONS),
            "available": available,
            "missing": [a for a in REQUIRED_ACTIONS if a not in available],
            "unimplemented_actions": list(MISSING_ACTIONS),
            "records": len(self.state.last_records),
            "campaigns": len(self.state.campaigns),
        }
