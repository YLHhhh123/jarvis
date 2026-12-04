"""测试公用夹具。

三样东西在这里造：
1. ``sys.path`` 补丁（让 ``import jarvis_adapter`` 不依赖安装）
2. 可配置的假插件（记录 start/stop/send 调用）
3. 本地 aiohttp mock server（真正跑一次 HTTP 往返，而不是 patch 掉 aiohttp
   的内部方法——后者会掩盖「超时参数到底传给谁了」这类错误）
"""

from __future__ import annotations

import os
import socket
import sys
from pathlib import Path
from typing import Any

# 让 tests/ 能 import 到同级的 jarvis_adapter 包（不要求 pip install -e）。
_CORE_ROOT = Path(__file__).resolve().parent.parent
if str(_CORE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CORE_ROOT))

import aiohttp  # noqa: E402
import pytest  # noqa: E402
from aiohttp import web  # noqa: E402

from jarvis_adapter.message import IncomingMessage, OutgoingMessage  # noqa: E402
from jarvis_adapter.plugin import AdapterPlugin  # noqa: E402


# --------------------------------------------------------------------------- #
# 环境隔离
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def _isolate_jarvis_env(monkeypatch: pytest.MonkeyPatch):
    """隔离 ``jarvis_adapter__`` 环境变量。

    为什么要 autouse：这些变量是**进程级**的，一个用例 setenv 之后如果没清，
    下一个用例会读到上一个用例的值。症状是「失败用例随机漂移」，而且单独跑
    那个用例永远是绿的 —— 最难查的一类故障。

    注意这里清的是**外层 shell 传进来的**变量（比如开发者为了试配置 export
    过 ``jarvis_adapter__CORE__JARVIS__BASE_URL``），不是用例自己 setenv 的：
    ``monkeypatch`` 在每个用例结束后会自动回滚，所以用例内的改动本来就不会
    泄漏出去，真正危险的是「进程启动时就带着」的那批。
    """
    for key in list(os.environ):
        if key.lower().startswith("jarvis_adapter__"):
            monkeypatch.delenv(key, raising=False)
    yield


_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


@pytest.fixture(autouse=True)
def _bypass_proxy_for_loopback(monkeypatch: pytest.MonkeyPatch):
    """让回环地址永远不走代理。

    为什么必须加：被测代码为了支持「必须走代理才能出网」的环境，用的是
    ``trust_env=True`` 的 session —— 它会读 ``HTTP_PROXY``。可是测试里的假
    服务全在 ``127.0.0.1`` 上，如果开发者宿主机 export 了 ``HTTP_PROXY`` 而
    ``NO_PROXY`` 又没覆盖回环，请求就会被塞进代理，症状是本地 mock 全部超时
    / 502，且只在「开了代理的机器」上复现。

    这里只补齐 ``NO_PROXY`` 的回环项，不动用例自己的断言。
    """
    existing = os.environ.get("NO_PROXY", "") or os.environ.get("no_proxy", "")
    parts = [p.strip() for p in existing.split(",") if p.strip()]
    for host in _LOOPBACK_HOSTS:
        if host not in parts:
            parts.append(host)
    merged = ",".join(parts)
    monkeypatch.setenv("NO_PROXY", merged)
    monkeypatch.setenv("no_proxy", merged)
    yield


def free_port() -> int:
    """取一个当前空闲的端口。

    为什么不硬编码：CI 或本机可能已有服务占用该端口，症状是
    「单独跑绿、一起跑红」，换台机器就复现不了。
    注意：这只探测可用性，真正绑定时仍可能被抢占 ——
    所以绑定后要用实际端口（``server.sockets[0].getsockname()[1]``），
    而不是假设就是探测到的那个。

    **能用 ``port=0`` 的地方优先用 0**：0 由内核在 bind 那一刻原子分配，
    连「探测完到绑定前被抢」这个窗口都不存在。这个函数只留给那些
    「必须先知道端口号才能拼 URL、且不方便从对象里读回来」的场合。
    """
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --------------------------------------------------------------------------- #
# 假插件
# --------------------------------------------------------------------------- #


class RecordingPlugin(AdapterPlugin):
    """记录一切的最小插件。"""

    name = "recording"
    version = "9.9.9"
    description = "测试用"

    def __init__(self) -> None:
        super().__init__()
        self.started = 0
        self.stopped = 0
        self.sent: list[OutgoingMessage] = []
        self.emitted: list[IncomingMessage] = []
        self.fail_stop_times = 0
        self.stop_delay = 0.0
        self.start_error: Exception | None = None
        self.send_error: Exception | None = None

    async def start(self) -> None:
        if self.start_error is not None:
            raise self.start_error
        self.started += 1

    async def stop(self) -> None:
        if self.stop_delay:
            import asyncio

            await asyncio.sleep(self.stop_delay)
        if self.fail_stop_times > 0:
            self.fail_stop_times -= 1
            raise RuntimeError("模拟 stop 失败")
        self.stopped += 1

    async def send(self, msg: OutgoingMessage) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(msg)

    async def push(self, msg: IncomingMessage) -> None:
        """测试里模拟「插件收到一条消息」。"""
        self.emitted.append(msg)
        await self.emit(msg)


def make_incoming(**overrides: Any) -> IncomingMessage:
    """造一条合法消息，只改需要改的字段。"""
    base: dict[str, Any] = {
        "platform": "test",
        "channel_id": "chan-1",
        "user_id": "user-1",
        "text": "你好",
    }
    base.update(overrides)
    return IncomingMessage(**base)


# --------------------------------------------------------------------------- #
# 本地 HTTP mock server
# --------------------------------------------------------------------------- #


class MockJarvis:
    """一个能按脚本回应的本地 Jarvis 桩。

    ``routes`` 的值可以是：

    - ``int``：只回状态码 + 固定 JSON 体
    - ``(status, dict)``：状态码 + JSON 体
    - 可调用对象 ``async (request) -> web.Response``：完全自定义
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.routes: dict[str, Any] = {}
        self.delay: float = 0.0
        self._runner: web.AppRunner | None = None
        self.base_url: str = ""

    async def __aenter__(self) -> "MockJarvis":
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    def on(self, path: str, response: Any) -> None:
        self.routes[path] = response

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        import asyncio

        path = "/" + request.match_info["tail"]
        body = await request.text()
        self.calls.append(
            {
                "method": request.method,
                "path": path,
                "body": body,
                "headers": dict(request.headers),
            }
        )
        if self.delay:
            await asyncio.sleep(self.delay)

        scripted = self.routes.get(path)
        if scripted is None:
            return web.json_response({"error": "not scripted", "path": path}, status=404)
        if callable(scripted):
            return await scripted(request)
        if isinstance(scripted, int):
            return web.json_response({"error": "scripted"}, status=scripted)
        status, payload = scripted
        return web.json_response(payload, status=status)

    @property
    def call_count(self) -> int:
        return len(self.calls)


@pytest.fixture
async def mock_Jarvis() -> Any:
    """本地 mock Jarvis，自动起停。"""
    async with MockJarvis() as server:
        yield server


@pytest.fixture
def recording_plugin() -> RecordingPlugin:
    return RecordingPlugin()


def aiohttp_available() -> bool:
    return aiohttp is not None
