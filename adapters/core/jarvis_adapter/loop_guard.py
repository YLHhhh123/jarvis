"""机器人循环保护：识别「两个 bot 在群里互相 @」这种烧 token 的死循环。

问题长什么样
------------
::

    A: @B 你好      ← 我们的 bot 收到 B 的消息，回一句
    B: @A 你好      ← B 的 bot 收到我们的消息，回一句
    A: @B 你好
    …  每秒几十次，直到平台风控或 token 烧光

插件层的 ``author.bot == true`` 挡不住它，因为：

1. 有的平台（自建 webhook、部分 Mastodon 实例、老版本客户端）**没有** is_bot 标志；
2. 两个**不同的** Jarvis 实例互相 @ 时，双方都认为「对面是普通用户」；
3. 插件层只挡「bot 发的」，挡不住「人用脚本伪装成人在刷」。

所以这一层必须放在框架里，作为**最后一道闸**。

判定算法（为什么不是纯计数）
----------------------------
纯「窗口内超过 N 条」会误伤：群里每分钟几十条很正常，同一个人也能连发几条。
真正区分 bot 与人的特征不是「密度」，而是**节奏**：

    我们刚回完一句，对面的下一条几乎同时就到。

人做不到这一点——打字要时间，读回复也要时间。bot 是事件驱动的，
「收到 → 回复 → 对方收到 → 再回复」这个环里没有人的延迟。

所以 :meth:`LoopGuard.is_looping` 的判定是：

1. 这个 ``(platform, channel_id, user_id)`` 的到达，紧跟在**我们刚回过**
   这个 session 之后（``record_reply`` 记下的时间在 ``window_seconds`` 内）；
2. 满足第 1 条的到达在窗口内累计到 ``threshold`` 条。

第 1 条是锚点，第 2 条是持续性。没有锚点的消息（刚启动后的第一条、
隔了很久才来的一条）只被忽略，不算可疑——所以正常对话不会被误判。

一旦节奏断了（超过窗口没有新消息），命中计数清零，不累计旧账。

触发之后进入 ``cooldown_seconds`` 冷却：冷却期内该 session 的消息一律拦，
既防抖动（避免在阈值上下反复横跳），也把「已经在循环」明确写进日志。
冷却期内每拦一次就把冷却**续期**一次，循环不停就一直静默，直到对面停下。

时间线示例（threshold=3, window=5s）
-----------------------------------
::

    t=0.0  我们回过 session            record_reply → 锚点
    t=0.3  B 发来 @我们                hits=1  放行
    t=0.3  我们回复 → 锚点刷新
    t=0.8  B 发来 @我们                hits=2  放行
    t=0.8  我们回复 → 锚点刷新
    t=1.4  B 发来 @我们                hits=3  触发 → 冷却 30s
    t=2.0  B 发来 @我们                冷却中 → 拦，冷却续期
    …                                 直到 B 停手

第 3 次触发，也就是说「前 3 条可疑消息里第 3 条被拦」。
端到端场景（bot A/B 互相 @ 5 次）里，第 1 条是「首次触发」（无锚点），
于是第 4 条被拦——与需求里的验收数字一致。

内存与并发
----------
- 键是 ``(platform, channel_id, user_id)`` 而不是 session_id：一个群里可能
  同时有多个 bot，按 session 追踪会把它们混成一坨。
- 每个键只存一个 ``deque`` 的时间戳，超窗自动 ``popleft``。
- 键总数封顶 ``max_tracked``，超了按 LRU（``OrderedDict``）淘汰最久没动的，
  跑几个月也不会涨内存。
- 一把 ``threading.Lock``：框架是单 event loop，但 ``is_looping`` 会被
  不同 task 在 await 边界交错调用，保守加锁比事后查竞态便宜。
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque
from typing import Callable, Deque

from .message import IncomingMessage
from .session import make_session_id

#: 默认判定窗口（秒）。5 秒够一个 LLM 往返 + 网络抖动。
DEFAULT_WINDOW_SECONDS = 5.0

#: 默认冷却时间（秒）。触发一次后静默 30 秒，让环自然断掉。
DEFAULT_COOLDOWN_SECONDS = 30.0

#: 默认追踪键上限。
DEFAULT_MAX_TRACKED = 1000

TrackKey = tuple[str, str, str]
"""``(platform, channel_id, user_id)``。"""


class _Track:
    """单个追踪键的状态。"""

    __slots__ = ("hits", "cooldown_until", "session_id")

    def __init__(self, session_id: str) -> None:
        #: 紧跟在回复之后到达的时间戳（单调时钟）。
        self.hits: Deque[float] = deque()
        #: 冷却截止时刻。0 表示不在冷却。
        self.cooldown_until: float = 0.0
        #: 这条键属于哪个会话。``reset()`` 要靠它成批清理。
        self.session_id = session_id


class LoopGuard:
    """检测 bot 互相触发的循环。

    用法（管线里）::

        guard = LoopGuard(threshold=cfg.loop_guard_threshold)
        decision = decide(msg, cfg, loop_guard=guard)   # 内部会记账
        ...
        await plugin.send(outgoing)
        guard.record_reply(session_id)                  # 回复发出后记账

    两个记账动作缺一不可：只判不记，等于没有锚点，永远不触发；
    只记不判，等于没有闸门。
    """

    def __init__(
        self,
        threshold: int = 3,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        max_tracked: int = DEFAULT_MAX_TRACKED,
        *,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if threshold < 1:
            raise ValueError(f"threshold 至少为 1，收到 {threshold}")
        if window_seconds <= 0:
            raise ValueError(f"window_seconds 必须为正数，收到 {window_seconds}")
        if max_tracked < 1:
            raise ValueError(f"max_tracked 至少为 1，收到 {max_tracked}")
        if cooldown_seconds < 0:
            raise ValueError(f"cooldown_seconds 不能为负，收到 {cooldown_seconds}")

        self._threshold = threshold
        self._window = window_seconds
        self._max_tracked = max_tracked
        self._cooldown = cooldown_seconds
        # 注入时钟只为测试；生产走 monotonic（不受系统时间跳变影响）。
        self._clock: Callable[[], float] = clock or time.monotonic

        self._tracks: "OrderedDict[TrackKey, _Track]" = OrderedDict()
        self._last_reply: "OrderedDict[str, float]" = OrderedDict()
        self._lock = threading.Lock()

        self._triggered = 0
        self._blocked = 0
        self._evicted = 0

    # -- 只读属性（测试与监控用） ------------------------------------------ #

    @property
    def threshold(self) -> int:
        return self._threshold

    @property
    def window_seconds(self) -> float:
        return self._window

    @property
    def cooldown_seconds(self) -> float:
        return self._cooldown

    @property
    def max_tracked(self) -> int:
        return self._max_tracked

    @property
    def tracked_count(self) -> int:
        """当前追踪的键数量（判断有没有内存泄漏用）。"""
        with self._lock:
            return len(self._tracks)

    # -- 外部接口 ---------------------------------------------------------- #

    def is_looping(self, msg: IncomingMessage) -> bool:
        """这条消息是否说明陷入了循环。

        **有副作用**：每次调用都会把这条到达记进追踪表。这是刻意的——
        ``decide()`` 每条消息只调它一次，记在这里才能让「上一条什么时候来的」
        在下一条判定时可用。

        返回 ``True`` 表示「拦下来」，调用方应跳过这条消息。
        """
        key: TrackKey = (msg.platform, msg.channel_id, msg.user_id)
        session_id = make_session_id(msg)
        now = self._clock()

        with self._lock:
            track = self._tracks.get(key)
            if track is None:
                track = _Track(session_id)
                self._tracks[key] = track
            else:
                # 访问即刷新 LRU 顺序
                self._tracks.move_to_end(key)
            self._evict_tracks_if_needed()

            # 冷却期内：无条件拦，并续期（循环不停就一直静默）。
            if track.cooldown_until and now < track.cooldown_until:
                track.cooldown_until = now + self._cooldown
                self._blocked += 1
                return True

            reply_at = self._last_reply.get(session_id)
            if reply_at is not None:
                self._last_reply.move_to_end(session_id)
                self._evict_replies_if_needed()

            # 没有锚点，或锚点已经过期：这是普通到达，不累计、不算可疑。
            if reply_at is None or (now - reply_at) > self._window:
                track.hits.clear()
                return False

            # 回复后窗口内又来了：记一次命中。
            track.hits.append(now)
            self._prune_hits(track, now)

            if len(track.hits) >= self._threshold:
                track.cooldown_until = now + self._cooldown
                track.hits.clear()
                self._triggered += 1
                self._blocked += 1
                return True
            return False

    def record_reply(self, session_id: str) -> None:
        """记录「刚刚回过这个 session」，作为下次判定「响应后立刻又来」的锚点。

        必须在**发送成功之后**调：发送失败意味着对方没收到，不会立刻回，
        那种情况下「马上又来一条」多半是另一个人插话。
        """
        if not session_id:
            return
        now = self._clock()
        with self._lock:
            self._last_reply[session_id] = now
            self._last_reply.move_to_end(session_id)
            self._evict_replies_if_needed()

    def reset(self, session_id: str) -> None:
        """手动解除某个 session 的循环状态（运维手段）。

        清掉两样东西：该 session 下所有追踪键的命中与冷却、回复锚点。
        典型场景：循环是平台抽风导致的，修好平台后不想等冷却走完。
        """
        with self._lock:
            self._last_reply.pop(session_id, None)
            for key in [k for k, t in self._tracks.items() if t.session_id == session_id]:
                self._tracks.pop(key, None)

    def stats(self) -> dict[str, int]:
        """监控用的计数快照。"""
        with self._lock:
            now = self._clock()
            cooling = sum(
                1
                for t in self._tracks.values()
                if t.cooldown_until and now < t.cooldown_until
            )
            return {
                "tracked": len(self._tracks),
                "reply_anchors": len(self._last_reply),
                "triggered": self._triggered,
                "blocked": self._blocked,
                "cooling": cooling,
                "evicted": self._evicted,
            }

    # -- 内部 -------------------------------------------------------------- #

    def _prune_hits(self, track: _Track, now: float) -> None:
        """丢掉滑出窗口的命中。"""
        cutoff = now - self._window
        while track.hits and track.hits[0] < cutoff:
            track.hits.popleft()

    def _evict_tracks_if_needed(self) -> None:
        """追踪表超限：按 LRU 淘汰最久没被访问的键。"""
        while len(self._tracks) > self._max_tracked:
            self._tracks.popitem(last=False)
            self._evicted += 1

    def _evict_replies_if_needed(self) -> None:
        """回复锚点表也封顶，防止长跑涨内存。"""
        while len(self._last_reply) > self._max_tracked:
            self._last_reply.popitem(last=False)


__all__ = [
    "DEFAULT_COOLDOWN_SECONDS",
    "DEFAULT_MAX_TRACKED",
    "DEFAULT_WINDOW_SECONDS",
    "LoopGuard",
    "TrackKey",
]
