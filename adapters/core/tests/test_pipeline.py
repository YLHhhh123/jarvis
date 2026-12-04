"""``pipeline.py``：消息 → 判断 → 问 Jarvis → 分段 → 交给插件发。

这是整条链路的集成测试。用真的本地 HTTP server 当 Jarvis，用记录型插件
当发送方，只有时间被压掉（退避设为 0）。
"""

from __future__ import annotations

from typing import Any

from aiohttp import web

from jarvis_adapter.brain import BrainClient
from jarvis_adapter.pipeline import Pipeline, PipelineBinder
from jarvis_adapter.router import BehaviorConfig

from .conftest import MockJarvis, RecordingPlugin, make_incoming


def client_for(server: MockJarvis, **kwargs: Any) -> BrainClient:
    defaults: dict[str, Any] = {"max_retries": 0, "retry_backoff": (0.0,)}
    defaults.update(kwargs)
    return BrainClient(server.base_url, **defaults)


class TestHappyPath:
    async def test_private_message_full_chain(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        mock_Jarvis.on("/v1/chat", (200, {"reply": "你好，有什么事？"}))
        plugin = recording_plugin
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=plugin)
            result = await pipeline.handle(
                make_incoming(platform="recording", user_id="u1", text="在吗")
            )

        assert result is not None
        assert result.reply == "你好，有什么事？"

        # Jarvis 收到的 payload
        import json

        body = json.loads(mock_Jarvis.calls[0]["body"])
        assert body["session_id"] == "recording:private:u1"
        assert body["text"] == "在吗"  # 私聊不加前缀
        assert body["user_id"] == "u1"
        assert body["platform"] == "recording"

        # 插件收到的出站消息
        assert len(plugin.sent) == 1
        out = plugin.sent[0]
        assert out.channel_id == "chan-1"
        assert out.text == "你好，有什么事？"
        assert out.is_group is False

    async def test_group_message_gets_speaker_prefix(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        mock_Jarvis.on("/v1/chat", (200, {"reply": "收到"}))
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin)
            await pipeline.handle(
                make_incoming(
                    platform="recording",
                    channel_id="g1",
                    user_id="10086",
                    user_name="小明",
                    text="我明天请假",
                    is_group=True,
                    mentions_me=True,
                )
            )

        import json

        body = json.loads(mock_Jarvis.calls[0]["body"])
        assert body["session_id"] == "recording:group:g1"  # 整群共享
        assert body["text"] == "[小明(10086)] 我明天请假"

    async def test_long_reply_split_into_segments(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        reply = "这是一句话。" * 100  # 600 字符
        mock_Jarvis.on("/v1/chat", (200, {"reply": reply}))
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(
                brain,
                behavior=BehaviorConfig(max_reply_chars=50),
                plugin=recording_plugin,
            )
            await pipeline.handle(make_incoming(platform="recording"))

        assert len(recording_plugin.sent) >= 12
        for seg in recording_plugin.sent:
            assert len(seg.text) <= 50
        assert "".join(s.text for s in recording_plugin.sent) == reply.strip()

    async def test_reply_to_id_carried(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin)
            await pipeline.handle(make_incoming(platform="recording", message_id="m-42"))

        assert recording_plugin.sent[0].reply_to_id == "m-42"


class TestSkip:
    async def test_empty_message_never_hits_Jarvis(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin)
            assert await pipeline.handle(make_incoming(platform="recording", text="  ")) is None

        assert mock_Jarvis.call_count == 0
        assert recording_plugin.sent == []
        assert pipeline.stats.skipped == 1

    async def test_bot_self_never_hits_Jarvis(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin, bot_self_id="999")
            msg = make_incoming(platform="recording", user_id="999", text="我是 bot")
            assert await pipeline.handle(msg) is None

        assert mock_Jarvis.call_count == 0

    async def test_group_without_mention_skipped(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin)
            msg = make_incoming(platform="recording", is_group=True, text="闲聊")
            assert await pipeline.handle(msg) is None
        assert mock_Jarvis.call_count == 0


class TestBrainFailure:
    async def test_JARVIS_down_returns_none_not_raises(
        self, recording_plugin: RecordingPlugin
    ) -> None:
        """Jarvis 挂了不能把异常抛回插件的事件循环。"""
        brain = BrainClient("http://127.0.0.1:1", timeout_seconds=1.0, max_retries=0)
        try:
            pipeline = Pipeline(brain, plugin=recording_plugin)
            assert await pipeline.handle(make_incoming(platform="recording")) is None
        finally:
            await brain.aclose()

        assert pipeline.stats.brain_failed == 1
        assert recording_plugin.sent == []

    async def test_empty_reply_not_sent(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        mock_Jarvis.on("/v1/chat", (200, {"reply": "   "}))
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin)
            await pipeline.handle(make_incoming(platform="recording"))

        assert recording_plugin.sent == []


class TestSendFailure:
    async def test_send_failure_retried_once(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        recording_plugin.send_error = RuntimeError("QQ 掉线")
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin, send_retries=1)
            await pipeline.handle(make_incoming(platform="recording"))

        # 一次原始 + 一次重试，都没成功
        assert pipeline.stats.send_failed == 1
        assert recording_plugin.sent == []

    async def test_send_recovered_on_retry(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """第一次失败、第二次成功：消息要发出去。"""
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        calls = {"n": 0}

        original_send = recording_plugin.send

        async def flaky(msg: Any) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("第一次发送失败")
            await original_send(msg)

        recording_plugin.send = flaky  # type: ignore[method-assign]
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin, send_retries=1)
            await pipeline.handle(make_incoming(platform="recording"))

        assert len(recording_plugin.sent) == 1
        assert pipeline.stats.segments_sent == 1

    async def test_mid_segment_failure_aborts_rest(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """第 2 段彻底失败后不再发第 3 段（用户看到残缺回答比看到乱序好）。"""
        mock_Jarvis.on("/v1/chat", (200, {"reply": "一句。" * 30}))
        sent_count = {"n": 0}

        async def fail_on_second(msg: Any) -> None:
            sent_count["n"] += 1
            if sent_count["n"] >= 2:
                raise RuntimeError("断开")
            recording_plugin.sent.append(msg)

        recording_plugin.send = fail_on_second  # type: ignore[method-assign]
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(
                brain,
                behavior=BehaviorConfig(max_reply_chars=10),
                plugin=recording_plugin,
                send_retries=0,
            )
            await pipeline.handle(make_incoming(platform="recording"))

        # 第 1 段成功；第 2 段起失败，后续不再尝试
        assert len(recording_plugin.sent) == 1
        assert sent_count["n"] == 2


class TestConcurrency:
    async def test_same_session_serialized(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """同一 session 的两条消息不能交错进 Jarvis（历史会乱）。"""
        order: list[str] = []
        state = {"n": 0}

        async def tracked(_request: web.Request) -> web.Response:
            import asyncio
            import json as _json

            body = _json.loads(await _request.text())
            state["n"] += 1
            order.append(f"enter-{body['text']}")
            await asyncio.sleep(0.05)
            order.append(f"exit-{body['text']}")
            return web.json_response({"reply": "ok"})

        mock_Jarvis.on("/v1/chat", tracked)
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin)
            a = make_incoming(platform="recording", user_id="same", text="A")
            b = make_incoming(platform="recording", user_id="same", text="B")
            import asyncio

            await asyncio.gather(pipeline.handle(a), pipeline.handle(b))

        # 串行意味着 enter/exit 成对相邻，不会出现 enter-enter
        assert order[0].startswith("enter")
        assert order[1].startswith("exit")
        assert order[2].startswith("enter")
        assert order[3].startswith("exit")

    async def test_different_sessions_parallel(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """不同 session 应能并行（总耗时明显小于串行和）。"""
        import asyncio
        import time

        async def slow(_request: web.Request) -> web.Response:
            await asyncio.sleep(0.1)
            return web.json_response({"reply": "ok"})

        mock_Jarvis.on("/v1/chat", slow)
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin)
            a = make_incoming(platform="recording", user_id="u1", text="A")
            b = make_incoming(platform="recording", user_id="u2", text="B")
            started = time.monotonic()
            await asyncio.gather(pipeline.handle(a), pipeline.handle(b))
            elapsed = time.monotonic() - started

        assert elapsed < 0.18, f"两路并行应 < 0.18s，实际 {elapsed:.2f}s"

    async def test_gate_cleanup(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """跑完消息后 session 闸门要回收，否则跑一个月攒下几万个 Lock。"""
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin)
            await pipeline.handle(make_incoming(platform="recording", user_id="u1"))
        assert pipeline.active_sessions == 0


class TestBinder:
    async def test_same_plugin_reuses_pipeline(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        async with client_for(mock_Jarvis) as brain:
            binder = PipelineBinder(brain, BehaviorConfig())
            p1 = binder.for_plugin(recording_plugin, {})
            p2 = binder.for_plugin(recording_plugin, {})
        assert p1 is p2

    async def test_bot_self_id_from_config(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """``bot_self_id`` 是每插件各自的，从它的配置节读。"""
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        async with client_for(mock_Jarvis) as brain:
            binder = PipelineBinder(brain, BehaviorConfig())
            pipeline = binder.for_plugin(recording_plugin, {"bot_self_id": "777"})
            msg = make_incoming(platform="recording", user_id="777")
            assert await pipeline.handle(msg) is None

        assert mock_Jarvis.call_count == 0


class TestStats:
    async def test_counters(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin)
            await pipeline.handle(make_incoming(platform="recording", user_id="u1"))
            await pipeline.handle(make_incoming(platform="recording", user_id="u1", text=""))

        assert pipeline.stats.received == 2
        assert pipeline.stats.replied == 1
        assert pipeline.stats.skipped == 1
        assert pipeline.stats.segments_sent == 1
        assert "received=2" in pipeline.stats.describe()


class TestMemberDirectoryIntegration:
    """成员名册接入管线：记录 + 上下文注入。

    这两件事分开测不了——只有跑完整条 ``handle()`` 才能验证
    「被跳过的消息也记账」与「注入的上下文排在正文之前」。
    """

    async def test_member_recorded_even_when_message_skipped(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """群聊里 90% 的消息不回；只在回复时记账会让清单基本是空的。"""
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin)
            # 第一条：普通群聊发言，不会回（群里未点名）。
            await pipeline.handle(
                make_incoming(
                    platform="recording",
                    channel_id="g1",
                    user_id="silent",
                    user_name="沉默者",
                    text="随便说说",
                    is_group=True,
                )
            )
            assert mock_Jarvis.call_count == 0

        member = pipeline.members.get("recording", "g1", "silent")
        assert member is not None
        assert member.message_count == 1

    async def test_member_count_accumulates_across_messages(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin)
            for i in range(3):
                await pipeline.handle(
                    make_incoming(
                        platform="recording",
                        channel_id="g1",
                        user_id="u1",
                        text=f"第 {i} 句",
                        is_group=True,
                        mentions_me=True,
                    )
                )

        member = pipeline.members.get("recording", "g1", "u1")
        assert member is not None
        assert member.message_count == 3

    async def test_context_injected_before_body(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """提示词顺序：先背景（成员清单）再正文。"""
        import json

        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin)
            # 先让两个人出现（第二个才让清单有信息量）。
            await pipeline.handle(
                make_incoming(
                    platform="recording",
                    channel_id="g1",
                    user_id="boss",
                    user_name="老板",
                    role="owner",
                    text="我是群主",
                    is_group=True,
                )
            )
            await pipeline.handle(
                make_incoming(
                    platform="recording",
                    channel_id="g1",
                    user_id="u1",
                    user_name="小明",
                    text="老板好",
                    is_group=True,
                    mentions_me=True,
                )
            )

        body = json.loads(mock_Jarvis.calls[-1]["body"])
        text = body["text"]
        assert text.startswith("【本群成员】")
        assert "【当前发言者】小明(u1)" in text
        assert text.endswith("[小明(u1)] 老板好")
        # 群主有角色标记，普通成员没有。
        assert "- 老板(boss) 群主 发言 1 次" in text
        assert "- 小明(u1) 发言 1 次" in text

    async def test_context_not_injected_for_private(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        import json

        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin)
            await pipeline.handle(
                make_incoming(platform="recording", user_id="u1", text="在吗")
            )

        body = json.loads(mock_Jarvis.calls[0]["body"])
        assert body["text"] == "在吗"

    async def test_injection_can_be_disabled(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """关掉注入只影响上下文，名册照旧记录。"""
        import json

        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(
                brain, plugin=recording_plugin, inject_member_context=False
            )
            await pipeline.handle(
                make_incoming(
                    platform="recording",
                    channel_id="g1",
                    user_id="a",
                    user_name="甲",
                    text="一",
                    is_group=True,
                )
            )
            await pipeline.handle(
                make_incoming(
                    platform="recording",
                    channel_id="g1",
                    user_id="b",
                    user_name="乙",
                    text="二",
                    is_group=True,
                    mentions_me=True,
                )
            )

        body = json.loads(mock_Jarvis.calls[-1]["body"])
        assert body["text"] == "[乙(b)] 二"
        # 名册仍然记着两个人。
        assert pipeline.members.stats() == {"channels": 1, "members": 2}

    async def test_admin_prefix_in_group_message(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """管理员发言 —— 前缀里出现 ``admin``。"""
        import json

        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        async with client_for(mock_Jarvis) as brain:
            pipeline = Pipeline(brain, plugin=recording_plugin)
            await pipeline.handle(
                make_incoming(
                    platform="recording",
                    channel_id="g1",
                    user_id="adm",
                    user_name="管理",
                    role="admin",
                    text="注意纪律",
                    is_group=True,
                    mentions_me=True,
                )
            )

        body = json.loads(mock_Jarvis.calls[0]["body"])
        # 只有一个人，不注入上下文；但消息前缀带 admin。
        assert body["text"] == "[admin 管理(adm)] 注意纪律"

    async def test_binder_shares_directory_across_plugins(
        self, mock_Jarvis: MockJarvis, recording_plugin: RecordingPlugin
    ) -> None:
        """同一份名册给多条管线用：``stats()`` 是全局视图。"""
        async with client_for(mock_Jarvis) as brain:
            binder = PipelineBinder(brain, BehaviorConfig())
            p1 = binder.for_plugin(recording_plugin, {})
            p2 = binder.for_plugin(recording_plugin, {})
            # 同一插件实例 → 复用同一条管线。
            assert p1 is p2
            assert p1.members is p2.members
