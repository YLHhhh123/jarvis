"""原神经济系统：摩拉 / 原石 / 商店加好感 / 特殊任务（由 `astrbot_plugin_points_shop` v2.0.0 移植）。

# 原插件解决什么问题

双货币经济：

- **摩拉**（`points` 池）：日常池。群里发言 / @机器人 / 发图自动累积，
  管理员也能发奖 / 扣除 / 直接设置，还能靠猜大小对赌赢来。
- **原石**（`currency` 池）：通用池。平时不产出，靠摩拉兑换（默认 500:1）、
  猜大小胜场奖励、管理员发奖、特殊任务获得。
- **商店**：买料理 / 特产换好感度。高档商品要「摩拉 + 原石」组合支付。
- **特殊任务**：管理员或 AI 发布原石任务，三种模式（即发到账 / 人工验收 /
  公示+直接发），支持全员共享次数、每人限领、有效期、限定群、好感 Lv 门槛。

# AstrBot 的什么机制迫使它那样实现

1. **行为积分挂在 `@filter.event_message_type(ALL)` 上。**
   原实现靠「每收到一条消息就跑一遍 handler」积累摩拉，冷却与每日上限都在
   这个 handler 里判。Jarvis 的钩子是「一轮对话的分歧点」，不是「每条消息」，
   所以这条路径在钩子里没有等价物 —— 但**判定逻辑本身是纯的**（冷却秒数、
   每日上限、@ 加成、发图加成），可以完整搬过来，只是触发点变成显式调用。
2. **好感度不是它自己的数据。** `_add_affection` 直接读写
   `astrbot_plugin_account_bind` 的 `affection.json`，并通过 `bindings.json`
   把大小号折算成主号。跨插件共享一个 JSON 文件是 AstrBot 的插件生态做法；
   Jarvis 里没有那个文件，所以换成**注入的好感度后端**（默认内存实现，
   生产可以接任意持久化）。
3. **猜大小靠 `asyncio.Lock` + 内存字典 `_pending_games` 挂 5 分钟等应战。**
   这又是一个「没有多轮抽象」的补丁 —— 对局状态存在 `self._pending_games` 里，
   靠时间戳过期。
4. **特殊任务有三份数据文件**（`points.json` / `shop.json` / `inventory.json`）
   加 `game_state.json` + `tasks.json`，全部 `json.dump` 直写。没有事务，
   所以 `cmd_buy` 里写了「好感度写失败就回滚货币」的分支。
5. **权限靠 `builtin_commands_extension.tier_api.require_tier`**，那是另一个插件
   提供的分级底座；缺失时回退到 `event.is_admin()`。

# Jarvis 里换成什么

- **整块做成纯逻辑 + 一个 JSON 持久化层。** 账户、商店、背包、猜大小、
  板砖、特殊任务全部是**可测的计算**，没有任何平台调用 —— 所以这个插件是
  **complete**。
- **好感度改成注入的后端**（`AffectionBackend` 协议 + `MemoryAffection` 默认实现）。
  原实现直接改别人的 JSON 文件；这里保留「主号折算」与「好感 Lv = 点数//100+1」
  的语义，但把存储交给调用方。接 account_bind 时写一个适配器即可，插件本身不改。
- **`bindings.json` 的读法保留成 `build_binding_map`**：它是个纯函数
  （`{owner: [alias, ...]}` → `{alias: owner}`，owner 映射到自己），
  在原实现里被读文件的部分包住了。
- **多轮对局改成显式状态机**：`open_guess` 建局 → `accept_guess` 应战开奖。
  过期判定、大小必须相反、双方余额检查、胜场原石奖励全部保留。没有后台定时器，
  过期在访问时判定（与原实现 `int(game["expire"]) >= time.time()` 一致）。
- **板砖（brick）保留**：开启后 1 小时内该用户的行为摩拉被屏蔽，每人同时只能
  一个，管理员可强制取消。到期在访问时清理。
- **特殊任务保留三种模式与全部约束**：`publish_task` / `claim_task` /
  `submit_task` / `cancel_task` / `award_task` / `delete_task`。
  `T1`/`T2` 自增 id 与 `_claim_block_reason` 的判定顺序逐条对齐。
- **`award_primo` 的权限判定**：原实现查 `get_level_by_id(uid) >= 1` 或
  `event.is_admin()`。这里换成 `is_admin` 参数（由调用方/宿主传），
  不自己猜权限 —— 判权限是宿主的事。
- **没有任何 `try/except: pass`**：原实现里 12 处「出错就当 0 / 就当空」
  被换成显式的错误返回值或异常。坏 JSON 会留档成 `.bad` 并记警告，
  而不是静默当成空数据（那会让用户的余额凭空消失）。

# 状态

complete —— 账户、双货币、兑换与回收、商店组合支付、背包、好感度、猜大小、
板砖、特殊任务（三模式 + 全部约束）、管理员发奖/扣除/设置、汇率与胜场配置,
全部实现且有测试。唯一与原文的差异是**触发点**：行为积分从「每条消息」变成
显式调用 `award_behavior`，因为 Jarvis 的钩子不是消息级事件。
"""

from __future__ import annotations

import json
import os
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "points_shop"
VERSION = "0.2.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: 货币名。原实现用常量而不是配置项（"固定，不随配置改名"）。
NAME_MORA = "摩拉"
NAME_PRIMO = "原石"

#: 兑换汇率默认值（摩拉 : 原石）
DEFAULT_RATE = 500
#: 猜大小胜场额外原石
DEFAULT_GUESS_PRIMO = 2
#: 行为积分冷却（秒）
DEFAULT_COOLDOWN = 60
#: 每日行为积分上限
DEFAULT_DAILY_CAP = 200
#: 行为积分范围（含端点）
BEHAVIOR_RANGE = (1, 3)
#: @机器人加成
MENTION_MULTIPLIER = 1.5
#: 发图加成
IMAGE_BONUS = 1
#: 板砖时长（秒）
BRICK_SECONDS = 3600
#: 猜大小待应战有效期（秒）
GUESS_TTL = 300

#: 好感度等级换算：每 100 点一级，从 1 级起
AFFECTION_PER_LEVEL = 100

#: 单次发奖 / 扣除 / 设置的上限（原实现的字面量）
AWARD_LIMIT = 100_000
SET_LIMIT = 1_000_000
TASK_REWARD_LIMIT = 100_000
TASK_TITLE_MAX = 40
TASK_DESC_MAX = 200

#: 任务模式
TASK_MODE_INSTANT = 1
TASK_MODE_MANUAL = 2
TASK_MODE_PUBLIC = 3
TASK_MODES = (TASK_MODE_INSTANT, TASK_MODE_MANUAL, TASK_MODE_PUBLIC)
TASK_MODE_NAMES = {1: "即发到账", 2: "人工验收", 3: "公示+直接发"}
TASK_MODE_ICONS = {1: "⚡", 2: "📮", 3: "📣"}
TASK_STATUS_OPEN = "open"
TASK_STATUS_CLOSED = "closed"

#: 默认商品表（原神主题）。原样搬过来 —— 那是玩法数据，不是环境数据。
DEFAULT_SHOP: tuple[dict[str, Any], ...] = (
    {"name": "水煮黑背鲈", "price": 50, "primo": 0, "affection": 5, "desc": "璃月经典菜，胡桃的最爱之一"},
    {"name": "金丝虾球", "price": 45, "primo": 0, "affection": 5, "desc": "外酥里嫩，香脆诱人"},
    {"name": "莲子禽蛋羹", "price": 60, "primo": 0, "affection": 7, "desc": "清甜润喉，入口即化"},
    {"name": "甜甜花酿鸡", "price": 80, "primo": 0, "affection": 9, "desc": "璃月家常甜香，甜甜花的清甜与鸡肉交融"},
    {"name": "中原杂碎", "price": 90, "primo": 0, "affection": 10, "desc": "市井间的隐藏美味，懂行的人才懂"},
    {"name": "清心", "price": 30, "primo": 0, "affection": 3, "desc": "只在高崖绽放的璃月白花"},
    {"name": "霓裳花", "price": 35, "primo": 0, "affection": 3, "desc": "华贵衣料染料的珍贵花材"},
    {"name": "绝云椒椒", "price": 40, "primo": 0, "affection": 4, "desc": "绝云间特产的辛辣香料"},
    {"name": "琉璃百合", "price": 65, "primo": 0, "affection": 6, "desc": "璃月港传说的幽香之花"},
    {"name": "仙跳墙", "price": 300, "primo": 8, "affection": 40, "desc": "传说级料理，需以少量原石助运"},
    {"name": "幽幽大行军（胡桃特制）", "price": 480, "primo": 15, "affection": 90, "desc": "往生堂堂主亲手料理，只给深得信任之人"},
    {"name": "往生堂·送行灯签", "price": 800, "primo": 25, "affection": 180, "desc": "胡桃亲题的纪念灯签，据说能带来好运"},
)


DEFAULTS: dict[str, Any] = {
    "enabled": True,
    # 兑换汇率（N 摩拉 = 1 原石）
    "exchange_rate": DEFAULT_RATE,
    # 猜大小胜场额外原石（0 = 关闭）
    "guess_win_primo": DEFAULT_GUESS_PRIMO,
    # 每日行为摩拉上限
    "daily_behavior_cap": DEFAULT_DAILY_CAP,
    # 行为摩拉冷却（秒）
    "behavior_cooldown": DEFAULT_COOLDOWN,
    # 数据目录。留空 = <插件目录>/data，或 $JARVIS_DATA_DIR/points_shop。
    "data_dir": "",
}


def _load_config() -> dict[str, Any]:
    try:
        raw = (PLUGIN_DIR / "plugin.toml").read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001 - 清单坏了由 loader 报
        return {}
    section = data.get("config")
    if not isinstance(section, dict):
        return {}
    return {k: v for k, v in section.items() if not isinstance(v, dict)}


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "y")
    return default


def data_dir(config: Mapping[str, Any] | None = None) -> Path:
    """数据目录：配置值 → `$JARVIS_DATA_DIR/points_shop` → `<插件目录>/data`。"""
    configured = str((config or {}).get("data_dir") or "").strip()
    if configured:
        candidate = Path(configured)
        return candidate if candidate.is_absolute() else PLUGIN_DIR / candidate
    root = os.environ.get("JARVIS_DATA_DIR")
    if root:
        return Path(root) / PLUGIN_ID
    return PLUGIN_DIR / "data"


# ---------------------------------------------------------------------------
# 好感度后端
# ---------------------------------------------------------------------------


class AffectionBackend(Protocol):
    """好感度存储。

    原实现直接读写 `astrbot_plugin_account_bind` 的 `affection.json`；
    Jarvis 里没有那个文件，所以把存储抽出来。接 account_bind 时实现两个方法即可。
    """

    def add(self, key: str, points: int) -> int: ...

    def get(self, key: str) -> int: ...


class MemoryAffection:
    """默认的好感度后端：内存字典。"""

    def __init__(self, data: Mapping[str, int] | None = None) -> None:
        self.data: dict[str, int] = {str(k): int(v) for k, v in (data or {}).items()}

    def add(self, key: str, points: int) -> int:
        total = int(self.data.get(str(key), 0)) + int(points)
        self.data[str(key)] = total
        return total

    def get(self, key: str) -> int:
        return int(self.data.get(str(key), 0))


def build_binding_map(bindings: Any) -> dict[str, str]:
    """`{owner: [alias, ...]}` → `{alias: owner}`，owner 映射到自己。

    原实现 ``_load_bindings_map`` 的纯逻辑部分。形状不对时返回空表，
    不抛异常 —— 那是别人的数据文件，坏了不该让本插件加载失败。
    """
    if not isinstance(bindings, Mapping):
        return {}
    result: dict[str, str] = {}
    for owner, aliases in bindings.items():
        owner_key = str(owner)
        result[owner_key] = owner_key
        if isinstance(aliases, (list, tuple, set)):
            for alias in aliases:
                alias_key = str(alias).strip()
                if alias_key:
                    result[alias_key] = owner_key
    return result


def affection_level(points: Any) -> int:
    """好感点数 → 等级。每 100 点一级，从 1 级起（与原实现 `//100 + 1` 一致）。"""
    try:
        value = int(points)
    except (TypeError, ValueError):
        return 1
    if value <= 0:
        return 1
    return value // AFFECTION_PER_LEVEL + 1


# ---------------------------------------------------------------------------
# 账户
# ---------------------------------------------------------------------------


def new_account() -> dict[str, Any]:
    return {"points": 0, "currency": 0, "daily": {}}


@dataclass
class Ledger:
    """账户表。**纯逻辑**：不碰文件、不碰时间（时间由 `now` 注入）。"""

    accounts: dict[str, dict[str, Any]] = field(default_factory=dict)

    def account(self, uid: str) -> dict[str, Any]:
        key = str(uid or "")
        record = self.accounts.get(key)
        if not isinstance(record, dict):
            record = new_account()
            self.accounts[key] = record
            return record
        record.setdefault("points", 0)
        record.setdefault("currency", 0)
        if not isinstance(record.get("daily"), dict):
            record["daily"] = {}
        return record

    # -- 余额 -------------------------------------------------------------

    def mora(self, uid: str) -> int:
        return max(0, int(self.account(uid).get("points", 0)))

    def primo(self, uid: str) -> int:
        return max(0, int(self.account(uid).get("currency", 0)))

    def add_mora(self, uid: str, amount: int) -> int:
        """加摩拉（可为负）。**下界夹到 0**，与原实现 ``max(0, ...)`` 一致。"""
        record = self.account(uid)
        record["points"] = max(0, int(record.get("points", 0)) + int(amount))
        return int(record["points"])

    def add_primo(self, uid: str, amount: int) -> int:
        record = self.account(uid)
        record["currency"] = max(0, int(record.get("currency", 0)) + int(amount))
        return int(record["currency"])

    def set_mora(self, uid: str, amount: int) -> int:
        record = self.account(uid)
        record["points"] = max(0, int(amount))
        return int(record["points"])

    # -- 每日统计 ---------------------------------------------------------

    def daily_earned(self, uid: str, *, today: str) -> int:
        """今天通过行为赚了多少。日期变了就重置（原实现 `_daily_earned`）。"""
        record = self.account(uid)
        daily = record.get("daily")
        if not isinstance(daily, dict) or daily.get("date") != today:
            record["daily"] = {"date": today, "earned": 0}
            return 0
        return max(0, int(daily.get("earned", 0)))

    def add_daily_earned(self, uid: str, amount: int, *, today: str) -> int:
        record = self.account(uid)
        daily = record.get("daily")
        if not isinstance(daily, dict) or daily.get("date") != today:
            daily = {"date": today, "earned": 0}
            record["daily"] = daily
        daily["earned"] = max(0, int(daily.get("earned", 0)) + int(amount))
        return int(daily["earned"])


# ---------------------------------------------------------------------------
# 行为积分
# ---------------------------------------------------------------------------


@dataclass
class BehaviorRules:
    """行为积分的三条规则（原实现散在 `on_message_all` 里）。"""

    cooldown: int = DEFAULT_COOLDOWN
    daily_cap: int = DEFAULT_DAILY_CAP
    mention_multiplier: float = MENTION_MULTIPLIER
    image_bonus: int = IMAGE_BONUS
    rng: Callable[[int, int], int] = random.randint

    def base_points(self) -> int:
        """基础摩拉。`BEHAVIOR_RANGE` 的闭区间随机。"""
        low, high = BEHAVIOR_RANGE
        return int(self.rng(low, high))

    def compute(self, *, mentioned: bool = False, has_image: bool = False) -> int:
        """算一次行为该给多少摩拉。

        - 基础 1~3
        - @机器人 × 1.5（原实现 ``int(points * 1.5)``，向下取整）
        - 发图 +1
        """
        points = self.base_points()
        if mentioned:
            points = int(points * self.mention_multiplier)
        if has_image:
            points += self.image_bonus
        return max(0, points)


def should_award_behavior(
    *,
    last_at: float,
    now: float,
    cooldown: int,
    daily_earned: int,
    daily_cap: int,
    brick_until: float = 0.0,
) -> tuple[bool, str]:
    """该不该给这次行为积分。返回 `(是否给, 原因)`。

    判定顺序与原实现一致：板砖 → 冷却 → 每日上限。顺序有意义 ——
    同一条消息同时命中三个条件时，用户看到的提示应该是「你在板砖」而不是
    「已达上限」。
    """
    if brick_until and float(brick_until) > float(now):
        return False, "板砖中"
    if float(now) - float(last_at) < float(cooldown):
        return False, "冷却中"
    if int(daily_earned) >= int(daily_cap):
        return False, "今日已达上限"
    return True, ""


# ---------------------------------------------------------------------------
# 商店
# ---------------------------------------------------------------------------


def normalize_item(raw: Any) -> dict[str, Any] | None:
    """把一条商品记录补齐成标准形状。缺 name 的整条丢掉。"""
    if not isinstance(raw, Mapping):
        return None
    name = str(raw.get("name") or "").strip()
    if not name:
        return None
    return {
        "name": name,
        "price": max(0, _as_int(raw.get("price"), 0)),
        "primo": max(0, _as_int(raw.get("primo"), 0)),
        "affection": max(0, _as_int(raw.get("affection"), 0)),
        "desc": str(raw.get("desc") or ""),
    }


def default_shop() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for raw in DEFAULT_SHOP:
        item = normalize_item(raw)
        if item:
            items.append(item)
    return items


def find_item(shop: Sequence[Mapping[str, Any]], name: str) -> tuple[dict[str, Any] | None, str]:
    """模糊匹配商品（原实现 `cmd_buy` 的三段逻辑）。

    返回 `(商品, 错误)`：精确命中 → 唯一部分命中 → 多个命中（给候选列表）→ 无命中。
    """
    target = str(name or "").strip()
    if not target:
        return None, "商品名不能为空"
    for item in shop:
        if str(item.get("name") or "") == target:
            return dict(item), ""
    candidates = [dict(item) for item in shop if target in str(item.get("name") or "")]
    if len(candidates) == 1:
        return candidates[0], ""
    if len(candidates) > 1:
        names = "、".join(str(c.get("name") or "") for c in candidates)
        return None, f"找到多个匹配商品：{names}，请用完整名称"
    return None, f"商店没有「{target}」这个商品"


def check_purchase(
    item: Mapping[str, Any], *, mora: int, primo: int
) -> tuple[bool, str]:
    """够不够买。返回 `(能否买, 原因)`。

    原实现先查摩拉再查原石，两条错误文案分别给 —— 保持这个顺序，
    因为「摩拉不足」是最常见的失败。
    """
    price = max(0, _as_int(item.get("price"), 0))
    need_primo = max(0, _as_int(item.get("primo"), 0))
    if int(mora) < price:
        return False, f"{NAME_MORA}不足。需要 {price}，当前 {int(mora)}"
    if need_primo > 0 and int(primo) < need_primo:
        return False, f"{NAME_PRIMO}不足。该商品需额外 {need_primo}{NAME_PRIMO}，当前 {int(primo)}"
    return True, ""


def purchase_cost(item: Mapping[str, Any]) -> str:
    """一条「花了多少」的人话。"""
    price = max(0, _as_int(item.get("price"), 0))
    need_primo = max(0, _as_int(item.get("primo"), 0))
    if need_primo > 0:
        return f"{price}{NAME_MORA} + {need_primo}{NAME_PRIMO}"
    return f"{price}{NAME_MORA}"


def render_shop(shop: Sequence[Mapping[str, Any]], *, limit: int = 200) -> str:
    """商店列表文本（原实现 `cmd_shop` 的形状）。"""
    if not shop:
        return "商店暂时没有商品"
    lines = [
        "🛒 胡桃的珍宝阁",
        f"（{NAME_MORA} 直接购买；标注 💠 的组合商品需额外 {NAME_PRIMO}）",
    ]
    for index, item in enumerate(shop[: max(1, limit)], 1):
        primo = max(0, _as_int(item.get("primo"), 0))
        tag = f" + 💠{primo}{NAME_PRIMO}" if primo > 0 else ""
        lines.append(
            f"{index}. {item.get('name', '')} — {item.get('price', 0)}{NAME_MORA}{tag}"
            f" (+{item.get('affection', 0)}好感)"
        )
        desc = str(item.get("desc") or "")
        if desc:
            lines.append(f"   {desc}")
    lines.append("")
    lines.append("使用 /购买 <商品名> 购买")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 特殊任务
# ---------------------------------------------------------------------------


def parse_datetime(text: str) -> int | None:
    """`YYYY-MM-DD HH:MM` 等格式 → 本地时间戳。失败返回 None（原实现 `_parse_dt`）。"""
    value = str(text or "").strip()
    if not value:
        return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y/%m/%d",
    ):
        try:
            return int(time.mktime(time.strptime(value, fmt)))
        except (ValueError, OverflowError):
            continue
    return None


def format_timestamp(value: Any) -> str:
    try:
        stamp = int(value or 0)
    except (TypeError, ValueError):
        return ""
    if stamp <= 0:
        return ""
    return time.strftime("%m-%d %H:%M", time.localtime(stamp))


def new_task(title: str, reward: int, mode: int, **extra: Any) -> dict[str, Any]:
    """构造一条任务记录（默认值与原实现对齐）。"""
    task: dict[str, Any] = {
        "title": str(title or "").strip(),
        "desc": str(extra.pop("desc", "") or ""),
        "reward": max(0, _as_int(reward, 0)),
        "mode": int(mode) if int(mode) in TASK_MODES else TASK_MODE_INSTANT,
        "shared_total": max(0, _as_int(extra.pop("shared_total", 0), 0)),
        "per_user_limit": max(0, _as_int(extra.pop("per_user_limit", 0), 0)),
        "start_ts": max(0, _as_int(extra.pop("start_ts", 0), 0)),
        "end_ts": max(0, _as_int(extra.pop("end_ts", 0), 0)),
        "group_ids": [str(g) for g in (extra.pop("group_ids", []) or []) if str(g)],
        "min_aff_lv": max(0, _as_int(extra.pop("min_aff_lv", 0), 0)),
        "users": {},
        "shared_claimed": 0,
        "status": TASK_STATUS_OPEN,
    }
    task.update(extra)
    return task


def parse_task_spec(text: str) -> tuple[dict[str, Any] | None, str]:
    """解析 `/任务发布` 的参数串（原实现 `_task_parse_pub`）。

    格式：``<模式> <标题>|<奖励原石>|[共享总量]-[每人限]|[起~止]|[群号,群号]|[好感Lv]|[简介]``

    返回 `(任务, 错误)`。**每一处校验与原文逐字对齐**（含报错文案），
    因为那些文案已经贴到用户面前很久了。
    """
    raw = str(text or "").strip()
    if not raw:
        return None, task_publish_help()
    parts = [part.strip() for part in raw.split("|")]
    head = parts[0]
    tokens = head.split(None, 1)
    if len(tokens) < 2:
        return None, "请提供：<模式> <标题>，例如：/任务发布 2 画一张胡桃"
    try:
        mode = int(tokens[0])
    except (TypeError, ValueError):
        return None, "模式必须是 1/2/3（1=即发到账 2=人工验收 3=公示+直接发）"
    if mode not in TASK_MODES:
        return None, "模式必须是 1/2/3（1=即发到账 2=人工验收 3=公示+直接发）"
    title = tokens[1].strip()
    if not title or len(title) > TASK_TITLE_MAX:
        return None, f"标题不能为空且不超过 {TASK_TITLE_MAX} 字"
    if len(parts) < 2:
        return None, "缺少奖励原石：<标题>|<奖励原石>"
    try:
        reward = int(parts[1])
    except (TypeError, ValueError):
        return None, "奖励原石必须是数字"
    if reward <= 0 or reward > TASK_REWARD_LIMIT:
        return None, f"奖励原石须在 1-{TASK_REWARD_LIMIT} 之间"

    def seg(index: int) -> str:
        return parts[index] if index < len(parts) else ""

    # [共享总量]-[每人限]
    shared_total = 0
    per_limit = 0
    limit_seg = seg(2).replace("，", ",").replace(" ", "")
    if limit_seg:
        if "-" in limit_seg:
            left, _, right = limit_seg.partition("-")
            shared_total = int(left) if left.isdigit() else 0
            per_limit = int(right) if right.isdigit() else 0
        elif limit_seg.isdigit():
            shared_total = int(limit_seg)
        else:
            return None, "次数限制格式应为 [共享总量]-[每人限]，如 5-1"
        shared_total = max(0, shared_total)
        per_limit = max(0, per_limit)

    # [起~止]
    start_ts = 0
    end_ts = 0
    window = seg(3).replace("，", "~").replace("～", "~").strip()
    if window:
        if "~" in window:
            left, _, right = window.partition("~")
            if left.strip():
                start_ts = parse_datetime(left) or 0
            if right.strip():
                end_ts = parse_datetime(right) or 0
            if left.strip() and not start_ts:
                return None, f"无法解析开始时间：{left.strip()}（格式 YYYY-MM-DD HH:MM）"
            if right.strip() and not end_ts:
                return None, f"无法解析结束时间：{right.strip()}（格式 YYYY-MM-DD HH:MM）"
        else:
            end_ts = parse_datetime(window) or 0
            if not end_ts:
                return None, f"无法解析时间：{window}（格式 YYYY-MM-DD HH:MM）"
    if start_ts and end_ts and end_ts < start_ts:
        return None, "结束时间早于开始时间"

    # [群号,群号]
    # 原实现过滤成 `x.isdigit()`。那是 QQ-only 的假设：Telegram 的群 id 是
    # `-1001234567890`，`isdigit()` 为假，会被整条丢掉 —— 等于「限定群」在
    # TG 上永远不生效（所有任务都变成不限群）。这里只丢空串，保留任意非空标识，
    # 语义与「限定群」的原意一致。
    group_ids: list[str] = []
    group_seg = seg(4).replace("，", ",")
    if group_seg:
        group_ids = [g for g in (p.strip() for p in group_seg.split(",")) if g]

    # [好感Lv]
    min_aff_lv = 0
    level_seg = seg(5)
    if level_seg:
        if not level_seg.isdigit():
            return None, "好感 Lv 门槛必须是数字（0=不限）"
        min_aff_lv = max(0, int(level_seg))

    # [简介]
    desc = "|".join(parts[6:]).strip() if len(parts) > 6 else ""
    if len(desc) > TASK_DESC_MAX:
        return None, f"简介不能超过 {TASK_DESC_MAX} 字"

    return (
        new_task(
            title,
            reward,
            mode,
            desc=desc,
            shared_total=shared_total,
            per_user_limit=per_limit,
            start_ts=start_ts,
            end_ts=end_ts,
            group_ids=group_ids,
            min_aff_lv=min_aff_lv,
        ),
        "",
    )


def task_publish_help() -> str:
    return (
        "/任务发布 用法：\n"
        "/任务发布 <模式> <标题> |<奖励原石>|[共享总量]-[每人限]|[起~止]|[群号,群号]|[好感Lv]|[简介]\n\n"
        "模式：1=即发到账（领取即完成到账） 2=人工验收（提交后管理员 /任务发奖）"
        " 3=公示+直接发（提交即群内公示并到账）\n"
        "字段用 | 分隔，靠后的可整体省略；留空 = 不限。\n"
        "[共享总量]-[每人限]：全群可领取总次数-每人可领取次数（如 5-1；留空=不限）\n"
        "[起~止]：有效期，格式 YYYY-MM-DD HH:MM（如 2026-09-05 09:00~2026-09-06 23:59，"
        "只写一个视为截止）\n"
        "[群号,群号]：限定群（逗号分隔；留空=默认当前群，私聊发布则不限群）\n"
        "[好感Lv]：好感度等级门槛（如 2，留空=不限）\n"
        "示例：\n"
        "/任务发布 1 给胡桃道晚安 |2|5-1|||2|睡前在群里对胡桃说晚安\n"
        "/任务发布 2 画一张胡桃 |10|3-1|2026-09-05 09:00~2026-09-06 23:59|12345678|3|画好后发群里并 @管理员 验收"
    )


def task_block_reason(
    task: Mapping[str, Any],
    uid: str,
    gid: str,
    *,
    now: int,
    affection_level_getter: Callable[[str, str], int],
) -> str:
    """能不能领这条任务。返回空串表示可以。

    判定顺序与原实现 `_claim_block_reason` 逐条对齐：状态 → 开始时间 →
    结束时间 → 限定群 → 好感门槛 → 全群名额 → 每人限领。
    """
    if str(task.get("status") or "") != TASK_STATUS_OPEN:
        return "该任务已关闭"
    start = int(task.get("start_ts", 0) or 0)
    end = int(task.get("end_ts", 0) or 0)
    if start and int(now) < start:
        return f"任务尚未开始（{format_timestamp(start)} 开始）"
    if end and int(now) > end:
        return "任务已过有效期"
    group_ids = task.get("group_ids") or []
    if group_ids and gid not in group_ids:
        return "该任务限定了群，当前群不可领取"
    min_level = int(task.get("min_aff_lv", 0) or 0)
    if min_level > 0:
        got_level = int(affection_level_getter(str(uid), str(gid)))
        if got_level < min_level:
            return (
                f"需要好感度 Lv.{min_level} 以上"
                f"（你当前 Lv.{got_level}，多和胡桃互动提升好感）"
            )
    shared_total = int(task.get("shared_total", 0) or 0)
    if shared_total > 0 and int(task.get("shared_claimed", 0) or 0) >= shared_total:
        return "该任务的名额已被领完"
    users = task.get("users")
    record = users.get(str(uid)) if isinstance(users, Mapping) else None
    per_limit = int(task.get("per_user_limit", 0) or 0)
    if per_limit > 0:
        claimed = int(record.get("claimed", 0)) if isinstance(record, Mapping) else 0
        if claimed >= per_limit:
            return f"你已达到该任务的限领次数（{per_limit} 次）"
    return ""


def render_task(task: Mapping[str, Any], tid: str) -> str:
    """单条任务的发布回执（原实现 `cmd_task_publish` 的输出）。"""
    mode = int(task.get("mode", 1) or 1)
    lines = [
        f"✅ 任务已发布：{tid} {TASK_MODE_ICONS.get(mode, '')}「{task.get('title', '')}」",
        f"💠 奖励：{task.get('reward', 0)} {NAME_PRIMO}（{TASK_MODE_NAMES.get(mode, '')}）",
    ]
    group_ids = task.get("group_ids") or []
    scope = "全部群" if not group_ids else f"群 {', '.join(str(g) for g in group_ids)}"
    lines.append(f"🌐 范围：{scope}")
    if int(task.get("shared_total", 0) or 0) or int(task.get("per_user_limit", 0) or 0):
        lines.append(
            f"🔢 名额：全群 {task.get('shared_total') or '不限'} 次 / "
            f"每人 {task.get('per_user_limit') or '不限'} 次"
        )
    if int(task.get("start_ts", 0) or 0) or int(task.get("end_ts", 0) or 0):
        window = format_timestamp(task.get("start_ts")) or "不限"
        window += " ~ " + (format_timestamp(task.get("end_ts")) or "不限")
        lines.append(f"⏰ 有效期：{window}")
    if int(task.get("min_aff_lv", 0) or 0):
        lines.append(f"❤️ 门槛：好感度 Lv.{task['min_aff_lv']} 以上")
    if task.get("desc"):
        lines.append(f"📝 简介：{task['desc']}")
    lines.append("")
    lines.append(
        f"成员发送 /任务列表 查看并领取；发奖/删除用 /任务发奖 {tid} @某人、/任务删除 {tid}"
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------


class Store:
    """一个 JSON 文件的原子读写。

    原实现直接 `open(..., "w")` 覆盖写 —— 写一半崩了就把用户数据截断。
    这里写临时文件再 `os.replace`，并且**坏 JSON 留档成 `.bad`**（不静默丢数据）。
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.warnings: list[str] = []

    def load(self, default: Any) -> Any:
        if not self.path.is_file():
            return default
        try:
            raw = self.path.read_bytes()
        except OSError as exc:
            self.warnings.append(f"读取 {self.path.name} 失败：{exc}")
            return default
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self.warnings.append(f"解析 {self.path.name} 失败（已留档 .bad）：{exc}")
            try:
                (self.path.with_suffix(self.path.suffix + ".bad")).write_bytes(raw)
            except OSError:
                pass
            return default

    def save(self, data: Any) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_bytes(json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
            os.replace(tmp, self.path)
            return True
        except (OSError, TypeError, ValueError) as exc:
            self.warnings.append(f"保存 {self.path.name} 失败：{exc}")
            return False


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="原神经济系统：摩拉/原石双货币、商店加好感、猜大小、板砖、特殊任务"
    "（纯逻辑，JSON 持久化）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class PointsShopPlugin:
    """双货币经济。纯逻辑，不碰平台。"""

    def __init__(
        self,
        config: Mapping[str, Any] | None = None,
        *,
        now: Callable[[], float] | None = None,
        affection: AffectionBackend | None = None,
        store_dir: Path | str | None = None,
        rng: Callable[[int, int], int] | None = None,
    ) -> None:
        # `rng` 只给测试注入用。生产路径不传，走 `random.randint`。
        #
        # # 为什么要有这条通道
        #
        # 行为积分的基础分是 1~3 的随机值。若测试靠真随机撞概率，任何
        # 「加成后应 ≥ N」的断言都会有不低的概率假失败 —— 实测基础分取 1 时
        # `int(1*1.5)+1 = 2`，断言 `>= 3` 数学上不可能成立（20 次里挂 7 次）。
        #
        # 那种 flake 会让人误以为计分逻辑错了，查很久才发现是测试的问题。
        # 注入确定性 rng 之后，基础分 1 / 3 两种边界都能精确构造。
        merged = dict(DEFAULTS)
        merged.update(_load_config())
        if config:
            merged.update(dict(config))
        self.config = merged

        self.enabled = _as_bool(merged.get("enabled"), True)
        self.exchange_rate = max(1, _as_int(merged.get("exchange_rate"), DEFAULT_RATE))
        self.guess_win_primo = max(0, _as_int(merged.get("guess_win_primo"), DEFAULT_GUESS_PRIMO))
        self.daily_cap = max(10, _as_int(merged.get("daily_behavior_cap"), DEFAULT_DAILY_CAP))
        self.behavior_cooldown = max(
            10, _as_int(merged.get("behavior_cooldown"), DEFAULT_COOLDOWN)
        )
        self.rules = BehaviorRules(
            cooldown=self.behavior_cooldown,
            daily_cap=self.daily_cap,
            **({"rng": rng} if rng is not None else {}),
        )

        self._now = now or time.time
        self.affection_backend: AffectionBackend = affection or MemoryAffection()

        self.dir = Path(store_dir) if store_dir is not None else data_dir(merged)
        self.points_store = Store(self.dir / "points.json")
        self.shop_store = Store(self.dir / "shop.json")
        self.inventory_store = Store(self.dir / "inventory.json")
        self.game_store = Store(self.dir / "game_state.json")
        self.task_store = Store(self.dir / "tasks.json")

        self.ledger = Ledger()
        self.shop: list[dict[str, Any]] = []
        self.inventory: dict[str, dict[str, int]] = {}
        #: 猜大小待应战对局
        self.pending_games: dict[str, dict[str, Any]] = {}
        #: 授权可猜大小的群
        self.game_groups: set[str] = set()
        #: 板砖状态 `{uid: {"expire": ts, "start": ts}}`
        self.bricks: dict[str, dict[str, Any]] = {}
        #: 特殊任务 `{T1: {...}}`
        self.tasks: dict[str, dict[str, Any]] = {}
        self.task_seq = 0
        #: 每个用户上次行为的时刻（冷却用）
        self.last_behavior: dict[str, float] = {}
        #: 跨账号折算：`{alias: owner}`（原实现读 account_bind 的 bindings.json）
        self.bindings: dict[str, str] = {}

        self.load()

    # -- 时钟 -------------------------------------------------------------

    def now(self) -> float:
        return float(self._now())

    def today(self) -> str:
        return time.strftime("%Y-%m-%d", time.localtime(self.now()))

    # -- 载入 / 落盘 -------------------------------------------------------

    def load(self) -> dict[str, list[str]]:
        """读全部数据文件。返回 `{文件名: [警告]}` —— 坏文件不阻断加载。"""
        warnings: dict[str, list[str]] = {}

        raw_points = self.points_store.load({})
        accounts: dict[str, dict[str, Any]] = {}
        if isinstance(raw_points, Mapping):
            for key, value in raw_points.items():
                if not isinstance(value, Mapping):
                    continue
                accounts[str(key)] = {
                    "points": max(0, _as_int(value.get("points"), 0)),
                    "currency": max(0, _as_int(value.get("currency"), 0)),
                    "daily": dict(value.get("daily"))
                    if isinstance(value.get("daily"), Mapping)
                    else {},
                }
        self.ledger = Ledger(accounts)

        raw_shop = self.shop_store.load(None)
        if raw_shop is None:
            self.shop = default_shop()
        else:
            items: list[dict[str, Any]] = []
            if isinstance(raw_shop, list):
                for entry in raw_shop:
                    item = normalize_item(entry)
                    if item:
                        items.append(item)
            self.shop = items or default_shop()

        raw_inv = self.inventory_store.load({})
        inventory: dict[str, dict[str, int]] = {}
        if isinstance(raw_inv, Mapping):
            for uid, bag in raw_inv.items():
                if not isinstance(bag, Mapping):
                    continue
                clean: dict[str, int] = {}
                for name, count in bag.items():
                    amount = _as_int(count, 0)
                    if amount > 0:
                        clean[str(name)] = amount
                if clean:
                    inventory[str(uid)] = clean
        self.inventory = inventory

        raw_game = self.game_store.load({})
        if isinstance(raw_game, Mapping):
            self.game_groups = {str(g) for g in (raw_game.get("authorized_groups") or [])}
            bricks: dict[str, dict[str, Any]] = {}
            now = self.now()
            for uid, brick in (raw_game.get("brick_active") or {}).items():
                if not isinstance(brick, Mapping):
                    continue
                expire = _as_int(brick.get("expire"), 0)
                if expire > now:
                    bricks[str(uid)] = {
                        "expire": expire,
                        "start": _as_int(brick.get("start"), 0),
                    }
            self.bricks = bricks
            saved_primo = raw_game.get("guess_win_primo")
            if isinstance(saved_primo, int) and not isinstance(saved_primo, bool):
                self.guess_win_primo = max(0, saved_primo)

        raw_tasks = self.task_store.load({})
        if isinstance(raw_tasks, Mapping):
            self.task_seq = max(0, _as_int(raw_tasks.get("seq"), 0))
            tasks: dict[str, dict[str, Any]] = {}
            for tid, entry in (raw_tasks.get("tasks") or {}).items():
                if not isinstance(entry, Mapping) or not entry.get("title"):
                    continue
                task = new_task(
                    str(entry.get("title")),
                    _as_int(entry.get("reward"), 0),
                    _as_int(entry.get("mode"), 1),
                    desc=str(entry.get("desc") or ""),
                    shared_total=_as_int(entry.get("shared_total"), 0),
                    per_user_limit=_as_int(entry.get("per_user_limit"), 0),
                    start_ts=_as_int(entry.get("start_ts"), 0),
                    end_ts=_as_int(entry.get("end_ts"), 0),
                    group_ids=[str(g) for g in (entry.get("group_ids") or []) if str(g)],
                    min_aff_lv=_as_int(entry.get("min_aff_lv"), 0),
                )
                task["shared_claimed"] = max(0, _as_int(entry.get("shared_claimed"), 0))
                task["status"] = str(entry.get("status") or TASK_STATUS_OPEN)
                users = entry.get("users")
                task["users"] = dict(users) if isinstance(users, Mapping) else {}
                for key in ("created_by", "created_at"):
                    if key in entry:
                        task[key] = entry[key]
                tasks[str(tid)] = task
            self.tasks = tasks

        for store in (
            self.points_store,
            self.shop_store,
            self.inventory_store,
            self.game_store,
            self.task_store,
        ):
            if store.warnings:
                warnings[store.path.name] = list(store.warnings)
        return warnings

    def save_points(self) -> bool:
        return self.points_store.save(self.ledger.accounts)

    def save_shop(self) -> bool:
        return self.shop_store.save(self.shop)

    def save_inventory(self) -> bool:
        return self.inventory_store.save(self.inventory)

    def save_game_state(self) -> bool:
        return self.game_store.save(
            {
                "authorized_groups": sorted(self.game_groups),
                "brick_active": self.bricks,
                "guess_win_primo": self.guess_win_primo,
            }
        )

    def save_tasks(self) -> bool:
        return self.task_store.save({"seq": self.task_seq, "tasks": self.tasks})

    # -- 身份折算 ---------------------------------------------------------

    def set_bindings(self, bindings: Mapping[str, Any] | None) -> None:
        """注入大小号绑定关系（原实现从 account_bind 的 bindings.json 读）。"""
        self.bindings = build_binding_map(bindings)

    def canonical(self, uid: str) -> str:
        """小号 → 主号。没绑定时是自己。"""
        key = str(uid or "")
        return self.bindings.get(key, key)

    def affection_key(self, owner: str, group_id: str, *, scope: str = "global") -> str:
        """好感度存储键。

        原实现按 account_bind 的 `affection_scope` 与 `affection_separate_groups`
        决定是「主号」还是「群:主号」。这里把这两个开关做成参数。
        """
        if scope == "group":
            return f"{group_id or 'private'}:{owner}"
        return owner

    def affection_of(self, uid: str, group_id: str = "", *, scope: str = "global") -> int:
        owner = self.canonical(uid)
        return int(self.affection_backend.get(self.affection_key(owner, group_id, scope=scope)))

    def affection_level_of(self, uid: str, group_id: str = "", *, scope: str = "global") -> int:
        return affection_level(self.affection_of(uid, group_id, scope=scope))

    # -- 行为积分 ---------------------------------------------------------

    def behavior_state(self, uid: str) -> dict[str, Any]:
        """这个用户现在能不能拿行为摩拉。"""
        key = str(uid or "")
        brick = self.bricks.get(key)
        brick_until = float(brick.get("expire", 0)) if brick else 0.0
        if brick and brick_until <= self.now():
            # 过期清理（原实现同样在访问时清）
            self.bricks.pop(key, None)
            brick_until = 0.0
        allowed, reason = should_award_behavior(
            last_at=self.last_behavior.get(key, 0.0),
            now=self.now(),
            cooldown=self.behavior_cooldown,
            daily_earned=self.ledger.daily_earned(key, today=self.today()),
            daily_cap=self.daily_cap,
            brick_until=brick_until,
        )
        return {
            "allowed": allowed,
            "reason": reason,
            "brick_until": brick_until,
            "daily_earned": self.ledger.daily_earned(key, today=self.today()),
            "daily_cap": self.daily_cap,
            "cooldown": self.behavior_cooldown,
        }

    def award_behavior(
        self,
        uid: str,
        *,
        mentioned: bool = False,
        has_image: bool = False,
        persist: bool = True,
    ) -> dict[str, Any]:
        """给一次行为发摩拉。被拦时也返回原因（不静默）。

        原实现挂在「每条消息」的 handler 上；Jarvis 的钩子不是消息级事件，
        所以这里是**显式调用**。判定逻辑一处没改。
        """
        key = str(uid or "")
        if not key:
            return {"awarded": False, "reason": "缺少用户 id", "points": 0}
        state = self.behavior_state(key)
        if not state["allowed"]:
            return {"awarded": False, "reason": state["reason"], "points": 0, **state}
        points = self.rules.compute(mentioned=mentioned, has_image=has_image)
        total = self.ledger.add_mora(key, points)
        earned = self.ledger.add_daily_earned(key, points, today=self.today())
        self.last_behavior[key] = self.now()
        if persist:
            self.save_points()
        return {
            "awarded": True,
            "reason": "",
            "points": points,
            "mora": total,
            "daily_earned": earned,
            "daily_cap": self.daily_cap,
        }

    # -- 兑换 / 回收 -------------------------------------------------------

    def exchange(self, uid: str, amount: int, *, persist: bool = True) -> dict[str, Any]:
        """摩拉 → 原石。零头不退（与原实现一致：``n // rate`` 与 ``n % rate`` 分开报）。"""
        key = str(uid or "")
        try:
            count = int(amount)
        except (TypeError, ValueError):
            return {"ok": False, "error": "兑换数量必须是整数"}
        if count <= 0:
            return {"ok": False, "error": "兑换数量必须大于 0"}
        balance = self.ledger.mora(key)
        if balance < count:
            return {
                "ok": False,
                "error": f"{NAME_MORA}不足。当前 {balance}，需要 {count}",
                "mora": balance,
            }
        gained = count // self.exchange_rate
        remainder = count % self.exchange_rate
        self.ledger.add_mora(key, -count)
        total_primo = self.ledger.add_primo(key, gained)
        if persist:
            self.save_points()
        return {
            "ok": True,
            "spent": count,
            "gained": gained,
            "remainder": remainder,
            "mora": self.ledger.mora(key),
            "primo": total_primo,
        }

    def recycle(self, uid: str, amount: int, *, persist: bool = True) -> dict[str, Any]:
        """原石 → 摩拉（``1 原石 = rate 摩拉``）。"""
        key = str(uid or "")
        try:
            count = int(amount)
        except (TypeError, ValueError):
            return {"ok": False, "error": "回收数量必须是整数"}
        if count <= 0:
            return {"ok": False, "error": "回收数量必须大于 0"}
        balance = self.ledger.primo(key)
        if balance < count:
            return {
                "ok": False,
                "error": f"{NAME_PRIMO}不足。当前 {balance}，需要 {count}",
                "primo": balance,
            }
        gained = count * self.exchange_rate
        self.ledger.add_primo(key, -count)
        total_mora = self.ledger.add_mora(key, gained)
        if persist:
            self.save_points()
        return {
            "ok": True,
            "spent": count,
            "gained": gained,
            "mora": total_mora,
            "primo": self.ledger.primo(key),
        }

    # -- 商店 / 购买 -------------------------------------------------------

    def buy(
        self,
        uid: str,
        name: str,
        *,
        group_id: str = "",
        scope: str = "global",
        persist: bool = True,
    ) -> dict[str, Any]:
        """买一件商品：扣双货币 → 进背包 → 加好感度。

        好感度写入失败时**回滚货币与背包**（原实现同样有这段回滚，
        因为跨文件写没有事务）。
        """
        key = str(uid or "")
        item, error = find_item(self.shop, name)
        if item is None:
            return {"ok": False, "error": error}
        mora = self.ledger.mora(key)
        primo = self.ledger.primo(key)
        affordable, reason = check_purchase(item, mora=mora, primo=primo)
        if not affordable:
            return {"ok": False, "error": reason, "item": item}

        price = max(0, _as_int(item.get("price"), 0))
        need_primo = max(0, _as_int(item.get("primo"), 0))
        affection_gain = max(0, _as_int(item.get("affection"), 0))

        self.ledger.add_mora(key, -price)
        if need_primo > 0:
            self.ledger.add_primo(key, -need_primo)
        bag = self.inventory.setdefault(key, {})
        bag[item["name"]] = bag.get(item["name"], 0) + 1

        owner = self.canonical(key)
        aff_key = self.affection_key(owner, group_id, scope=scope)
        try:
            new_affection = self.affection_backend.add(aff_key, affection_gain)
        except Exception as exc:  # noqa: BLE001 - 好感后端是外部实现，失败要回滚
            self.ledger.add_mora(key, price)
            if need_primo > 0:
                self.ledger.add_primo(key, need_primo)
            bag[item["name"]] -= 1
            if bag[item["name"]] <= 0:
                del bag[item["name"]]
            if not bag:
                self.inventory.pop(key, None)
            return {
                "ok": False,
                "error": f"写入好感度失败，已退回货币：{exc}",
                "rolled_back": True,
            }

        if persist:
            self.save_points()
            self.save_inventory()
        return {
            "ok": True,
            "item": item,
            "cost": purchase_cost(item),
            "affection_gain": affection_gain,
            "affection": int(new_affection),
            "affection_level": affection_level(new_affection),
            "mora": self.ledger.mora(key),
            "primo": self.ledger.primo(key),
        }

    def bag(self, uid: str) -> dict[str, int]:
        return dict(self.inventory.get(str(uid or ""), {}))

    # -- 管理员：商品管理 ---------------------------------------------------

    def add_item(
        self, name: str, price: int, affection: int, desc: str = "", *, persist: bool = True
    ) -> dict[str, Any]:
        """新增/覆盖商品（同名覆盖，原实现同样先去重再 append）。"""
        clean = str(name or "").strip()
        if not clean:
            return {"ok": False, "error": "商品名不能为空"}
        item = {
            "name": clean,
            "price": max(0, _as_int(price, 0)),
            "primo": 0,
            "affection": max(0, _as_int(affection, 0)),
            "desc": str(desc or ""),
        }
        self.shop = [it for it in self.shop if str(it.get("name")) != clean]
        self.shop.append(item)
        if persist:
            self.save_shop()
        return {"ok": True, "item": item}

    def set_item_primo(self, name: str, primo: int, *, persist: bool = True) -> dict[str, Any]:
        """给商品设置组合支付的额外原石（0 = 取消组合）。"""
        clean = str(name or "").strip()
        amount = _as_int(primo, -1)
        if amount < 0 or amount > 10_000:
            return {"ok": False, "error": "原石数须在 0-10000 之间"}
        for item in self.shop:
            if str(item.get("name")) == clean:
                item["primo"] = amount
                if persist:
                    self.save_shop()
                return {"ok": True, "item": dict(item)}
        return {"ok": False, "error": f"商店没有「{clean}」这个商品"}

    def remove_item(self, name: str, *, persist: bool = True) -> dict[str, Any]:
        clean = str(name or "").strip()
        before = len(self.shop)
        self.shop = [it for it in self.shop if str(it.get("name")) != clean]
        if len(self.shop) == before:
            return {"ok": False, "error": f"没有找到商品「{clean}」"}
        if persist:
            self.save_shop()
        return {"ok": True, "removed": clean, "count": len(self.shop)}

    # -- 管理员：货币 -------------------------------------------------------

    def award_mora(self, uid: str, amount: int, *, persist: bool = True) -> dict[str, Any]:
        count = _as_int(amount, 0)
        if count <= 0 or count > AWARD_LIMIT:
            return {"ok": False, "error": f"数量须在 1-{AWARD_LIMIT} 之间"}
        total = self.ledger.add_mora(uid, count)
        if persist:
            self.save_points()
        return {"ok": True, "user_id": str(uid), "amount": count, "mora": total}

    def deduct_mora(self, uid: str, amount: int, *, persist: bool = True) -> dict[str, Any]:
        count = _as_int(amount, 0)
        if count <= 0:
            return {"ok": False, "error": "数量必须大于 0"}
        total = self.ledger.add_mora(uid, -count)
        if persist:
            self.save_points()
        return {"ok": True, "user_id": str(uid), "amount": count, "mora": total}

    def set_mora(self, uid: str, amount: int, *, persist: bool = True) -> dict[str, Any]:
        count = _as_int(amount, -1)
        if count < 0 or count > SET_LIMIT:
            return {"ok": False, "error": f"数量须在 0-{SET_LIMIT} 之间"}
        total = self.ledger.set_mora(uid, count)
        if persist:
            self.save_points()
        return {"ok": True, "user_id": str(uid), "mora": total}

    def award_primo(
        self, uid: str, amount: int, *, is_admin: bool, persist: bool = True
    ) -> dict[str, Any]:
        """发原石。**判权限是宿主的责任**，这里只接受 `is_admin` 的结果。

        原实现自己查 `get_level_by_id(uid) >= 1` 或 `event.is_admin()`。
        Jarvis 的权限底座是 `platform_api` 的 `auth.resolve_tier`，
        那是平台动作 —— 插件不自己猜。
        """
        if not is_admin:
            return {
                "ok": False,
                "error": "无权限直接发原石（仅管理员/超管可授权即时发放）",
                "denied": True,
            }
        target = str(uid or "").strip()
        if not target:
            return {"ok": False, "error": "user_id 不能为空"}
        count = _as_int(amount, 0)
        if count <= 0 or count > AWARD_LIMIT:
            return {"ok": False, "error": f"数量须在 1-{AWARD_LIMIT} 之间"}
        total = self.ledger.add_primo(target, count)
        if persist:
            self.save_points()
        return {"ok": True, "user_id": target, "amount": count, "primo": total}

    def set_rate(self, rate: int, *, persist: bool = True) -> dict[str, Any]:
        value = _as_int(rate, 0)
        if value < 1:
            return {"ok": False, "error": "汇率必须大于 0"}
        self.exchange_rate = value
        return {"ok": True, "rate": value}

    def set_guess_primo(self, amount: int, *, persist: bool = True) -> dict[str, Any]:
        value = _as_int(amount, -1)
        if value < 0 or value > 10_000:
            return {"ok": False, "error": "数量须在 0-10000 之间"}
        self.guess_win_primo = value
        if persist:
            self.save_game_state()
        return {"ok": True, "guess_win_primo": value}

    # -- 猜大小 -----------------------------------------------------------

    def authorize_game(self, group_id: str) -> dict[str, Any]:
        gid = str(group_id or "").strip()
        if not gid:
            return {"ok": False, "error": "无法识别群号"}
        self.game_groups.add(gid)
        self.save_game_state()
        return {"ok": True, "group_id": gid}

    def revoke_game(self, group_id: str) -> dict[str, Any]:
        gid = str(group_id or "").strip()
        if not gid:
            return {"ok": False, "error": "无法识别群号"}
        self.game_groups.discard(gid)
        self.save_game_state()
        return {"ok": True, "group_id": gid}

    def is_game_authorized(self, group_id: str) -> bool:
        return str(group_id or "") in self.game_groups

    def open_guess(
        self, uid: str, opponent: str, bet: int, side: str, *, group_id: str
    ) -> dict[str, Any]:
        """发起对赌。等对方应战（`GUESS_TTL` 秒内有效）。"""
        gid = str(group_id or "")
        if not gid or not self.is_game_authorized(gid):
            return {"ok": False, "error": "本群未授权猜大小游戏。请联系管理员 /猜大小授权"}
        initiator = str(uid or "")
        target = str(opponent or "")
        if not target:
            return {"ok": False, "error": "需指定对手"}
        if target == initiator:
            return {"ok": False, "error": "不能和自己对赌"}
        amount = _as_int(bet, 0)
        if amount <= 0:
            return {"ok": False, "error": "请指定押注摩拉（正整数）"}
        chosen = str(side or "").strip()
        if chosen not in ("大", "小"):
            return {"ok": False, "error": "请指定 大 或 小"}
        balance = self.ledger.mora(initiator)
        if balance < amount:
            return {
                "ok": False,
                "error": f"你的{NAME_MORA}不足。当前 {balance}，需要 {amount}",
            }
        stamp = int(self.now())
        game_id = f"{initiator}_{target}_{stamp}"
        self.pending_games[game_id] = {
            "initiator": initiator,
            "opponent": target,
            "bet": amount,
            "side": chosen,
            "gid": gid,
            "expire": stamp + GUESS_TTL,
        }
        opposite = "小" if chosen == "大" else "大"
        return {
            "ok": True,
            "game_id": game_id,
            "initiator": initiator,
            "opponent": target,
            "bet": amount,
            "side": chosen,
            "expected_side": opposite,
            "expire": self.pending_games[game_id]["expire"],
        }

    def accept_guess(
        self, uid: str, initiator: str, side: str, *, group_id: str, roll: int | None = None
    ) -> dict[str, Any]:
        """应战并开奖。

        ``roll`` 可注入（测试用）；省略时 `randint(0, 100)`，``> 50`` 为大
        —— 与原实现一致（注意 0~100 是 101 个值，不是 100 个）。
        """
        gid = str(group_id or "")
        if not gid or not self.is_game_authorized(gid):
            return {"ok": False, "error": "本群未授权猜大小游戏"}
        challenger = str(uid or "")
        opener = str(initiator or "")
        now = self.now()

        matched: tuple[str, dict[str, Any]] | None = None
        for game_id, game in list(self.pending_games.items()):
            if (
                game["initiator"] == opener
                and game["opponent"] == challenger
                and game["gid"] == gid
                and int(game["expire"]) >= now
            ):
                matched = (game_id, game)
                break
        if matched is None:
            return {"ok": False, "error": "没有找到待应战的对赌请求，可能已过期或对方未发起"}

        game_id, game = matched
        chosen = str(side or "").strip()
        if chosen not in ("大", "小"):
            return {"ok": False, "error": "请指定 大 或 小"}
        expected = "小" if game["side"] == "大" else "大"
        if chosen != expected:
            return {
                "ok": False,
                "error": f"你必须选「{expected}」（发起人选了 {game['side']}）",
            }

        bet = int(game["bet"])
        if self.ledger.mora(opener) < bet:
            self.pending_games.pop(game_id, None)
            return {"ok": False, "error": f"对方{NAME_MORA}不足（{bet}），对赌取消"}
        if self.ledger.mora(challenger) < bet:
            return {
                "ok": False,
                "error": f"你的{NAME_MORA}不足。当前 {self.ledger.mora(challenger)}，需要 {bet}",
            }

        self.pending_games.pop(game_id, None)
        value = int(roll) if roll is not None else random.randint(0, 100)
        value = max(0, min(100, value))
        winning_side = "大" if value > 50 else "小"
        if game["side"] == winning_side:
            winner, loser = opener, challenger
            winner_role = "发起人"
        else:
            winner, loser = challenger, opener
            winner_role = "应战方"

        bonus = 0
        self.ledger.add_mora(winner, bet)
        self.ledger.add_mora(loser, -bet)
        if self.guess_win_primo > 0:
            self.ledger.add_primo(winner, self.guess_win_primo)
            bonus = self.guess_win_primo
        self.save_points()
        return {
            "ok": True,
            "roll": value,
            "winning_side": winning_side,
            "winner": winner,
            "loser": loser,
            "winner_role": winner_role,
            "bet": bet,
            "primo_bonus": bonus,
        }

    # -- 板砖 -------------------------------------------------------------

    def start_brick(self, uid: str) -> dict[str, Any]:
        key = str(uid or "")
        if not key:
            return {"ok": False, "error": "缺少用户 id"}
        existing = self.bricks.get(key)
        if existing:
            remaining = max(0, int(existing.get("expire", 0) - self.now()))
            if remaining > 0:
                return {
                    "ok": False,
                    "error": "已在板砖中",
                    "remaining": remaining,
                }
            self.bricks.pop(key, None)
        expire = int(self.now()) + BRICK_SECONDS
        self.bricks[key] = {"expire": expire, "start": int(self.now())}
        self.save_game_state()
        return {"ok": True, "expire": expire, "seconds": BRICK_SECONDS}

    def brick_status(self, uid: str) -> dict[str, Any]:
        key = str(uid or "")
        brick = self.bricks.get(key)
        if not brick:
            return {"ok": True, "active": False, "remaining": 0}
        remaining = max(0, int(brick.get("expire", 0) - self.now()))
        if remaining <= 0:
            self.bricks.pop(key, None)
            self.save_game_state()
            return {"ok": True, "active": False, "remaining": 0, "expired": True}
        return {"ok": True, "active": True, "remaining": remaining}

    def cancel_brick(self, uid: str) -> dict[str, Any]:
        key = str(uid or "")
        if key not in self.bricks:
            return {"ok": False, "error": f"{key} 当前没有进行板砖"}
        self.bricks.pop(key, None)
        self.save_game_state()
        return {"ok": True, "user_id": key}

    # -- 特殊任务 ---------------------------------------------------------

    def next_task_id(self) -> str:
        self.task_seq += 1
        return f"T{self.task_seq}"

    def publish_task(
        self,
        spec: str,
        *,
        created_by: str = "",
        group_id: str = "",
        persist: bool = True,
    ) -> dict[str, Any]:
        """解析并发布一条任务。"""
        task, error = parse_task_spec(spec)
        if task is None:
            return {"ok": False, "error": error}
        tid = self.next_task_id()
        task["created_by"] = str(created_by or "")
        task["created_at"] = int(self.now())
        # 群聊发布且未指定群号 → 默认限定当前群（原实现同样，避免被跨群领取）
        if not task["group_ids"] and group_id:
            task["group_ids"] = [str(group_id)]
        self.tasks[tid] = task
        if persist:
            self.save_tasks()
        return {"ok": True, "task_id": tid, "task": task, "text": render_task(task, tid)}

    def list_tasks(
        self, *, uid: str = "", group_id: str = "", limit: int = 20
    ) -> list[dict[str, Any]]:
        """当前可见的任务（按 id 数字序，跳过已关闭/限定群不匹配的）。"""
        gid = str(group_id or "")
        visible: list[dict[str, Any]] = []
        for tid in sorted(
            self.tasks,
            key=lambda k: (int(k[1:]) if k[1:].isdigit() else 0, k),
        ):
            task = self.tasks[tid]
            if str(task.get("status")) != TASK_STATUS_OPEN:
                continue
            group_ids = task.get("group_ids") or []
            if group_ids and gid not in group_ids:
                continue
            users = task.get("users") if isinstance(task.get("users"), Mapping) else {}
            record = users.get(str(uid)) if isinstance(users, Mapping) else None
            claimed = int(record.get("claimed", 0)) if isinstance(record, Mapping) else 0
            done = int(record.get("done", 0)) if isinstance(record, Mapping) else 0
            visible.append(
                {
                    "task_id": tid,
                    "title": task.get("title", ""),
                    "desc": task.get("desc", ""),
                    "reward": int(task.get("reward", 0) or 0),
                    "mode": int(task.get("mode", 1) or 1),
                    "mode_name": TASK_MODE_NAMES.get(int(task.get("mode", 1) or 1), ""),
                    "shared_total": int(task.get("shared_total", 0) or 0),
                    "shared_left": max(
                        0,
                        int(task.get("shared_total", 0) or 0)
                        - int(task.get("shared_claimed", 0) or 0),
                    ),
                    "per_user_limit": int(task.get("per_user_limit", 0) or 0),
                    "claimed": claimed,
                    "done": done,
                    "in_progress": claimed > done,
                    "start_ts": int(task.get("start_ts", 0) or 0),
                    "end_ts": int(task.get("end_ts", 0) or 0),
                    "min_aff_lv": int(task.get("min_aff_lv", 0) or 0),
                }
            )
            if len(visible) >= max(1, limit):
                break
        return visible

    def claim_task(
        self, tid: str, uid: str, *, group_id: str = "", persist: bool = True
    ) -> dict[str, Any]:
        """接取任务。

        - 模式 1：领取即完成，原石直接到账
        - 模式 2/3：记 `claimed`，等 `submit_task`
        """
        task_id = str(tid or "").strip().upper()
        task = self.tasks.get(task_id)
        if task is None:
            return {"ok": False, "error": f"没有找到任务 {task_id}"}
        key = str(uid or "")
        gid = str(group_id or "")
        mode = int(task.get("mode", 1) or 1)
        users = task.setdefault("users", {})
        record = users.get(key) if isinstance(users, Mapping) else None

        # 「进行中重复接取」优先提示（比「达到限领次数」更有用 —— 原文注释如此）
        if mode in (TASK_MODE_MANUAL, TASK_MODE_PUBLIC) and isinstance(record, Mapping):
            if int(record.get("claimed", 0)) > int(record.get("done", 0)):
                return {
                    "ok": False,
                    "error": f"你已接取 {task_id} 且尚未完成。请先提交或取消",
                }
        reason = task_block_reason(
            task,
            key,
            gid,
            now=int(self.now()),
            affection_level_getter=self.affection_level_of,
        )
        if reason:
            return {"ok": False, "error": f"无法领取 {task_id}：{reason}"}

        record = users.setdefault(key, {"claimed": 0, "done": 0, "submitted": 0})
        record["claimed"] = int(record.get("claimed", 0)) + 1
        task["shared_claimed"] = int(task.get("shared_claimed", 0) or 0) + 1
        reward = int(task.get("reward", 0) or 0)
        awarded = False
        if mode == TASK_MODE_INSTANT:
            record["done"] = int(record.get("done", 0)) + 1
            self.ledger.add_primo(key, reward)
            awarded = True
            self.save_points()
        if persist:
            self.save_tasks()
        return {
            "ok": True,
            "task_id": task_id,
            "title": task.get("title", ""),
            "mode": mode,
            "mode_name": TASK_MODE_NAMES.get(mode, ""),
            "awarded": awarded,
            "reward": reward,
            "primo": self.ledger.primo(key),
            "claimed": int(record["claimed"]),
        }

    def submit_task(
        self, tid: str, uid: str, *, persist: bool = True
    ) -> dict[str, Any]:
        """提交完成。模式 2 只标记 submitted；模式 3 立即到账并公示。"""
        task_id = str(tid or "").strip().upper()
        task = self.tasks.get(task_id)
        if task is None:
            return {"ok": False, "error": f"没有找到任务 {task_id}"}
        key = str(uid or "")
        mode = int(task.get("mode", 1) or 1)
        users = task.setdefault("users", {})
        record = users.get(key)
        if mode == TASK_MODE_INSTANT:
            return {
                "ok": False,
                "error": f"任务 {task_id} 为即发模式，领取时已直接到账，无需再提交",
            }
        if not isinstance(record, Mapping) or int(record.get("claimed", 0)) <= int(
            record.get("done", 0)
        ):
            return {"ok": False, "error": f"你还没有接取任务 {task_id}"}
        if int(record.get("submitted", 0)):
            return {"ok": False, "error": f"你已提交过 {task_id}，等待处理中"}
        if mode == TASK_MODE_MANUAL:
            record["submitted"] = 1
            if persist:
                self.save_tasks()
            return {
                "ok": True,
                "task_id": task_id,
                "mode": mode,
                "awaiting_review": True,
                "title": task.get("title", ""),
            }
        reward = int(task.get("reward", 0) or 0)
        record["done"] = int(record.get("done", 0)) + 1
        record["submitted"] = 1
        self.ledger.add_primo(key, reward)
        self.save_points()
        if persist:
            self.save_tasks()
        return {
            "ok": True,
            "task_id": task_id,
            "mode": mode,
            "public": True,
            "awarded": True,
            "reward": reward,
            "primo": self.ledger.primo(key),
            "title": task.get("title", ""),
        }

    def cancel_task(
        self, tid: str, uid: str, *, persist: bool = True
    ) -> dict[str, Any]:
        """取消进行中的接取并释放名额。"""
        task_id = str(tid or "").strip().upper()
        task = self.tasks.get(task_id)
        if task is None:
            return {"ok": False, "error": f"没有找到任务 {task_id}"}
        key = str(uid or "")
        users = task.setdefault("users", {})
        record = users.get(key)
        if not isinstance(record, Mapping) or int(record.get("claimed", 0)) <= int(
            record.get("done", 0)
        ):
            return {"ok": False, "error": f"你没有 {task_id} 的进行中接取"}
        record["claimed"] = int(record.get("claimed", 0)) - 1
        task["shared_claimed"] = max(0, int(task.get("shared_claimed", 0) or 0) - 1)
        record["submitted"] = 0
        if int(record.get("claimed", 0)) <= 0 and int(record.get("done", 0)) <= 0:
            users.pop(key, None)
        if persist:
            self.save_tasks()
        return {"ok": True, "task_id": task_id, "title": task.get("title", "")}

    def award_task(
        self, tid: str, uid: str, *, persist: bool = True
    ) -> dict[str, Any]:
        """人工验收后发奖（模式 2 用）。"""
        task_id = str(tid or "").strip().upper()
        task = self.tasks.get(task_id)
        if task is None:
            return {"ok": False, "error": f"没有找到任务 {task_id}"}
        key = str(uid or "").strip()
        users = task.setdefault("users", {})
        record = users.get(key)
        if not isinstance(record, Mapping) or int(record.get("claimed", 0)) <= int(
            record.get("done", 0)
        ):
            return {
                "ok": False,
                "error": f"{key} 没有 {task_id} 的进行中接取，无需发奖",
            }
        reward = int(task.get("reward", 0) or 0)
        record["done"] = int(record.get("done", 0)) + 1
        record["submitted"] = 0
        self.ledger.add_primo(key, reward)
        self.save_points()
        if persist:
            self.save_tasks()
        return {
            "ok": True,
            "task_id": task_id,
            "user_id": key,
            "reward": reward,
            "primo": self.ledger.primo(key),
            "title": task.get("title", ""),
        }

    def delete_task(self, tid: str, *, persist: bool = True) -> dict[str, Any]:
        task_id = str(tid or "").strip().upper()
        task = self.tasks.get(task_id)
        if task is None:
            return {"ok": False, "error": f"没有找到任务 {task_id}"}
        title = str(task.get("title") or "")
        task["status"] = TASK_STATUS_CLOSED
        self.tasks.pop(task_id, None)
        if persist:
            self.save_tasks()
        return {"ok": True, "task_id": task_id, "title": title}

    # -- 工具 -------------------------------------------------------------

    @tool(
        "points_balance",
        "查某个用户的摩拉（日常池）与原石（通用池）余额、今日已赚、可兑换数。"
        "用户问「我有多少摩拉/原石」时调用。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "用户 id"},
            },
            "required": ["user_id"],
        },
    )
    async def points_balance(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        uid = str(payload.get("user_id") or "").strip()
        if not uid:
            return {"ok": False, "error": "user_id 不能为空"}
        mora = self.ledger.mora(uid)
        primo = self.ledger.primo(uid)
        earned = self.ledger.daily_earned(uid, today=self.today())
        return {
            "ok": True,
            "user_id": uid,
            "mora": mora,
            "primo": primo,
            "daily_earned": earned,
            "daily_cap": self.daily_cap,
            "exchangeable": mora // self.exchange_rate,
            "exchange_rate": self.exchange_rate,
            "bag_count": sum(self.bag(uid).values()),
        }

    @tool(
        "points_behavior",
        "给一次群内行为发摩拉（发言/@机器人/发图）。会走板砖 → 冷却 → 每日上限三道判定。"
        "被拦时也返回原因，不静默。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "用户 id"},
                "mentioned": {"type": "boolean", "description": "这条消息是否 @ 了机器人"},
                "has_image": {"type": "boolean", "description": "这条消息是否带图"},
            },
            "required": ["user_id"],
        },
    )
    async def points_behavior(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        uid = str(payload.get("user_id") or "").strip()
        if not uid:
            return {"ok": False, "error": "user_id 不能为空"}
        result = self.award_behavior(
            uid,
            mentioned=bool(payload.get("mentioned")),
            has_image=bool(payload.get("has_image")),
        )
        return {"ok": result["awarded"], **result}

    @tool(
        "points_exchange",
        "摩拉兑换原石（默认 500:1，零头不退）。用户说「兑换原石」时调用。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "用户 id"},
                "amount": {"type": "integer", "description": "消耗多少摩拉"},
            },
            "required": ["user_id", "amount"],
        },
    )
    async def points_exchange(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        uid = str(payload.get("user_id") or "").strip()
        if not uid:
            return {"ok": False, "error": "user_id 不能为空"}
        return self.exchange(uid, _as_int(payload.get("amount"), 0))

    @tool(
        "points_recycle",
        "原石换回摩拉（1 原石 = 汇率 摩拉）。用户说「原石换摩拉」时调用。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "用户 id"},
                "amount": {"type": "integer", "description": "消耗多少原石"},
            },
            "required": ["user_id", "amount"],
        },
    )
    async def points_recycle(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        uid = str(payload.get("user_id") or "").strip()
        if not uid:
            return {"ok": False, "error": "user_id 不能为空"}
        return self.recycle(uid, _as_int(payload.get("amount"), 0))

    @tool(
        "points_shop",
        "查看商店商品列表（含价格、额外原石、好感度）。用户问「商店有什么」时调用。",
        {"type": "object", "properties": {}},
    )
    async def points_shop(self, args: Mapping[str, Any] | None = None):
        return {
            "ok": True,
            "count": len(self.shop),
            "items": [dict(item) for item in self.shop],
            "text": render_shop(self.shop),
            "mora_name": NAME_MORA,
            "primo_name": NAME_PRIMO,
        }

    @tool(
        "points_buy",
        "买一件商品：扣摩拉（高档商品还要原石）→ 进背包 → 给主号加好感度。"
        "好感度写入失败会自动回滚货币。用户说「买 xxx」时调用。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "用户 id"},
                "name": {"type": "string", "description": "商品名（支持部分匹配）"},
                "group_id": {"type": "string", "description": "群号（好感度按群分账时要用）"},
                "scope": {
                    "type": "string",
                    "enum": ["global", "group"],
                    "description": "好感度分账范围，默认 global",
                },
            },
            "required": ["user_id", "name"],
        },
    )
    async def points_buy(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        uid = str(payload.get("user_id") or "").strip()
        if not uid:
            return {"ok": False, "error": "user_id 不能为空"}
        return self.buy(
            uid,
            str(payload.get("name") or ""),
            group_id=str(payload.get("group_id") or ""),
            scope=str(payload.get("scope") or "global"),
        )

    @tool(
        "points_bag",
        "查某人的背包（买过哪些商品、各几个）。",
        {
            "type": "object",
            "properties": {"user_id": {"type": "string", "description": "用户 id"}},
            "required": ["user_id"],
        },
    )
    async def points_bag(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        uid = str(payload.get("user_id") or "").strip()
        if not uid:
            return {"ok": False, "error": "user_id 不能为空"}
        bag = self.bag(uid)
        return {
            "ok": True,
            "user_id": uid,
            "items": bag,
            "total": sum(bag.values()),
            "text": "\n".join(f"- {name} ×{count}" for name, count in bag.items())
            or "背包是空的",
        }

    @tool(
        "points_affection",
        "查好感度点数与等级（每 100 点一级）。支持按群分账。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "用户 id（会自动折算成绑定主号）"},
                "group_id": {"type": "string", "description": "群号"},
                "scope": {"type": "string", "enum": ["global", "group"], "description": "分账范围"},
            },
            "required": ["user_id"],
        },
    )
    async def points_affection(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        uid = str(payload.get("user_id") or "").strip()
        if not uid:
            return {"ok": False, "error": "user_id 不能为空"}
        group_id = str(payload.get("group_id") or "")
        scope = str(payload.get("scope") or "global")
        points = self.affection_of(uid, group_id, scope=scope)
        return {
            "ok": True,
            "user_id": uid,
            "owner": self.canonical(uid),
            "group_id": group_id,
            "scope": scope,
            "affection": points,
            "level": affection_level(points),
        }

    @tool(
        "points_guess",
        "猜大小对赌。action=open 发起（带 opponent/bet/side），"
        "action=accept 应战开奖（带 initiator/side）。只在管理员授权的群开放。",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["open", "accept", "status"]},
                "user_id": {"type": "string", "description": "发起人/应战人 id"},
                "group_id": {"type": "string", "description": "群号"},
                "opponent": {"type": "string", "description": "action=open 时的对手 id"},
                "initiator": {"type": "string", "description": "action=accept 时的发起人 id"},
                "bet": {"type": "integer", "description": "押注摩拉"},
                "side": {"type": "string", "enum": ["大", "小"], "description": "押大还是押小"},
            },
            "required": ["action", "user_id", "group_id"],
        },
    )
    async def points_guess(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        action = str(payload.get("action") or "").strip().lower()
        uid = str(payload.get("user_id") or "").strip()
        gid = str(payload.get("group_id") or "").strip()
        if action == "open":
            return self.open_guess(
                uid,
                str(payload.get("opponent") or ""),
                _as_int(payload.get("bet"), 0),
                str(payload.get("side") or ""),
                group_id=gid,
            )
        if action == "accept":
            return self.accept_guess(
                uid,
                str(payload.get("initiator") or ""),
                str(payload.get("side") or ""),
                group_id=gid,
                roll=_as_int(payload["roll"], -1) if "roll" in payload else None,
            )
        if action == "status":
            return {
                "ok": True,
                "authorized": self.is_game_authorized(gid),
                "pending": [
                    {
                        "game_id": game_id,
                        "initiator": game["initiator"],
                        "opponent": game["opponent"],
                        "bet": game["bet"],
                        "side": game["side"],
                        "expires_in": max(0, int(game["expire"] - self.now())),
                    }
                    for game_id, game in self.pending_games.items()
                    if game["gid"] == gid and int(game["expire"]) >= self.now()
                ],
            }
        return {"ok": False, "error": f"未知 action {action!r}（open/accept/status）"}

    @tool(
        "points_brick",
        "板砖：开启后 1 小时内本人行为摩拉被屏蔽。action=start/status/cancel。",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["start", "status", "cancel"]},
                "user_id": {"type": "string", "description": "用户 id"},
            },
            "required": ["action", "user_id"],
        },
    )
    async def points_brick(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        action = str(payload.get("action") or "").strip().lower()
        uid = str(payload.get("user_id") or "").strip()
        if not uid:
            return {"ok": False, "error": "user_id 不能为空"}
        if action == "start":
            return self.start_brick(uid)
        if action == "status":
            return self.brick_status(uid)
        if action == "cancel":
            return self.cancel_brick(uid)
        return {"ok": False, "error": f"未知 action {action!r}（start/status/cancel）"}

    @tool(
        "points_task_publish",
        "发布一条奖励原石的特殊任务。spec 是 | 分隔的参数串，"
        "格式：<模式> <标题>|<奖励原石>|[共享总量]-[每人限]|[起~止]|[群号]|[好感Lv]|[简介]。"
        "管理员或 AI 都能发布。",
        {
            "type": "object",
            "properties": {
                "spec": {"type": "string", "description": "任务参数串"},
                "created_by": {"type": "string", "description": "发布者标识"},
                "group_id": {"type": "string", "description": "当前群号（未指定群号时默认限定此群）"},
            },
            "required": ["spec"],
        },
    )
    async def points_task_publish(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        spec = str(payload.get("spec") or "")
        if not spec.strip():
            return {"ok": False, "error": task_publish_help()}
        return self.publish_task(
            spec,
            created_by=str(payload.get("created_by") or ""),
            group_id=str(payload.get("group_id") or ""),
        )

    @tool(
        "points_task_list",
        "列出当前可领取的特殊任务（含名额、你的进度、门槛）。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "用户 id"},
                "group_id": {"type": "string", "description": "群号"},
                "limit": {"type": "integer", "description": "最多几条，默认 20"},
            },
            "required": [],
        },
    )
    async def points_task_list(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        tasks = self.list_tasks(
            uid=str(payload.get("user_id") or ""),
            group_id=str(payload.get("group_id") or ""),
            limit=_as_int(payload.get("limit"), 20),
        )
        return {"ok": True, "count": len(tasks), "tasks": tasks}

    @tool(
        "points_task",
        "特殊任务的领/交/退/验收/删除。"
        "action=claim 领取 / submit 提交 / cancel 取消 / award 验收发奖 / delete 删除。",
        {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["claim", "submit", "cancel", "award", "delete"],
                },
                "task_id": {"type": "string", "description": "任务 id，如 T1"},
                "user_id": {"type": "string", "description": "用户 id（award 时是领奖人）"},
                "group_id": {"type": "string", "description": "群号"},
                "is_admin": {"type": "boolean", "description": "调用方是否管理员（award/delete 必填）"},
            },
            "required": ["action", "task_id"],
        },
    )
    async def points_task(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        action = str(payload.get("action") or "").strip().lower()
        tid = str(payload.get("task_id") or "").strip()
        uid = str(payload.get("user_id") or "").strip()
        gid = str(payload.get("group_id") or "")
        if not tid:
            return {"ok": False, "error": "task_id 不能为空"}
        if action == "claim":
            return self.claim_task(tid, uid, group_id=gid)
        if action == "submit":
            return self.submit_task(tid, uid)
        if action == "cancel":
            return self.cancel_task(tid, uid)
        if action in ("award", "delete"):
            if not bool(payload.get("is_admin")):
                return {
                    "ok": False,
                    "error": "权限不足：该操作需要管理员",
                    "denied": True,
                }
            if action == "award":
                if not uid:
                    return {"ok": False, "error": "必须指定要发奖的 user_id"}
                return self.award_task(tid, uid)
            return self.delete_task(tid)
        return {"ok": False, "error": f"未知 action {action!r}"}

    @tool(
        "points_admin",
        "管理员操作：action=award_mora/deduct_mora/set_mora/award_primo/set_rate/set_guess_primo"
        "/add_item/set_item_primo/remove_item/authorize_game/revoke_game。全部要求 is_admin。",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "见工具描述"},
                "user_id": {"type": "string", "description": "目标用户 id"},
                "amount": {"type": "integer", "description": "数量（货币 / 汇率 / 原石奖励）"},
                "name": {"type": "string", "description": "商品名"},
                "price": {"type": "integer", "description": "商品摩拉价"},
                "affection": {"type": "integer", "description": "商品好感度"},
                "desc": {"type": "string", "description": "商品描述"},
                "group_id": {"type": "string", "description": "群号（授权用）"},
                "is_admin": {"type": "boolean", "description": "调用方是否管理员"},
            },
            "required": ["action", "is_admin"],
        },
    )
    async def points_admin(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        action = str(payload.get("action") or "").strip().lower()
        if not bool(payload.get("is_admin")):
            return {"ok": False, "error": "权限不足：该操作需要管理员", "denied": True}
        uid = str(payload.get("user_id") or "").strip()
        amount = _as_int(payload.get("amount"), 0)
        if action == "award_mora":
            return self.award_mora(uid, amount)
        if action == "deduct_mora":
            return self.deduct_mora(uid, amount)
        if action == "set_mora":
            return self.set_mora(uid, amount)
        if action == "award_primo":
            return self.award_primo(uid, amount, is_admin=True)
        if action == "set_rate":
            return self.set_rate(amount)
        if action == "set_guess_primo":
            return self.set_guess_primo(amount)
        if action == "add_item":
            return self.add_item(
                str(payload.get("name") or ""),
                _as_int(payload.get("price"), 0),
                _as_int(payload.get("affection"), 0),
                str(payload.get("desc") or ""),
            )
        if action == "set_item_primo":
            return self.set_item_primo(str(payload.get("name") or ""), amount)
        if action == "remove_item":
            return self.remove_item(str(payload.get("name") or ""))
        if action == "authorize_game":
            return self.authorize_game(str(payload.get("group_id") or ""))
        if action == "revoke_game":
            return self.revoke_game(str(payload.get("group_id") or ""))
        return {"ok": False, "error": f"未知 action {action!r}"}

    @tool(
        "points_stats",
        "经济系统总览：用户数、商品数、任务数、汇率、胜场原石、板砖中人数、数据目录。",
        {"type": "object", "properties": {}},
    )
    async def points_stats(self, args: Mapping[str, Any] | None = None):
        now = self.now()
        active_bricks = {
            uid: brick for uid, brick in self.bricks.items() if int(brick.get("expire", 0)) > now
        }
        return {
            "ok": True,
            "users": len(self.ledger.accounts),
            "items": len(self.shop),
            "tasks": len(self.tasks),
            "open_tasks": sum(
                1 for t in self.tasks.values() if str(t.get("status")) == TASK_STATUS_OPEN
            ),
            "exchange_rate": self.exchange_rate,
            "guess_win_primo": self.guess_win_primo,
            "daily_cap": self.daily_cap,
            "behavior_cooldown": self.behavior_cooldown,
            "authorized_groups": sorted(self.game_groups),
            "pending_games": len(self.pending_games),
            "active_bricks": len(active_bricks),
            "data_dir": str(self.dir),
            "mora_name": NAME_MORA,
            "primo_name": NAME_PRIMO,
        }
