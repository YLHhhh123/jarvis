"""端到端：循环场景 + 陌生人私聊「真的省了 token」。

这两个用例是本轮需求的验收点，走的是完整链路：
``Pipeline.handle()`` → ``decide()`` → ``BrainClient`` → ``plugin.send()``。
用真的本地 HTTP server 当 Jarvis，靠 ``mock_Jarvis.call_count`` 证明
**请求根本没发出去**——不是「发了但没回」。
"""

from __future__ import annotations

from typing import Any

from jarvis_adapter.brain import BrainClient
from jarvis_adapter.loop_guard import LoopGuard
from jarvis_adapter.pipeline import Pipeline
from jarvis_adapter.router import BehaviorConfig, GroupRule
from jarvis_adapter.session import make_session_id

from .conftest import MockJarvis, RecordingPlugin, make_incoming


def client_for(server: MockJarvis, **kwargs: Any) -> BrainClient:
    defaults: dict[str, Any] = {"max_retries": 0, "retry_backoff": (0.0,)}
    defaults.update(kwargs)
    return BrainClient(server.base_url, **defaults)


class FakeClock:
    """管线测试也用假时钟：循环靠时间推进触发，不能靠真 sleep。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestBotLoopScenario:
    async def test_five_round_ping_pong_blocked_at_fourth(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """模拟 bot A（我们）与 bot B 互相 @：第 4 次必须被拦下来。

        时间线（threshold=3, window=5s，每次往返 0.3s）：

        - 第 1 次：B 先开口，我们还没回过任何东西 → 无锚点 → 放行（正常）
        - 第 2、3 次：紧跟在我们回复之后 → hits 涨到 2
        - 第 4 次：hits 到 3 → 拦下，进入冷却
        - 第 5 次：冷却中 → 继续拦
        """
        mock_Jarvis.on("/v1/chat", (200, {"reply": "你好呀"}))
        clock = FakeClock()
        guard = LoopGuard(threshold=3, window_seconds=5.0, cooldown_seconds=30.0, clock=clock)

        bot_b = "10002"
        cfg = BehaviorConfig(default_group_rule=GroupRule(require_mention=True))

        replies = []
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(
                brain, behavior=cfg, plugin=recording_plugin, loop_guard=guard
            )
            for round_no in range(1, 6):
                msg = make_incoming(
                    platform="recording",
                    channel_id="g1",
                    user_id=bot_b,
                    text=f"@我 你好 #{round_no}",
                    is_group=True,
                    mentions_me=True,
                )
                result = await pipeline.handle(msg)
                replies.append(result)
                clock.advance(0.3)

        answered = [i + 1 for i, r in enumerate(replies) if r is not None]
        blocked = [i + 1 for i, r in enumerate(replies) if r is None]

        assert answered == [1, 2, 3], f"应回前 3 次，实际回了 {answered}"
        assert blocked == [4, 5], f"应拦第 4/5 次，实际拦了 {blocked}"
        # Jarvis 只被调了 3 次 —— 后两次一条请求都没发出
        assert mock_Jarvis.call_count == 3
        assert pipeline.stats.loop_blocked == 2
        assert guard.stats()["triggered"] == 1
        # 只有 3 条回复真的发给了插件
        assert len(recording_plugin.sent) == 3

    async def test_human_normal_pace_never_blocked(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """同一个群里真人慢慢聊 6 轮，一次都不能误拦。"""
        mock_Jarvis.on("/v1/chat", (200, {"reply": "在的"}))
        clock = FakeClock()
        guard = LoopGuard(threshold=3, window_seconds=5.0, clock=clock)

        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin, loop_guard=guard)
            for i in range(6):
                await pipeline.handle(
                    make_incoming(
                        channel_id="g1",
                        user_id="human-1",
                        text=f"问题 {i}",
                        is_group=True,
                        mentions_me=True,
                    )
                )
                clock.advance(10.0)  # 真人打字 10 秒一条

        assert mock_Jarvis.call_count == 6
        assert pipeline.stats.loop_blocked == 0

    async def test_reset_recovers_after_manual_intervention(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """运维 ``reset()`` 之后立刻恢复响应（不用等 30 秒冷却）。"""
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        clock = FakeClock()
        guard = LoopGuard(threshold=2, window_seconds=5.0, cooldown_seconds=300.0, clock=clock)
        cfg = BehaviorConfig(default_group_rule=GroupRule(require_mention=True))

        def ping(i: int) -> Any:
            return make_incoming(
                platform="qq", channel_id="g1", user_id="botB", text=f"@{i}",
                is_group=True, mentions_me=True,
            )

        session = make_session_id(ping(0))

        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, behavior=cfg, plugin=recording_plugin, loop_guard=guard)
            await pipeline.handle(ping(1))          # 无锚点，放行
            clock.advance(0.2)
            await pipeline.handle(ping(2))          # hits=1，放行
            clock.advance(0.2)
            assert await pipeline.handle(ping(3)) is None   # hits=2 → 拦
            clock.advance(0.2)
            assert await pipeline.handle(ping(4)) is None   # 冷却中

            guard.reset(session)
            assert await pipeline.handle(ping(5)) is not None   # 恢复

        assert mock_Jarvis.call_count == 3

    async def test_ping_pong_across_two_JARVIS_instances(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """两个独立 Jarvis 实例互相 @：每边一个 guard，各自按自己看到的节奏拦。

        这是需求里点名的场景——插件层的 is_bot 挡不住，只有框架层能拦。
        """
        mock_Jarvis.on("/v1/chat", (200, {"reply": "@对方 你也好"}))
        clock = FakeClock()
        cfg = BehaviorConfig(default_group_rule=GroupRule(require_mention=True))

        async with client_for(mock_Jarvis) as brain:
            guard_a = LoopGuard(threshold=3, window_seconds=5.0, clock=clock)
            guard_b = LoopGuard(threshold=3, window_seconds=5.0, clock=clock)
            pa = Pipeline(brain, behavior=cfg, plugin=recording_plugin, loop_guard=guard_a)
            pb = Pipeline(brain, behavior=cfg, plugin=recording_plugin, loop_guard=guard_b)

            results = []
            for r in range(1, 6):
                results.append(
                    await pa.handle(
                        make_incoming(
                            channel_id="g1", user_id="bot-B", text=f"@{r}",
                            is_group=True, mentions_me=True,
                        )
                    )
                )
                clock.advance(0.1)
                # B 那边同时也在跑它的 guard；这里只是模拟对方也吃到了消息
                guard_b.is_looping(
                    make_incoming(
                        channel_id="g1", user_id="me", text=f"@{r}",
                        is_group=True, mentions_me=True,
                    )
                )
                guard_b.record_reply("recording:group:g1")
                clock.advance(0.2)

        assert [r is not None for r in results] == [True, True, True, False, False]


class TestStrangerPrivateMessage:
    async def test_stranger_not_replied_and_JARVIS_untouched(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """陌生人私聊：不响应，且 **一条 HTTP 请求都没有**（真省 token）。"""
        cfg = BehaviorConfig(allow_from=("owner-1",))
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, behavior=cfg, plugin=recording_plugin)
            result = await pipeline.handle(
                make_incoming(
                    platform="recording", user_id="random-stranger", is_group=False
                )
            )

        assert result is None
        assert recording_plugin.sent == []
        assert mock_Jarvis.call_count == 0, "既然不该回，就一分钱 token 都不该花"
        assert pipeline.stats.skipped == 1
        assert pipeline.stats.replied == 0

    async def test_owner_still_served(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        mock_Jarvis.on("/v1/chat", (200, {"reply": "老板好"}))
        cfg = BehaviorConfig(allow_from=("owner-1",))
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, behavior=cfg, plugin=recording_plugin)
            result = await pipeline.handle(
                make_incoming(platform="recording", user_id="owner-1", is_group=False)
            )

        assert result is not None
        assert mock_Jarvis.call_count == 1
        assert len(recording_plugin.sent) == 1

    async def test_denied_user_blocked_even_if_allowed(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        cfg = BehaviorConfig(allow_from=("u1",), deny_from=("u1",))
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, behavior=cfg, plugin=recording_plugin)
            assert await pipeline.handle(make_incoming(platform="recording", user_id="u1")) is None

        assert mock_Jarvis.call_count == 0


class TestDisabledGroup:
    async def test_disabled_group_silent_even_when_mentioned(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        cfg = BehaviorConfig(group_rules={"g-dead": GroupRule(enabled=False)})
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, behavior=cfg, plugin=recording_plugin)
            result = await pipeline.handle(
                make_incoming(
                    platform="recording", channel_id="g-dead", is_group=True,
                    mentions_me=True, text="@我 在吗",
                )
            )

        assert result is None
        assert mock_Jarvis.call_count == 0
        assert recording_plugin.sent == []


class TestPipelineLoopGuardDefaults:
    async def test_pipeline_builds_guard_from_behavior(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """不显式传 guard 时，管线按 ``loop_guard_threshold`` 自建一个。"""
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(
                brain,
                behavior=BehaviorConfig(loop_guard_threshold=7),
                plugin=recording_plugin,
            )
        assert isinstance(pipeline.loop_guard, LoopGuard)
        assert pipeline.loop_guard.threshold == 7

    async def test_record_reply_only_on_successful_send(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """发送失败不记锚点：对方没收到，不会「立刻回」。"""
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        recording_plugin.send_error = RuntimeError("掉线")
        clock = FakeClock()
        guard = LoopGuard(threshold=1, window_seconds=5.0, clock=clock)

        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(
                brain, plugin=recording_plugin, loop_guard=guard, send_retries=0
            )
            await pipeline.handle(make_incoming(platform="recording", user_id="u1"))
            clock.advance(0.1)
            # 没有锚点 → 下一条不会被判循环
            assert guard.is_looping(
                make_incoming(platform="recording", user_id="u1")
            ) is False

    async def test_successful_send_records_anchor(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        clock = FakeClock()
        guard = LoopGuard(threshold=2, window_seconds=5.0, clock=clock)

        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin, loop_guard=guard)
            await pipeline.handle(make_incoming(platform="recording", user_id="u1"))
            clock.advance(0.1)
            # 锚点已在 → 第一条紧跟的消息算 hits=1（不到 2，放行）
            assert guard.is_looping(
                make_incoming(platform="recording", user_id="u1")
            ) is False
            clock.advance(0.1)
            # 第二条 → hits=2 → 拦
            assert guard.is_looping(
                make_incoming(platform="recording", user_id="u1")
            ) is True

    async def test_stats_describe_includes_loop(self) -> None:
        from jarvis_adapter.pipeline import PipelineStats

        assert "loop_blocked=0" in PipelineStats().describe()
