"""大小号账号绑定 + 会话合并 + 好感度（移植自 `astrbot_plugin_account_bind` v1.1.0）。

# 原插件解决什么问题

一个主号可以绑若干小号（QQ / Telegram / 微信），绑定后：

1. **会话级合并**：小号**私聊**机器人时，`unified_msg_origin` 归一化成主号，
   大小号真共用同一段聊天记录与上下文；回复仍发到原小号。
2. **好感度按「主号」累计**：小号发言算到主号头上；`/好感 [@某人]` 查询；
   LLM 请求时按等级注入。

三条绑定路径：主号发起 + 小号 `/绑定确认`（可带验证码）、管理员
`/绑定直连 <主号> <小号>`、直接编辑 `bindings.json`。

# AstrBot 的什么机制迫使它那样实现

1. **会话合并必须改写 `event.session_id`。** AstrBot 的会话键就是这个字段，
   改成主号 uid 就等于共用会话。但**只有「发送目标不依赖 session_id」的平台
   才能这么做**（aiocqhttp / telegram）；`weixin_oc` 的发目标是 session_id
   本身，改了会把回复投给错误的人 —— 所以它只共享好感度，不合并会话。
2. **`qq_official` 连绑定都特殊。** 入站不写 `role`（`is_admin()` 恒 False），
   @ 别人不会变成 `At` 段而是正文里的 `<@openid>` 纯文本，且 openid 不是纯
   数字。所以 `_extract_qq` 要按平台分三套提取规则。
3. **好感度有「全局 / 按群」两种口径。** `affection_scope` 决定 key 是
   `owner` 还是 `gid:owner`；`affection_separate_groups` 里的群永远按群独立。
   历史上存过 `gid:owner`，切到 global 时要**一次迁移合并**。
4. **好感度累计要冷却。** 60 秒内同一 key 只记一次，否则刷屏就能刷满。

# Jarvis 里换成什么

- **全部是纯逻辑，完整实现**：`canonical` / `is_alias` / 反向表
  `aliases_of` / `affection_key` / `AffectionLedger`（累计 + 冷却 + 等级 + 迁移）
  / `BindingTable`（绑定、待确认、验证码、TTL、三种路径）/ `extract_account_ids`
  （按平台三套规则）/ `decide_session_merge` / `render_affection_block`。
- **平台差异做成数据表**：`SUPPORTED_PLATFORMS` / `SESSION_MERGE_PLATFORMS`，
  不是 if-else 堆。
- **绑定表双向对称**：`BindingTable` 内部同时维护 `owner -> aliases` 与
  `alias -> owner` 两张表，任何一边变更两边同时更新 —— 原插件每次都线性
  扫 `bindings` 找 owner，O(n) 且容易不一致。
- **钩子**：`on_turn_begin`（会话合并，返回 `Modified{ident}`）+
  `on_llm_request`（注入好感度，返回 `Modified{system_append}`）。

# 状态

**complete** —— 绑定、解绑、验证码、会话合并判定、好感度累计/查询/注入
全部可用，且不需要任何平台动作（纯状态机）。原插件里唯一涉及平台的两个
行为（`set_qq_profile` 同步昵称、`sp` 存原始资料）属于别的插件职责。

注意 `DECISIONS.md` 第五节：本插件与 `account_link` **都要保留**，能力不同 ——
bind 合并同类账号的会话，link 打通跨平台身份并同步管理员权限。
"""

from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import plugin_api
from plugin_api import Continue, Modified, hook, plugin, tool

PLUGIN_ID = "account-bind"
VERSION = "1.1.0"

#: 本插件**不需要**平台动作：纯状态机。留空是刻意的，测试会核。
REQUIRED_ACTIONS: tuple[str, ...] = ()

# ---------------------------------------------------------------------------
# 平台能力表（原插件顶部三个常量）
# ---------------------------------------------------------------------------

#: 绑定/好感度支持的平台。
SUPPORTED_PLATFORMS: tuple[str, ...] = ("aiocqhttp", "telegram", "weixin_oc", "qq_official")
#: 会话合并（改 session_id）安全的平台：发送目标不依赖 session_id。
#: qq_official 特意不在里面 —— 官方通道回发依赖原始 session_id。
SESSION_MERGE_PLATFORMS: tuple[str, ...] = ("aiocqhttp", "telegram")

#: 验证码有效期（秒）。
PENDING_TTL = 600
#: 好感度累计冷却（秒）。
AFFECT_COOLDOWN = 60
#: 默认每次发言/被 @ 的加点。
DEFAULT_AFFECT_ON_MESSAGE = 1
DEFAULT_AFFECT_ON_MENTION = 2
#: 每多少点升一级。
POINTS_PER_LEVEL = 100

SCOPE_GLOBAL = "global"
SCOPE_GROUP = "group"

#: 私聊时用的伪群号（原插件同）。
PRIVATE_GROUP = "private"

#: 从正文抠账号 id 的正则（按平台）。
_RE_DIGITS = re.compile(r"\d{5,}")
_RE_WORD_ID = re.compile(r"[A-Za-z0-9_\-]+")
_RE_OFFICIAL_MENTION = re.compile(r"<@!?([0-9A-Za-z_\-]{16,64})>")
#: qq_official 上要剔掉的伪 id。
OFFICIAL_FAKE_IDS = frozenset({"all", "qq_official", "unknown_selfid"})


# ---------------------------------------------------------------------------
# 账号 id 提取（原插件 `_extract_qq`）
# ---------------------------------------------------------------------------


def extract_account_ids(
    platform: str,
    text: str = "",
    at_ids: Iterable[Any] = (),
) -> list[str]:
    """从 @ 列表与正文里提取账号 id，按平台分流，去重保序。

    三套规则（与原实现逐条对应）：

    | 平台 | 来源 | 过滤 |
    |---|---|---|
    | `weixin_oc` | @ + 正文里所有字母数字串 | 不过滤（wxid 不是纯数字） |
    | `qq_official` | @ + 正文 ``<@openid>`` + 正文纯数字 | 只剔 `all`/占位 self_id |
    | 其他 | @ + 正文 ≥5 位数字 | 必须 `isdigit()` |

    为什么要分：官方通道「@ 别人」不会变成 `At` 段，而是留下来一段
    `<@openid>` 文本；微信的 id 是 ``wxid_xxx`` 形状。用同一套 `isdigit`
    过滤会把这两种情况全丢掉。
    """
    name = str(platform or "").strip().lower()
    ids: list[str] = [str(item) for item in at_ids if item is not None]
    body = str(text or "")

    if name == "weixin_oc":
        ids.extend(match.group(0) for match in _RE_WORD_ID.finditer(body))
    elif name == "qq_official":
        ids.extend(match.group(1) for match in _RE_OFFICIAL_MENTION.finditer(body))
        # openid 里常含连续数字（`<@ABCDEF0123456789ABCD>`），直接对原文跑
        # `\d{5,}` 会把中间那段数字当成另一个账号 id 抠出来。先把 openid 段
        # 从正文里抹掉再抠数字 —— 原实现没做这步，会多出一个假 id。
        masked = _RE_OFFICIAL_MENTION.sub(" ", body)
        ids.extend(match.group(0) for match in _RE_DIGITS.finditer(masked))
    else:
        ids.extend(match.group(0) for match in _RE_DIGITS.finditer(body))

    if name == "qq_official":
        ids = [value for value in ids if value and value not in OFFICIAL_FAKE_IDS]
    elif name != "weixin_oc":
        ids = [value for value in ids if value.isdigit()]

    seen: set[str] = set()
    result: list[str] = []
    for value in ids:
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return result


def platform_supports_binding(platform: str) -> bool:
    return str(platform or "").strip().lower() in SUPPORTED_PLATFORMS


def platform_supports_session_merge(platform: str) -> bool:
    return str(platform or "").strip().lower() in SESSION_MERGE_PLATFORMS


# ---------------------------------------------------------------------------
# 绑定表
# ---------------------------------------------------------------------------


@dataclass
class PendingBind:
    """一条待确认的绑定请求（主号发起，小号确认）。"""

    owner: str
    target: str
    code: str
    expires_at: float

    def expired(self, now: float) -> bool:
        return float(self.expires_at) <= float(now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "code": self.code,
            "expire": int(self.expires_at),
        }

    @classmethod
    def from_dict(cls, owner: str, data: Any) -> "PendingBind | None":
        if not isinstance(data, Mapping):
            return None
        target = str(data.get("target") or "").strip()
        if not target:
            return None
        try:
            expires = float(data.get("expire") or 0)
        except (TypeError, ValueError):
            expires = 0.0
        return cls(
            owner=str(owner),
            target=target,
            code=str(data.get("code") or ""),
            expires_at=expires,
        )


class BindingTable:
    """主号 ↔ 小号的双向绑定表 + 待确认队列。

    内部两张表保证对称：``_owners[owner] = [alias...]`` 与
    ``_owner_of[alias] = owner``。任何变更都同时更新两边，
    ``canonical()`` 因此是 O(1) 而不是原插件的 O(n) 线性扫描。
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        ttl: float = PENDING_TTL,
        code_factory: Callable[[], str] | None = None,
    ) -> None:
        self.clock = clock if clock is not None else time.time
        self.ttl = float(ttl)
        self.code_factory = code_factory or (lambda: str(random.randint(1000, 9999)))
        self._owners: dict[str, list[str]] = {}
        self._owner_of: dict[str, str] = {}
        self.pending: dict[str, PendingBind] = {}

    # -- 查询 -----------------------------------------------------------

    def canonical(self, uid: Any) -> str:
        """把任意 uid 归一成主号。没绑过就返回自己。"""
        value = str(uid or "")
        if not value:
            return value
        return self._owner_of.get(value, value)

    def is_alias(self, uid: Any) -> bool:
        value = str(uid or "")
        return bool(value) and value != self.canonical(value)

    def aliases_of(self, owner: Any) -> list[str]:
        """主号名下的全部小号（副本）。"""
        return list(self._owners.get(str(owner or ""), ()))

    def owner_of(self, uid: Any) -> str:
        """某个 uid 的主号（== ``canonical``）。"""
        return self.canonical(uid)

    def owner_count(self) -> int:
        return len(self._owners)

    def alias_count(self) -> int:
        return sum(len(v) for v in self._owners.values())

    def is_owner(self, uid: Any) -> bool:
        """是不是某个主号（名下有至少一个小号）。"""
        return bool(self._owners.get(str(uid or "")))

    # -- 变更 -----------------------------------------------------------

    def bind(self, owner: Any, alias: Any) -> dict[str, Any]:
        """直接建立绑定（不做权限/验证码检查，那是插件层的事）。

        Returns:
            ``{"ok": bool, "changed": bool, "reason": str}``。已经绑好时
            ``changed=False`` 且 ``ok=True``（幂等）。
        """
        owner_id = str(owner or "").strip()
        alias_id = str(alias or "").strip()
        if not owner_id or not alias_id:
            return {"ok": False, "changed": False, "reason": "owner 与 alias 都不能为空"}
        if owner_id == alias_id:
            return {"ok": False, "changed": False, "reason": "不能绑定自己"}
        if self.is_alias(owner_id):
            return {
                "ok": False,
                "changed": False,
                "reason": f"{owner_id} 已经是 {self.canonical(owner_id)} 的小号，请用主号操作",
            }

        # 先看「本来就绑在这名下」——这是幂等路径，不能落到下面的「已被别人绑」
        # 分支里（那会返回 ok=False，让重复调用看起来像失败）。
        bucket = self._owners.setdefault(owner_id, [])
        if alias_id in bucket:
            return {"ok": True, "changed": False, "reason": "已绑定"}

        if self.canonical(alias_id) != alias_id:
            # 已在别人名下：撤销刚才可能建出来的空 bucket，别留下脏状态。
            if not bucket:
                self._owners.pop(owner_id, None)
            return {
                "ok": False,
                "changed": False,
                "reason": f"{alias_id} 已被绑定到 {self.canonical(alias_id)}",
            }

        bucket.append(alias_id)
        self._owner_of[alias_id] = owner_id
        return {"ok": True, "changed": True, "reason": ""}

    def unbind(self, owner: Any, alias: Any) -> bool:
        """解除绑定。没绑过返回 ``False``。"""
        owner_id = str(owner or "").strip()
        alias_id = str(alias or "").strip()
        bucket = self._owners.get(owner_id)
        if not bucket or alias_id not in bucket:
            return False
        bucket.remove(alias_id)
        self._owner_of.pop(alias_id, None)
        if not bucket:
            self._owners.pop(owner_id, None)
        return True

    def unbind_all(self, owner: Any) -> list[str]:
        """解除主号名下所有小号，返回被解绑的列表。"""
        owner_id = str(owner or "").strip()
        aliases = list(self._owners.pop(owner_id, []))
        for alias in aliases:
            self._owner_of.pop(alias, None)
        return aliases

    # -- 待确认 ---------------------------------------------------------

    def start_pending(self, owner: Any, target: Any) -> PendingBind:
        """发起一次绑定，生成验证码。返回新建的待确认记录。"""
        owner_id = str(owner or "").strip()
        target_id = str(target or "").strip()
        record = PendingBind(
            owner=owner_id,
            target=target_id,
            code=str(self.code_factory()),
            expires_at=self.clock() + self.ttl,
        )
        self.pending[owner_id] = record
        return record

    def find_pending_for(self, target: Any, *, now: float | None = None) -> PendingBind | None:
        """找出「目标是这个 uid」的未过期待确认记录。

        过期的顺手清掉（原实现是 `continue` 跳过，留着会一直挡路）。
        """
        moment = self.clock() if now is None else float(now)
        target_id = str(target or "").strip()
        expired_owners: list[str] = []
        found: PendingBind | None = None
        for owner, record in self.pending.items():
            if record.target != target_id:
                continue
            if record.expired(moment):
                expired_owners.append(owner)
                continue
            found = record
            break
        for owner in expired_owners:
            self.pending.pop(owner, None)
        return found

    def confirm_pending(
        self, target: Any, code: str = "", *, now: float | None = None
    ) -> dict[str, Any]:
        """小号侧确认绑定。

        验证码为空时按「确认制」通过（原实现的兼容分支）；非空时必须匹配。

        Returns:
            ``{"ok", "owner", "alias", "reason"}``。
        """
        target_id = str(target or "").strip()
        if not target_id:
            return {"ok": False, "reason": "缺少确认者 id"}
        if self.is_alias(target_id):
            return {
                "ok": False,
                "owner": self.canonical(target_id),
                "reason": f"你已经是 {self.canonical(target_id)} 的小号",
            }
        record = self.find_pending_for(target_id, now=now)
        if record is None:
            return {
                "ok": False,
                "reason": "没有找到待确认的绑定请求。请让主号先发起绑定。",
            }
        supplied = str(code or "").strip()
        if supplied and supplied != record.code:
            return {"ok": False, "owner": record.owner, "reason": "验证码不正确"}
        applied = self.bind(record.owner, target_id)
        if not applied["ok"]:
            return {"ok": False, "owner": record.owner, "reason": applied["reason"]}
        self.pending.pop(record.owner, None)
        return {"ok": True, "owner": record.owner, "alias": target_id, "reason": ""}

    def cancel_pending(self, owner: Any) -> bool:
        return self.pending.pop(str(owner or ""), None) is not None

    def prune_pending(self, *, now: float | None = None) -> list[str]:
        """清掉全部过期待确认，返回被清掉的 owner 列表。"""
        moment = self.clock() if now is None else float(now)
        expired = [owner for owner, rec in self.pending.items() if rec.expired(moment)]
        for owner in expired:
            self.pending.pop(owner, None)
        return expired

    # -- 序列化 ---------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "bindings": {owner: list(aliases) for owner, aliases in self._owners.items()},
            "pending": {owner: rec.to_dict() for owner, rec in self.pending.items()},
        }

    @classmethod
    def from_dict(
        cls,
        data: Any,
        *,
        clock: Callable[[], float] | None = None,
        ttl: float = PENDING_TTL,
        code_factory: Callable[[], str] | None = None,
    ) -> "BindingTable":
        """从 JSON 结构恢复。**不信任文件里的不对称**：以 ``bindings`` 为准
        重建反向表，坏条目跳过。"""
        table = cls(clock=clock, ttl=ttl, code_factory=code_factory)
        if not isinstance(data, Mapping):
            return table
        raw_bindings = data.get("bindings")
        if isinstance(raw_bindings, Mapping):
            for owner, aliases in raw_bindings.items():
                if not isinstance(aliases, list):
                    continue
                for alias in aliases:
                    table.bind(str(owner), str(alias))
        raw_pending = data.get("pending")
        if isinstance(raw_pending, Mapping):
            for owner, item in raw_pending.items():
                record = PendingBind.from_dict(str(owner), item)
                if record is not None:
                    table.pending[str(owner)] = record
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
        restored = BindingTable.from_dict(data, clock=self.clock, ttl=self.ttl)
        self._owners = restored._owners
        self._owner_of = restored._owner_of
        self.pending = restored.pending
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


# ---------------------------------------------------------------------------
# 好感度
# ---------------------------------------------------------------------------


def affection_key(owner: str, group_id: str, *, scope: str = SCOPE_GLOBAL, separate_groups: Sequence[str] = ()) -> str:
    """好感度存储 key。

    - 群在 ``separate_groups`` 里 → 永远按群独立（``gid:owner``）
    - ``scope == group`` → 按群（``gid:owner``）
    - 否则 → 全局（``owner``）
    """
    gid = str(group_id or PRIVATE_GROUP)
    owner_id = str(owner or "")
    if not owner_id:
        return ""
    if gid in {str(item) for item in separate_groups}:
        return f"{gid}:{owner_id}"
    if str(scope or SCOPE_GLOBAL) == SCOPE_GROUP:
        return f"{gid}:{owner_id}"
    return owner_id


def level_of(points: int) -> int:
    """好感点 → 等级。100 点一级，从 Lv.1 起。"""
    try:
        value = int(points)
    except (TypeError, ValueError):
        return 1
    return max(0, value) // POINTS_PER_LEVEL + 1


@dataclass
class AffectionLedger:
    """好感度账本：累计（带冷却）、查询、迁移、序列化。

    ``clock`` 可注入 —— 冷却判定要能测。
    """

    scope: str = SCOPE_GLOBAL
    separate_groups: list[str] = field(default_factory=list)
    on_message: int = DEFAULT_AFFECT_ON_MESSAGE
    on_mention: int = DEFAULT_AFFECT_ON_MENTION
    cooldown: float = AFFECT_COOLDOWN
    clock: Callable[[], float] = field(default=time.time)
    #: ``{key: {"points": int, "updated": int}}``
    entries: dict[str, dict[str, int]] = field(default_factory=dict)
    #: ``{key: last_ts}`` 冷却表（不持久化）
    last_affect: dict[str, float] = field(default_factory=dict)

    def key_for(self, owner: str, group_id: str = "") -> str:
        return affection_key(
            owner, group_id, scope=self.scope, separate_groups=self.separate_groups
        )

    # -- 读 -------------------------------------------------------------

    def points(self, owner: str, group_id: str = "") -> int:
        key = self.key_for(owner, group_id)
        return int(self.entries.get(key, {}).get("points", 0) or 0)

    def level(self, owner: str, group_id: str = "") -> int:
        return level_of(self.points(owner, group_id))

    def record(self, owner: str, group_id: str = "") -> dict[str, int] | None:
        key = self.key_for(owner, group_id)
        entry = self.entries.get(key)
        return dict(entry) if entry else None

    # -- 写 -------------------------------------------------------------

    def add(
        self,
        owner: str,
        group_id: str = "",
        *,
        mention: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """给一次发言累计好感。

        Returns:
            ``{"ok", "points", "level", "delta", "cooldown_left", "key"}``。
            冷却期内 ``ok=False`` 且 ``delta=0`` —— 原实现是直接 return，
            这里返回原因，调用方能分辨「没加」和「加不了」。
        """
        key = self.key_for(owner, group_id)
        if not key:
            return {"ok": False, "points": 0, "level": 1, "delta": 0, "cooldown_left": 0.0, "key": ""}

        moment = self.clock() if now is None else float(now)
        delta = int(self.on_mention if mention else self.on_message)
        last = self.last_affect.get(key, 0.0)
        elapsed = moment - last
        if elapsed < self.cooldown:
            return {
                "ok": False,
                "points": self.points(owner, group_id),
                "level": self.level(owner, group_id),
                "delta": 0,
                "cooldown_left": round(self.cooldown - elapsed, 3),
                "key": key,
            }

        self.last_affect[key] = moment
        entry = self.entries.setdefault(key, {"points": 0, "updated": 0})
        entry["points"] = int(entry.get("points", 0)) + delta
        entry["updated"] = int(moment)
        return {
            "ok": True,
            "points": entry["points"],
            "level": level_of(entry["points"]),
            "delta": delta,
            "cooldown_left": 0.0,
            "key": key,
        }

    def set_points(self, owner: str, group_id: str, points: int) -> None:
        """直接设定（迁移与测试用）。"""
        key = self.key_for(owner, group_id)
        if not key:
            return
        self.entries[key] = {"points": int(points), "updated": int(self.clock())}

    def reset_cooldown(self, key: str = "") -> None:
        if key:
            self.last_affect.pop(key, None)
        else:
            self.last_affect.clear()

    # -- 迁移 -----------------------------------------------------------

    def migrate_global(self) -> dict[str, int]:
        """scope=global 时把 ``gid:owner`` 的历史数据合并到 ``owner``。

        ``separate_groups`` 里的群保留独立 key（原实现同）。返回
        ``{被合并掉的 key: 合并前点数}`` 供审计。
        """
        if str(self.scope) != SCOPE_GLOBAL:
            return {}
        separate = {str(item) for item in self.separate_groups}
        merged: dict[str, dict[str, int]] = {}
        audit: dict[str, int] = {}
        for key, entry in self.entries.items():
            if ":" not in key:
                # 无冒号的键本身就是全局 key。**必须累加不能覆盖** ——
                # 它可能在 `gid:owner` 之后被遍历到，覆盖会丢掉已合并的点数。
                target = merged.setdefault(key, {"points": 0, "updated": 0})
                target["points"] = int(target.get("points", 0)) + int(entry.get("points", 0) or 0)
                target["updated"] = max(
                    int(target.get("updated", 0)), int(entry.get("updated", 0) or 0)
                )
                continue
            gid, owner = key.rsplit(":", 1)
            if gid in separate:
                merged[key] = dict(entry)
                continue
            audit[key] = int(entry.get("points", 0) or 0)
            target = merged.setdefault(owner, {"points": 0, "updated": 0})
            target["points"] = int(target.get("points", 0)) + int(entry.get("points", 0) or 0)
            target["updated"] = max(int(target.get("updated", 0)), int(entry.get("updated", 0) or 0))
        self.entries = merged
        return audit

    # -- 序列化 ---------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {key: dict(value) for key, value in self.entries.items()}

    @classmethod
    def from_dict(
        cls,
        data: Any,
        *,
        scope: str = SCOPE_GLOBAL,
        separate_groups: Sequence[str] = (),
        clock: Callable[[], float] | None = None,
    ) -> "AffectionLedger":
        ledger = cls(
            scope=scope,
            separate_groups=[str(item) for item in separate_groups],
            clock=clock if clock is not None else time.time,
        )
        if not isinstance(data, Mapping):
            return ledger
        for key, value in data.items():
            if not isinstance(value, Mapping):
                continue
            try:
                points = int(value.get("points", 0) or 0)
            except (TypeError, ValueError):
                points = 0
            try:
                updated = int(value.get("updated", 0) or 0)
            except (TypeError, ValueError):
                updated = 0
            ledger.entries[str(key)] = {"points": points, "updated": updated}
        ledger.migrate_global()
        return ledger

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
        restored = AffectionLedger.from_dict(
            data, scope=self.scope, separate_groups=self.separate_groups, clock=self.clock
        )
        self.entries = restored.entries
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


def render_affection_block(owner: str, group_id: str, points: int) -> str:
    """注入 system prompt 的好感度段落（原插件 `on_llm_request` 里那段）。"""
    level = level_of(points)
    scope_text = "本群" if str(group_id or PRIVATE_GROUP) != PRIVATE_GROUP else "当前对话"
    return (
        f"[用户好感度] 当前用户（主号 {owner}）在{scope_text}的好感度等级 Lv.{level}"
        f"（好感点 {points}）。好感度越高，可以表现得越亲近、越信任。"
    )


def render_affection_text(owner: str, group_id: str, points: int) -> str:
    """`/好感` 的回复文本。"""
    level = level_of(points)
    scope_text = "本群" if str(group_id or PRIVATE_GROUP) != PRIVATE_GROUP else "当前对话"
    return f"❤️ 主号 {owner} 在{scope_text}好感度：Lv.{level}（好感点 {points}）"


def render_binding_text(owner: str, aliases: Sequence[str]) -> str:
    """`/绑定列表` 的文本。"""
    if not aliases:
        return f"主号：{owner}\n你还没有绑定任何小号。用法：/绑定 <小号账号ID>"
    return f"主号：{owner}\n小号：{'、'.join(aliases)}"


def decide_session_merge(
    *, platform: str, uid: str, owner: str, is_private: bool
) -> dict[str, Any]:
    """会话合并判定。

    Returns:
        ``{"merge": bool, "canonical": str, "reason": str}``。

    三条约束（原实现逐条对应）：

    1. 不是小号 → 不合并；
    2. 不是私聊 → 不合并（群里小号发言不该共用别人的私聊会话）；
    3. 平台不支持（``weixin_oc`` / ``qq_official``）→ 不合并，
       但**仍然记 canonical**（好感度照旧按主号累计）。
    """
    if not owner or owner == uid:
        return {"merge": False, "canonical": str(owner or uid), "reason": "not_alias"}
    if not is_private:
        return {"merge": False, "canonical": owner, "reason": "not_private_chat"}
    if not platform_supports_session_merge(platform):
        return {"merge": False, "canonical": owner, "reason": "platform_unsafe"}
    return {"merge": True, "canonical": owner, "reason": "merged"}


def has_mention_bot(
    *, self_id: str, at_ids: Iterable[Any] = (), at_names: Iterable[Any] = ()
) -> bool:
    """消息里是否 @ 了机器人。

    - aiocqhttp：``At.qq`` 是机器人 QQ 号（数字）
    - telegram：``At`` 的 qq/name 是用户名，比较要忽略大小写
    - ``@all`` 也算（原实现同）
    - weixin_oc 私聊没 @ 概念，调用方不传 at 就自然是 False
    """
    target = str(self_id or "").strip()
    for value in at_ids:
        text = str(value or "").strip()
        if text == "all":
            return True
        if text and target and text.lower() == target.lower():
            return True
    for value in at_names:
        text = str(value or "").strip()
        if text and target and text.lower() == target.lower():
            return True
    return False


def is_command_text(text: str) -> bool:
    """是不是指令消息（好感度不按指令累计）—— 原实现看 ``startswith("/")``。"""
    return str(text or "").strip().startswith("/")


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


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="大小号绑定：会话合并 + 好感度按主号累计（纯状态机，无需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS, plugin_api.CAP_HOOKS],
)
class AccountBindPlugin:
    """大小号绑定。"""

    def __init__(self) -> None:
        config = _load_config()
        self.enabled = bool(config.get("enabled", True))
        self.affection_enabled = bool(config.get("affection_enabled", True))
        self.inject_affection = bool(config.get("inject_affection", True))
        self.scope = str(config.get("affection_scope") or SCOPE_GLOBAL)
        self.separate_groups = [str(x) for x in (config.get("affection_separate_groups") or [])]

        data_dir = str(config.get("data_dir") or "").strip()
        self.data_dir = Path(data_dir).expanduser() if data_dir else None
        bindings_path = self.data_dir / "bindings.json" if self.data_dir else None
        affection_path = self.data_dir / "affection.json" if self.data_dir else None
        self.bindings_path = bindings_path
        self.affection_path = affection_path

        self.bindings = BindingTable()
        if bindings_path is not None:
            self.bindings.load(bindings_path)

        self.affection = AffectionLedger(
            scope=self.scope,
            separate_groups=self.separate_groups,
            on_message=int(config.get("affect_on_message", DEFAULT_AFFECT_ON_MESSAGE) or 1),
            on_mention=int(config.get("affect_on_mention", DEFAULT_AFFECT_ON_MENTION) or 2),
        )
        if affection_path is not None:
            self.affection.load(affection_path)

    # -- 内部 -----------------------------------------------------------

    def _persist_bindings(self) -> None:
        if self.bindings_path is not None:
            self.bindings.save(self.bindings_path)

    def _persist_affection(self) -> None:
        if self.affection_path is not None:
            self.affection.save(self.affection_path)

    # -- 钩子：会话合并 -------------------------------------------------

    @hook("on_turn_begin", priority=1000000)
    async def merge_session(self, ctx):
        """小号私聊时把会话归一化到主号。

        `priority=1000000` 是**故意的极端大**：原插件也用 1000000，因为会话
        合并必须发生在一切「按会话读状态」的钩子之前 —— 否则那些钩子先读到
        小号的会话，合并就白做了。

        返回 `Modified(payload={"ident": {...}})`：只改 `session_id`，
        其余身份字段原样透传。
        """
        if not self.enabled:
            return Continue()
        payload = ctx.payload if isinstance(ctx.payload, Mapping) else {}
        ident = payload.get("ident")
        if not isinstance(ident, Mapping):
            return Continue()

        platform = str(ident.get("platform") or "")
        uid = str(ident.get("sender_id") or "")
        if not uid or not platform_supports_binding(platform):
            return Continue()

        owner = self.bindings.canonical(uid)
        if owner == uid:
            return Continue()

        # 「私聊」需要 sender_id == group_id 或 group_id 缺席才算 —— 按协议，
        # group_id 缺席只表示「不知道」，所以这里保守地要求 group_id 缺失或等于自己。
        group_id = ident.get("group_id")
        is_private = group_id is None or str(group_id) == uid
        decision = decide_session_merge(
            platform=platform, uid=uid, owner=owner, is_private=is_private
        )
        if not decision["merge"]:
            return Continue()

        merged = dict(ident)
        merged["session_id"] = decision["canonical"]
        merged["canonical_id"] = decision["canonical"]
        return Modified(payload={"ident": merged})

    # -- 钩子：好感度注入 -----------------------------------------------

    @hook("on_llm_request", priority=-160)
    async def inject_affection_hook(self, ctx):
        """把好感度等级注入 system prompt。

        `priority=-160` 与原插件一致：要比人格注入更早，这样「越亲近」的
        提示不会被后面的人格段覆盖。
        """
        if not (self.enabled and self.affection_enabled and self.inject_affection):
            return Continue()
        payload = ctx.payload if isinstance(ctx.payload, Mapping) else {}
        ident = payload.get("ident")
        if not isinstance(ident, Mapping):
            return Continue()

        uid = str(ident.get("sender_id") or "")
        if not uid:
            return Continue()
        platform = str(ident.get("platform") or "")
        if platform and not platform_supports_binding(platform):
            return Continue()

        owner = self.bindings.canonical(uid)
        group_id = str(ident.get("group_id") or PRIVATE_GROUP)
        points = self.affection.points(owner, group_id)
        if points <= 0:
            return Continue()
        return Modified(
            payload={"system_append": render_affection_block(owner, group_id, points)}
        )

    # -- 工具：绑定 -----------------------------------------------------

    @tool(
        "account_bind_request",
        "主号发起绑定：生成验证码，等小号确认。用户说「把我的小号绑到主号」时用。",
        {
            "type": "object",
            "properties": {
                "owner": {"type": "string", "description": "主号 id"},
                "target": {"type": "string", "description": "要绑的小号 id"},
                "is_admin": {"type": "boolean", "description": "发起人是否管理员（管理员直接绑成功）"},
            },
            "required": ["owner", "target"],
        },
    )
    async def account_bind_request(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        owner = str(args.get("owner") or "").strip()
        target = str(args.get("target") or "").strip()
        if not owner or not target:
            return {"ok": False, "error": "owner 与 target 都不能为空"}
        if owner == target:
            return {"ok": False, "error": "不能绑定自己"}
        if self.bindings.is_alias(owner):
            return {
                "ok": False,
                "error": f"你是主号 {self.bindings.canonical(owner)} 的小号，请用主号执行绑定",
            }

        # 管理员直连：跳过验证码
        if bool(args.get("is_admin")):
            applied = self.bindings.bind(owner, target)
            if not applied["ok"]:
                return {"ok": False, "error": applied["reason"]}
            self._persist_bindings()
            return {
                "ok": True,
                "direct": True,
                "changed": applied["changed"],
                "text": f"✅ 已由管理员直接绑定：{owner} ←→ {target}",
                "bindings": self.bindings.to_dict()["bindings"],
            }

        record = self.bindings.start_pending(owner, target)
        self._persist_bindings()
        return {
            "ok": True,
            "direct": False,
            "code": record.code,
            "expires_in_minutes": int(self.bindings.ttl // 60),
            "text": (
                f"🔐 已发起绑定：主号 {owner} → 小号 {target}\n"
                f"请让 {target} 发送：/绑定确认 {record.code}\n"
                f"（验证码 {int(self.bindings.ttl // 60)} 分钟内有效）"
            ),
        }

    @tool(
        "account_bind_confirm",
        "小号侧确认绑定。可带验证码，也可不带（确认制）。",
        {
            "type": "object",
            "properties": {
                "alias": {"type": "string", "description": "确认者（小号）自己的 id"},
                "code": {"type": "string", "description": "验证码；留空表示确认制"},
            },
            "required": ["alias"],
        },
    )
    async def account_bind_confirm(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        alias = str(args.get("alias") or "").strip()
        if not alias:
            return {"ok": False, "error": "alias 不能为空"}
        result = self.bindings.confirm_pending(alias, str(args.get("code") or ""))
        if not result["ok"]:
            return {"ok": False, "error": result["reason"], "owner": result.get("owner", "")}
        self._persist_bindings()
        return {
            "ok": True,
            "owner": result["owner"],
            "alias": result["alias"],
            "text": f"✅ 绑定成功！{result['owner']} ←→ {result['alias']} 现在共享聊天记录和好感度。",
        }

    @tool(
        "account_bind_direct",
        "管理员直接把两个账号绑在一起，不需要验证码。",
        {
            "type": "object",
            "properties": {
                "owner": {"type": "string"},
                "alias": {"type": "string"},
            },
            "required": ["owner", "alias"],
        },
    )
    async def account_bind_direct(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        owner = str(args.get("owner") or "").strip()
        alias = str(args.get("alias") or "").strip()
        if not owner or not alias:
            return {"ok": False, "error": "owner 与 alias 都不能为空"}
        applied = self.bindings.bind(owner, alias)
        if not applied["ok"]:
            return {"ok": False, "error": applied["reason"]}
        self.bindings.cancel_pending(owner)
        self._persist_bindings()
        return {
            "ok": True,
            "changed": applied["changed"],
            "text": f"✅ 管理员已绑定：主号 {owner} ←→ 小号 {alias}",
            "bindings": self.bindings.to_dict()["bindings"],
        }

    @tool(
        "account_unbind",
        "解除一个小号的绑定。只能主号操作（或管理员）。",
        {
            "type": "object",
            "properties": {
                "owner": {"type": "string", "description": "操作者 id（主号）"},
                "alias": {"type": "string", "description": "要解绑的小号 id"},
                "is_admin": {"type": "boolean"},
            },
            "required": ["owner", "alias"],
        },
    )
    async def account_unbind(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        actor = str(args.get("owner") or "").strip()
        alias = str(args.get("alias") or "").strip()
        if not actor or not alias:
            return {"ok": False, "error": "owner 与 alias 都不能为空"}
        canonical = self.bindings.canonical(actor)
        if canonical != actor and not bool(args.get("is_admin")):
            return {"ok": False, "error": "你是小号，请用主号执行解绑"}
        removed = self.bindings.unbind(canonical, alias)
        if not removed:
            return {"ok": False, "error": f"{alias} 不在 {canonical} 的绑定列表中"}
        self._persist_bindings()
        return {"ok": True, "text": f"✅ 已解绑：{canonical} ←→ {alias}"}

    @tool(
        "account_bind_list",
        "查看某个账号的绑定关系（主号看名下小号，小号看自己的主号）。",
        {
            "type": "object",
            "properties": {"user_id": {"type": "string", "description": "要查的账号 id"}},
            "required": ["user_id"],
        },
    )
    async def account_bind_list(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        uid = str(args.get("user_id") or "").strip()
        if not uid:
            return {"ok": False, "error": "user_id 不能为空"}
        owner = self.bindings.canonical(uid)
        aliases = self.bindings.aliases_of(owner)
        return {
            "ok": True,
            "owner": owner,
            "is_alias": owner != uid,
            "aliases": aliases,
            "text": render_binding_text(owner, aliases),
        }

    @tool(
        "account_canonical",
        "查一个账号归一化后的主号 id。用户问「我的小号算谁的」时用。",
        {
            "type": "object",
            "properties": {"uid": {"type": "string"}},
            "required": ["uid"],
        },
    )
    async def account_canonical(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        uid = str(args.get("uid") or "").strip()
        if not uid:
            return {"ok": False, "error": "uid 不能为空"}
        owner = self.bindings.canonical(uid)
        return {
            "ok": True,
            "uid": uid,
            "canonical": owner,
            "is_alias": owner != uid,
            "aliases": self.bindings.aliases_of(owner),
        }

    # -- 工具：好感度 ---------------------------------------------------

    @tool(
        "account_affection",
        "查某个账号的好感度（自动归一到主号）。用户问「我对你多少好感」时用。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string"},
                "group_id": {"type": "string", "description": "群号；私聊留空"},
            },
            "required": ["user_id"],
        },
    )
    async def account_affection(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        uid = str(args.get("user_id") or "").strip()
        if not uid:
            return {"ok": False, "error": "user_id 不能为空"}
        if not self.affection_enabled:
            return {"ok": False, "error": "好感度功能已关闭"}
        owner = self.bindings.canonical(uid)
        group_id = str(args.get("group_id") or PRIVATE_GROUP)
        points = self.affection.points(owner, group_id)
        if points <= 0:
            scope_text = "本群" if group_id != PRIVATE_GROUP else "当前对话"
            return {
                "ok": True,
                "owner": owner,
                "points": 0,
                "level": 1,
                "text": f"主号 {owner} 在{scope_text}还没有好感度记录",
            }
        return {
            "ok": True,
            "owner": owner,
            "points": points,
            "level": level_of(points),
            "text": render_affection_text(owner, group_id, points),
        }

    @tool(
        "account_add_affection",
        "给一次发言累计好感度（内部用：钩子无法持久化时由调用方驱动）。"
        "同一 key 在冷却期内只记一次。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string"},
                "group_id": {"type": "string"},
                "text": {"type": "string", "description": "本轮消息文本，用于判断是不是指令"},
                "mention_bot": {"type": "boolean", "description": "是否 @ 了机器人"},
                "now": {"type": "number", "description": "可选：当前时间戳"},
            },
            "required": ["user_id"],
        },
    )
    async def account_add_affection(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        uid = str(args.get("user_id") or "").strip()
        if not uid:
            return {"ok": False, "error": "user_id 不能为空"}
        if not self.affection_enabled:
            return {"ok": False, "error": "好感度功能已关闭"}
        if is_command_text(args.get("text")):
            return {"ok": False, "error": "指令消息不计好感度", "skipped": "command"}
        owner = self.bindings.canonical(uid)
        group_id = str(args.get("group_id") or PRIVATE_GROUP)
        now = args.get("now")
        outcome = self.affection.add(
            owner,
            group_id,
            mention=bool(args.get("mention_bot")),
            now=float(now) if now is not None else None,
        )
        if outcome["ok"]:
            self._persist_affection()
        return dict(outcome, owner=owner, group_id=group_id)

    @tool(
        "account_affection_scope",
        "查好感度的统计口径（全局 / 按群 / 哪些群独立）。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def account_affection_scope(self, args: Mapping[str, Any] | None = None):
        return {
            "ok": True,
            "scope": self.scope,
            "separate_groups": list(self.separate_groups),
            "on_message": self.affection.on_message,
            "on_mention": self.affection.on_mention,
            "cooldown_seconds": self.affection.cooldown,
            "points_per_level": POINTS_PER_LEVEL,
            "entries": len(self.affection.entries),
        }

    @tool(
        "account_capabilities",
        "查本插件的能力边界：需要哪些平台动作、哪些平台能合并会话。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def account_capabilities(self, args: Mapping[str, Any] | None = None):
        return {
            "ok": True,
            "required_actions": list(REQUIRED_ACTIONS),
            "supported_platforms": list(SUPPORTED_PLATFORMS),
            "session_merge_platforms": list(SESSION_MERGE_PLATFORMS),
            "owners": self.bindings.owner_count(),
            "aliases": self.bindings.alias_count(),
            "pending": len(self.bindings.pending),
            "note": (
                "纯状态机：绑定、解绑、会话合并判定、好感度累计都不需要平台动作。"
                "会话合并只对 aiocqhttp / telegram 生效（其它平台改 session_id 会把"
                "回复投到错误目标）；weixin_oc / qq_official 只共享好感度。"
            ),
        }


# ---------------------------------------------------------------------------
# 独立函数（给别人的代码直接 import，不经工具层）
# ---------------------------------------------------------------------------


def bind_pair(table: BindingTable, owner: str, alias: str) -> dict[str, Any]:
    """便捷入口：绑一对。等同 ``table.bind(...)``。"""
    return table.bind(owner, alias)
