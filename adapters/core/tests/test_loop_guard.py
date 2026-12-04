"""``loop_guard.py``：窗口、阈值、冷却、LRU、线程安全。

全部用注入的假时钟驱动，不用 ``sleep``：真实时间会让这类测试既慢又偶发
（CI 机器抖动 0.1s 就能让「窗口 5 秒」的断言翻车）。
"""

from __future__ import annotations

import threading

import pytest

from jarvis_adapter.loop_guard import LoopGuard

from .conftest import make_incoming


class FakeClock:
    """可手动推进的单调时钟。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_guard(**kwargs: object) -> tuple[LoopGuard, FakeClock]:
    clock = FakeClock()
    params: dict[str, object] = {"clock": clock}
    params.update(kwargs)
    return LoopGuard(**params), clock  # type: ignore[arg-type]


def group_msg(user_id: str = "botB", channel_id: str = "g1") -> object:
    return make_incoming(
        platform="qq", channel_id=channel_id, user_id=user_id, is_group=True,
        mentions_me=True,
    )


# --------------------------------------------------------------------------- #
# 12. 正常节奏不触发
# --------------------------------------------------------------------------- #


class TestNormalRhythm:
    def test_spaced_messages_never_trigger(self) -> None:
        """间隔 10 秒（远超 5 秒窗口）的对话，无论多少条都不该被拦。"""
        guard, clock = make_guard(threshold=3, window_seconds=5.0)
        msg = group_msg()

        for _ in range(10):
            assert guard.is_looping(msg) is False  # type: ignore[arg-type]
            guard.record_reply("qq:group:g1")
            clock.advance(10.0)

        assert guard.stats()["triggered"] == 0

    def test_first_message_without_anchor_is_never_looping(self) -> None:
        """刚启动、还没回过任何东西时，任何消息都不算循环。"""
        guard, _ = make_guard(threshold=1, window_seconds=5.0)
        assert guard.is_looping(group_msg()) is False  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# 13. 密集节奏触发
# --------------------------------------------------------------------------- #


class TestDenseRhythm:
    def test_three_hits_in_window_triggers(self) -> None:
        """回复后 5 秒内连续 3 条 → 第 3 条被拦。"""
        guard, clock = make_guard(threshold=3, window_seconds=5.0)
        msg = group_msg()

        guard.record_reply("qq:group:g1")
        clock.advance(0.2)
        assert guard.is_looping(msg) is False  # type: ignore[arg-type]   # hits=1

        guard.record_reply("qq:group:g1")
        clock.advance(0.2)
        assert guard.is_looping(msg) is False  # type: ignore[arg-type]   # hits=2

        guard.record_reply("qq:group:g1")
        clock.advance(0.2)
        assert guard.is_looping(msg) is True  # type: ignore[arg-type]    # hits=3 → 拦

        assert guard.stats()["triggered"] == 1

    def test_threshold_is_configurable(self) -> None:
        guard, clock = make_guard(threshold=5, window_seconds=5.0)
        msg = group_msg()
        for i in range(4):
            guard.record_reply("qq:group:g1")
            clock.advance(0.1)
            assert guard.is_looping(msg) is False  # type: ignore[arg-type], i<=3 未到 5

        guard.record_reply("qq:group:g1")
        clock.advance(0.1)
        assert guard.is_looping(msg) is True  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# 14~15. 冷却
# --------------------------------------------------------------------------- #


class TestCooldown:
    def test_keeps_blocking_during_cooldown(self) -> None:
        guard, clock = make_guard(threshold=1, window_seconds=5.0, cooldown_seconds=30.0)
        msg = group_msg()

        guard.record_reply("qq:group:g1")
        clock.advance(0.1)
        assert guard.is_looping(msg) is True  # type: ignore[arg-type]   # 触发

        # 冷却期内：即使锚点早就过期、即使隔了很久，仍然拦
        for _ in range(5):
            clock.advance(1.0)
            assert guard.is_looping(msg) is True  # type: ignore[arg-type]

        assert guard.stats()["blocked"] == 6

    def test_recovers_after_cooldown(self) -> None:
        """冷却走完后自动解除（不再需要手动 reset）。"""
        guard, clock = make_guard(threshold=1, window_seconds=5.0, cooldown_seconds=10.0)
        msg = group_msg()

        guard.record_reply("qq:group:g1")
        clock.advance(0.1)
        assert guard.is_looping(msg) is True  # type: ignore[arg-type]

        clock.advance(11.0)  # 越过冷却，且锚点也早过期
        assert guard.is_looping(msg) is False  # type: ignore[arg-type]

    def test_cooldown_renews_while_loop_continues(self) -> None:
        """循环不停就一直静默：冷却期内每拦一次都续期。

        如果只设一次性截止时间，循环每次都能在冷却结束后「漏一次」，
        token 照样烧，只是烧得慢一点。
        """
        guard, clock = make_guard(threshold=1, window_seconds=5.0, cooldown_seconds=10.0)
        msg = group_msg()

        guard.record_reply("qq:group:g1")
        clock.advance(0.1)
        assert guard.is_looping(msg) is True  # type: ignore[arg-type]

        # 每 9 秒来一条（单条都不到冷却截止），续期让它一直拦
        for _ in range(5):
            clock.advance(9.0)
            assert guard.is_looping(msg) is True  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# 16. 不同 session 互不影响
# --------------------------------------------------------------------------- #


class TestIsolation:
    def test_other_channel_not_affected(self) -> None:
        guard, clock = make_guard(threshold=1, window_seconds=5.0, cooldown_seconds=30.0)

        guard.record_reply("qq:group:g1")
        clock.advance(0.1)
        assert guard.is_looping(group_msg(channel_id="g1")) is True  # type: ignore[arg-type]

        # 另一个群完全不受影响
        assert guard.is_looping(group_msg(channel_id="g2")) is False  # type: ignore[arg-type]

    def test_other_user_in_same_channel_isolated(self) -> None:
        """命中计数按人分开累计：一个人刷到被拦，不会把另一个人一起带进冷却。

        注意锚点是**会话级**的（「我们刚回过这个会话」），所以回复后每个人
        各自的第一条都会记 1 次命中——这是有意的：bot 循环里对面的每一条
        都紧跟在我们回复之后。但**冷却**与**触发**只看本人的累计，
        所以 B 被拦不代表 C 会被拦。
        """
        guard, clock = make_guard(threshold=3, window_seconds=5.0, cooldown_seconds=30.0)

        # botB 连刷 3 条 → 第 3 条触发冷却
        for expected in (False, False, True):
            guard.record_reply("qq:group:g1")
            clock.advance(0.1)
            assert guard.is_looping(group_msg(user_id="botB")) is expected  # type: ignore[arg-type]

        # humanC 只发 1 条：不在冷却里，不该被拦
        guard.record_reply("qq:group:g1")
        clock.advance(0.1)
        assert guard.is_looping(group_msg(user_id="humanC")) is False  # type: ignore[arg-type]

        # 而 botB 仍在冷却
        assert guard.is_looping(group_msg(user_id="botB")) is True  # type: ignore[arg-type]

    def test_private_and_group_same_id_isolated(self) -> None:
        """``user_id == channel_id`` 时（私聊典型形状）两者不能互相带节奏。"""
        guard, clock = make_guard(threshold=3, window_seconds=5.0, cooldown_seconds=30.0)

        private_msg = make_incoming(platform="qq", channel_id="42", user_id="42")
        group = make_incoming(
            platform="qq", channel_id="42", user_id="42", is_group=True, mentions_me=True
        )

        # 私聊锚点不该让群聊那一路累计到触发
        for _ in range(2):
            guard.record_reply("qq:private:42")
            clock.advance(0.1)
            assert guard.is_looping(private_msg) is False  # type: ignore[arg-type]
        # 群聊没有自己的锚点 → 不累计
        assert guard.is_looping(group) is False  # type: ignore[arg-type]
        assert guard.stats()["triggered"] == 0


# --------------------------------------------------------------------------- #
# 17. LRU
# --------------------------------------------------------------------------- #


class TestLru:
    def test_max_tracked_evicts_oldest(self) -> None:
        guard, clock = make_guard(threshold=3, window_seconds=5.0, max_tracked=10)

        for i in range(50):
            guard.record_reply(f"qq:group:g{i}")
            clock.advance(0.01)
            guard.is_looping(group_msg(channel_id=f"g{i}"))  # type: ignore[arg-type]

        assert guard.tracked_count <= 10
        assert guard.stats()["evicted"] >= 40
        assert guard.stats()["tracked"] == 10

    def test_access_refreshes_lru_order(self) -> None:
        """被反复访问的键不会因为「进来得早」就被淘汰。"""
        guard, clock = make_guard(threshold=3, window_seconds=5.0, max_tracked=3)

        # 让 g0 成为最老的键
        for name in ("g0", "g1", "g2"):
            guard.is_looping(group_msg(channel_id=name))  # type: ignore[arg-type]
            clock.advance(0.01)

        # 再访问一次 g0，它变成最新
        guard.is_looping(group_msg(channel_id="g0"))  # type: ignore[arg-type]
        clock.advance(0.01)

        # 新键 g3 进来应该挤掉 g1 而不是 g0
        guard.is_looping(group_msg(channel_id="g3"))  # type: ignore[arg-type]

        assert guard.tracked_count == 3
        remaining = {k[1] for k in guard._tracks}  # noqa: SLF001 - 测试要验证具体淘汰对象
        assert "g0" in remaining
        assert "g1" not in remaining

    def test_eviction_does_not_break_detection(self) -> None:
        """淘汰后仍然能正常判定（不能因为 KeyError 崩掉）。"""
        guard, clock = make_guard(threshold=1, window_seconds=5.0, max_tracked=2)
        for i in range(20):
            guard.is_looping(group_msg(channel_id=f"g{i}"))  # type: ignore[arg-type]
            guard.record_reply(f"qq:group:g{i}")
        clock.advance(0.1)
        assert guard.is_looping(group_msg(channel_id="g19")) is True  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# 18. reset
# --------------------------------------------------------------------------- #


class TestReset:
    def test_reset_clears_cooldown_immediately(self) -> None:
        guard, clock = make_guard(threshold=1, window_seconds=5.0, cooldown_seconds=300.0)
        msg = group_msg()

        guard.record_reply("qq:group:g1")
        clock.advance(0.1)
        assert guard.is_looping(msg) is True  # type: ignore[arg-type]

        guard.reset("qq:group:g1")
        assert guard.is_looping(msg) is False  # type: ignore[arg-type]

    def test_reset_only_affects_given_session(self) -> None:
        guard, clock = make_guard(threshold=1, window_seconds=5.0, cooldown_seconds=300.0)
        guard.record_reply("qq:group:g1")
        guard.record_reply("qq:group:g2")
        clock.advance(0.1)
        assert guard.is_looping(group_msg(channel_id="g1")) is True  # type: ignore[arg-type]
        assert guard.is_looping(group_msg(channel_id="g2")) is True  # type: ignore[arg-type]

        guard.reset("qq:group:g1")
        assert guard.is_looping(group_msg(channel_id="g1")) is False  # type: ignore[arg-type]
        # g2 仍在冷却里
        assert guard.is_looping(group_msg(channel_id="g2")) is True  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# 参数校验 / 时钟 / 线程
# --------------------------------------------------------------------------- #


class TestConstruction:
    def test_rejects_bad_params(self) -> None:
        with pytest.raises(ValueError):
            LoopGuard(threshold=0)
        with pytest.raises(ValueError):
            LoopGuard(window_seconds=0)
        with pytest.raises(ValueError):
            LoopGuard(window_seconds=-1)
        with pytest.raises(ValueError):
            LoopGuard(max_tracked=0)
        with pytest.raises(ValueError):
            LoopGuard(cooldown_seconds=-1)

    def test_stats_shape(self) -> None:
        guard, _ = make_guard()
        s = guard.stats()
        assert set(s) == {
            "tracked",
            "reply_anchors",
            "triggered",
            "blocked",
            "cooling",
            "evicted",
        }
        assert all(isinstance(v, int) for v in s.values())

    def test_default_clock_is_monotonic(self) -> None:
        """不注入时钟时用 monotonic：系统时间被 NTP 拨动也不能让窗口错乱。"""
        guard = LoopGuard(threshold=3, window_seconds=5.0)
        msg = make_incoming(platform="qq", channel_id="g", user_id="b", is_group=True)
        assert guard.is_looping(msg) is False
        guard.record_reply("qq:group:g")
        assert guard.is_looping(msg) is False  # 只到 1 次

    def test_thread_safety_smoke(self) -> None:
        """并发打同一把 guard 不能抛异常、不能把计数弄丢。"""
        guard, _ = make_guard(threshold=1000, window_seconds=5.0, max_tracked=500)
        errors: list[BaseException] = []

        def worker(n: int) -> None:
            try:
                for i in range(50):
                    sid = f"qq:group:g{n % 5}"
                    guard.is_looping(
                        make_incoming(
                            platform="qq", channel_id=f"g{n % 5}", user_id=f"u{i}",
                            is_group=True,
                        )
                    )
                    guard.record_reply(sid)
                    guard.stats()
            except BaseException as exc:  # noqa: BLE001 - 测试要抓住任何异常
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        assert guard.tracked_count <= 500
