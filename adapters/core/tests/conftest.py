"""测试公用夹具。

三样东西在这里造：
1. ``sys.path`` 补丁（让 ``import jarvis_adapter`` 不依赖安装）
2. 可配置的假插件（记录 start/stop/send 调用）
3. 本地 aiohttp mock server（真正跑一次 HTTP 往返，而不是 patch 掉 aiohttp
   的内部方法——后者会掩盖「超时参数到底传给谁了」这类错误）
"""

from __future__ import annotations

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
