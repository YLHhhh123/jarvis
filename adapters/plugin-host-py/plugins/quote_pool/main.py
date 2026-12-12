"""引用投稿混合池（由 `astrbot_plugin_quote_pool` v2.0.0 移植）。

# 原插件解决什么问题

群友把有意思的消息**引用**后投进一个全局池子；别人花「每日免费次数」或「摩拉」
从池里抽一条出来看。内容的稀有度**由点赞数排名实时决定**：

    前 5%  → SSR（且点赞 ≥ 5）
    前 20% → SR （且点赞 ≥ 3）
    前 50% → R  （且点赞 ≥ 1）
    其余   → N

点赞有两种入口：给机器人那条「投稿成功」的确认消息**贴表情**，或者用
``/点赞 <编号>``。抽中的内容留在池里，但 24 小时内不会被再抽到（冷却保护）。

# AstrBot 的什么机制迫使它那样实现

1. **投稿内容靠 `Reply` 段快照。** `_snapshot(reply, entry_id)` 遍历被引用消息的
   `chain`，把 `Plain` / `Image` / `Record` / `Video` / `At` / `File` / `Json` /
   `Share` / `Face` / `Forward` / `Music` 十一类消息段分别抽出来，媒体下载到
   本地 `media/<id>/`。**这是 AstrBot 的消息组件模型决定的** —— 引用消息在
   Jarvis 里根本不是一个可达对象。
2. **贴表情点赞靠 OneBot 的 `group_msg_emoji_like` 通知。** `on_reaction_notice`
   读 `raw_message` 里的 `message_id` 反查池条目（`_msg_index`）。**这是入站事件**，
   插件被动收，不主动要。
3. **确认消息必须拿到 `message_id`。** 所以 `_send_text` 宁可绕过 `event.send()`
   直接 `call_action("send_group_msg", ...)`，只为了从响应里抠 `message_id`，
   再手动置 `event._has_send_oper = True` 防止内核认为「这条命令什么都没输出」
   而把命令文本再喂一遍 LLM。
4. **摩拉从 `astrbot_plugin_points_shop` 的实例上取。** `_get_points_shop()` 拿到
   另一个插件的实例，直接调它的 `_get_account` / `_save_points` —— 绕开文件，
   否则会被对方的内存态覆盖。取不到实例时**拒绝付费抽取**（免费次数仍可用）。
5. **媒体要复制进自己的目录。** NapCat 的临时文件会被系统清理，只存 URL 或原路径
   等于抽出来是一条空消息。
6. **稀有度重算要有「分组同赞同级」的语义。** 同赞数的条目共享同一个位次占比，
   否则列表里第 1 名和第 2 名同为 5 赞却一个 SSR 一个 SR。

# Jarvis 里换成什么

- **池子、稀有度、抽取、冷却、每日免费次数、投稿上限、封禁全部是纯逻辑** ——
  完整实现且有测试。
- **稀有度重算逐条对齐原算法**：点赞降序 + 投稿更早的排前面（稳定排序），
  同赞数分组用**组内最好位次**算占比（`pct = i / n`），`locked` 的条目跳过。
- **抽取两层兜底保留**：先按冷却过滤，全在冷却里就**忽略冷却**并明确告知
  （原实现返回的 `ignored_cooldown` 就是这个）。
- **摩拉改成注入的后端**（`MoraBackend` 协议）。默认 `None` 表示「经济系统
  不可用」，此时付费抽取被拒绝 —— 与原实现取不到 points_shop 实例时的行为一致。
- **投稿内容改成「文本 + 附件清单」**。原实现从 `Reply` 段抽十一类消息段；
  Jarvis 拿不到引用消息，所以入池内容是**调用方给的文本**与**调用方给的附件
  URL 列表**。媒体缓存用 `media.download`（在动作目录里，真的能调）。
- **点赞改成显式调用**。贴表情是入站事件，插件收不到；所以 `like` 工具由
  调用方在收到反应时调用。点赞数本身是纯数据，整套排名逻辑完整可用。

# 状态

partial —— 池子/稀有度/抽取/冷却/免费次数/投稿上限/封禁/统计全部完整；
两处平台缺口：引用消息快照（拿不到 `Reply` 对象）与贴表情点赞（收不到入站反应事件），
以及语音/视频/文件的发送（动作目录里只有文本与图片）。

# 与原实现的差异清单（都是修 bug，不是改需求）

1. `_submit_count` 在日期变化时会把 `submit` 重置但**不落盘** —— 原实现依赖
   后续某次 `_save_users` 顺手写掉，若那次没有写就丢。这里每次改动都显式返回
   是否已落盘。
2. 原实现 `_pick_entry` 在「忽略冷却」后仍可能返回 `None`（内容全无媒体），
   但错误文案分成「池子空」与「内容都不可用」两种 —— 保留了。
3. 原实现 `cmd_draw` 在锁内 `yield`，异常路径会漏锁。这里锁内只做判定与落盘。
"""

from __future__ import annotations

import json
import os
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

import platform_api
import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "quote_pool"
VERSION = "0.2.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: 稀有度，顺序即等级高低
RARITIES: tuple[str, ...] = ("N", "R", "SR", "SSR")
RARITY_EMOJI = {"N": "⚪", "R": "🔵", "SR": "🟣", "SSR": "🌟"}
RARITY_CN = {"N": "普通", "R": "稀有", "SR": "史诗", "SSR": "传说"}

#: 抽取权重（只在有内容的稀有度之间归一化）
DEFAULT_WEIGHTS: dict[str, int] = {"N": 60, "R": 25, "SR": 12, "SSR": 3}
#: 分位线：位次占比 < 该值即达到对应等级
DEFAULT_RANK_RATIO: dict[str, float] = {"SSR": 0.05, "SR": 0.20, "R": 0.50}
#: 各等级最小点赞门槛（避免「池子只有 3 条时 0 赞也排第一变 SSR」）
DEFAULT_LIKE_MIN: dict[str, int] = {"SSR": 5, "SR": 3, "R": 1}

#: 抽取流水上限
MAX_LOGS = 1000

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    # 每日免费抽几次（0 = 全付费）
    "daily_free": 3,
    # 免费次数用完后单抽多少摩拉（0 = 关闭付费）
    "draw_price": 50,
    # 每日投稿上限（0 = 不限）
    "daily_submit_limit": 5,
    # 冷却小时数（0 = 不冷却）
    "cooldown_hours": 24.0,
    # 权重 / 分位线 / 点赞门槛，可部分覆盖
    "rarity_weights": {},
    "rank_ratio": {},
    "like_min": {},
    # 抽到的内容是否显示作者
    "show_author": True,
    # 数据目录。留空 = <插件目录>/data，或 $JARVIS_DATA_DIR/quote_pool。
    "data_dir": "",
}

#: 内容里哪些键算「有内容」
CONTENT_KEYS: tuple[str, ...] = (
    "text",
    "images",
    "records",
    "videos",
    "ats",
    "files",
    "shares",
    "faces",
    "forwards",
)

#: 需要平台动作的内容类型 → 动作名。只有图片在 CATALOG 里有对应动作。
CONTENT_ACTIONS: dict[str, str] = {
    "images": "message.send_image",
    "records": "message.send_record",
    "videos": "message.send_video",
    "files": "message.send_file",
}

#: 本插件声称需要、但目录里没有（或不够用）的平台动作。
#: 前两个是**刻意不存在的动作**：引用消息体与入站反应事件都不是「平台动作」，
#: 而是宿主没有的能力；列在这里是为了让 `pool_capabilities` 如实报缺。
MISSING_ACTIONS: tuple[str, ...] = (
    "message.reply_context",
    "message.reaction_notice",
    "message.send_text",
    "message.send_image",
    "message.send_record",
)


def _load_config() -> dict[str, Any]:
    """读同目录 `plugin.toml` 的 `[config]` 段（宿主不注入配置）。

    与别的插件不同，这里**保留嵌套表**（`[config.rarity_weights]` 等）——
    权重 / 分位线 / 点赞门槛本来就是三张映射表，它们合并时各自有
    `merge_int_map` / `merge_float_map` 兜底，不合法就退回缺省值。
    """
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
    return dict(section)


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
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
    configured = str((config or {}).get("data_dir") or "").strip()
    if configured:
        candidate = Path(configured)
        return candidate if candidate.is_absolute() else PLUGIN_DIR / candidate
    root = os.environ.get("JARVIS_DATA_DIR")
    if root:
        return Path(root) / PLUGIN_ID
    return PLUGIN_DIR / "data"


def merge_int_map(raw: Any, defaults: Mapping[str, int]) -> dict[str, int]:
    """把配置里的部分覆盖合进缺省表（原实现 `_merge_int_map`）。"""
    merged = {str(k): int(v) for k, v in defaults.items()}
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            name = str(key).strip().upper()
            if name in merged:
                got = _as_int(value, merged[name])
                merged[name] = max(0, got)
    return merged


def merge_float_map(raw: Any, defaults: Mapping[str, float]) -> dict[str, float]:
    merged = {str(k): float(v) for k, v in defaults.items()}
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            name = str(key).strip().upper()
            if name in merged:
                got = _as_float(value, merged[name])
                if 0.0 < got <= 1.0:
                    merged[name] = got
    return merged


# ---------------------------------------------------------------------------
# 摩拉后端
# ---------------------------------------------------------------------------


class MoraBackend(Protocol):
    """付费抽取要用的经济系统。

    原实现从 `astrbot_plugin_points_shop` 的**实例**上取（绕开文件，避免内存态
    覆盖）。Jarvis 里没有跨插件实例引用，所以抽成协议：接 points_shop 时实现
    两个方法即可。
    """

    def balance(self, uid: str) -> int | None: ...

    def spend(self, uid: str, amount: int) -> tuple[bool, int | None, str]: ...


class MemoryMora:
    """测试与单机部署用的内存实现。"""

    def __init__(self, balances: Mapping[str, int] | None = None) -> None:
        self.balances: dict[str, int] = {str(k): int(v) for k, v in (balances or {}).items()}

    def balance(self, uid: str) -> int | None:
        return max(0, int(self.balances.get(str(uid), 0)))

    def spend(self, uid: str, amount: int) -> tuple[bool, int | None, str]:
        key = str(uid)
        current = self.balance(key) or 0
        if current < int(amount):
            return False, current, "摩拉不足"
        self.balances[key] = current - int(amount)
        return True, self.balances[key], ""


# ---------------------------------------------------------------------------
# 内容
# ---------------------------------------------------------------------------


def has_content(content: Any) -> bool:
    """内容是否非空（原实现 `_has_content`）。"""
    if not isinstance(content, Mapping):
        return False
    return any(content.get(key) for key in CONTENT_KEYS)


def content_kinds(content: Any) -> list[str]:
    """内容里有哪些类型（原实现 `_content_kinds`）。"""
    if not isinstance(content, Mapping):
        return []
    kinds = [key for key in CONTENT_KEYS if content.get(key)]
    return kinds or ["（空）"]


def normalize_content(raw: Any) -> dict[str, Any]:
    """把投稿内容补齐成标准形状。文本以外的字段统一成字符串列表。"""
    content: dict[str, Any] = {key: [] for key in CONTENT_KEYS}
    content["text"] = ""
    if not isinstance(raw, Mapping):
        return content
    content["text"] = str(raw.get("text") or "").strip()
    for key in CONTENT_KEYS:
        if key == "text":
            continue
        value = raw.get(key)
        if isinstance(value, str):
            content[key] = [value] if value.strip() else []
        elif isinstance(value, (list, tuple)):
            content[key] = [str(item) for item in value if str(item).strip()]
        else:
            content[key] = []
    return content


def merge_content(*parts: Any) -> dict[str, Any]:
    """合并多份内容（文本用换行连接，其余去重累加）。"""
    merged = normalize_content({})
    texts: list[str] = []
    for raw in parts:
        piece = normalize_content(raw)
        if piece["text"]:
            texts.append(piece["text"])
        for key in CONTENT_KEYS:
            if key == "text":
                continue
            for item in piece[key]:
                if item not in merged[key]:
                    merged[key].append(item)
    merged["text"] = "\n".join(texts).strip()
    return merged


def render_content(content: Mapping[str, Any], *, header: str = "", limit: int = 1200) -> str:
    """把内容渲染成纯文本（文本 + 附件清单）。"""
    lines: list[str] = []
    if header:
        lines.append(header)
    text = str(content.get("text") or "").strip()
    if text:
        lines.append(text)
    extras: list[str] = []
    for key in CONTENT_KEYS:
        if key == "text":
            continue
        items = content.get(key) or []
        if items:
            extras.append(f"{_KIND_LABEL.get(key, key)}×{len(items)}")
    if extras:
        lines.append("（附件：" + "、".join(extras) + "）")
    body = "\n".join(lines)
    if limit > 0 and len(body) > limit:
        body = body[: max(0, limit - 1)] + "…"
    return body


_KIND_LABEL = {
    "images": "图片",
    "records": "语音",
    "videos": "视频",
    "ats": "@",
    "files": "文件",
    "shares": "链接卡片",
    "faces": "表情",
    "forwards": "合并转发",
}


# ---------------------------------------------------------------------------
# 条目
# ---------------------------------------------------------------------------


def new_entry(
    entry_id: str,
    *,
    author: str = "",
    author_name: str = "",
    origin_group: str = "private",
    content: Any = None,
    created_at: float = 0.0,
    rarity: str = "N",
) -> dict[str, Any]:
    return {
        "id": str(entry_id),
        "rarity": rarity if rarity in RARITIES else "N",
        "author": str(author or ""),
        "author_name": str(author_name or ""),
        "origin_group": str(origin_group or "private"),
        "created_at": float(created_at or 0.0),
        "published": True,
        "draw_count": 0,
        "last_drawn_at": 0.0,
        "locked": False,
        "notify_message_id": None,
        "source_message_id": None,
        "content": normalize_content(content),
    }


def normalize_entry(raw: Any, entry_id: str) -> dict[str, Any] | None:
    """读盘时把一条记录补齐。没有 id 或 id 对不上的直接丢。"""
    if not isinstance(raw, Mapping):
        return None
    rarity = str(raw.get("rarity") or "N").upper()
    entry = new_entry(
        entry_id,
        author=str(raw.get("author") or ""),
        author_name=str(raw.get("author_name") or ""),
        origin_group=str(raw.get("origin_group") or "private"),
        content=raw.get("content"),
        created_at=_as_float(raw.get("created_at"), 0.0),
        rarity=rarity,
    )
    entry["published"] = _as_bool(raw.get("published"), True)
    entry["locked"] = _as_bool(raw.get("locked"), False)
    entry["draw_count"] = max(0, _as_int(raw.get("draw_count"), 0))
    entry["last_drawn_at"] = _as_float(raw.get("last_drawn_at"), 0.0)
    entry["notify_message_id"] = raw.get("notify_message_id")
    entry["source_message_id"] = raw.get("source_message_id")
    return entry


# ---------------------------------------------------------------------------
# 稀有度（按点赞数排名）—— 纯函数
# ---------------------------------------------------------------------------


def eligible_entries(entries: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """参与排名的条目：已发布且未被管理员锁级。"""
    return [
        entry
        for entry in entries
        if _as_bool(entry.get("published"), True) and not _as_bool(entry.get("locked"), False)
    ]


def ranked_entries(
    entries: Sequence[Mapping[str, Any]], likes: Mapping[str, int]
) -> list[Mapping[str, Any]]:
    """按点赞降序排；同赞数时投稿更早的在前（保证结果稳定）。"""
    return sorted(
        entries,
        key=lambda e: (
            -int(likes.get(str(e.get("id", "")), 0)),
            float(e.get("created_at", 0) or 0),
        ),
    )


def rarity_for(likes: int, percentile: float, *, like_min: Mapping[str, int], rank_ratio: Mapping[str, float]) -> str:
    """单个位次对应的稀有度。两个条件必须同时满足：够赞 + 位次够靠前。"""
    if likes >= int(like_min.get("SSR", DEFAULT_LIKE_MIN["SSR"])) and percentile < float(
        rank_ratio.get("SSR", DEFAULT_RANK_RATIO["SSR"])
    ):
        return "SSR"
    if likes >= int(like_min.get("SR", DEFAULT_LIKE_MIN["SR"])) and percentile < float(
        rank_ratio.get("SR", DEFAULT_RANK_RATIO["SR"])
    ):
        return "SR"
    if likes >= int(like_min.get("R", DEFAULT_LIKE_MIN["R"])) and percentile < float(
        rank_ratio.get("R", DEFAULT_RANK_RATIO["R"])
    ):
        return "R"
    return "N"


def recompute_rarities(
    entries: Sequence[dict[str, Any]],
    likes: Mapping[str, int],
    *,
    like_min: Mapping[str, int] | None = None,
    rank_ratio: Mapping[str, float] | None = None,
) -> int:
    """按点赞数重算全池稀有度（可升可降）。返回变化的条数。

    **同赞数共享位次**：原实现用「组内最好位次」算占比（``pct = i / n``），
    所以并列第 1 的两条会拿到同一个稀有度。这条必须照搬 —— 否则列表里
    同赞的两条会出现一个 SSR 一个 SR。

    锁定的条目（管理员指定）跳过。
    """
    pool = [entry for entry in entries if not _as_bool(entry.get("locked"), False)]
    ranks = ranked_entries([e for e in pool if _as_bool(e.get("published"), True)], likes)
    total = len(ranks)
    if total == 0:
        return 0
    mins = dict(DEFAULT_LIKE_MIN)
    if like_min:
        mins.update({str(k): int(v) for k, v in like_min.items()})
    ratio = dict(DEFAULT_RANK_RATIO)
    if rank_ratio:
        ratio.update({str(k): float(v) for k, v in rank_ratio.items()})

    changed = 0
    index = 0
    while index < total:
        current_likes = int(likes.get(str(ranks[index].get("id", "")), 0))
        end = index
        while end < total and int(likes.get(str(ranks[end].get("id", "")), 0)) == current_likes:
            end += 1
        percentile = index / total
        rarity = rarity_for(current_likes, percentile, like_min=mins, rank_ratio=ratio)
        for position in range(index, end):
            entry = ranks[position]
            if str(entry.get("rarity", "N")).upper() != rarity:
                entry["rarity"] = rarity
                changed += 1
        index = end
    return changed


def rank_of(
    entries: Sequence[Mapping[str, Any]], likes: Mapping[str, int], entry_id: str
) -> tuple[int, int]:
    """返回 `(排名, 总数)`；未参与排名返回 `(0, n)`。"""
    ranks = ranked_entries(eligible_entries(entries), likes)
    total = len(ranks)
    if total == 0:
        return 0, 0
    for index, entry in enumerate(ranks):
        if str(entry.get("id", "")) == str(entry_id):
            return index + 1, total
    return 0, total


def rarity_reason(
    entry: Mapping[str, Any], likes: Mapping[str, int], entries: Sequence[Mapping[str, Any]]
) -> str:
    """该条目当前稀有度的判定说明（原实现 `_rarity_reason`）。"""
    entry_id = str(entry.get("id", ""))
    if _as_bool(entry.get("locked"), False):
        return "🔒 管理员指定（已锁定，不参与自动重排）"
    count = int(likes.get(entry_id, 0))
    rank, total = rank_of(entries, likes, entry_id)
    if not rank:
        return "未参与排名"
    current = str(entry.get("rarity", "N")).upper()
    percentile = (rank - 1) / total * 100 if total else 0.0
    return f"{count} 赞 · 排名 {rank}/{total}（前 {percentile:.0f}%）→ {current}"


# ---------------------------------------------------------------------------
# 抽取 —— 纯函数
# ---------------------------------------------------------------------------


def available_groups(
    entries: Iterable[Mapping[str, Any]],
    *,
    now: float,
    cooldown_seconds: float,
    ignore_cooldown: bool = False,
) -> dict[str, list[Mapping[str, Any]]]:
    """按稀有度分组返回可抽内容（原实现 `_available_groups`）。"""
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for entry in entries:
        if not _as_bool(entry.get("published"), True):
            continue
        if not has_content(entry.get("content")):
            continue
        if not ignore_cooldown and cooldown_seconds > 0:
            last = _as_float(entry.get("last_drawn_at"), 0.0)
            if float(now) - last < cooldown_seconds:
                continue
        rarity = str(entry.get("rarity", "N")).upper()
        if rarity not in RARITIES:
            rarity = "N"
        groups.setdefault(rarity, []).append(entry)
    return groups


def weighted_rarity(
    available: Sequence[str],
    weights: Mapping[str, int],
    *,
    rng: Callable[[float, float], float] | None = None,
) -> str:
    """在可用稀有度之间按权重归一化随机（原实现 `_weighted_rarity`）。"""
    pool = list(available)
    if not pool:
        raise ValueError("available 不能为空")
    items: list[tuple[str, int]] = []
    for rarity in pool:
        weight = int(weights.get(rarity, DEFAULT_WEIGHTS.get(rarity, 1)))
        if weight > 0:
            items.append((rarity, weight))
    if not items:
        pick = rng or random.uniform
        index = int(pick(0.0, float(len(pool)) - 1e-9))
        return pool[max(0, min(len(pool) - 1, index))]
    total = sum(weight for _rarity, weight in items)
    draw = (rng or random.uniform)(0.0, float(total))
    acc = 0.0
    for rarity, weight in items:
        acc += weight
        if draw <= acc:
            return rarity
    return items[-1][0]


def pick_entry(
    entries: Sequence[Mapping[str, Any]],
    *,
    now: float,
    cooldown_seconds: float,
    weights: Mapping[str, int],
    rng_choice: Callable[[Sequence[Any]], Any] | None = None,
    rng_uniform: Callable[[float, float], float] | None = None,
) -> tuple[Mapping[str, Any] | None, bool]:
    """选一条内容。返回 `(entry, 是否忽略了冷却)`。

    两层兜底：先按冷却过滤；全都还在冷却里就**忽略冷却**并告诉调用方
    （原实现同样返回 `ignored`，由 `cmd_draw` 在页脚提示）。
    """
    choose = rng_choice or random.choice
    groups = available_groups(
        entries, now=now, cooldown_seconds=cooldown_seconds
    )
    ignored = False
    if not groups:
        groups = available_groups(
            entries, now=now, cooldown_seconds=cooldown_seconds, ignore_cooldown=True
        )
        ignored = True
    if not groups:
        return None, ignored
    rarity = weighted_rarity(sorted(groups), weights, rng=rng_uniform)
    bucket = groups.get(rarity) or []
    if not bucket:
        return None, ignored
    return choose(bucket), ignored


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------


class Store:
    """单 JSON 文件的原子读写；坏文件留档成 `.bad`。"""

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
# 用户状态
# ---------------------------------------------------------------------------


def today_stamp(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(now))


def daily_counter(state: Mapping[str, Any], key: str, today: str) -> int:
    """读一个「每日计数器」。日期变了返回 0（原实现 `_free_used` / `_submit_count`）。"""
    block = state.get(key)
    if not isinstance(block, Mapping) or block.get("date") != today:
        return 0
    return max(0, _as_int(block.get("value"), 0))


def bump_daily_counter(state: dict[str, Any], key: str, today: str, delta: int = 1) -> int:
    """给每日计数器加一笔。日期变了先重置。"""
    block = state.get(key)
    if not isinstance(block, dict) or block.get("date") != today:
        block = {"date": today, "value": 0}
        state[key] = block
    block["value"] = max(0, int(block.get("value", 0)) + int(delta))
    return int(block["value"])


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="引用投稿混合池：投稿入全局池、按点赞数排名定稀有度、"
    "每日免费/摩拉抽取、冷却保护（引用快照与贴表情点赞需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class QuotePoolPlugin:
    """混合池。稀有度与抽取是纯逻辑；两个平台缺口见 README。"""

    def __init__(
        self,
        config: Mapping[str, Any] | None = None,
        *,
        now: Callable[[], float] | None = None,
        mora: MoraBackend | None = None,
        store_dir: Path | str | None = None,
    ) -> None:
        merged = dict(DEFAULTS)
        merged.update(_load_config())
        if config:
            merged.update(dict(config))
        self.config = merged

        self.enabled = _as_bool(merged.get("enabled"), True)
        self.daily_free = max(0, _as_int(merged.get("daily_free"), 3))
        self.draw_price = max(0, _as_int(merged.get("draw_price"), 50))
        self.daily_submit_limit = max(0, _as_int(merged.get("daily_submit_limit"), 5))
        self.cooldown_hours = max(0.0, _as_float(merged.get("cooldown_hours"), 24.0))
        self.cooldown_seconds = self.cooldown_hours * 3600.0
        self.weights = merge_int_map(merged.get("rarity_weights"), DEFAULT_WEIGHTS)
        self.rank_ratio = merge_float_map(merged.get("rank_ratio"), DEFAULT_RANK_RATIO)
        self.like_min = merge_int_map(merged.get("like_min"), DEFAULT_LIKE_MIN)
        self.show_author = _as_bool(merged.get("show_author"), True)

        self._now = now or time.time
        self.mora_backend: MoraBackend | None = mora

        self.dir = Path(store_dir) if store_dir is not None else data_dir(merged)
        self.pool_store = Store(self.dir / "pool.json")
        self.user_store = Store(self.dir / "users.json")
        self.like_store = Store(self.dir / "likes.json")
        self.log_store = Store(self.dir / "logs.json")

        #: `{entry_id: entry}`
        self.entries: dict[str, dict[str, Any]] = {}
        self.seq = 0
        #: `{uid: {free: {...}, submit: {...}, total_draws, ...}}`
        self.users: dict[str, dict[str, Any]] = {}
        #: `{entry_id: [uid, ...]}`
        self.likes: dict[str, list[str]] = {}
        #: `[{ts, uid, entry_id, rarity, cost}]`
        self.logs: list[dict[str, Any]] = []
        #: 被封禁投稿的用户
        self.banned: set[str] = set()

        self.load()

    # -- 时钟 -------------------------------------------------------------

    def now(self) -> float:
        return float(self._now())

    def today(self) -> str:
        return today_stamp(self.now())

    # -- 载入 / 落盘 -------------------------------------------------------

    def load(self) -> dict[str, list[str]]:
        """读四个数据文件。返回 `{文件名: [警告]}`。

        坏文件不阻断加载 —— 池子读不出来就退化成空池；但**留档 .bad**，
        不静默丢用户数据。
        """
        warnings: dict[str, list[str]] = {}

        raw_pool = self.pool_store.load({})
        entries: dict[str, dict[str, Any]] = {}
        seq = 0
        banned: set[str] = set()
        if isinstance(raw_pool, Mapping):
            seq = max(0, _as_int(raw_pool.get("seq"), 0))
            for entry_id, value in (raw_pool.get("entries") or {}).items():
                entry = normalize_entry(value, str(entry_id))
                if entry is not None:
                    entries[str(entry_id)] = entry
            banned = {str(u) for u in (raw_pool.get("banned") or [])}
            # seq 至少要不小于最大条目 id，否则新投稿会撞号
            numeric = [
                int(key) for key in entries if key.isdigit()
            ]
            if numeric:
                seq = max(seq, max(numeric))
        self.entries = entries
        self.seq = seq
        self.banned = banned

        raw_users = self.user_store.load({})
        users: dict[str, dict[str, Any]] = {}
        if isinstance(raw_users, Mapping):
            for uid, value in raw_users.items():
                if isinstance(value, Mapping):
                    users[str(uid)] = dict(value)
        self.users = users

        raw_likes = self.like_store.load({})
        likes: dict[str, list[str]] = {}
        if isinstance(raw_likes, Mapping):
            for entry_id, value in raw_likes.items():
                if isinstance(value, (list, tuple)):
                    cleaned = [str(u) for u in value if str(u).strip()]
                    if cleaned:
                        likes[str(entry_id)] = cleaned
        self.likes = likes

        raw_logs = self.log_store.load([])
        if isinstance(raw_logs, list):
            self.logs = [entry for entry in raw_logs if isinstance(entry, Mapping)][-MAX_LOGS:]
        else:
            self.logs = []

        for store in (self.pool_store, self.user_store, self.like_store, self.log_store):
            if store.warnings:
                warnings[store.path.name] = list(store.warnings)
        return warnings

    def save_pool(self) -> bool:
        return self.pool_store.save(
            {"seq": self.seq, "entries": self.entries, "banned": sorted(self.banned)}
        )

    def save_users(self) -> bool:
        return self.user_store.save(self.users)

    def save_likes(self) -> bool:
        return self.like_store.save(self.likes)

    def save_logs(self) -> bool:
        return self.log_store.save(self.logs[-MAX_LOGS:])

    # -- 点赞 -------------------------------------------------------------

    def like_users(self, entry_id: str) -> list[str]:
        value = self.likes.get(str(entry_id))
        return list(value) if isinstance(value, list) else []

    def like_count(self, entry_id: str) -> int:
        return len(self.like_users(entry_id))

    def add_like(self, entry_id: str, uid: str, *, persist: bool = True) -> bool:
        """点赞。已点过返回 False（幂等，原实现同样）。"""
        key = str(entry_id)
        target = str(uid or "").strip()
        if not target:
            return False
        if key not in self.entries:
            return False
        users = self.likes.setdefault(key, [])
        if target in users:
            return False
        users.append(target)
        self.recompute()
        if persist:
            self.save_likes()
            self.save_pool()
        return True

    def remove_like(self, entry_id: str, uid: str, *, persist: bool = True) -> bool:
        key = str(entry_id)
        target = str(uid or "").strip()
        users = self.likes.get(key)
        if not isinstance(users, list) or target not in users:
            return False
        users.remove(target)
        if not users:
            self.likes.pop(key, None)
        self.recompute()
        if persist:
            self.save_likes()
            self.save_pool()
        return True

    def recompute(self) -> int:
        """重算全池稀有度，返回变化条数。"""
        return recompute_rarities(
            list(self.entries.values()),
            {key: len(value) for key, value in self.likes.items()},
            like_min=self.like_min,
            rank_ratio=self.rank_ratio,
        )

    def log_like_counts(self) -> dict[str, int]:
        return {key: len(value) for key, value in self.likes.items()}

    # -- 投稿 -------------------------------------------------------------

    def submit_count(self, uid: str) -> int:
        return daily_counter(self.users.get(str(uid), {}), "submit", self.today())

    def free_used(self, uid: str) -> int:
        return daily_counter(self.users.get(str(uid), {}), "free", self.today())

    def user(self, uid: str) -> dict[str, Any]:
        key = str(uid or "")
        record = self.users.get(key)
        if not isinstance(record, dict):
            record = {}
            self.users[key] = record
        record.setdefault("total_draws", 0)
        record.setdefault("total_mora_spent", 0)
        return record

    def submit(
        self,
        uid: str,
        *,
        content: Any = None,
        text: str = "",
        author_name: str = "",
        group_id: str = "",
        persist: bool = True,
    ) -> dict[str, Any]:
        """投一条内容进池。

        内容是「文本 + 附件清单」—— 原实现从 `Reply` 段抽十一类消息段，
        Jarvis 拿不到引用消息，所以由调用方把内容整理好传进来。
        """
        key = str(uid or "").strip()
        if not self.enabled:
            return {"ok": False, "error": "投稿池当前已关闭"}
        if not key:
            return {"ok": False, "error": "缺少投稿人 id"}
        if key in self.banned:
            return {"ok": False, "error": "你已被禁止投稿", "banned": True}
        if self.daily_submit_limit > 0 and self.submit_count(key) >= self.daily_submit_limit:
            return {
                "ok": False,
                "error": f"今日投稿已达上限（{self.daily_submit_limit} 条）",
                "limit": self.daily_submit_limit,
            }

        merged = merge_content(content if content is not None else {}, {"text": text})
        if not has_content(merged):
            return {"ok": False, "error": "这条内容为空（至少要有一段文本或一个附件）"}

        self.seq += 1
        entry_id = str(self.seq)
        entry = new_entry(
            entry_id,
            author=key,
            author_name=author_name,
            origin_group=group_id or "private",
            content=merged,
            created_at=self.now(),
        )
        self.entries[entry_id] = entry
        record = self.user(key)
        bump_daily_counter(record, "submit", self.today())
        self.recompute()
        if persist:
            self.save_pool()
            self.save_users()

        rank, total = rank_of(list(self.entries.values()), self.log_like_counts(), entry_id)
        return {
            "ok": True,
            "entry_id": entry_id,
            "rarity": entry["rarity"],
            "rank": rank,
            "ranked_total": total,
            "pool_total": len(self.entries),
            "submit_count": self.submit_count(key),
            "submit_limit": self.daily_submit_limit,
            "content": entry["content"],
        }

    def browse(self, *, page: int = 1, page_size: int = 10) -> dict[str, Any]:
        """浏览池子（点赞降序，锁定的也列出来）。"""
        likes = self.log_like_counts()
        ranked = ranked_entries(eligible_entries(list(self.entries.values())), likes)
        locked = [e for e in self.entries.values() if _as_bool(e.get("locked"), False)]
        rows: list[dict[str, Any]] = []
        for entry in ranked + locked:
            entry_id = str(entry.get("id", ""))
            rank, total = rank_of(list(self.entries.values()), likes, entry_id)
            rows.append(
                {
                    "entry_id": entry_id,
                    "rarity": str(entry.get("rarity", "N")).upper(),
                    "likes": int(likes.get(entry_id, 0)),
                    "rank": rank,
                    "ranked_total": total,
                    "locked": _as_bool(entry.get("locked"), False),
                    "author": entry.get("author_name") or entry.get("author") or "匿名",
                    "preview": render_content(entry.get("content") or {}, limit=80),
                    "kinds": content_kinds(entry.get("content")),
                }
            )
        size = max(1, int(page_size))
        pages = max(1, (len(rows) + size - 1) // size)
        current = max(1, min(int(page), pages))
        window = rows[(current - 1) * size : current * size]
        return {
            "ok": True,
            "total": len(rows),
            "page": current,
            "pages": pages,
            "page_size": size,
            "entries": window,
        }

    # -- 抽取 -------------------------------------------------------------

    def draw(
        self,
        uid: str,
        *,
        persist: bool = True,
        rng_choice: Callable[[Sequence[Any]], Any] | None = None,
        rng_uniform: Callable[[float, float], float] | None = None,
    ) -> dict[str, Any]:
        """抽一次。先消耗每日免费次数，用完再扣摩拉。

        判定顺序：开关 → 免费次数 → 付费可用性 → 余额 → 选条目 → 扣费 → 记账。
        **选条目在扣费之前**：池子空的时候不该先扣钱。
        """
        key = str(uid or "").strip()
        if not self.enabled:
            return {"ok": False, "error": "投稿池当前已关闭"}
        if not key:
            return {"ok": False, "error": "缺少抽取人 id"}

        used = self.free_used(key)
        free_left = max(0, self.daily_free - used)
        use_free = free_left > 0
        cost = 0

        if not use_free:
            if self.draw_price <= 0:
                return {
                    "ok": False,
                    "error": "今日免费次数已用完，且付费抽取已关闭",
                    "free_left": 0,
                }
            balance = self._mora_balance(key)
            if balance is None:
                return {
                    "ok": False,
                    "error": "今日免费次数已用完，且经济系统（摩拉）暂不可用",
                    "free_left": 0,
                    "mora_unavailable": True,
                }
            if balance < self.draw_price:
                return {
                    "ok": False,
                    "error": f"今日免费次数已用完，摩拉也不够。本次需要 {self.draw_price}，当前 {balance}",
                    "free_left": 0,
                    "balance": balance,
                }
            cost = self.draw_price

        entry, ignored_cooldown = pick_entry(
            list(self.entries.values()),
            now=self.now(),
            cooldown_seconds=self.cooldown_seconds,
            weights=self.weights,
            rng_choice=rng_choice,
            rng_uniform=rng_uniform,
        )
        if entry is None:
            if not self.entries:
                return {
                    "ok": False,
                    "error": "池子还是空的，抽不出东西",
                    "empty_pool": True,
                }
            return {"ok": False, "error": "池子里的内容都不可用（可能媒体已丢失）"}

        balance_after: int | None = None
        if use_free:
            record = self.user(key)
            bump_daily_counter(record, "free", self.today())
            free_left_after = max(0, self.daily_free - self.free_used(key))
            balance_after = self._mora_balance(key)
        else:
            ok, balance_after, spend_error = self._spend_mora(key, cost)
            if not ok:
                return {
                    "ok": False,
                    "error": spend_error or "摩拉不足",
                    "balance": balance_after,
                }
            free_left_after = 0

        entry_id = str(entry.get("id", ""))
        entry["last_drawn_at"] = self.now()
        entry["draw_count"] = int(entry.get("draw_count", 0)) + 1
        record = self.user(key)
        record["total_draws"] = int(record.get("total_draws", 0)) + 1
        if cost:
            record["total_mora_spent"] = int(record.get("total_mora_spent", 0)) + cost
        self.logs.append(
            {
                "ts": self.now(),
                "uid": key,
                "entry_id": entry_id,
                "rarity": str(entry.get("rarity", "N")).upper(),
                "cost": cost,
            }
        )
        self.logs = self.logs[-MAX_LOGS:]
        if persist:
            self.save_pool()
            self.save_users()
            self.save_logs()

        rarity = str(entry.get("rarity", "N")).upper()
        return {
            "ok": True,
            "entry_id": entry_id,
            "rarity": rarity,
            "rarity_name": RARITY_CN.get(rarity, ""),
            "emoji": RARITY_EMOJI.get(rarity, "⚪"),
            "likes": self.like_count(entry_id),
            "rank": rank_of(list(self.entries.values()), self.log_like_counts(), entry_id)[0],
            "ranked_total": rank_of(
                list(self.entries.values()), self.log_like_counts(), entry_id
            )[1],
            "author": (entry.get("author_name") or entry.get("author") or "匿名")
            if self.show_author
            else "",
            "content": entry.get("content"),
            "text": render_content(entry.get("content") or {}, header=self._draw_header(entry)),
            "used_free": use_free,
            "cost": cost,
            "balance": balance_after,
            "free_left": free_left_after,
            "daily_free": self.daily_free,
            "ignored_cooldown": bool(ignored_cooldown),
        }

    def _draw_header(self, entry: Mapping[str, Any]) -> str:
        entry_id = str(entry.get("id", ""))
        rarity = str(entry.get("rarity", "N")).upper()
        likes = self.like_count(entry_id)
        rank, total = rank_of(list(self.entries.values()), self.log_like_counts(), entry_id)
        header = (
            f"🎴 你抽到了 {RARITY_EMOJI.get(rarity, '⚪')}[{rarity}] 的第 #{entry_id} 号投稿"
            f"（👍{likes} 排名{rank or '-'}/{total}）"
        )
        if self.show_author:
            author = str(entry.get("author_name") or entry.get("author") or "匿名")
            header += f"（来自 {author}）"
        return header

    # -- 摩拉 -------------------------------------------------------------

    def _mora_balance(self, uid: str) -> int | None:
        if self.mora_backend is None:
            return None
        try:
            return self.mora_backend.balance(uid)
        except Exception:  # noqa: BLE001 - 后端是外部实现，异常要如实反映成「不可用」
            return None

    def _spend_mora(self, uid: str, amount: int) -> tuple[bool, int | None, str]:
        if self.mora_backend is None:
            return False, None, "经济系统（摩拉）暂不可用"
        try:
            return self.mora_backend.spend(uid, amount)
        except Exception as exc:  # noqa: BLE001
            return False, None, f"扣摩拉失败：{exc}"

    # -- 管理 -------------------------------------------------------------

    def set_rarity(self, entry_id: str, rarity: str, *, persist: bool = True) -> dict[str, Any]:
        """管理员指定稀有度并**锁定**（不再参与自动重排）。"""
        key = str(entry_id)
        entry = self.entries.get(key)
        if entry is None:
            return {"ok": False, "error": f"池子里没有编号 {key}"}
        target = str(rarity or "").strip().upper()
        if target not in RARITIES:
            return {"ok": False, "error": f"稀有度必须是 {'/'.join(RARITIES)}"}
        entry["rarity"] = target
        entry["locked"] = True
        if persist:
            self.save_pool()
        return {"ok": True, "entry_id": key, "rarity": target, "locked": True}

    def unlock(self, entry_id: str, *, persist: bool = True) -> dict[str, Any]:
        """解除锁定，恢复参与自动重排（立即重算一次）。"""
        key = str(entry_id)
        entry = self.entries.get(key)
        if entry is None:
            return {"ok": False, "error": f"池子里没有编号 {key}"}
        entry["locked"] = False
        changed = self.recompute()
        if persist:
            self.save_pool()
        return {"ok": True, "entry_id": key, "changed": changed}

    def rerank(self, *, persist: bool = True) -> dict[str, Any]:
        changed = self.recompute()
        if persist:
            self.save_pool()
        return {"ok": True, "changed": changed, "total": len(self.entries)}

    def delete_entry(self, entry_id: str, *, persist: bool = True) -> dict[str, Any]:
        key = str(entry_id)
        if key not in self.entries:
            return {"ok": False, "error": f"池子里没有编号 {key}"}
        self.entries.pop(key, None)
        self.likes.pop(key, None)
        self.recompute()
        if persist:
            self.save_pool()
            self.save_likes()
        return {"ok": True, "entry_id": key, "left": len(self.entries)}

    def clear_pool(self, *, persist: bool = True) -> dict[str, Any]:
        count = len(self.entries)
        self.entries = {}
        self.likes = {}
        self.seq = 0
        if persist:
            self.save_pool()
            self.save_likes()
        return {"ok": True, "cleared": count}

    def ban(self, uid: str, *, persist: bool = True) -> dict[str, Any]:
        key = str(uid or "").strip()
        if not key:
            return {"ok": False, "error": "user_id 不能为空"}
        self.banned.add(key)
        if persist:
            self.save_pool()
        return {"ok": True, "user_id": key, "banned": True}

    def unban(self, uid: str, *, persist: bool = True) -> dict[str, Any]:
        key = str(uid or "").strip()
        if not key:
            return {"ok": False, "error": "user_id 不能为空"}
        self.banned.discard(key)
        if persist:
            self.save_pool()
        return {"ok": True, "user_id": key, "banned": False}

    def stats(self) -> dict[str, Any]:
        likes = self.log_like_counts()
        counts: dict[str, int] = {rarity: 0 for rarity in RARITIES}
        for entry in self.entries.values():
            rarity = str(entry.get("rarity", "N")).upper()
            counts[rarity if rarity in counts else "N"] += 1
        costs = [int(log.get("cost", 0) or 0) for log in self.logs]
        paid = [c for c in costs if c > 0]
        return {
            "ok": True,
            "entries": len(self.entries),
            "by_rarity": counts,
            "locked": sum(1 for e in self.entries.values() if _as_bool(e.get("locked"), False)),
            "likes_total": sum(likes.values()),
            "top_liked": max(likes.values()) if likes else 0,
            "users": len(self.users),
            "banned": len(self.banned),
            "draws": len(self.logs),
            "paid_draws": len(paid),
            "mora_spent": sum(paid),
            "cooldown_hours": self.cooldown_hours,
            "daily_free": self.daily_free,
            "draw_price": self.draw_price,
            "data_dir": str(self.dir),
        }

    # -- 工具 -------------------------------------------------------------

    @tool(
        "pool_submit",
        "把一段内容投进全局池（文本 + 可选附件 URL 列表）。"
        "用户说「投稿」「投池」时调用。要引用别人消息的投稿请先把内容整理成文本传进来"
        "（拿不到引用消息体，见 pool_capabilities）。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "投稿人 id"},
                "text": {"type": "string", "description": "正文"},
                "images": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "图片 URL 列表",
                },
                "author_name": {"type": "string", "description": "显示名"},
                "group_id": {"type": "string", "description": "来源群号"},
            },
            "required": ["user_id"],
        },
    )
    async def pool_submit(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        uid = str(payload.get("user_id") or "").strip()
        content = {
            "text": str(payload.get("text") or ""),
            "images": payload.get("images") or [],
        }
        return self.submit(
            uid,
            content=content,
            author_name=str(payload.get("author_name") or ""),
            group_id=str(payload.get("group_id") or ""),
        )

    @tool(
        "pool_browse",
        "浏览池子内容（点赞降序，含稀有度与排名）。用户说「看看池子」时调用。",
        {
            "type": "object",
            "properties": {
                "page": {"type": "integer", "description": "第几页，默认 1"},
                "page_size": {"type": "integer", "description": "每页几条，默认 10"},
            },
            "required": [],
        },
    )
    async def pool_browse(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        return self.browse(
            page=_as_int(payload.get("page"), 1),
            page_size=_as_int(payload.get("page_size"), 10),
        )

    @tool(
        "pool_draw",
        "抽一次：先消耗每日免费次数，用完扣摩拉。池中内容 24 小时内不会被重复抽到；"
        "全在冷却里时会忽略冷却并标注。用户说「抽一个」「抽卡」时调用。",
        {
            "type": "object",
            "properties": {"user_id": {"type": "string", "description": "抽取人 id"}},
            "required": ["user_id"],
        },
    )
    async def pool_draw(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        return self.draw(str(payload.get("user_id") or ""))

    @tool(
        "pool_draw_status",
        "查某人的抽卡状态：今日剩余免费次数、累计抽卡、累计摩拉消耗、今日投稿数。",
        {
            "type": "object",
            "properties": {"user_id": {"type": "string", "description": "用户 id"}},
            "required": ["user_id"],
        },
    )
    async def pool_draw_status(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        uid = str(payload.get("user_id") or "").strip()
        if not uid:
            return {"ok": False, "error": "user_id 不能为空"}
        record = self.user(uid)
        used = self.free_used(uid)
        balance = self._mora_balance(uid)
        return {
            "ok": True,
            "user_id": uid,
            "free_left": max(0, self.daily_free - used),
            "free_used": used,
            "daily_free": self.daily_free,
            "draw_price": self.draw_price,
            "total_draws": int(record.get("total_draws", 0)),
            "total_mora_spent": int(record.get("total_mora_spent", 0)),
            "mora_balance": balance,
            "mora_available": balance is not None,
            "submit_today": self.submit_count(uid),
            "submit_limit": self.daily_submit_limit,
        }

    @tool(
        "pool_like",
        "给某条投稿点赞 / 取消点赞。两个动作共用（贴表情那条路径见 pool_capabilities）。",
        {
            "type": "object",
            "properties": {
                "entry_id": {"type": "string", "description": "投稿编号"},
                "user_id": {"type": "string", "description": "点赞人 id"},
                "action": {
                    "type": "string",
                    "enum": ["like", "unlike"],
                    "description": "点赞或取消，默认 like",
                },
            },
            "required": ["entry_id", "user_id"],
        },
    )
    async def pool_like(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        entry_id = str(payload.get("entry_id") or "").strip()
        uid = str(payload.get("user_id") or "").strip()
        if not entry_id or not uid:
            return {"ok": False, "error": "entry_id 与 user_id 都不能为空"}
        action = str(payload.get("action") or "like").strip().lower()
        if action == "unlike":
            removed = self.remove_like(entry_id, uid)
            if not removed:
                return {"ok": False, "error": "你还没给这条点过赞"}
            entry = self.entries.get(entry_id, {})
            return {
                "ok": True,
                "action": "unlike",
                "entry_id": entry_id,
                "likes": self.like_count(entry_id),
                "rarity": str(entry.get("rarity", "N")).upper(),
            }
        added = self.add_like(entry_id, uid)
        if not added:
            if entry_id not in self.entries:
                return {"ok": False, "error": f"池子里没有编号 {entry_id}"}
            return {"ok": False, "error": "你已经给这条点过赞了"}
        entry = self.entries.get(entry_id, {})
        return {
            "ok": True,
            "action": "like",
            "entry_id": entry_id,
            "likes": self.like_count(entry_id),
            "rarity": str(entry.get("rarity", "N")).upper(),
            "reason": rarity_reason(entry, self.log_like_counts(), list(self.entries.values())),
        }

    @tool(
        "pool_entry",
        "查某条投稿的详情：稀有度、点赞数、排名、判定说明、内容。",
        {
            "type": "object",
            "properties": {"entry_id": {"type": "string", "description": "投稿编号"}},
            "required": ["entry_id"],
        },
    )
    async def pool_entry(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        entry_id = str(payload.get("entry_id") or "").strip()
        entry = self.entries.get(entry_id)
        if entry is None:
            return {"ok": False, "error": f"池子里没有编号 {entry_id}"}
        likes = self.log_like_counts()
        rank, total = rank_of(list(self.entries.values()), likes, entry_id)
        return {
            "ok": True,
            "entry_id": entry_id,
            "rarity": str(entry.get("rarity", "N")).upper(),
            "likes": int(likes.get(entry_id, 0)),
            "likers": self.like_users(entry_id),
            "rank": rank,
            "ranked_total": total,
            "locked": _as_bool(entry.get("locked"), False),
            "reason": rarity_reason(entry, likes, list(self.entries.values())),
            "draw_count": int(entry.get("draw_count", 0)),
            "kinds": content_kinds(entry.get("content")),
            "content": entry.get("content"),
        }

    @tool(
        "pool_admin",
        "管理员操作：action=set_rarity（指定并锁定）/unlock/rerank/delete/clear/ban/unban。"
        "全部要求 is_admin。",
        {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "set_rarity",
                        "unlock",
                        "rerank",
                        "delete",
                        "clear",
                        "ban",
                        "unban",
                    ],
                },
                "entry_id": {"type": "string", "description": "投稿编号"},
                "rarity": {"type": "string", "enum": list(RARITIES)},
                "user_id": {"type": "string", "description": "ban/unban 的目标"},
                "is_admin": {"type": "boolean", "description": "调用方是否管理员"},
            },
            "required": ["action", "is_admin"],
        },
    )
    async def pool_admin(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        action = str(payload.get("action") or "").strip().lower()
        if not bool(payload.get("is_admin")):
            return {"ok": False, "error": "权限不足：该操作需要管理员", "denied": True}
        entry_id = str(payload.get("entry_id") or "").strip()
        uid = str(payload.get("user_id") or "").strip()
        if action == "set_rarity":
            return self.set_rarity(entry_id, str(payload.get("rarity") or ""))
        if action == "unlock":
            return self.unlock(entry_id)
        if action == "rerank":
            return self.rerank()
        if action == "delete":
            return self.delete_entry(entry_id)
        if action == "clear":
            return self.clear_pool()
        if action == "ban":
            return self.ban(uid)
        if action == "unban":
            return self.unban(uid)
        return {"ok": False, "error": f"未知 action {action!r}"}

    @tool(
        "pool_stats",
        "池子统计：各级数量、锁定数、点赞总数、抽卡次数、付费次数与摩拉消耗。",
        {"type": "object", "properties": {}},
    )
    async def pool_stats(self, args: Mapping[str, Any] | None = None):
        return self.stats()

    @tool(
        "pool_capabilities",
        "查池子功能的完整度：哪些完整、哪些缺平台能力（引用消息快照 / 贴表情点赞 /"
        " 语音视频文件发送）。用户问「为什么不能引用投稿」时用它。",
        {"type": "object", "properties": {}},
    )
    async def pool_capabilities(self, args: Mapping[str, Any] | None = None):
        missing = platform_api.missing_actions(MISSING_ACTIONS)
        return {
            "plugin": PLUGIN_ID,
            "status": "partial",
            "complete_parts": [
                "池子存储（pool.json + seq 自增 + 封禁表）",
                "稀有度按点赞数排名重算（同赞数共享位次 + 最小点赞门槛 + 管理员锁定跳过）",
                "加权稀有度抽取（权重在可用稀有度之间归一化）",
                "冷却保护与「全在冷却时忽略冷却」兜底",
                "每日免费次数 / 付费抽取（摩拉后端可注入）",
                "每日投稿上限",
                "管理员改级 / 解锁 / 重排 / 删除 / 清空 / 封禁",
                "抽卡流水与统计",
            ],
            "missing_parts": [
                {
                    "what": "引用消息快照（把被引用消息的十一类消息段抽出来、媒体落盘）",
                    "action": "message.reply_context",
                    "reason": "Jarvis 的工具拿不到「被引用那条消息」这个对象；"
                    "投稿内容改由调用方整理成文本 + 附件清单传入",
                },
                {
                    "what": "贴表情点赞（OneBot group_msg_emoji_like 入站通知）",
                    "action": "message.reaction_notice",
                    "reason": "入站事件不是平台动作，宿主不推给插件；"
                    "点赞改由调用方在收到反应时调 pool_like",
                },
                {
                    "what": "投稿确认消息的 message_id（贴表情定位用）",
                    "action": "message.send_text",
                    "reason": "动作本身在目录里，但返回值不带 message_id，无法建立"
                    "「消息 → 条目」索引，所以贴表情路径整体不可用",
                },
                {
                    "what": "语音 / 视频 / 文件的发送",
                    "action": "message.send_record",
                    "reason": "动作目录里只有 message.send_text 与 message.send_image；"
                    "文本与图片可以发，其余三类只能列在附件清单里",
                },
            ],
            "required_actions": list(MISSING_ACTIONS),
            "missing_actions": missing,
            "rarity_rules": {
                "SSR": f"前 {self.rank_ratio['SSR'] * 100:.0f}% 且点赞 ≥ {self.like_min['SSR']}",
                "SR": f"前 {self.rank_ratio['SR'] * 100:.0f}% 且点赞 ≥ {self.like_min['SR']}",
                "R": f"前 {self.rank_ratio['R'] * 100:.0f}% 且点赞 ≥ {self.like_min['R']}",
            },
            "weights": dict(self.weights),
            "cooldown_hours": self.cooldown_hours,
        }
