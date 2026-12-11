"""account-link —— 验证码把 TG 号与 QQ 号认成同一人，并同步管理员权限。

移植自 ``astrbot_plugin_account_link`` v1.0.0。

# 原插件解决什么问题

QQ 与 TG 是两套独立身份，同一个人在 TG 上没有任何 QQ 侧的权限。
本插件用「验证码」把两个平台的账号认成同一人，并把**有权限那一侧**的管理员
身份同步到**没有权限那一侧**：

    1. 在 QQ 私聊发 /绑定码  → 得到 6 位码（10 分钟有效）
    2. 在 TG 私聊发 /绑定 123456 → 绑定成功，TG 号立刻获得同样的管理员权限
    3. /解绑 → 解除绑定，同时把同步过去的权限收回来

# AstrBot 的什么机制迫使它那样实现

1. **身份键只能是 ``platform:sender_id``。** AstrBot 的 ``event`` 是唯一知道
   「我是谁、在哪个平台」的东西，所以原实现到处 ``_umo(event)``；
   两个平台之间没有公共的用户表可查。
2. **配置写回要 ``cfg.save_config()``，权限分级却存在 ``sp`` 全局键里。**
   AstrBot 的管理员分两套：``cmd_config.json`` 的 ``admins_id``（全局管理员）
   和 ``builtin_commands_extension.tier_ids`` 的
   ``top_admin_ids / mid_admin_ids / normal_admin_ids``（分级超管）。
   两套都要写，且**写第二个要先读全量再写回**（sp 是键值不是文档）——
   所以原实现里 `_grant_like` 有一段「读出来、逐个 level 追加、有改动才写回」。
3. **验证码存内存/跨重启要落盘。** 原实现用 ``sp.global_put`` 存
   ``account_link.codes``，并在生成时顺手清理过期项。
4. **回收权限是"盲删"**：解绑时它直接把 ``dst_id`` 从 admins_id 与
   tier_ids 里删掉，**不检查这个 id 是不是本来就在里面**。这是个真实缺陷
   （见下文），移植时按"保留意图 + 修掉明显错误"处理。

# 在 Jarvis 里换成什么做法

- **纯逻辑全部完整实现，并且是可注入存储的**：
  ``CodeStore``（``secrets`` 生成、TTL、单次使用、过期清理）、
  ``PairStore``（双向对称、幂等）、``AdminDirectory``（admins_id +
  三级 tier_ids 的增删，含 ``grant`` 的"只加本来属于 src 的等级"与
  ``revoke`` 的**只回收真的由本插件授予的**）。
  存储实现是 ``JsonFileStore`` —— 标准库 JSON 落盘，原子写。
- **平台侧只剩一件事**：知道「当前是谁」（``session.context``）。
  这一件在当前宿主里没有 → 整插件标 **partial**，但除它之外全绿。
- **修掉原实现的两个缺陷**：
  1. ``revoke`` 以前盲删 dst_id，会误删一个本来就在 admins_id 里的账号。
     现在 ``grant`` 会记下"我授予了什么"（``grants``），``revoke`` 只回收
     记录在案的那部分。
  2. 验证码以前用 ``random``（非密码学安全）。现在 ``secrets.randbelow``。
     6 位纯数字只有 100 万种，安全性主要靠 TTL + 单次使用 + 同平台拒绑，
     这一点在 README 里写明，不吹。

# 缺什么（partial）

``session.context`` —— 拿不到「当前平台 + 发送者 id」就没法发起绑定。
缺它时工具抛 ``PlatformCapabilityMissing``；而验证码校验、绑定表读写、
权限同步这些**不需要平台**的能力可以通过传 ``platform`` / ``user_id``
参数直接使用（也就是能被内核/其它插件调用）。
"""

from __future__ import annotations

import json
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, MutableMapping, Sequence

import platform_api
import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "account-link"
VERSION = "1.0.0"

REQUIRED_ACTIONS: tuple[str, ...] = ("session.context",)

#: 验证码有效期（秒），与原实现一致
CODE_TTL = 600

#: 验证码位数
CODE_DIGITS = 6

#: 分级超管的三个等级键，顺序即"从高到低"
TIER_KEYS: tuple[str, ...] = ("top_admin_ids", "mid_admin_ids", "normal_admin_ids")

#: 全局管理员键
ADMINS_KEY = "admins_id"


# ---------------------------------------------------------------------------
# 身份键
# ---------------------------------------------------------------------------


def identity_key(platform: str, user_id: str | int) -> str:
    """``platform:user_id`` —— 与原实现的 ``_umo`` 同构。"""
    return f"{str(platform or '').strip()}:{str(user_id).strip()}"


def split_key(key: str) -> tuple[str, str]:
    """拆回 ``(platform, user_id)``。没有冒号时平台为空。"""
    text = str(key or "")
    if ":" not in text:
        return "", text
    platform, _, user_id = text.partition(":")
    return platform, user_id


def id_of(key: str) -> str:
    """只要 id 部分。AstrBot 侧的 admins_id / tier_ids 存的都是裸 id。"""
    return split_key(key)[1]


def same_platform(a: str, b: str) -> bool:
    return split_key(a)[0] == split_key(b)[0]


# ---------------------------------------------------------------------------
# 验证码
# ---------------------------------------------------------------------------


def generate_code(digits: int = CODE_DIGITS, *, rng: Callable[[int], int] | None = None) -> str:
    """生成 ``digits`` 位纯数字验证码。

    用 ``secrets``（``random`` 是可预测的 PRNG，原实现用了它）。
    ``rng`` 给测试注入确定性来源。
    """
    if digits <= 0:
        raise ValueError("digits 必须为正")
    pick = rng if rng is not None else (lambda upper: secrets.randbelow(upper))
    value = 0
    for _ in range(digits):
        value = value * 10 + pick(10)
    return f"{value:0{digits}d}"


@dataclass
class CodeEntry:
    """一条验证码记录。"""

    code: str
    source: str
    issued_at: float

    def age(self, now: float) -> float:
        return now - self.issued_at

    def expired(self, now: float, ttl: float = CODE_TTL) -> bool:
        return self.age(now) >= ttl

    def as_dict(self) -> dict[str, Any]:
        return {"from": self.source, "ts": self.issued_at}


class CodeStore:
    """验证码存储。内存 + 可选落盘，注入时钟。

    三件事都在这里：生成时清过期、校验时判 TTL、成功后删除（单次使用）。
    """

    def __init__(
        self,
        *,
        ttl: float = CODE_TTL,
        clock: Callable[[], float] | None = None,
        digits: int = CODE_DIGITS,
        rng: Callable[[int], int] | None = None,
        max_attempts: int = 5,
    ) -> None:
        self.ttl = float(ttl)
        self._clock = clock if clock is not None else time.time
        self.digits = int(digits)
        self._rng = rng
        self.max_attempts = int(max_attempts)
        #: code -> CodeEntry
        self._codes: dict[str, CodeEntry] = {}
        #: source -> 连续失败次数（防爆破：6 位码只有 100 万种）
        self._failures: dict[str, int] = {}

    # -- 基本操作 --------------------------------------------------------
    def purge(self, now: float | None = None) -> list[str]:
        """清掉过期项，返回被清掉的码。"""
        at = self._clock() if now is None else now
        dead = [code for code, entry in self._codes.items() if entry.expired(at, self.ttl)]
        for code in dead:
            self._codes.pop(code, None)
        return dead

    def issue(self, source: str) -> tuple[str, CodeEntry]:
        """给 ``source`` 签发一个新码。

        同一个 source 重新签发时，**旧码作废**（否则一个用户手里会同时有
        多张有效票，谁先说出去谁赢）。
        """
        self.purge()
        for code in [c for c, e in self._codes.items() if e.source == source]:
            self._codes.pop(code, None)
        code = generate_code(self.digits, rng=self._rng)
        while code in self._codes:  # 极小概率撞号，重抽
            code = generate_code(self.digits, rng=self._rng)
        entry = CodeEntry(code=code, source=source, issued_at=self._clock())
        self._codes[code] = entry
        return code, entry

    def lookup(self, code: str) -> CodeEntry | None:
        """按码查记录（不消费），过期即视为不存在并顺手清掉。"""
        entry = self._codes.get(str(code or "").strip())
        if entry is None:
            return None
        if entry.expired(self._clock(), self.ttl):
            self._codes.pop(entry.code, None)
            return None
        return entry

    def consume(self, code: str) -> CodeEntry | None:
        """取出并删除（单次使用）。"""
        entry = self.lookup(code)
        if entry is not None:
            self._codes.pop(entry.code, None)
        return entry

    def drop(self, code: str) -> None:
        self._codes.pop(str(code or "").strip(), None)

    def clear(self) -> None:
        self._codes.clear()
        self._failures.clear()

    # -- 爆破防护 --------------------------------------------------------
    def note_failure(self, source: str) -> int:
        """记一次失败，返回累计次数。"""
        key = str(source or "")
        self._failures[key] = self._failures.get(key, 0) + 1
        return self._failures[key]

    def note_success(self, source: str) -> None:
        self._failures.pop(str(source or ""), None)

    def blocked(self, source: str) -> bool:
        """失败次数到顶就拒绝继续试。"""
        return self._failures.get(str(source or ""), 0) >= self.max_attempts

    # -- 序列化 ----------------------------------------------------------
    def dump(self, now: float | None = None) -> dict[str, dict[str, Any]]:
        self.purge(now)
        return {code: entry.as_dict() for code, entry in self._codes.items()}

    def load(self, raw: Mapping[str, Any] | None, now: float | None = None) -> None:
        self._codes.clear()
        at = self._clock() if now is None else now
        for code, item in (raw or {}).items():
            if not isinstance(item, Mapping):
                continue
            source = str(item.get("from") or "")
            try:
                ts = float(item.get("ts") or 0)
            except (TypeError, ValueError):
                continue
            entry = CodeEntry(code=str(code), source=source, issued_at=ts)
            if entry.expired(at, self.ttl):
                continue
            self._codes[entry.code] = entry

    def __len__(self) -> int:
        return len(self._codes)


# ---------------------------------------------------------------------------
# 绑定关系
# ---------------------------------------------------------------------------


@dataclass
class PairStore:
    """``key -> 对面 key`` 的对称映射。

    两个方向都写（原实现也是），这样「我的绑定」不必反查。
    """

    pairs: dict[str, str] = field(default_factory=dict)

    def get(self, key: str) -> str | None:
        return self.pairs.get(str(key))

    def link(self, a: str, b: str) -> None:
        """建立双向绑定。任一侧已有旧绑定会先被拆掉（避免三角关系）。"""
        if not a or not b or a == b:
            raise ValueError("绑定双方必须是非空且不同的身份")
        for key in (a, b):
            other = self.pairs.get(key)
            if other and other not in (a, b):
                self.pairs.pop(other, None)
        self.pairs[a] = b
        self.pairs[b] = a

    def unlink(self, key: str) -> str | None:
        """拆掉 ``key`` 的绑定，返回被拆掉的对面 key（没有则 None）。"""
        other = self.pairs.pop(str(key), None)
        if other:
            self.pairs.pop(other, None)
        return other

    def dump(self) -> dict[str, str]:
        return dict(self.pairs)

    def load(self, raw: Mapping[str, Any] | None) -> None:
        self.pairs = {str(k): str(v) for k, v in (raw or {}).items() if isinstance(v, str)}

    def __len__(self) -> int:
        return len(self.pairs)


# ---------------------------------------------------------------------------
# 管理员目录（纯逻辑核心）
# ---------------------------------------------------------------------------


@dataclass
class AdminDirectory:
    """``admins_id`` + 三级 ``tier_ids`` 的增删。

    这是本插件**唯一有真正业务价值**的部分：把「谁在 QQ 是超管」这件事
    搬到 TG 那边的权限表里。原实现它写在两个互不相干的地方
    （``cmd_config.json`` 与 ``sp`` 键），这里统一成一个可序列化的结构：

        {
          "admins_id": ["123", ...],
          "tier_ids": {"top_admin_ids": [], "mid_admin_ids": [], "normal_admin_ids": []}
        }

    ``grants`` 记录「本插件授予过什么」，使得 ``revoke`` 只回收自己授的 ——
    原实现盲删 dst_id，会把一个本来就合法的管理员误删。
    """

    admins_id: list[str] = field(default_factory=list)
    tier_ids: dict[str, list[str]] = field(default_factory=lambda: {k: [] for k in TIER_KEYS})
    #: src_id -> {"admins": bool, "tiers": [level_key, ...]}
    grants: dict[str, dict[str, Any]] = field(default_factory=dict)

    # -- 序列化 ----------------------------------------------------------
    def as_dict(self) -> dict[str, Any]:
        return {
            "admins_id": list(self.admins_id),
            "tier_ids": {k: list(v) for k, v in self.tier_ids.items()},
            "grants": {k: {"admins": bool(v.get("admins")), "tiers": list(v.get("tiers") or [])}
                       for k, v in self.grants.items()},
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> "AdminDirectory":
        data = raw if isinstance(raw, Mapping) else {}

        def _ids(value: Any) -> list[str]:
            """只接受 list/tuple。字符串会被逐字符迭代成一个假用户表 —— 必须先挡掉。"""
            if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
                return []
            return [str(x) for x in value if str(x)]

        tiers_raw = data.get("tier_ids") if isinstance(data.get("tier_ids"), Mapping) else {}
        tiers = {key: _ids(tiers_raw.get(key)) for key in TIER_KEYS}
        grants_raw = data.get("grants") if isinstance(data.get("grants"), Mapping) else {}
        grants: dict[str, dict[str, Any]] = {}
        for key, value in grants_raw.items():
            if not isinstance(value, Mapping):
                continue
            grants[str(key)] = {
                "admins": bool(value.get("admins")),
                "tiers": [str(t) for t in (value.get("tiers") or []) if str(t)],
            }
        return cls(admins_id=_ids(data.get(ADMINS_KEY)), tier_ids=tiers, grants=grants)

    # -- 查询 ------------------------------------------------------------
    def is_admin(self, user_id: str) -> bool:
        return str(user_id) in self.admins_id

    def levels_of(self, user_id: str) -> list[str]:
        """该用户在三级里各占哪些等级（保持 TIER_KEYS 顺序）。"""
        uid = str(user_id)
        return [key for key in TIER_KEYS if uid in self.tier_ids.get(key, [])]

    def highest_tier(self, user_id: str) -> int:
        """最高的等级序号：0=无，1=顶层，2=中级，3=普通。无任何等级返回 99。

        这个数字只用于展示与调试；权限判定请不要用它。
        """
        levels = self.levels_of(user_id)
        if not levels:
            return 99
        return TIER_KEYS.index(levels[0]) + 1

    # -- 写 --------------------------------------------------------------
    def _add(self, bucket: list[str], value: str) -> bool:
        if value in bucket:
            return False
        bucket.append(value)
        return True

    def grant(self, src_key: str, dst_key: str) -> list[str]:
        """把 ``src`` 的管理员身份同步给 ``dst``。返回动作描述（空 = 无需同步）。

        「同步什么」由 src 自己决定：src 在 admins_id 里才同步 admins；
        src 在哪几级 tier 里就只同步那几级。**绝不凭空给顶级权限。**
        """
        src_id = id_of(src_key)
        dst_id = id_of(dst_key)
        if not src_id or not dst_id:
            raise ValueError("grant 需要两个有效身份")
        if src_id == dst_id:
            return []

        acts: list[str] = []
        record = self.grants.setdefault(dst_id, {"admins": False, "tiers": []})

        if self.is_admin(src_id) and self._add(self.admins_id, dst_id):
            record["admins"] = True
            acts.append(f"已加入全局管理员 admins_id: {dst_id}")

        for level in self.levels_of(src_id):
            bucket = self.tier_ids.setdefault(level, [])
            if self._add(bucket, dst_id):
                if level not in record["tiers"]:
                    record["tiers"].append(level)
                acts.append(f"已加入 {level}: {dst_id}")

        if not record["admins"] and not record["tiers"]:
            self.grants.pop(dst_id, None)
        return acts

    def revoke(self, dst_key: str) -> list[str]:
        """回收**本插件曾授予**的权限。没授过就什么都不做。

        这是与原实现的差别所在：原实现无论有没有授过都硬删，
        于是「一个本来就在 admins_id 里的人解绑，会被顺手降权」。
        """
        dst_id = id_of(dst_key)
        if not dst_id:
            return []
        record = self.grants.pop(dst_id, None)
        if not record:
            return []

        acts: list[str] = []
        if record.get("admins") and dst_id in self.admins_id:
            self.admins_id = [x for x in self.admins_id if x != dst_id]
            acts.append(f"已从 admins_id 移除: {dst_id}")
        removed_levels: list[str] = []
        for level in record.get("tiers") or []:
            bucket = self.tier_ids.get(level) or []
            if dst_id in bucket:
                self.tier_ids[level] = [x for x in bucket if x != dst_id]
                removed_levels.append(level)
        if removed_levels:
            acts.append("已从 tier_ids 移除: " + ", ".join(removed_levels))
        return acts


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------


class JsonFileStore:
    """一个 JSON 文件放全部状态：codes / pairs / admins / grants。

    用 ``read_bytes`` / ``write_bytes``（不依赖平台默认编码），写的时候先写
    临时文件再 ``os.replace``，避免半个文件。
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, Any]:
        try:
            raw = self.path.read_bytes()
        except OSError:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            # 坏文件不该让插件加载失败；如实返回空表，下一次写会覆盖它。
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, data: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(dict(data), ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_bytes(payload)
        os.replace(tmp, self.path)


def default_store_path() -> Path:
    """默认落盘位置：``$JARVIS_PLUGIN_DATA`` 或插件目录下的 ``data/``。"""
    base = os.environ.get("JARVIS_PLUGIN_DATA")
    root = Path(base) if base else Path(__file__).resolve().parent / "data"
    return root / "account_link.json"


# ---------------------------------------------------------------------------
# 服务层：把 store 的四个部分串起来
# ---------------------------------------------------------------------------


class LinkService:
    """绑定服务的完整业务层。**不依赖任何平台**，只吃 identity key。"""

    def __init__(
        self,
        store: JsonFileStore | None = None,
        *,
        clock: Callable[[], float] | None = None,
        ttl: float = CODE_TTL,
        rng: Callable[[int], int] | None = None,
    ) -> None:
        self.store = store if store is not None else JsonFileStore(default_store_path())
        self.codes = CodeStore(ttl=ttl, clock=clock or time.time, rng=rng)
        self.pairs = PairStore()
        self.admins = AdminDirectory()
        self.load()

    # -- 持久化 ----------------------------------------------------------
    def load(self) -> None:
        data = self.store.load()
        self.codes.load(data.get("codes") if isinstance(data.get("codes"), Mapping) else None)
        self.pairs.load(data.get("pairs") if isinstance(data.get("pairs"), Mapping) else None)
        self.admins = AdminDirectory.from_dict(data.get("admins") if isinstance(data.get("admins"), Mapping) else None)

    def save(self) -> None:
        self.store.save(
            {
                "codes": self.codes.dump(),
                "pairs": self.pairs.dump(),
                "admins": self.admins.as_dict(),
            }
        )

    # -- 绑定码 ----------------------------------------------------------
    def issue_code(self, source_key: str) -> dict[str, Any]:
        if not source_key or ":" not in source_key:
            raise ValueError("签发验证码需要 platform:user_id 形式的身份")
        code, entry = self.codes.issue(source_key)
        self.save()
        return {
            "ok": True,
            "code": code,
            "source": source_key,
            "ttl_seconds": int(self.codes.ttl),
            "message": (
                f"验证码：{code}\n"
                f"请到**另一个平台**的私聊里输入这个验证码完成绑定。\n"
                f"（{int(self.codes.ttl // 60)} 分钟内有效，本码来自 {source_key}）"
            ),
        }

    def redeem(self, code: str, target_key: str) -> dict[str, Any]:
        """用验证码把 ``target_key`` 与签发方绑定，并同步权限。"""
        code = str(code or "").strip()
        if not code:
            return {"ok": False, "error": "用法：/绑定 <验证码>（先在另一平台发 /绑定码 获取）"}
        if not target_key or ":" not in target_key:
            raise ValueError("兑换验证码需要 platform:user_id 形式的身份")
        if self.codes.blocked(target_key):
            return {
                "ok": False,
                "error": f"验证码错误次数过多（{self.codes.max_attempts} 次），请重新生成。",
            }

        entry = self.codes.lookup(code)
        if entry is None:
            attempts = self.codes.note_failure(target_key)
            self.save()
            return {
                "ok": False,
                "error": "验证码无效或已过期，请重新生成。",
                "attempts": attempts,
            }
        if entry.source == target_key:
            return {"ok": False, "error": "不能与自己绑定。请到另一个平台的私聊里输入该验证码。"}
        if same_platform(entry.source, target_key):
            return {"ok": False, "error": "两个身份来自同一平台，无需绑定。"}

        src_key = entry.source
        self.codes.consume(code)
        self.codes.note_success(target_key)
        self.pairs.link(src_key, target_key)
        acts = self.admins.grant(src_key, target_key)
        self.save()
        return {
            "ok": True,
            "source": src_key,
            "target": target_key,
            "permission_actions": acts,
            "message": (
                f"✅ 绑定成功：\n  {target_key}\n  ↔ {src_key}"
                + (
                    "\n\n已同步管理员权限：\n  - " + "\n  - ".join(acts)
                    if acts
                    else "\n\n（源账号不是管理员，未同步权限）"
                )
            ),
        }

    def my_binding(self, key: str) -> dict[str, Any]:
        other = self.pairs.get(key)
        if other:
            return {
                "ok": True,
                "identity": key,
                "bound": other,
                "message": f"当前身份：{key}\n已绑定：{other}",
            }
        return {
            "ok": True,
            "identity": key,
            "bound": "",
            "message": f"当前身份：{key}\n尚未绑定其它平台账号。",
        }

    def unbind(self, key: str) -> dict[str, Any]:
        other = self.pairs.unlink(key)
        if not other:
            return {"ok": False, "error": "当前没有绑定。"}
        acts = self.admins.revoke(key)
        self.save()
        return {
            "ok": True,
            "identity": key,
            "was_bound": other,
            "permission_actions": acts,
            "message": f"已解绑：{key} ↔ {other}"
            + ("\n" + "\n".join(f"  - {a}" for a in acts) if acts else ""),
        }


# ---------------------------------------------------------------------------
# 进程级服务（懒建，测试可注入自己的）
# ---------------------------------------------------------------------------


_SERVICE: LinkService | None = None


def service() -> LinkService:
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = LinkService()
    return _SERVICE


def set_service(svc: LinkService | None) -> LinkService | None:
    """替换进程级服务，返回旧的（测试用）。"""
    global _SERVICE
    previous = _SERVICE
    _SERVICE = svc
    return previous


async def current_identity(platform: str = "", user_id: str = "") -> str:
    """取当前身份键。显式给了 platform/user_id 就不问平台。"""
    if platform and user_id:
        return identity_key(platform, user_id)
    if user_id and not platform:
        return identity_key(platform, user_id)
    ctx = await platform_api.call("session.context", plugin_id=PLUGIN_ID)
    if not isinstance(ctx, Mapping):
        raise TypeError("session.context 必须返回 mapping")
    got_platform = str(ctx.get("platform") or "")
    got_user = str(ctx.get("sender_id") or ctx.get("user_id") or "")
    if not got_user:
        raise platform_api.PlatformCapabilityMissing(
            "session.context",
            params=("platform", "sender_id"),
            plugin_id=PLUGIN_ID,
            detail="会话上下文里没有 platform / sender_id，无法确定「我是谁」",
        )
    return identity_key(got_platform, got_user)


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="跨平台账号绑定：验证码把 TG 号与 QQ 号认成同一人并同步管理员权限"
    "（验证码/绑定表/权限同步 complete，取当前身份需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class AccountLinkPlugin:
    """TG ↔ QQ 绑定与权限同步。"""

    def __init__(self) -> None:
        self._service: LinkService | None = None

    @property
    def svc(self) -> LinkService:
        """优先用注入的服务；否则用进程级单例（懒建，避免 import 期落盘）。"""
        return self._service if self._service is not None else service()

    # ------------------------------------------------------------ 工具
    @tool(
        "account_link_issue_code",
        "生成一个 6 位绑定验证码（10 分钟内有效，单次使用），用于把当前平台的账号与另一个平台绑定。"
        "用户说「我要绑定 / 给我个绑定码 / 把 TG 和 QQ 对上」时用它。",
        {
            "type": "object",
            "properties": {
                "platform": {"type": "string", "description": "可选：平台名，缺省取会话上下文"},
                "user_id": {"type": "string", "description": "可选：平台内用户 id，缺省取会话上下文"},
            },
        },
    )
    async def issue_code(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        key = await current_identity(str(args.get("platform") or ""), str(args.get("user_id") or ""))
        return self.svc.issue_code(key)

    @tool(
        "account_link_redeem",
        "用另一个平台生成的验证码完成跨平台绑定；若源账号是管理员，会把管理员权限同步过来。"
        "用户说「绑定码是 123456 / 输入验证码」时用它。",
        {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "6 位验证码"},
                "platform": {"type": "string", "description": "可选：当前平台名"},
                "user_id": {"type": "string", "description": "可选：当前平台用户 id"},
            },
            "required": ["code"],
        },
    )
    async def redeem(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        key = await current_identity(str(args.get("platform") or ""), str(args.get("user_id") or ""))
        return self.svc.redeem(str(args.get("code") or ""), key)

    @tool(
        "account_link_my_binding",
        "查当前身份绑定了哪个平台的哪个账号。用户问「我绑了谁 / 我的绑定状态」时用它。",
        {
            "type": "object",
            "properties": {
                "platform": {"type": "string"},
                "user_id": {"type": "string"},
            },
        },
    )
    async def my_binding(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        key = await current_identity(str(args.get("platform") or ""), str(args.get("user_id") or ""))
        return self.svc.my_binding(key)

    @tool(
        "account_link_unbind",
        "解除跨平台绑定，并回收此前同步过去的管理员权限（只回收本插件授过的）。"
        "用户说「解绑 / 取消绑定」时用它。",
        {
            "type": "object",
            "properties": {
                "platform": {"type": "string"},
                "user_id": {"type": "string"},
            },
        },
    )
    async def unbind(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        key = await current_identity(str(args.get("platform") or ""), str(args.get("user_id") or ""))
        return self.svc.unbind(key)

    @tool(
        "account_link_permissions",
        "查一个用户当前的权限画像：是否全局管理员、占哪些分级超管等级、本插件给他授过什么。"
        "排查「权限怎么没同步过来」时用它。",
        {
            "type": "object",
            "properties": {"user_id": {"type": "string", "description": "平台内用户 id（裸 id）"}},
            "required": ["user_id"],
        },
    )
    async def permissions(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        uid = str(args.get("user_id") or "").strip()
        if not uid:
            return {"ok": False, "error": "需要 user_id"}
        admins = self.svc.admins
        return {
            "ok": True,
            "user_id": uid,
            "is_admin": admins.is_admin(uid),
            "tiers": admins.levels_of(uid),
            "granted_by_this_plugin": admins.grants.get(uid, {}),
        }

    @tool(
        "account_link_capabilities",
        "查账号绑定需要的平台动作与当前缺哪些。用户问「绑定能不能用」时用它。",
        {"type": "object", "properties": {}},
    )
    async def capabilities(self, args: Mapping[str, Any] | None = None):
        missing = platform_api.missing_actions(REQUIRED_ACTIONS)
        return {
            "plugin": PLUGIN_ID,
            "status": "partial" if missing else "complete",
            "complete_parts": [
                "验证码生成/校验（secrets + TTL + 单次使用 + 失败计数）",
                "绑定关系存储（双向对称，JSON 落盘）",
                "管理员权限同步（admins_id + 三级 tier_ids，只回收自己授的）",
            ],
            "required_actions": platform_api.describe_actions(REQUIRED_ACTIONS),
            "missing_actions": missing,
        }
