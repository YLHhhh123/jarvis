"""自攒的聊天历史（``HistoryStore``）。

# 为什么要自己攒，而不是「读平台的历史」

原 AstrBot 的那两个阶段（``group_context`` / ``cross_group_memory``）都**不读历史**：
它们挂在 ``event_message_type(GROUP_MESSAGE)`` 上，来一条群消息就往自己的环形缓冲里
塞一条，请求时再从缓冲里取。也就是说 —— 它们依靠的是「AstrBot 把每条群消息都
回调给插件」这个前提。

Jarvis 的 Python 宿主没有这个前提：钩子只有 4 个时机，``on_turn_begin`` / ``on_turn_end``
一轮各一次，拿不到「别人在群里说的话」。所以这里把「收集」也搬进管线：

    on_turn_begin  → 记住这一轮的用户原话（还没落库）
    on_turn_end    → 把「用户原话 + 最终回复」写成一条历史

这样历史是**自己攒的**：不依赖平台、不依赖内核、重启后从 JSONL 恢复。
代价只有一个，如实写在这里：**只能看到经过本宿主的那部分对话**。别人的群消息
一条都收不到 —— 那是 ``group_id`` / 平台事件通道到位后才能补的（见 README）。

# 存储形状

一行一条 JSON，一个 key 一个文件：

    var/history/<safe-key>-<sha1前8位>.jsonl
    {"rid":"1733900000123-1","ts":1733900000.123,"key":"group:789",
     "role":"user","text":"...","sender_id":"42","group_id":"789",
     "session_id":"qq:42","nick":"小明"}

文件名带 key 的 sha1 前 8 位：``session:qq:1`` 与 ``session_qq_1`` 会 sanitize 成
同一个名字，加哈希才真的唯一。

# 并发

宿主的钩子是同步处理（``host.py`` 的 ``_run_hooks`` 在一个 loop 里串行 await），
所以这里不做锁。**写盘是同步的小 append**，单行几百字节，不引入线程。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

#: 每个 key 在内存里保留多少条（也是读盘时只取尾部多少行）。
DEFAULT_PER_KEY_LIMIT = 300

#: 最多跟踪多少个 key（防止 key 爆炸把内存吃满）。
DEFAULT_MAX_KEYS = 400

_ROLE_USER = "user"
_ROLE_ASSISTANT = "assistant"

_UNSAFE = re.compile(r"[^0-9A-Za-z_.\-]+")


@dataclass(frozen=True)
class Record:
    """一条历史记录。``rid`` 单调递增，用作「消费式注入」的水位线。"""

    rid: str
    ts: float
    key: str
    role: str
    text: str
    sender_id: str = ""
    group_id: str = ""
    session_id: str = ""
    nick: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "rid": self.rid,
            "ts": self.ts,
            "key": self.key,
            "role": self.role,
            "text": self.text,
            "sender_id": self.sender_id,
            "group_id": self.group_id,
            "session_id": self.session_id,
            "nick": self.nick,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "Record | None":
        """坏行返回 None —— 历史里有一行坏掉不该让整条历史不可用。"""
        try:
            return cls(
                rid=str(data["rid"]),
                ts=float(data["ts"]),
                key=str(data["key"]),
                role=str(data["role"]),
                text=str(data["text"]),
                sender_id=str(data.get("sender_id") or ""),
                group_id=str(data.get("group_id") or ""),
                session_id=str(data.get("session_id") or ""),
                nick=str(data.get("nick") or ""),
            )
        except (KeyError, TypeError, ValueError):
            return None


def key_filename(key: str) -> str:
    """``group:789`` → ``group_789-<sha1前8>.jsonl``。"""
    safe = _UNSAFE.sub("_", key).strip("_")[:40] or "key"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
    return f"{safe}-{digest}.jsonl"


class HistoryStore:
    """按 key 分桶的聊天历史。key 由调用方给出（见 ``resolve_scope``）。"""

    def __init__(
        self,
        root: Path | str,
        *,
        per_key_limit: int = DEFAULT_PER_KEY_LIMIT,
        max_keys: int = DEFAULT_MAX_KEYS,
        clock: Callable[[], float] = time.time,
        enabled: bool = True,
    ) -> None:
        self.root = Path(root)
        self.per_key_limit = max(10, int(per_key_limit))
        self.max_keys = max(4, int(max_keys))
        self._clock = clock
        self.enabled = bool(enabled)

        self._by_key: dict[str, deque[Record]] = {}
        self._by_user: dict[str, deque[Record]] = {}
        self._seq = 0
        self._writes = 0
        self._load_errors: list[str] = []
        self._loaded = False

    # -- 生命周期 --------------------------------------------------------

    def load(self) -> "HistoryStore":
        """从磁盘恢复。目录不存在就直接当空历史（不是错误）。"""
        self._loaded = True
        self._by_key.clear()
        self._by_user.clear()
        self._seq = 0
        if not self.enabled or not self.root.is_dir():
            return self
        files = sorted(self.root.glob("*.jsonl"))
        # 只读最近的 max_keys 个文件：key 太多时老 key 价值低于启动成本。
        for path in files[-self.max_keys :]:
            try:
                raw = path.read_bytes()
            except OSError as exc:  # pragma: no cover - 权限问题
                self._load_errors.append(f"{path.name}: {exc}")
                continue
            lines = raw.decode("utf-8", "replace").splitlines()
            for line in lines[-self.per_key_limit :]:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = Record.from_json(json.loads(line))
                except ValueError:
                    continue
                if record is not None:
                    self._remember(record, persist=False)
        return self

    def close(self) -> None:
        self._loaded = False

    # -- 写 --------------------------------------------------------------

    def append(
        self,
        *,
        key: str,
        role: str,
        text: str,
        sender_id: str = "",
        group_id: str = "",
        session_id: str = "",
        nick: str = "",
        ts: float | None = None,
        persist: bool = True,
    ) -> Record | None:
        """追加一条。``text`` 为空（或只有空白）时不写，返回 None。

        空文本不落库：一轮被静默的对话 ``reply`` 就是空串，记下来只会让
        ``group_context`` 注入一堆空行。
        """
        body = (text or "").strip()
        if not body or not key or not role:
            return None
        stamp = float(self._clock() if ts is None else ts)
        self._seq += 1
        record = Record(
            rid=f"{int(stamp * 1000)}-{self._seq}",
            ts=stamp,
            key=str(key),
            role=str(role),
            text=body,
            sender_id=str(sender_id or ""),
            group_id=str(group_id or ""),
            session_id=str(session_id or ""),
            nick=str(nick or ""),
        )
        self._remember(record, persist=False)
        if persist and self.enabled:
            self._write_line(record)
        return record

    def _remember(self, record: Record, *, persist: bool) -> None:
        bucket = self._by_key.get(record.key)
        if bucket is None:
            if len(self._by_key) >= self.max_keys:
                # 淘汰最久没更新的 key（deque 尾部是最新的，取头部 ts 最小者）
                oldest = min(self._by_key, key=lambda k: self._by_key[k][-1].ts)
                self._by_key.pop(oldest, None)
            bucket = deque(maxlen=self.per_key_limit)
            self._by_key[record.key] = bucket
        bucket.append(record)

        if record.sender_id:
            user_bucket = self._by_user.get(record.sender_id)
            if user_bucket is None:
                if len(self._by_user) >= self.max_keys:
                    oldest_u = min(self._by_user, key=lambda k: self._by_user[k][-1].ts)
                    self._by_user.pop(oldest_u, None)
                user_bucket = deque(maxlen=self.per_key_limit)
                self._by_user[record.sender_id] = user_bucket
            user_bucket.append(record)

        # rid 里的序号部分要接着最大的往下走，否则重启后可能撞号。
        try:
            seq = int(record.rid.rsplit("-", 1)[-1])
        except (ValueError, IndexError):
            seq = 0
        self._seq = max(self._seq, seq)

    def _write_line(self, record: Record) -> None:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(record.to_json(), ensure_ascii=False) + "\n"
            with open(self.root / key_filename(record.key), "ab") as handle:
                handle.write(payload.encode("utf-8"))
            self._writes += 1
        except OSError as exc:  # pragma: no cover - 磁盘满/权限
            self._load_errors.append(f"写入失败: {exc}")

    # -- 读 --------------------------------------------------------------

    def keys(self) -> list[str]:
        return sorted(self._by_key)

    def is_empty(self) -> bool:
        return not any(self._by_key.values())

    def recent(
        self,
        key: str,
        limit: int = 0,
        *,
        roles: Sequence[str] | None = None,
        exclude_sender: str | None = None,
        after_rid: str | None = None,
    ) -> list[Record]:
        """取某个 key 的记录，**旧 → 新**。

        ``limit<=0`` 表示不限（仍受 ``per_key_limit`` 约束）。
        ``after_rid`` 用于消费式注入的水位线：只返回 rid 大于它的记录。
        """
        bucket = self._by_key.get(key)
        if not bucket:
            return []
        items: Iterable[Record] = bucket
        if roles:
            allowed = set(roles)
            items = [r for r in items if r.role in allowed]
        else:
            items = list(items)
        if exclude_sender:
            items = [r for r in items if r.sender_id != exclude_sender]
        if after_rid:
            pivot = _rid_sort_key(after_rid)
            items = [r for r in items if _rid_sort_key(r.rid) > pivot]
        items = list(items)
        if limit and limit > 0:
            items = items[-limit:]
        return items

    def by_user(self, user_id: str, limit: int = 0, *, exclude_key: str | None = None) -> list[Record]:
        """某个用户在所有 key 下的记录（跨群记忆用），旧 → 新。"""
        bucket = self._by_user.get(str(user_id))
        if not bucket:
            return []
        items = list(bucket)
        if exclude_key:
            items = [r for r in items if r.key != exclude_key]
        if limit and limit > 0:
            items = items[-limit:]
        return items

    def last_rid(self, key: str) -> str:
        bucket = self._by_key.get(key)
        return bucket[-1].rid if bucket else ""

    def stats(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "root": str(self.root),
            "keys": len(self._by_key),
            "records": sum(len(b) for b in self._by_key.values()),
            "users": len(self._by_user),
            "writes": self._writes,
            "loaded": self._loaded,
            "errors": list(self._load_errors[-5:]),
        }


def _rid_sort_key(rid: str) -> tuple[int, int]:
    """``"1733900000123-7"`` → ``(1733900000123, 7)``，坏格式排最前。"""
    head, _, tail = str(rid).partition("-")
    try:
        return (int(head), int(tail or 0))
    except ValueError:
        return (0, 0)
