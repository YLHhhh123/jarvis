"""结果缓存：TTL + LRU，纯内存，零依赖。

# 原插件的缓存怎么做的

三处：

1. ``Debouncer`` —— 会话级 **防抖**（同一 link / resource_id 在 N 秒内只处理一次）；
2. ``HybridCache``（phigros）—— LRU + 磁盘两级；
3. ``LimitedSizeDict``（parser 的工具类）—— 有界字典，但没有 TTL。

这里把「防抖」与「缓存」分开，因为它们的失效语义不同：

- **防抖**（``Debouncer``）只看时间窗口，值不重要；命中就**跳过整轮**。
- **缓存**（``ResultCache``）存的是结果，过期要重算；命中就**直接返回**。

两者都在同一个 ``ParseContext`` 上，共享一个可注入的时钟（测试要能拨表）。
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Generic, Iterable, TypeVar

T = TypeVar("T")

#: 缺省 TTL（秒）。原插件 ``cache_clean_interval`` 与 phigros 的 ``lru_ttl`` 都在这个量级。
DEFAULT_TTL = 300.0


@dataclass(slots=True)
class _Slot(Generic[T]):
    value: T
    expires_at: float


class TTLCache(Generic[T]):
    """带上限与 TTL 的缓存。

    ``put`` 满了就淘汰**最久未用**的（``OrderedDict`` 的 first）。``get`` 命中会把
    该键移到末尾，所以它是 LRU 而不是 FIFO —— 热的结果不会被冷的新条目挤掉。
    """

    def __init__(
        self,
        *,
        capacity: int = 256,
        ttl: float = DEFAULT_TTL,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if capacity < 1:
            raise ValueError(f"capacity 必须 >= 1，收到 {capacity}")
        self.capacity = int(capacity)
        self.ttl = float(ttl)
        self._clock = clock or (lambda: 0.0)
        self._data: "OrderedDict[str, _Slot[T]]" = OrderedDict()
        #: 统计：命中 / 未命中 / 过期。进 ``parser_stats`` 工具。
        self.hits = 0
        self.misses = 0
        self.expired = 0
        self.evicted = 0

    # -- 读写 ------------------------------------------------------------

    def get(self, key: str) -> T | None:
        slot = self._data.get(key)
        if slot is None:
            self.misses += 1
            return None
        if slot.expires_at <= self._clock():
            self._data.pop(key, None)
            self.expired += 1
            self.misses += 1
            return None
        self._data.move_to_end(key)
        self.hits += 1
        return slot.value

    def put(self, key: str, value: T, *, ttl: float | None = None) -> None:
        lifetime = self.ttl if ttl is None else float(ttl)
        if key in self._data:
            self._data.move_to_end(key)
        self._data[key] = _Slot(value=value, expires_at=self._clock() + lifetime)
        while len(self._data) > self.capacity:
            self._data.popitem(last=False)
            self.evicted += 1

    def get_or_set(self, key: str, factory: Callable[[], T], *, ttl: float | None = None) -> T:
        """命中就返回，未命中调 ``factory()`` 并写入。``factory`` 抛异常则不缓存。"""
        found = self.get(key)
        if found is not None:
            return found
        value = factory()
        self.put(key, value, ttl=ttl)
        return value

    # -- 维护 ------------------------------------------------------------

    def invalidate(self, key: str) -> bool:
        return self._data.pop(key, None) is not None

    def clear(self) -> int:
        count = len(self._data)
        self._data.clear()
        return count

    def purge_expired(self) -> int:
        now = self._clock()
        dead = [k for k, slot in self._data.items() if slot.expires_at <= now]
        for key in dead:
            self._data.pop(key, None)
        self.expired += len(dead)
        return len(dead)

    def keys(self) -> Iterable[str]:
        return tuple(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and self.get(key) is not None

    def stats(self) -> dict[str, Any]:
        total = self.hits + self.misses
        return {
            "capacity": self.capacity,
            "ttl": self.ttl,
            "size": len(self._data),
            "hits": self.hits,
            "misses": self.misses,
            "expired": self.expired,
            "evicted": self.evicted,
            "hit_rate": round(self.hits / total, 4) if total else 0.0,
        }


class Debouncer:
    """会话级防抖。

    与 ``TTLCache`` 的区别：这里**不需要值**，只需要「这个 key 在窗口内见过没」。
    原实现 ``_hit`` 每次都顺手清理过期键，所以长时间运行不会涨内存。
    """

    def __init__(self, interval: float = 60.0, *, clock: Callable[[], float] | None = None) -> None:
        self.interval = float(interval)
        self._clock = clock or (lambda: 0.0)
        #: ``{session: {key: 首次命中时间}}``
        self._seen: dict[str, dict[str, float]] = {}

    def hit(self, session: str, key: str) -> bool:
        """``True`` 表示窗口内见过（调用方应该跳过）。第一次返回 ``False``。"""
        if self.interval <= 0:
            return False
        now = self._clock()
        bucket = self._seen.setdefault(session, {})
        cutoff = now - self.interval
        for existing in [k for k, ts in bucket.items() if ts < cutoff]:
            bucket.pop(existing, None)
        if key in bucket:
            return True
        bucket[key] = now
        return False

    def hit_link(self, session: str, link: str) -> bool:
        """基于链接文本。原插件同名方法。"""
        return self.hit(session, f"link:{link}")

    def hit_resource(self, session: str, resource_id: str) -> bool:
        """基于结果指纹。原插件同名方法。"""
        return self.hit(session, f"res:{resource_id}")

    def forget(self, session: str) -> int:
        """清掉一个会话的全部记录，返回条数。"""
        return len(self._seen.pop(session, {}) or {})

    def sessions(self) -> list[str]:
        return sorted(self._seen)

    def stats(self) -> dict[str, Any]:
        return {
            "interval": self.interval,
            "sessions": len(self._seen),
            "entries": sum(len(b) for b in self._seen.values()),
        }


__all__ = ["DEFAULT_TTL", "Debouncer", "TTLCache"]
