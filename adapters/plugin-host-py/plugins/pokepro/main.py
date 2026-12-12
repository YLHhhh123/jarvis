"""专业戳一戳（由 `astrbot_plugin_pokepro` v1.0.0 移植，1028 行）。

# 原插件解决什么问题

QQ 的「戳一戳」是个轻量互动：有人戳你一下，你可以戳回去。原插件把这件事
做成一套完整的响应系统：

1. **戳回去**（`antipoke`）：被戳就随机反戳 1..N 次，带用户级与群级冷却
2. **7 种响应模块**，按权重随机抽一个：
   `antipoke` 反戳 / `llm` 让模型说句话 / `face` 回 QQ 表情 / `meme` 回表情包 /
   `record` 回语音 / `ban` 禁言对方 / `command` 触发一条命令
3. **别人被戳时随机跟戳**（`follow_prob`）
4. **定时戳**：cron 表达式，按 `群:QQ` 目标列表批量戳
5. **指令戳**：`/戳 @某人 3`，支持 `我` / `全体成员` / 无目标时按群历史兜底
6. **LLM 工具**：让模型主动戳某个人

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| `aiocqhttp` 的 notice 事件（`post_type=notice` / `notice_type=notify` / `sub_type=poke`） | `PokeEvent.from_event()` 要从 `message_obj.raw_message` 这个**嵌套字典**里判三层 |
| `client.group_poke` / `friend_poke` | 群戳与私戳是**两个不同的 API**，`_normalize_id` 还要把 `0`/`""`/`None` 都归一成 `None` |
| `event.get_messages()` 取 `At` 段 | `/戳` 的目标靠遍历消息段 + 正则兜底（`@12345` 这种纯文本形态） |
| `client.get_group_member_list` | `全体成员` 要靠拉群成员列表 + `random.sample` |
| `client.get_group_msg_history` | 没有任何目标时**按最近群消息的发言人兜底** —— 这是「戳上一条说话的人」的隐式语义 |
| `ChatMember.role` 三级（owner/admin/member） | 禁言前必须查**机器人自己**和**目标**两边的角色，四种拒绝理由 |
| `APScheduler` + `CronTrigger.from_crontab` | 定时戳；进程常驻是前提 |
| `context.get_event_queue().put_nowait(evt)` | `command` 模块要把一条伪造事件塞回事件队列 —— 这是唯一能「让插件触发另一个命令」的手段 |
| `ConfigNode` + 类型注解自省 | 因为聚合插件（`entertainment`）与独立插件共用代码，配置层级不同 |

# 在 Jarvis 里换成什么做法

**判定、冷却、权重抽取、目标解析、权限检查、统计全部是纯逻辑，完整保留。**
「发一个戳」需要平台能力，走 `platform_api`。

| 原实现 | Jarvis | 差异 |
|---|---|---|
| `PokeEvent.from_event`（读 `raw_message` 三层） | `PokeEvent.from_dict` 接一个普通 dict | 数据形状不变，来源变了：宿主没有 notice 事件，事件得由适配器转成 dict 喂进来 |
| `client.group_poke` / `friend_poke` | `qq.group_poke` / `qq.friend_poke` 两个平台动作 | 两个动作分开，理由与原实现一致（群戳与私戳不是一回事） |
| `Cooldown`（`time.monotonic`） | 同左，但注入 `clock` | 测试不用 sleep |
| 7 模块权重抽取 | 同左（`random.choices`） | 纯逻辑 |
| `check_ban_permission` | 同左，改成吃 `get_member_role` 的返回 | 四级判定与四种理由逐字保留 |
| `APScheduler` cron | `poke_schedule_tick` 工具 + `should_fire` 纯函数 | 宿主没有常驻调度器（见下） |
| `context.get_event_queue()` 塞伪造事件 | **做不到** | 见「缺什么 3」 |
| `ConfigNode` | `plugin.toml` `[config]` 扁平读 + `_shared/plugin_config.py` | 不再需要嵌套代理 |
| `@filter.command` / `@filter.llm_tool` | 七个工具 | 内核 v3 只有 `ToolCall` |

### 定时戳怎么在没有调度器的情况下做

宿主没有 `APScheduler`。做成**工具 + 纯函数**：

```
poke_schedule_tick(now=...)
  → 逐个目标算 should_fire(cron, last_fired_at, now)
  → 到点的调 platform_api 发戳，记 last_fired_at
```

`should_fire` 是纯函数：解析标准 5 段 cron（`m h dom mon dow`），支持
`*` / `数字` / `a-b` / `*/n` / `a,b`，算「这一分钟内该不该触发」。
真正的定时交给**内核 cron 每分钟调一次这个工具**（README 写明）。

这样做的好处不只是「宿主没调度器」：`last_fired_at` 落盘以后，
**宿主重启不会补戳一堆**（原实现的 APScheduler 会补），也不会因为一次
tick 卡住就永久漏掉。

# 状态与「发戳」的边界

`partial`：

- **发戳需要平台能力**：`qq.group_poke` / `qq.friend_poke`。缺的时候
  `poke_send` 返回 `delivered=false` 并把 `PlatformCapabilityMissing` 的
  动作名带出来，**不假装成功**
- **启停调度、抽取模块、算冷却、判权限、统计**全部本地可测

# ⚠️ 缺什么（四条）

## 1. 发戳需要平台能力

默认客户端不支持任何动作。`poke_send` 会返回：

```json
{"ok": true, "delivered": false,
 "reason": "platform_capability_missing",
 "action": "qq.group_poke",
 "message": "…当前宿主只提供 chat / hooks / tools…"}
```

`ok=true` 是因为决策确实做了（冷却通过、目标合法、次数正常），
`delivered=false` 才是「话没送出去」。这两个维度不能压成一个布尔。

## 2. 没有 notice 事件入口

Jarvis 的钩子只有 4 个（`on_turn_begin` / `on_llm_request` / `on_llm_response` /
`on_turn_end`），**没有「戳一戳」这个事件类型**。所以「被戳 → 自动响应」
那条链在协议层没有入口。

做法：`poke_event` 工具吃一个 `PokeEvent` 形状的 dict（`post_type` /
`notice_type` / `sub_type` / `user_id` / `target_id` / `group_id` / `self_id`），
由**适配器**在收到 notice 时转成工具调用。`PokeEvent.from_dict` 的三层判定
与语义属性（`is_self_poked` / `is_self_send` / `is_group_poke`）逐字保留 ——
适配器只要按原形状喂进来，判定逻辑一行不用改。

## 3. `command` 模块做不到「伪造事件塞回队列」

原实现的 `respond_cmd` 复制一份 event、把消息改成命令文本、塞进
`context.get_event_queue()`，于是「戳一戳」能触发任意命令。

Jarvis 没有事件队列，插件也拿不到「执行命令」的通道。降级：
`command` 模块**不自动执行**，只把「该执行的命令」放进返回值
（`suggested_command`），由调用方（内核 / 适配器）决定要不要执行。
`poke_settings` 里 `command_module_supported=false` 如实报。

## 4. `memes` / `record` 的素材在磁盘上

原实现从 `data/plugin_data/<插件>/files/meme/pool/` 找表情包、从配置里读语音
相对路径。本插件保留这套路径解析（`resolve_meme_pool` / `resolve_record`），
但**没有素材可发**：插件目录里不放二进制。缺素材时如实回
`reason=no_asset`，不随机拿个空字符串去发。

# 状态

`partial`：判定 / 冷却 / 权重 / 目标解析 / 权限 / 统计 / cron 全是 `complete`；
「发出去」与「event 入口」需要平台能力与适配器配合。
"""

from __future__ import annotations

import json
import random
import re
import sys
import threading
import time
import inspect
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

_PLUGIN_DIR = Path(__file__).resolve().parent
_SHARED = _PLUGIN_DIR.parent / "_shared"
for _p in (str(_PLUGIN_DIR), str(_SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, str(_p))

import platform_api  # noqa: E402
import plugin_config  # noqa: E402
from plugin_api import plugin, tool  # noqa: E402

PLUGIN_ID = "pokepro"
VERSION = "1.0.0"
_MAIN_FILE = __file__

#: 七个响应模块（原实现的 `PokeModel` 枚举）。
MODEL_ANTIPOKE = "antipoke"
MODEL_LLM = "llm"
MODEL_FACE = "face"
MODEL_MEME = "meme"
MODEL_RECORD = "record"
MODEL_BAN = "ban"
MODEL_COMMAND = "command"

#: 模块顺序固定，权重抽取与配置键一一对应。
MODELS: tuple[str, ...] = (
    MODEL_ANTIPOKE,
    MODEL_LLM,
    MODEL_FACE,
    MODEL_MEME,
    MODEL_RECORD,
    MODEL_BAN,
    MODEL_COMMAND,
)

#: 允许的图片扩展名（原实现从 `image_ref_utils.ALLOWED_IMAGE_EXTENSIONS` 来）。
ALLOWED_IMAGE_EXTS: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
)

#: 群成员角色（OneBot 口径）。
ROLE_OWNER = "owner"
ROLE_ADMIN = "admin"
ROLE_MEMBER = "member"

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "on_poke": True,
    "poke_cd": 3,
    "group_poke_cd": 10,
    "follow_prob": 0.15,
    "poke_max_times": 5,
    "poke_interval": 0.6,
    "poke_keywords": [],
    # 七个模块的权重（0 = 关闭）
    "weight_antipoke": 40,
    "weight_llm": 20,
    "weight_face": 15,
    "weight_meme": 10,
    "weight_record": 5,
    "weight_ban": 5,
    "weight_command": 5,
    # 各模块参数
    "antipoke_max_times": 3,
    "face_pool": [1],
    "face_max_copy": 3,
    "meme_pool": [],
    "meme_paths": [],
    "record_pool": [],
    "ban_duration": 60,
    "ban_delta": 10,
    "command_pool": ["盒"],
    "llm_template": "（{username} 戳了你一下）",
    # 定时
    "schedule_enabled": False,
    "schedule_cron": "0 12 * * *",
    "schedule_targets": [],
    "schedule_times": 1,
    # 存储
    "state_path": "var/state.json",
    "log_poke": True,
}

#: 请求者身份在 payload / 参数里可能出现的键。
SENDER_KEYS: tuple[str, ...] = ("sender_id", "user_id", "uid")


def _log(message: str, enabled: bool = True) -> None:
    if enabled:
        sys.stderr.write(f"[{PLUGIN_ID}] {message}\n")
        sys.stderr.flush()


# ---------------------------------------------------------------------------
# 戳一戳事件
# ---------------------------------------------------------------------------


@dataclass
class PokeEvent:
    """一条戳一戳通知。字段与原实现的 `PokeEvent` 一致。"""

    time: int = 0
    self_id: int = 0
    user_id: int = 0
    target_id: int = 0
    group_id: int | None = None
    post_type: str = ""
    notice_type: str = ""
    sub_type: str = ""
    raw_info: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, raw: Any) -> "PokeEvent | None":
        """从 notice 字典解析。**三层判定一条不减**：

        `post_type == "notice"` → `notice_type == "notify"` → `sub_type == "poke"`。

        为什么三层都要：OneBot 的 notice 覆盖面很广（好友请求、群成员变动、
        文件上传…），只判 `post_type` 会把它们全当戳一戳。
        """
        if not isinstance(raw, Mapping):
            return None
        if raw.get("post_type") != "notice":
            return None
        if raw.get("notice_type") != "notify":
            return None
        if raw.get("sub_type") != "poke":
            return None
        try:
            return cls(
                time=int(raw.get("time") or 0),
                self_id=int(raw.get("self_id") or 0),
                user_id=int(raw.get("user_id") or 0),
                target_id=int(raw.get("target_id") or 0),
                group_id=int(raw["group_id"]) if raw.get("group_id") not in (None, "") else None,
                post_type=str(raw.get("post_type") or ""),
                notice_type=str(raw.get("notice_type") or ""),
                sub_type=str(raw.get("sub_type") or ""),
                raw_info=list(raw.get("raw_info") or []),
            )
        except (TypeError, ValueError):
            return None

    @property
    def is_self_poked(self) -> bool:
        """戳的是不是机器人自己。"""
        return self.self_id == self.target_id

    @property
    def is_self_send(self) -> bool:
        """是不是机器人自己发出去的戳。"""
        return self.user_id == self.self_id

    @property
    def is_group_poke(self) -> bool:
        return self.group_id is not None

    @property
    def is_private_poke(self) -> bool:
        return self.group_id is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "time": self.time,
            "self_id": self.self_id,
            "user_id": self.user_id,
            "target_id": self.target_id,
            "group_id": self.group_id,
            "post_type": self.post_type,
            "notice_type": self.notice_type,
            "sub_type": self.sub_type,
        }


# ---------------------------------------------------------------------------
# 冷却
# ---------------------------------------------------------------------------


class Cooldown:
    """用户级 + 群级双层冷却。原实现的 `pokepro_lib/cooldown.py`。

    `allow()` **带副作用**（通过就记账），`remaining()` 只读。
    这个区分很重要：判冷却和查冷却剩多久是两个动作，混成一个会让
    「查一下还剩几秒」把冷却重置掉。
    """

    def __init__(self, *, user_cd: float = 0.0, group_cd: float = 0.0, clock: Any = None) -> None:
        self.user_cd = float(user_cd or 0)
        self.group_cd = float(group_cd or 0)
        self._clock = clock or time.monotonic
        self._last_user: dict[tuple[int, int], float] = {}
        self._last_group: dict[int, float] = {}

    def allow(self, group_id: int | None, user_id: int) -> bool:
        gid = int(group_id or 0)
        uid = int(user_id)
        now = self._clock()
        if self.user_cd > 0:
            last = self._last_user.get((gid, uid))
            if last is not None and now - last < self.user_cd:
                return False
        if gid and self.group_cd > 0:
            last_group = self._last_group.get(gid)
            if last_group is not None and now - last_group < self.group_cd:
                return False
        self._last_user[(gid, uid)] = now
        if gid and self.group_cd > 0:
            self._last_group[gid] = now
        return True

    def remaining(self, group_id: int | None, user_id: int) -> float:
        gid = int(group_id or 0)
        uid = int(user_id)
        now = self._clock()
        user_left = 0.0
        if self.user_cd > 0:
            last = self._last_user.get((gid, uid))
            if last is not None:
                user_left = self.user_cd - (now - last)
        group_left = 0.0
        if gid and self.group_cd > 0:
            last_group = self._last_group.get(gid)
            if last_group is not None:
                group_left = self.group_cd - (now - last_group)
        return max(user_left, group_left, 0.0)

    def reset(self, group_id: int | None, user_id: int, *, include_group: bool = False) -> None:
        gid = int(group_id or 0)
        self._last_user.pop((gid, int(user_id)), None)
        if include_group and gid:
            self._last_group.pop(gid, None)

    def clear(self) -> None:
        self._last_user.clear()
        self._last_group.clear()


# ---------------------------------------------------------------------------
# 权重抽取
# ---------------------------------------------------------------------------


def build_pool(weights: Mapping[str, int]) -> tuple[tuple[str, ...], tuple[int, ...]]:
    """把 `{模块: 权重}` 过滤成可抽取的池。权重 <= 0 的模块**不进池**。

    原实现：`[m for m in handlers if weight_of(m) > 0]`。全 0 时返回空池，
    调用方据此判定「功能已禁用」而不是「抽到了空模块」。
    """
    picked = [(model, int(weights.get(model, 0) or 0)) for model in MODELS]
    picked = [(model, weight) for model, weight in picked if weight > 0]
    if not picked:
        return (), ()
    models, values = zip(*picked)
    return tuple(models), tuple(values)


def pick_module(
    weights: Mapping[str, int], *, rng: random.Random | None = None
) -> str:
    """按权重抽一个模块。池空返回空串。"""
    models, values = build_pool(weights)
    if not models:
        return ""
    gen = rng or random
    return gen.choices(models, values, k=1)[0]


def weight_map(cfg: Mapping[str, Any]) -> dict[str, int]:
    """从扁平配置里取七个权重。键名 `weight_<模块>`。"""
    return {model: int(cfg.get(f"weight_{model}") or 0) for model in MODELS}


# ---------------------------------------------------------------------------
# 目标解析
# ---------------------------------------------------------------------------


_AT_INLINE = re.compile(r"@(\d{4,})")


def parse_targets(
    at_ids: Sequence[Any] = (),
    text: str = "",
    *,
    self_id: str | int = "",
) -> list[str]:
    """从「`At` 段 id 列表 + 消息文本」里解析戳的目标。

    原实现 `get_ats()`：

    1. 消息段里的 `At`
    2. 文本里的 `@12345` 形态
    3. **排除机器人自己**
    4. 保序去重

    第 3 条是刻意的：戳自己会形成回环（自己发戳 → 收到 notice →
    `is_self_send` 为真 → 忽略），白戳一次不如不戳。
    """
    out: list[str] = []
    seen: set[str] = set()
    me = str(self_id or "").strip()

    for value in at_ids or ():
        text_value = str(value or "").strip()
        if text_value and text_value.isdigit() and text_value not in seen:
            seen.add(text_value)
            out.append(text_value)

    for match in _AT_INLINE.finditer(str(text or "")):
        value = match.group(1)
        if value not in seen:
            seen.add(value)
            out.append(value)

    if me:
        out = [item for item in out if item != me]
    return out


def parse_schedule_targets(raw: Any) -> list[tuple[str, str]]:
    """解析 `["群:QQ", ...]`。格式错的条目**跳过**而不是整条配置报废（原实现同）。"""
    out: list[tuple[str, str]] = []
    items = raw if isinstance(raw, (list, tuple, set)) else str(raw or "").split()
    for item in items:
        text = str(item or "").strip()
        if not text or ":" not in text:
            continue
        group, _, qq = text.partition(":")
        group, qq = group.strip(), qq.strip()
        if group and qq:
            out.append((group, qq))
    return out


def normalize_times(raw: Any, *, maximum: int = 1) -> int:
    """把「戳几次」夹到 `[1, maximum]`。非数字按 1。"""
    try:
        value = int(raw) if raw is not None else 1
    except (TypeError, ValueError):
        value = 1
    return max(1, min(int(maximum or 1), value))


# ---------------------------------------------------------------------------
# 权限（禁言模块）
# ---------------------------------------------------------------------------


def check_ban_permission(
    bot_role: str,
    target_role: str,
) -> tuple[bool, str]:
    """判定机器人能不能禁言目标。四个拒绝理由，逐字保留原实现。

    原实现要发两次 `get_group_member_info`（自己 + 目标）才能拿到两个角色。
    这里把「取角色」与「判角色」分开：取角色是平台调用，判角色是纯函数。
    这样权限矩阵可以穷举测试，不用起假平台。

    | 机器人角色 | 目标角色 | 结果 |
    |---|---|---|
    | member | 任意 | 否（不是管理员） |
    | admin | owner | 否（群主不能禁） |
    | admin | admin | 否（同级不能禁） |
    | admin | member | 是 |
    | owner | owner | 否（群主不能禁） |
    | owner | admin | 是 |
    | owner | member | 是 |
    """
    bot = str(bot_role or ROLE_MEMBER).strip().lower()
    target = str(target_role or ROLE_MEMBER).strip().lower()
    if bot not in (ROLE_ADMIN, ROLE_OWNER):
        return False, "Bot不是群管理员，无法禁言"
    if target == ROLE_OWNER:
        return False, "目标用户是群主，无法禁言"
    if target == ROLE_ADMIN and bot != ROLE_OWNER:
        return False, "Bot权限不足，无法禁言管理员"
    return True, ""


def ban_seconds(duration: int, delta: int, *, rng: random.Random | None = None) -> int:
    """禁言时长 = 基准 ± 抖动，夹到 >= 0。原实现 `get_ban_time`。"""
    gen = rng or random
    span = max(0, int(delta or 0))
    offset = gen.randint(-span, span) if span else 0
    return max(0, int(duration or 0) + offset)


# ---------------------------------------------------------------------------
# cron（纯函数，用于「该不该在 now 这一分钟触发」）
# ---------------------------------------------------------------------------

_CRON_FIELDS = ("minute", "hour", "dom", "month", "dow")
_CRON_BOUNDS = {"minute": (0, 59), "hour": (0, 23), "dom": (1, 31), "month": (1, 12), "dow": (0, 6)}


def parse_cron(expr: str) -> dict[str, set[int]] | None:
    """解析标准 5 段 cron（`m h dom mon dow`）。非法返回 None。

    支持 `*` / `n` / `a-b` / `*/n` / `a,b,c`。**不支持** `7` 当周日
    （cron 惯例里 0 和 7 都是周日；这里只认 0，因为 OneBot 侧没人用 7，
    而多认一个值会让 `dow=0` 与 `dow=7` 在配置里表现不一致）。
    """
    parts = str(expr or "").split()
    if len(parts) != 5:
        return None
    out: dict[str, set[int]] = {}
    for name, part in zip(_CRON_FIELDS, parts):
        low, high = _CRON_BOUNDS[name]
        values: set[int] = set()
        for piece in part.split(","):
            piece = piece.strip()
            if not piece:
                return None
            step = 1
            if "/" in piece:
                base, _, step_text = piece.partition("/")
                try:
                    step = int(step_text)
                except ValueError:
                    return None
                if step <= 0:
                    return None
            else:
                base = piece
            if base == "*":
                start, end = low, high
            elif "-" in base:
                left, _, right = base.partition("-")
                try:
                    start, end = int(left), int(right)
                except ValueError:
                    return None
            else:
                try:
                    start = end = int(base)
                except ValueError:
                    return None
            if start < low or end > high or start > end:
                return None
            values.update(range(start, end + 1, step))
        if not values:
            return None
        out[name] = values
    return out


def cron_matches(parsed: Mapping[str, set[int]], moment: datetime) -> bool:
    """`moment` 这一分钟是否命中 cron。"""
    # cron 的周日是 0；Python 的 weekday() 里周一=0、周日=6。
    dow = (moment.weekday() + 1) % 7
    return (
        moment.minute in parsed["minute"]
        and moment.hour in parsed["hour"]
        and moment.day in parsed["dom"]
        and moment.month in parsed["month"]
        and dow in parsed["dow"]
    )


def should_fire(
    expr: str,
    *,
    last_fired_at: float,
    now: datetime,
) -> tuple[bool, str]:
    """这一分钟该不该触发定时戳。

    返回 ``(是否触发, 原因)``。三个必须挡住的情况：

    1. **cron 非法** → 不触发，原因是错在哪（而不是静默不工作）
    2. **这一分钟已经触发过**（`last_fired_at` 落在同一分钟）→ 不重复触发。
       内核 cron 可能一分钟调两次（重启、双实例），没有这道闸会戳两次。
    3. **cron 不匹配当前分钟** → 不触发
    """
    parsed = parse_cron(expr)
    if parsed is None:
        return False, f"cron 表达式非法：{expr!r}（需要 5 段：分 时 日 月 周）"
    if not cron_matches(parsed, now):
        return False, "当前分钟不匹配 cron"
    if last_fired_at > 0:
        last = datetime.fromtimestamp(last_fired_at)
        if (
            last.year == now.year
            and last.month == now.month
            and last.day == now.day
            and last.hour == now.hour
            and last.minute == now.minute
        ):
            return False, "这一分钟已经触发过"
    return True, "命中"


# ---------------------------------------------------------------------------
# 素材
# ---------------------------------------------------------------------------


def resolve_asset(raw: str, *, base: Path) -> Path | None:
    """把配置里的素材路径解析成绝对路径。相对路径按 `base` 解。

    原实现两套解析规则（`meme.pool` 按 data 目录、`meme.paths` 按根目录），
    这里统一成 `base` —— 插件目录就是它的「根」，少一套规则少一处错。
    """
    text = str(raw or "").strip()
    if not text:
        return None
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = base / path
    return path


def collect_images(entries: Iterable[str], *, base: Path) -> tuple[list[Path], list[str]]:
    """收集可用的图片素材。返回 `(存在的图片, 跳过原因)`。

    目录会递归扫（原实现 `rglob("*")`），非图片扩展名跳过并记原因。
    **不存在的路径不是错误** —— 只是没素材，如实报「跳过」。
    """
    found: list[Path] = []
    skipped: list[str] = []
    seen: set[str] = set()
    for entry in entries or ():
        path = resolve_asset(entry, base=base)
        if path is None:
            continue
        if path.is_file():
            candidates = [path]
        elif path.is_dir():
            candidates = sorted(p for p in path.rglob("*") if p.is_file())
        else:
            skipped.append(f"不存在：{path}")
            continue
        for item in candidates:
            if item.suffix.lower() not in ALLOWED_IMAGE_EXTS:
                skipped.append(f"格式不支持：{item.name}")
                continue
            key = str(item.resolve())
            if key in seen:
                continue
            seen.add(key)
            found.append(item)
    return found, skipped


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------


class Stats:
    """戳一戳统计：总次数、按模块、按目标、按发起方。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.total = 0
        self.by_module: dict[str, int] = {}
        self.by_target: dict[str, int] = {}
        self.by_sender: dict[str, int] = {}
        self.last_at: float = 0.0

    def record(self, *, module: str = "", target: str = "", sender: str = "", now: float = 0.0) -> None:
        with self._lock:
            self.total += 1
            if module:
                self.by_module[module] = self.by_module.get(module, 0) + 1
            if target:
                self.by_target[target] = self.by_target.get(target, 0) + 1
            if sender:
                self.by_sender[sender] = self.by_sender.get(sender, 0) + 1
            self.last_at = now or time.time()

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "total": self.total,
                "by_module": dict(sorted(self.by_module.items())),
                "by_target": dict(sorted(self.by_target.items())),
                "by_sender": dict(sorted(self.by_sender.items())),
                "last_at": self.last_at,
            }

    def top(self, mapping: Mapping[str, int], limit: int = 5) -> list[tuple[str, int]]:
        return sorted(mapping.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]

    def load(self, raw: Mapping[str, Any]) -> "Stats":
        with self._lock:
            try:
                self.total = int(raw.get("total") or 0)
            except (TypeError, ValueError):
                self.total = 0
            for name in ("by_module", "by_target", "by_sender"):
                value = raw.get(name)
                if isinstance(value, dict):
                    cleaned = {}
                    for k, v in value.items():
                        try:
                            cleaned[str(k)] = int(v)
                        except (TypeError, ValueError):
                            continue
                    setattr(self, name, cleaned)
            try:
                self.last_at = float(raw.get("last_at") or 0.0)
            except (TypeError, ValueError):
                self.last_at = 0.0
        return self


# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------


class PokeState:
    """``{stats: {...}, schedule_last_fired_at: float}``，原子写。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self.stats = Stats()
        self.schedule_last_fired_at: float = 0.0
        self.load_error = ""

    def load(self) -> "PokeState":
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
            stats = raw.get("stats")
            if isinstance(stats, dict):
                self.stats.load(stats)
            try:
                self.schedule_last_fired_at = float(raw.get("schedule_last_fired_at") or 0.0)
            except (TypeError, ValueError):
                self.schedule_last_fired_at = 0.0
            return self

    def save(self) -> None:
        with self._lock:
            payload = {
                "stats": self.stats.to_dict(),
                "schedule_last_fired_at": float(self.schedule_last_fired_at),
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_bytes(
                json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
            )
            tmp.replace(self.path)


# ---------------------------------------------------------------------------
# 平台动作
# ---------------------------------------------------------------------------


class PokeCapabilityMissing(RuntimeError):
    """宿主缺少发戳能力。带动作名 —— 「差什么」必须能回答。"""

    def __init__(self, action: str, *, detail: str = "") -> None:
        self.action = action
        self.detail = detail
        message = f"发戳能力缺失：需要宿主实现动作 {action}"
        if detail:
            message += f"（{detail}）"
        super().__init__(message)


class PokeTransport:
    """发戳传输层的协议。宿主实现它，插件只用它。

    两个方法都是硬要求：

    - `supports(action)` 必须**如实**回答，不能「乐观返回 True」——
      插件用它决定是否降级成「如实报缺」。
    - `poke(group_id, user_id)` 在动作不可用时抛 `PokeCapabilityMissing`。
      同步或异步实现都行：调用方用 `run_coroutine` 包一层，所以异步也可以
      （见 `PokeSender` 的实现）。
    """

    def supports(self, action: str) -> bool:  # pragma: no cover - 协议声明
        return False

    def poke(self, *, group_id: str | None, user_id: str) -> Any:  # pragma: no cover
        raise PokeCapabilityMissing(
            "qq.group_poke" if group_id else "qq.friend_poke",
            detail="传输层没有实现 poke()",
        )


def run_coroutine(coro: Any) -> Any:
    """在同步上下文里跑完协程（宿主可能在事件循环线程里调工具）。"""
    import asyncio

    box: dict[str, Any] = {}

    def _target() -> None:
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    thread = threading.Thread(target=_target, name="pokepro-platform-call", daemon=True)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


class PokeSender:
    """发戳。群戳与私戳是**两个动作**，与原实现一致。

    # 为什么不用 `platform_api.call` 直呼

    `platform_api.CATALOG` 里**没有**戳一戳动作（它现在只登记了 28 个：会话、
    消息、群管理、点赞、Telegram、微信…）。而 `platform_api` 的硬约束是
    「动作只能加在 CATALOG 里」—— 插件不能自己往里塞，也不该为了让一个动作
    能跑而去改宿主。

    所以这里立一层**插件自己的传输协议**：

        插件 ──要戳──> PokeTransport.poke(group_id, user_id) ──> 适配器

    - 默认 `UnsupportedPokeTransport`：`supports()` 一律 False、`poke()` 抛
      `PokeCapabilityMissing`。与 `platform_api` 的默认客户端同一个口径：
      **缺能力永远是显式异常，不是静默返回 None**。
    - 宿主/适配器哪天实现了真传输，`set_transport()` 注入一次即可，
      插件侧零改动。
    - 如果 `platform_api.CATALOG` 将来补上了 `qq.group_poke` /
      `qq.friend_poke`，`_action_for()` 会自动优先走平台层 —— 两条路都通。
    """

    def __init__(self, plugin_id: str = PLUGIN_ID) -> None:
        self.plugin_id = plugin_id
        self._transport: "PokeTransport | None" = None

    # -- 传输注入 -----------------------------------------------------------

    def set_transport(self, transport: "PokeTransport | None") -> "PokeTransport | None":
        """注入传输实现，返回旧的（测试与宿主装配用）。"""
        previous = self._transport
        self._transport = transport
        return previous

    def _action_for(self, group_id: str | None) -> str:
        return "qq.group_poke" if group_id else "qq.friend_poke"

    def _action_available(self, action: str) -> bool:
        """平台层有没有这个动作。**只看目录与客户端声称，不猜。**"""
        if action not in platform_api.CATALOG:
            return False
        return platform_api.supports(action)

    def can_poke(self) -> dict[str, bool]:
        group = self._action_available(self._action_for("1"))
        friend = self._action_available(self._action_for(None))
        if self._transport is not None:
            group = group or bool(self._transport.supports(self._action_for("1")))
            friend = friend or bool(self._transport.supports(self._action_for(None)))
        return {"group": group, "friend": friend}

    # -- 发送 ---------------------------------------------------------------

    def poke_one(self, user_id: str, group_id: str | None) -> dict[str, Any]:
        """戳一次。返回 `{ok, action, note}`，**失败不用异常表达**。"""
        uid = str(user_id or "").strip()
        if not uid or not uid.isdigit():
            return {"ok": False, "action": "", "note": f"user_id 必须是纯数字：{user_id!r}"}
        action = self._action_for(group_id)
        params: dict[str, Any] = {"user_id": uid}
        if group_id:
            params["group_id"] = str(group_id)

        # 1) 平台层有就优先走平台层（将来 CATALOG 补上时自动生效）
        if self._action_available(action):
            try:
                run_coroutine(platform_api.call(action, plugin_id=self.plugin_id, **params))
            except platform_api.PlatformCapabilityMissing as exc:
                return {
                    "ok": False,
                    "action": exc.action,
                    "note": f"平台能力缺失：{exc.action}",
                    "reason": "platform_capability_missing",
                }
            except Exception as exc:  # noqa: BLE001
                return {
                    "ok": False,
                    "action": action,
                    "note": f"发戳失败：{type(exc).__name__}: {exc}",
                    "reason": "platform_error",
                }
            return {"ok": True, "action": action, "note": ""}

        # 2) 插件自己的传输层
        if self._transport is not None and self._transport.supports(action):
            try:
                result = self._transport.poke(
                    group_id=str(group_id) if group_id else None, user_id=uid
                )
                # 传输层写成 async def 也认 —— 与 platform_api 的宽容口径一致。
                if inspect.isawaitable(result):
                    run_coroutine(result)
            except PokeCapabilityMissing as exc:
                return {
                    "ok": False,
                    "action": exc.action,
                    "note": f"发戳能力缺失：{exc.action}",
                    "reason": "platform_capability_missing",
                }
            except Exception as exc:  # noqa: BLE001
                return {
                    "ok": False,
                    "action": action,
                    "note": f"发戳失败：{type(exc).__name__}: {exc}",
                    "reason": "transport_error",
                }
            return {"ok": True, "action": action, "note": ""}

        # 3) 两条路都没有：如实报缺什么
        return {
            "ok": False,
            "action": action,
            "note": (
                f"平台能力缺失：{action}（platform_api.CATALOG 未登记该动作，"
                "且宿主没有注入戳一戳传输层）"
            ),
            "reason": "platform_capability_missing",
        }


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="专业戳一戳：定时/随机戳、戳回去、统计（判定与冷却 complete，"
    "实际发戳需平台能力 qq.group_poke / qq.friend_poke）",
    capabilities=["tools"],
)
class PokeproPlugin:
    """七个工具：发戳 / 响应事件 / 定时 tick / 设置 / 状态 / 统计 / 冷却查询。"""

    def __init__(self) -> None:
        self.cfg = plugin_config.load_config(
            PLUGIN_ID,
            DEFAULTS,
            manifest_path=plugin_config.default_manifest_path(_MAIN_FILE),
        )
        state_path = Path(str(self.cfg.get("state_path") or "var/state.json"))
        if not state_path.is_absolute():
            state_path = _PLUGIN_DIR / state_path
        self.state = PokeState(state_path).load()
        self.sender = PokeSender()        #: 冷却。用户级 3 秒、群级 10 秒（原实现缺省值）。
        self.cooldown = Cooldown(
            user_cd=float(self.cfg.get("poke_cd") or 0),
            group_cd=float(self.cfg.get("group_poke_cd") or 0),
        )
        self._rng = random.Random()
        self.clock = time.time

    # -- 配置 ---------------------------------------------------------------

    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled", True))

    def weights(self) -> dict[str, int]:
        return weight_map(self.cfg)

    def max_times(self) -> int:
        return max(1, int(self.cfg.get("poke_max_times") or 5))

    def asset_base(self) -> Path:
        return _PLUGIN_DIR

    def meme_images(self) -> tuple[list[Path], list[str]]:
        entries = list(self.cfg.get("meme_pool") or []) + list(self.cfg.get("meme_paths") or [])
        return collect_images([str(x) for x in entries], base=self.asset_base())

    def record_files(self) -> list[Path]:
        out: list[Path] = []
        for entry in self.cfg.get("record_pool") or []:
            path = resolve_asset(str(entry), base=self.asset_base())
            if path is not None and path.is_file():
                out.append(path)
        return out

    # -- 决策：被戳了要不要应、应什么 ---------------------------------------

    def respond_to_poke(self, event: PokeEvent, *, now: float | None = None) -> dict[str, Any]:
        """判定一次戳一戳事件该怎么响应。**纯逻辑，不发任何东西。**

        原实现的 `GetPokeHandler.handle()`，分支顺序逐条保留：

        1. 权重池空 → 功能禁用，不响应
        2. 自己发的戳 → 忽略（否则自戳会无限回环）
        3. 冷却未过 → 忽略
        4. 不是戳自己 → 按 `follow_prob` 随机跟戳（**跟戳完就结束**，
           不会再走模块抽取 —— 原实现这里就 `return` 了）
        5. 是戳自己 → 按权重抽一个模块

        返回里 `module` 是抽到的模块（可能为空），`follow` 表示这是跟戳。
        """
        stamp = self.clock() if now is None else float(now)
        out: dict[str, Any] = {
            "respond": False,
            "reason": "",
            "module": "",
            "follow": False,
            "event": event.to_dict(),
        }
        if not self.enabled():
            out["reason"] = "插件已停用"
            return out
        if not bool(self.cfg.get("on_poke", True)):
            out["reason"] = "on_poke 已关闭"
            return out

        models, _values = build_pool(self.weights())
        if not models:
            out["reason"] = "所有响应模块权重均为 0，戳一戳功能已禁用"
            return out

        if event.is_self_send:
            out["reason"] = "忽略自己发出的戳"
            return out

        if not self.cooldown.allow(event.group_id, event.user_id):
            out["reason"] = f"冷却中（还剩 {self.cooldown.remaining(event.group_id, event.user_id):.1f} 秒）"
            return out

        if not event.is_self_poked:
            prob = float(self.cfg.get("follow_prob") or 0)
            if self._rng.random() < prob:
                out["respond"] = True
                out["follow"] = True
                out["module"] = MODEL_ANTIPOKE
                out["reason"] = "别人被戳，随机跟戳"
                out["target"] = str(event.target_id)
                return out
            out["reason"] = "不是戳机器人，且未命中跟戳概率"
            return out

        module = pick_module(self.weights(), rng=self._rng)
        out["respond"] = True
        out["module"] = module
        out["reason"] = f"抽中响应模块 {module}"
        out["target"] = str(event.user_id)
        return out

    # -- 工具：发戳 ---------------------------------------------------------

    @tool(
        "poke_send",
        "戳指定用户（QQ 的戳一戳）。用户说「戳他一下 / 帮我戳戳某人」时用它。"
        "次数会被配置的 poke_max_times 夹紧；实际发送需要平台能力。",
        {
            "type": "object",
            "properties": {
                "user_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "目标用户 id 列表（纯数字）",
                },
                "times": {"type": "integer", "description": "每人戳几次，缺省 1"},
                "group_id": {"type": "string", "description": "群 id；缺省走私聊戳"},
                "sender_id": {"type": "string", "description": "发起方 id（统计与冷却用）"},
            },
            "required": ["user_ids"],
        },
    )
    def tool_send(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        if not self.enabled():
            return {"ok": False, "reason": "disabled", "message": "戳一戳插件已停用。"}

        raw_ids = data.get("user_ids")
        if isinstance(raw_ids, (str, int)):
            raw_ids = [raw_ids]
        targets = [str(x).strip() for x in (raw_ids or []) if str(x).strip()]
        if not targets:
            return {"ok": False, "reason": "no_target", "message": "没有指定要戳谁。"}

        times = normalize_times(data.get("times"), maximum=self.max_times())
        group_id = str(data.get("group_id") or "").strip() or None
        sender = str(data.get("sender_id") or "").strip()

        results: list[dict[str, Any]] = []
        delivered = 0
        for target in targets:
            for _ in range(times):
                one = self.sender.poke_one(target, group_id)
                results.append({"user_id": target, **one})
                if one["ok"]:
                    delivered += 1
                    self.state.stats.record(
                        module="manual",
                        target=target,
                        sender=sender,
                        now=self.clock(),
                    )
        self.state.save()

        total = len(results)
        missing = {r["action"] for r in results if r.get("reason") == "platform_capability_missing"}
        if delivered == total and total:
            message = f"已戳 {len(targets)} 人共 {total} 次。"
        elif delivered:
            message = f"戳了 {delivered}/{total} 次，其余失败：{results[0].get('note', '')}"
        else:
            message = (
                f"决策完成（{len(targets)} 人 × {times} 次），但一次都没发出去："
                + (f"缺平台动作 {'、'.join(sorted(missing))}" if missing else str(results[0].get("note", "")))
            )
        return {
            "ok": True,
            "targets": targets,
            "times": times,
            "attempted": total,
            "delivered": delivered,
            "delivered_all": delivered == total and total > 0,
            "missing_actions": sorted(missing),
            "results": results,
            "message": message,
        }

    # -- 工具：响应事件 -----------------------------------------------------

    @tool(
        "poke_respond",
        "处理一条戳一戳通知（notice），按配置决定戳回去/发表情/禁言等。"
        "由适配器在收到 poke notice 时调用，参数就是 OneBot 的 notice 字典。",
        {
            "type": "object",
            "properties": {
                "notice": {
                    "type": "object",
                    "description": "OneBot notice 原始字典（post_type/notice_type/sub_type/user_id/target_id/group_id/self_id）",
                },
            },
            "required": ["notice"],
        },
    )
    def tool_respond(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        event = PokeEvent.from_dict(data.get("notice"))
        if event is None:
            return {
                "ok": False,
                "reason": "not_poke",
                "message": "这不是一条戳一戳通知（需要 post_type=notice / notice_type=notify / sub_type=poke）。",
            }

        decision = self.respond_to_poke(event)
        out: dict[str, Any] = {
            "ok": True,
            "decision": decision,
            "action": "none",
            "delivered": False,
        }
        if not decision.get("respond"):
            out["message"] = f"不响应：{decision.get('reason')}"
            return out

        module = str(decision.get("module") or "")
        out["module"] = module
        if decision.get("follow"):
            one = self.sender.poke_one(str(decision.get("target") or ""), event.group_id)
            out["action"] = "follow_poke"
            out["delivered"] = bool(one["ok"])
            out["note"] = one["note"]
            out["message"] = (
                f"跟戳 {decision.get('target')}：{'成功' if one['ok'] else one['note']}"
            )
            if one["ok"]:
                self.state.stats.record(
                    module=MODEL_ANTIPOKE,
                    target=str(decision.get("target") or ""),
                    sender=str(event.user_id),
                    now=self.clock(),
                )
                self.state.save()
            return out

        payload = self._module_payload(module, event)
        out.update(payload)
        if payload.get("did_send"):
            self.state.stats.record(
                module=module,
                target=str(event.user_id),
                sender=str(event.user_id),
                now=self.clock(),
            )
            self.state.save()
        return out

    def _module_payload(self, module: str, event: PokeEvent) -> dict[str, Any]:
        """按模块产出「该干什么」。七个模块的执行体，与原实现一一对应。"""
        base: dict[str, Any] = {"action": module, "delivered": False, "did_send": False}
        if module == MODEL_ANTIPOKE:
            times = max(
                1,
                int(
                    self._rng.randint(
                        1, max(1, int(self.cfg.get("antipoke_max_times") or 1))
                    )
                ),
            )
            sent = 0
            for _ in range(times):
                one = self.sender.poke_one(str(event.user_id), event.group_id)
                if one["ok"]:
                    sent += 1
            base.update(
                {
                    "times": times,
                    "delivered": sent > 0,
                    "did_send": sent > 0,
                    "message": f"反戳 {event.user_id} {times} 次（成功 {sent} 次）",
                }
            )
            return base

        if module == MODEL_LLM:
            template = str(self.cfg.get("llm_template") or "")
            if not template:
                base["message"] = "llm 模板为空，跳过"
                base["reason"] = "no_template"
                return base
            # 原实现 `get_nickname` 要发两次平台调用。拿不到昵称时用 id 兜底 ——
            # 与 `get_nickname` 的最后一级一致（`or str(user_id)`）。
            base.update(
                {
                    "prompt": template.format(username=f"用户{event.user_id}"),
                    "message": "已生成给模型的提示（由内核决定是否调用模型）",
                    "reason": "handoff_to_llm",
                }
            )
            return base

        if module == MODEL_FACE:
            pool = [int(x) for x in (self.cfg.get("face_pool") or []) if str(x).strip().isdigit()]
            if not pool:
                base["message"] = "表情池为空"
                base["reason"] = "no_asset"
                return base
            count = self._rng.randint(1, max(1, int(self.cfg.get("face_max_copy") or 1)))
            face_id = self._rng.choice(pool)
            base.update(
                {
                    "face_id": face_id,
                    "count": count,
                    "message": f"回复 QQ 表情 {face_id} × {count}（需平台表情能力）",
                    "reason": "platform_capability_missing",
                }
            )
            return base

        if module == MODEL_MEME:
            images, skipped = self.meme_images()
            if not images:
                base["message"] = f"表情包池为空{('：' + skipped[0]) if skipped else ''}"
                base["reason"] = "no_asset"
                base["skipped"] = skipped[:5]
                return base
            chosen = self._rng.choice(images)
            base.update(
                {
                    "path": str(chosen),
                    "message": f"发送表情包 {chosen.name}（需平台图片能力）",
                    "reason": "platform_capability_missing",
                }
            )
            return base

        if module == MODEL_RECORD:
            files = self.record_files()
            if not files:
                base["message"] = "语音池为空"
                base["reason"] = "no_asset"
                return base
            chosen = self._rng.choice(files)
            base.update(
                {
                    "path": str(chosen),
                    "message": f"发送语音 {chosen.name}（需平台语音能力）",
                    "reason": "platform_capability_missing",
                }
            )
            return base

        if module == MODEL_BAN:
            base.update(
                {
                    "seconds": ban_seconds(
                        int(self.cfg.get("ban_duration") or 0),
                        int(self.cfg.get("ban_delta") or 0),
                        rng=self._rng,
                    ),
                    "target": str(event.user_id),
                    "group_id": event.group_id,
                    "message": "禁言需要先查双方角色（qq.get_group_member_role）",
                    "reason": "needs_role_lookup",
                }
            )
            return base

        if module == MODEL_COMMAND:
            pool = [str(x) for x in (self.cfg.get("command_pool") or []) if str(x).strip()]
            if not pool:
                base["message"] = "命令池为空"
                base["reason"] = "no_asset"
                return base
            base.update(
                {
                    "suggested_command": self._rng.choice(pool),
                    "message": "建议执行的命令（宿主没有事件队列，需调用方决定是否执行）",
                    "reason": "no_event_queue",
                }
            )
            return base

        base["message"] = f"未知模块 {module}"
        base["reason"] = "unknown_module"
        return base

    # -- 工具：定时 ---------------------------------------------------------

    @tool(
        "poke_schedule_tick",
        "定时戳的一分钟一跳。由内核 cron 每分钟调用一次；到点就按配置目标发戳，"
        "并把触发时刻落盘（同一分钟不会重复戳）。",
        {
            "type": "object",
            "properties": {
                "now": {"type": "string", "description": "ISO 时间，缺省取当前时刻（测试用）"},
            },
        },
    )
    def tool_schedule_tick(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        if not self.enabled():
            return {"ok": False, "reason": "disabled", "message": "插件已停用。"}
        if not bool(self.cfg.get("schedule_enabled", False)):
            return {"ok": True, "fired": False, "message": "定时戳未启用（schedule_enabled = false）。"}

        moment = self._moment(data.get("now"))
        if moment is None:
            return {"ok": False, "reason": "bad_time", "message": "now 必须是 ISO 时间。"}

        expr = str(self.cfg.get("schedule_cron") or "")
        fire, why = should_fire(expr, last_fired_at=self.state.schedule_last_fired_at, now=moment)
        if not fire:
            return {"ok": True, "fired": False, "reason": why, "message": f"未触发：{why}"}

        targets = parse_schedule_targets(self.cfg.get("schedule_targets"))
        if not targets:
            return {
                "ok": False,
                "reason": "no_target",
                "message": "定时戳没有配置目标（schedule_targets 需要 [\"群:QQ\"] 形态）。",
            }

        times = normalize_times(self.cfg.get("schedule_times"), maximum=self.max_times())
        results: list[dict[str, Any]] = []
        delivered = 0
        for group_id, user_id in targets:
            for _ in range(times):
                one = self.sender.poke_one(user_id, group_id)
                results.append({"group_id": group_id, "user_id": user_id, **one})
                if one["ok"]:
                    delivered += 1
                    self.state.stats.record(
                        module="schedule", target=user_id, sender="schedule", now=self.clock()
                    )

        # 无论有没有送达都落盘触发时刻：否则「缺平台能力」时每分钟都会重试一次，
        # 日志会被刷屏，而且一旦接上平台会补一整天。
        self.state.schedule_last_fired_at = moment.timestamp()
        self.state.save()
        missing = sorted({r["action"] for r in results if r.get("reason") == "platform_capability_missing"})
        return {
            "ok": True,
            "fired": True,
            "cron": expr,
            "targets": len(targets),
            "attempted": len(results),
            "delivered": delivered,
            "missing_actions": missing,
            "results": results,
            "message": (
                f"定时戳触发：{len(targets)} 个目标 × {times} 次，成功 {delivered} 次"
                + (f"；缺平台动作 {'、'.join(missing)}" if missing else "")
            ),
        }

    def _moment(self, raw: Any) -> datetime | None:
        text = str(raw or "").strip()
        if not text:
            return datetime.fromtimestamp(self.clock())
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None

    # -- 工具：设置 / 状态 -------------------------------------------------

    @tool(
        "poke_settings",
        "查看戳一戳的配置与能力自查：七个模块的权重、各模块素材是否就绪、"
        "定时开关与 cron、当前能发哪些戳。用户问「戳一戳怎么配的」时用它。",
        {"type": "object", "properties": {}},
    )
    def tool_settings(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        models, values = build_pool(self.weights())
        images, skipped = self.meme_images()
        records = self.record_files()
        faces = [x for x in (self.cfg.get("face_pool") or []) if str(x).strip()]
        commands = [x for x in (self.cfg.get("command_pool") or []) if str(x).strip()]
        can = self.sender.can_poke()
        info: dict[str, Any] = {
            "ok": True,
            "enabled": self.enabled(),
            "on_poke": bool(self.cfg.get("on_poke", True)),
            "poke_cd": float(self.cfg.get("poke_cd") or 0),
            "group_poke_cd": float(self.cfg.get("group_poke_cd") or 0),
            "follow_prob": float(self.cfg.get("follow_prob") or 0),
            "poke_max_times": self.max_times(),
            "weights": self.weights(),
            "active_modules": list(models),
            "assets": {
                "memes": len(images),
                "meme_skipped": skipped[:5],
                "records": len(records),
                "faces": len(faces),
                "commands": len(commands),
            },
            "schedule": {
                "enabled": bool(self.cfg.get("schedule_enabled", False)),
                "cron": str(self.cfg.get("schedule_cron") or ""),
                "cron_valid": parse_cron(str(self.cfg.get("schedule_cron") or "")) is not None,
                "targets": parse_schedule_targets(self.cfg.get("schedule_targets")),
                "times": normalize_times(self.cfg.get("schedule_times"), maximum=self.max_times()),
                "last_fired_at": self.state.schedule_last_fired_at,
            },
            "can_poke_group": can["group"],
            "can_poke_friend": can["friend"],
            # -- 降级项
            "event_entry_supported": False,
            "command_module_supported": False,
            "scheduler_supported": False,
        }
        if self.state.load_error:
            info["state_error"] = self.state.load_error
        notes: list[str] = []
        if not can["group"] and not can["friend"]:
            notes.append("宿主未注入平台客户端：qq.group_poke / qq.friend_poke 都不可用")
        if not models:
            notes.append("所有模块权重为 0：戳一戳不会响应任何事件")
        if not images:
            notes.append("表情包池为空：meme 模块会跳过")
        if not records:
            notes.append("语音池为空：record 模块会跳过")
        info["notes"] = notes
        info["message"] = "\n".join(
            [
                f"戳一戳 {'已启用' if info['enabled'] else '已停用'}",
                "模块权重：" + "、".join(f"{m}={w}" for m, w in zip(*build_pool(self.weights()))),
                f"发戳能力：群 {'✅' if can['group'] else '❌'} 私聊 {'✅' if can['friend'] else '❌'}",
                f"定时：{'开' if info['schedule']['enabled'] else '关'}（{info['schedule']['cron']}）",
            ]
            + [f"· {n}" for n in notes]
        )
        return info

    @tool(
        "poke_stats",
        "戳一戳统计：总次数、按模块、按目标、按发起方，以及最近一次触发时间。",
        {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "每个榜单显示前几名，缺省 5"},
            },
        },
    )
    def tool_stats(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        limit = max(1, min(50, int(data.get("limit") or 5)))
        raw = self.state.stats.to_dict()
        top_modules = self.state.stats.top(raw["by_module"], limit)
        top_targets = self.state.stats.top(raw["by_target"], limit)
        top_senders = self.state.stats.top(raw["by_sender"], limit)
        lines = [f"戳一戳总次数：{raw['total']}"]
        if top_modules:
            lines.append("按模块：" + "　".join(f"{k} {v}" for k, v in top_modules))
        if top_targets:
            lines.append("按目标：" + "　".join(f"{k} {v}" for k, v in top_targets))
        if top_senders:
            lines.append("按发起方：" + "　".join(f"{k} {v}" for k, v in top_senders))
        if raw["last_at"]:
            lines.append(
                "最近一次：" + datetime.fromtimestamp(raw["last_at"]).strftime("%Y-%m-%d %H:%M:%S")
            )
        return {
            "ok": True,
            **raw,
            "top_modules": top_modules,
            "top_targets": top_targets,
            "top_senders": top_senders,
            "message": "\n".join(lines),
        }

    @tool(
        "poke_cooldown",
        "查看某个用户/群的戳一戳冷却还剩多少秒。用户问「我什么时候能再戳」时用它。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "用户 id"},
                "group_id": {"type": "string", "description": "群 id（私聊留空）"},
                "reset": {"type": "boolean", "description": "为 true 时清掉冷却"},
            },
            "required": ["user_id"],
        },
    )
    def tool_cooldown(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        raw = str(data.get("user_id") or "").strip()
        if not raw.isdigit():
            return {"ok": False, "reason": "bad_id", "message": "user_id 必须是纯数字。"}
        group_raw = str(data.get("group_id") or "").strip()
        group = int(group_raw) if group_raw.isdigit() else None
        uid = int(raw)
        if bool(data.get("reset")):
            self.cooldown.reset(group, uid, include_group=bool(group))
            return {"ok": True, "reset": True, "remaining": 0.0, "message": f"已清掉 {raw} 的冷却。"}
        left = self.cooldown.remaining(group, uid)
        return {
            "ok": True,
            "reset": False,
            "remaining": round(left, 2),
            "message": f"{raw} 冷却还剩 {left:.1f} 秒。" if left > 0 else f"{raw} 可以直接戳。",
        }

    @tool(
        "poke_ban_check",
        "判定机器人能不能禁言某个群成员（纯权限判定，不实际禁言）。"
        "需要传入双方角色：owner / admin / member。",
        {
            "type": "object",
            "properties": {
                "bot_role": {"type": "string", "description": "机器人自己的群角色"},
                "target_role": {"type": "string", "description": "目标用户的群角色"},
            },
            "required": ["bot_role", "target_role"],
        },
    )
    def tool_ban_check(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        can, reason = check_ban_permission(
            str(data.get("bot_role") or ROLE_MEMBER),
            str(data.get("target_role") or ROLE_MEMBER),
        )
        return {
            "ok": True,
            "can_ban": can,
            "reason": reason,
            "seconds": ban_seconds(
                int(self.cfg.get("ban_duration") or 0),
                int(self.cfg.get("ban_delta") or 0),
                rng=self._rng,
            )
            if can
            else 0,
            "message": ("可以禁言。" if can else f"不能禁言：{reason}"),
        }
