"""``registrar.py``：向 Nexus 报到、心跳、下线。

测试策略与 ``test_brain.py`` 一致：用真的本地 aiohttp server，
不 patch ``ClientSession``。理由同样是「重试到底发没发出去」这类问题
只在真往返里看得见。

时间全部注入（``sleep``）：心跳节奏靠 sleep，真等 30 秒的测试会被所有人
从 CI 里删掉。``FakeSleep`` 前段不阻塞（首次注册要顺序跑完），
``pump()`` 之后才变成「一次放行一轮」的闸门 —— 这样心跳轮数完全确定，
既不真等，也不会因为空转而饿死事件循环。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable

import pytest
from aiohttp import web

from jarvis_adapter.brain import BrainClient
from jarvis_adapter.registrar import (
    DEFAULT_HEARTBEAT_INTERVAL,
    REGISTER_RETRY_BACKOFF,
    AdapterRegistrar,
)

from .conftest import MockJarvis, RecordingPlugin


class FakeSleep:
    """**闸门型**假 sleep：默认全关，测试显式放行。

    为什么默认要关：心跳循环是 ``while not stopped: sleep → 发一次``。
    如果注入一个「立刻返回」的 sleep，循环会以最大速度空转并发出无限多个
    真实 HTTP 请求 —— 本模块第一版测试就是这样挂死的（不是理论风险）。

    所以这里反过来：默认阻塞，``pump(n)`` 精确放行 n 轮。轮数完全确定，
    既不真等也不会空转。
    """

    def __init__(self) -> None:
        self.calls: list[float] = []
        self._q: asyncio.Queue[None] = asyncio.Queue()

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        await self._q.get()

    async def pump(self, rounds: int, timeout: float = 5.0) -> None:
        """放行 ``rounds`` 轮心跳，每轮都确认循环真的前进了一次。"""
        loop = asyncio.get_running_loop()
        for _ in range(rounds):
            before = len(self.calls)
            self._q.put_nowait(None)
            deadline = loop.time() + timeout
            while len(self.calls) <= before:
                if loop.time() > deadline:
                    raise AssertionError("心跳没有前进（可能被卡住或已停止）")
                await asyncio.sleep(0.001)

    def release(self) -> None:
        """放行一次，不等确认（用于 ``stop()`` 之前解除最后一轮阻塞）。"""
        self._q.put_nowait(None)


class TestRegistrarActions:
    """注册时上报的 ``actions`` 字段。"""

    async def test_payload_has_actions_when_callback_given(self):
        async with MockJarvis() as server:
            server.on("/v1/adapter/register", (200, {"ok": True}))
            plugin = RecordingPlugin()
            reg = AdapterRegistrar(
                _client(server),
                actions=lambda _name: ["message.send_text", "session.context"],
                sleep=FastSleep(),
                retry_sleep=FastSleep(),
            )
            reg.attach([plugin])
            await reg.start()
            try:
                posts = _posts(server, "/v1/adapter/register")
                assert posts, "应当至少发过一次注册"
                payload = json.loads(posts[0]["body"])
                assert payload["actions"] == ["message.send_text", "session.context"]
            finally:
                await reg.stop()

    async def test_payload_has_empty_actions_without_callback(self):
        """**向后兼容**：不传回调 → 空数组 → 执行部永远不会选中它。"""
        async with MockJarvis() as server:
            server.on("/v1/adapter/register", (200, {"ok": True}))
            reg = AdapterRegistrar(
                _client(server), sleep=FastSleep(), retry_sleep=FastSleep()
            )
            reg.attach([RecordingPlugin()])
            await reg.start()
            try:
                payload = json.loads(_posts(server, "/v1/adapter/register")[0]["body"])
                assert payload["actions"] == []
            finally:
                await reg.stop()


class FastSleep:
    """**不阻塞**的假 sleep，只记账。

    给「首次注册退避」用：那条路径是顺序 await 的，必须能立刻走完，
    否则 ``start()`` 永远不返回。它绝不会被心跳循环用到 —— 两个 sleep
    是**分开注入**的（见 ``AdapterRegistrar`` 的 ``retry_sleep`` 参数）。
    """

    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        # 让出一次调度：即便不真等，也要给其它 task 机会跑，
        # 否则在同一线程里连续 await 一个空协程会让别的 task 永远排不上。
        await asyncio.sleep(0)


def _client(server: MockJarvis) -> BrainClient:
    return BrainClient(server.base_url, max_retries=0, retry_backoff=(0.0,))


def _plugin() -> RecordingPlugin:
    return RecordingPlugin()


def _posts(server: MockJarvis, path: str = "/v1/adapter/register") -> list[dict[str, Any]]:
    return [c for c in server.calls if c["path"] == path]


async def wait_until(cond: Callable[[], bool], *, timeout: float = 5.0, what: str = "") -> None:
    """轮询等待一个可观察条件成立。

    为什么需要它：``FakeSleep.pump()`` 只能确认「心跳循环走过了 sleep」，
    而真正的那次 POST 还在飞行中。断言立刻读 ``stats`` 会撞上一个**竞态** ——
    测试挂不挂取决于调度顺序，这正是最该避免的一类不稳定测试。
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        if loop.time() > deadline:
            raise AssertionError(f"等待超时: {what or cond}")
        await asyncio.sleep(0.002)


# --------------------------------------------------------------------------- #
# 注册成功
# --------------------------------------------------------------------------- #


class TestRegisterSuccess:
    async def test_first_register_succeeds(self, mock_Jarvis: MockJarvis) -> None:
        """13. 首次注册成功：真的发出一次 POST。"""
        mock_Jarvis.on(
            "/v1/adapter/register",
            (
                200,
                {
                    "ok": True,
                    "adapter": {"id": "recording"},
                    "heartbeat_interval_secs": 30,
                    "liveness_ttl_ms": 90000,
                },
            ),
        )
        sleep = FakeSleep()
        async with _client(mock_Jarvis) as brain:
            reg = AdapterRegistrar(brain, sleep=sleep, retry_sleep=FastSleep())
            await reg.start([_plugin()])
            assert reg.registered_ids == ["recording"]
            assert reg.stats["registered"] == 1
            assert reg.running
            await reg.stop()

        posts = _posts(mock_Jarvis)
        assert len(posts) == 1, "首次注册只发一次（心跳任务还卡在 sleep 上）"
        body = json.loads(posts[0]["body"])
        assert body["id"] == "recording"
        assert body["platform"] == "recording"

    async def test_payload_contains_identity_and_voice(self, mock_Jarvis: MockJarvis) -> None:
        """18. 注册信息含 platform / version / voice 能力。"""
        mock_Jarvis.on("/v1/adapter/register", (200, {"ok": True, "adapter": {}}))
        async with _client(mock_Jarvis) as brain:
            reg = AdapterRegistrar(brain, sleep=FakeSleep(), platform="qq", version="2.0.0")
            await reg.start([_plugin()])
            await reg.stop()

        body = json.loads(_posts(mock_Jarvis)[0]["body"])
        assert body["platform"] == "qq"
        assert body["version"] == "2.0.0"
        # RecordingPlugin 没覆盖 supports_voice → False。
        assert body["voice_output"] is False
        # 框架对所有平台统一做 STT，所以「能收语音」恒为 True。
        assert body["voice_input"] is True

    async def test_version_falls_back_to_plugin_class_attr(self) -> None:
        """没显式传 version 时取插件自报的（9.9.9），不是空串。"""
        brain = BrainClient("http://127.0.0.1:1")
        try:
            reg = AdapterRegistrar(brain, sleep=FakeSleep())
            payload = reg._payload_for(_plugin())  # noqa: SLF001
        finally:
            await brain.aclose()
        assert payload["version"] == "9.9.9"
        assert payload["display_name"] == "测试用"

    async def test_voice_output_follows_plugin_capability(self) -> None:
        """能发语音的插件，voice_output 必须是 True（不能写死 False）。"""

        class VoicePlugin(RecordingPlugin):
            name = "voicey"

            @property
            def supports_voice(self) -> bool:
                return True

        brain = BrainClient("http://127.0.0.1:1")
        try:
            reg = AdapterRegistrar(brain, sleep=FakeSleep())
            payload = reg._payload_for(VoicePlugin())  # noqa: SLF001
        finally:
            await brain.aclose()
        assert payload["voice_output"] is True

    async def test_active_sessions_callback_is_read_each_beat(
        self, mock_Jarvis: MockJarvis
    ) -> None:
        """会话数是回调，每次心跳都读最新值（不是构造时快照）。"""
        mock_Jarvis.on("/v1/adapter/register", (200, {"ok": True}))
        counter = {"n": 1}
        sleep = FakeSleep()
        async with _client(mock_Jarvis) as brain:
            reg = AdapterRegistrar(brain, sleep=sleep, retry_sleep=FastSleep(), active_sessions=lambda: counter["n"])
            await reg.start([_plugin()])
            counter["n"] = 7
            await sleep.pump(1)
            await reg.stop()

        bodies = [json.loads(c["body"]) for c in _posts(mock_Jarvis)]
        assert bodies[0]["active_sessions"] == 1
        assert bodies[1]["active_sessions"] == 7, "第二次心跳应读到新值"


# --------------------------------------------------------------------------- #
# Nexus 没起
# --------------------------------------------------------------------------- #


class TestNexusDown:
    async def test_start_only_warns_when_nexus_down(self) -> None:
        """14. Nexus 没起时只 warn 不抛（这条是硬约束）。"""
        # 指向一个几乎不可能有服务的端口：连不上 → BrainUnavailable。
        # 用 port 1 而不是 mock：真实场景就是「连接被拒绝」。
        brain = BrainClient("http://127.0.0.1:1", max_retries=0, retry_backoff=(0.0,))
        retry = FastSleep()
        reg = AdapterRegistrar(brain, sleep=FakeSleep(), retry_sleep=retry)
        try:
            # 不抛就是通过。
            await reg.start([_plugin()])
            assert reg.registered_ids == ["recording"], "失败也要记下待注册清单"
            assert reg.stats["failures"] > 0
            assert reg.running, "心跳任务照常起 —— Nexus 后来起来能自动接上"
            # 首次 + 3 次退避：退避 sleep 被调用 3 次（第一次 delay 是 0）。
            assert retry.calls == list(REGISTER_RETRY_BACKOFF), (
                f"首次注册应按 {REGISTER_RETRY_BACKOFF} 退避，实际 {retry.calls}"
            )
        finally:
            await reg.stop()
            await brain.aclose()

    async def test_heartbeat_failure_retries_next_cycle(self, mock_Jarvis: MockJarvis) -> None:
        """17. 心跳失败不放弃：下一轮接着发。"""
        state = {"n": 0}

        async def flaky(request: Any) -> web.Response:
            state["n"] += 1
            if state["n"] <= 2:
                return web.json_response({"error": "boom"}, status=500)
            return web.json_response({"ok": True})

        mock_Jarvis.on("/v1/adapter/register", flaky)
        sleep = FakeSleep()
        async with _client(mock_Jarvis) as brain:
            reg = AdapterRegistrar(brain, sleep=sleep, retry_sleep=FastSleep())
            # 首次注册：500 → 退避 → 500 → 退避 → 200。
            await reg.start([_plugin()])
            assert reg.stats["registered"] >= 1, "退避重试应最终成功"
            assert state["n"] == 3

            # 心跳再来两轮：都成功。说明循环没因为先前失败而退出。
            await sleep.pump(2)
            assert state["n"] == 5
            await reg.stop()

    async def test_heartbeat_survives_failure_then_recovers(
        self, mock_Jarvis: MockJarvis
    ) -> None:
        """心跳途中失败一次，下一轮仍然发出（循环没死）。"""
        state = {"fail": False}

        async def toggle(request: Any) -> web.Response:
            if state["fail"]:
                return web.json_response({"error": "boom"}, status=503)
            return web.json_response({"ok": True})

        mock_Jarvis.on("/v1/adapter/register", toggle)
        sleep = FakeSleep()
        async with _client(mock_Jarvis) as brain:
            reg = AdapterRegistrar(brain, sleep=sleep, retry_sleep=FastSleep())
            await reg.start([_plugin()])
            before = len(_posts(mock_Jarvis))

            state["fail"] = True
            await sleep.pump(1)
            await wait_until(lambda: reg.stats["failures"] >= 1, what="失败计数")
            assert reg.stats["failures"] >= 1

            state["fail"] = False
            before_ok = reg.stats["registered"]
            await sleep.pump(1)
            await wait_until(
                lambda: reg.stats["registered"] > before_ok, what="恢复后的成功计数"
            )
            await reg.stop()

        after = len(_posts(mock_Jarvis))
        assert after == before + 2, "失败一轮 + 成功一轮都要真的发出去"
        assert reg.running is False

    async def test_stdio_transport_rejects_registration(self) -> None:
        """stdio 没有注册表：明确报错（不是静默成功）。"""
        from jarvis_adapter.errors import BrainBadRequest
        from jarvis_adapter.transport import StdioTransport

        transport = StdioTransport(("definitely-not-a-real-binary-xyz",))
        with pytest.raises(BrainBadRequest, match="stdio"):
            await transport.request("/v1/adapter/register", {"id": "x"})


# --------------------------------------------------------------------------- #
# 心跳节奏
# --------------------------------------------------------------------------- #


class TestHeartbeat:
    async def test_heartbeat_fires_on_interval(self, mock_Jarvis: MockJarvis) -> None:
        """15. 心跳按间隔发送，且间隔来自服务端。"""
        mock_Jarvis.on(
            "/v1/adapter/register",
            (200, {"ok": True, "heartbeat_interval_secs": 7, "liveness_ttl_ms": 21000}),
        )
        sleep = FakeSleep()
        async with _client(mock_Jarvis) as brain:
            reg = AdapterRegistrar(brain, sleep=sleep, retry_sleep=FastSleep(), interval=DEFAULT_HEARTBEAT_INTERVAL)
            await reg.start([_plugin()])
            # 服务端说 7 秒 → 采用它，不是本地的 30。
            assert reg.effective_interval == 7.0
            assert reg._server_ttl_ms == 21000  # noqa: SLF001

            await sleep.pump(3)
            await reg.stop()

        # 首次 + 3 轮心跳 = 4 次 POST。
        assert len(_posts(mock_Jarvis)) == 4
        # 每次等待都应该是服务端给的 7 秒。
        assert set(sleep.calls) == {7.0}, f"间隔应全为 7s，实际 {sleep.calls}"
        # 循环结构是「先等再发」，所以停下时它正等第 4 次 —— 比心跳轮数多一个。
        assert len(sleep.calls) >= 3
        assert reg.stats["heartbeats"] == 3

    async def test_heartbeat_uses_local_default_without_server_hint(
        self, mock_Jarvis: MockJarvis
    ) -> None:
        """服务端不回间隔时用本地默认 30 秒（老版本 Nexus / mock）。"""
        mock_Jarvis.on("/v1/adapter/register", (200, {"ok": True}))
        sleep = FakeSleep()
        async with _client(mock_Jarvis) as brain:
            reg = AdapterRegistrar(brain, sleep=sleep, retry_sleep=FastSleep())
            await reg.start([_plugin()])
            assert reg.effective_interval == DEFAULT_HEARTBEAT_INTERVAL
            await sleep.pump(1)
            await reg.stop()
        assert set(sleep.calls) == {DEFAULT_HEARTBEAT_INTERVAL}


# --------------------------------------------------------------------------- #
# 下线
# --------------------------------------------------------------------------- #


class TestUnregister:
    async def test_stop_unregisters_all(self, mock_Jarvis: MockJarvis) -> None:
        """16. stop 时 unregister（每个已注册的插件各一次 DELETE）。"""
        mock_Jarvis.on("/v1/adapter/register", (200, {"ok": True}))
        mock_Jarvis.on("/v1/adapter/recording", (200, {"ok": True, "removed": True}))
        async with _client(mock_Jarvis) as brain:
            reg = AdapterRegistrar(brain, sleep=FakeSleep())
            await reg.start([_plugin()])
            await reg.stop()

        deletes = [c for c in mock_Jarvis.calls if c["method"] == "DELETE"]
        assert len(deletes) == 1
        assert deletes[0]["path"] == "/v1/adapter/recording"
        assert reg.registered_ids == [], "下线后清单应清空"
        assert not reg.running

    async def test_stop_warns_when_server_errors(self, mock_Jarvis: MockJarvis) -> None:
        """Nexus 在 stop 之前出问题：只 warn，不抛。"""
        mock_Jarvis.on("/v1/adapter/register", (200, {"ok": True}))
        mock_Jarvis.on("/v1/adapter/recording", (500, {"error": "down"}))
        async with _client(mock_Jarvis) as brain:
            reg = AdapterRegistrar(brain, sleep=FakeSleep())
            await reg.start([_plugin()])
            # 不抛就是通过：服务端 90 秒后会自己清掉。
            await reg.stop()
        assert reg.registered_ids == []

    async def test_double_start_does_not_double_heartbeat(self, mock_Jarvis: MockJarvis) -> None:
        """重复 start 不该起第二个心跳任务（会让频率翻倍）。"""
        mock_Jarvis.on("/v1/adapter/register", (200, {"ok": True}))
        async with _client(mock_Jarvis) as brain:
            reg = AdapterRegistrar(brain, sleep=FakeSleep())
            await reg.start([_plugin()])
            task = reg._task  # noqa: SLF001
            await reg.start([_plugin()])
            assert reg._task is task, "第二次 start 不该换任务"  # noqa: SLF001
            await reg.stop()

    async def test_stop_clears_state_and_allows_restart(self, mock_Jarvis: MockJarvis) -> None:
        """stop 之后能再 start（幂等收尾 + 可再生）。"""
        mock_Jarvis.on("/v1/adapter/register", (200, {"ok": True}))
        mock_Jarvis.on("/v1/adapter/recording", (200, {"ok": True, "removed": True}))
        async with _client(mock_Jarvis) as brain:
            reg = AdapterRegistrar(brain, sleep=FakeSleep())
            await reg.start([_plugin()])
            await reg.stop()
            await reg.start([_plugin()])
            assert reg.running
            assert reg.registered_ids == ["recording"]
            await reg.stop()


# --------------------------------------------------------------------------- #
# BrainClient 的三个方法
# --------------------------------------------------------------------------- #


class TestBrainClientRegistry:
    async def test_list_adapters_returns_raw_dicts(self, mock_Jarvis: MockJarvis) -> None:
        mock_Jarvis.on(
            "/v1/adapters",
            (200, {"ok": True, "count": 1, "adapters": [{"id": "qq-main", "platform": "qq"}]}),
        )
        async with _client(mock_Jarvis) as brain:
            adapters = await brain.list_adapters()
        assert adapters == [{"id": "qq-main", "platform": "qq"}]

    async def test_unregister_missing_returns_false(self, mock_Jarvis: MockJarvis) -> None:
        """服务端对不存在的 id 回 removed:false（不是 404）。"""
        mock_Jarvis.on("/v1/adapter/ghost", (200, {"ok": True, "removed": False}))
        async with _client(mock_Jarvis) as brain:
            assert await brain.unregister_adapter("ghost") is False

    async def test_register_rejects_empty_id_locally(self) -> None:
        """空 id 本地就挡掉，不发出去换一个 400。"""
        from jarvis_adapter.errors import BrainBadRequest

        brain = BrainClient("http://127.0.0.1:1")
        try:
            with pytest.raises(BrainBadRequest, match="id 不能为空"):
                await brain.register_adapter({"id": "  "})
        finally:
            await brain.aclose()

    async def test_register_4xx_is_bad_request_not_retried(
        self, mock_Jarvis: MockJarvis
    ) -> None:
        """4xx 立即抛，不重试（重发 100 次还是 400）。"""
        from jarvis_adapter.errors import BrainBadRequest

        mock_Jarvis.on("/v1/adapter/register", (400, {"error": "bad"}))
        async with _client(mock_Jarvis) as brain:
            with pytest.raises(BrainBadRequest):
                await brain.register_adapter({"id": "x", "platform": "qq"})
        assert len(_posts(mock_Jarvis)) == 1, "4xx 不该重试"


# --------------------------------------------------------------------------- #
# 接线：_total_active_sessions
# --------------------------------------------------------------------------- #


class TestBinderWiring:
    def test_pipelines_snapshot_is_a_list(self) -> None:
        """``pipelines()`` 返回快照，遍历时不会被并发改表打断。"""
        from jarvis_adapter.pipeline import PipelineBinder
        from jarvis_adapter.router import BehaviorConfig

        brain = BrainClient("http://127.0.0.1:1")
        binder = PipelineBinder(brain, BehaviorConfig())
        assert binder.pipelines() == []

        plugin = _plugin()
        binder.for_plugin(plugin, {})
        snap = binder.pipelines()
        assert isinstance(snap, list)
        assert len(snap) == 1
        # 同一插件再取一次不新增。
        binder.for_plugin(plugin, {})
        assert len(binder.pipelines()) == 1

    def test_total_active_sessions_sums_pipelines(self) -> None:
        """总会话数 = 各管线之和（不是取最大）。"""
        from jarvis_adapter.main import _total_active_sessions
        from jarvis_adapter.pipeline import PipelineBinder
        from jarvis_adapter.router import BehaviorConfig

        brain = BrainClient("http://127.0.0.1:1")
        binder = PipelineBinder(brain, BehaviorConfig())
        p1 = binder.for_plugin(_plugin(), {})
        p2 = binder.for_plugin(
            type("Second", (RecordingPlugin,), {"name": "second"})(), {}
        )
        # 直接改内部计数器：这里要验的是「求和」这条规则，不是锁的行为。
        p1._gates["a"] = None  # type: ignore[assignment]  # noqa: SLF001
        p2._gates["b"] = None  # type: ignore[assignment]  # noqa: SLF001
        p2._gates["c"] = None  # type: ignore[assignment]  # noqa: SLF001
        assert _total_active_sessions(binder) == 3
