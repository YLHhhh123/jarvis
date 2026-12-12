"""动作端点（``action_server``）的真实 HTTP 测试。

为什么用 ``aiohttp.test_utils`` 起真服务而不是 mock 掉 ``request``：
被测的是**协议形状**（状态码、JSON 字段、路径里的 id 校验），而 mock 掉
请求对象后这些一个都验不到。

这里守的是执行部真正依赖的四件事：

1. ``POST /v1/adapter/{id}/action`` 的 body 形状与响应形状。
2. **不支持的动作回 200 + ok=false**（不是 4xx —— 那会被当成可重试错误）。
3. 请求体坏了回 400（那是调用方的错，重试无用）。
4. 路径里的 id 与本进程不一致时拒绝（不跨适配器转发）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

_CORE_ROOT = Path(__file__).resolve().parent.parent
if str(_CORE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CORE_ROOT))

from jarvis_adapter.action_server import ACTION_PATH, ActionServer, make_action_app  # noqa: E402
from jarvis_adapter.actions import PlatformActionHandler  # noqa: E402
from jarvis_adapter.message import OutgoingMessage  # noqa: E402
from jarvis_adapter.plugin import AdapterPlugin  # noqa: E402


class FakePlatform(AdapterPlugin):
    name = "fakeplat"
    version = "1.0.0"

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[OutgoingMessage] = []

    async def start(self) -> None:  # pragma: no cover
        pass

    async def stop(self) -> None:  # pragma: no cover
        pass

    async def send(self, msg: OutgoingMessage) -> None:
        self.sent.append(msg)


@pytest.fixture
async def client():
    plugin = FakePlatform()
    handler = PlatformActionHandler(plugin)
    app = make_action_app(handler, adapter_id="qq-main")
    server = TestServer(app)
    async with TestClient(server) as c:
        c.plugin = plugin  # type: ignore[attr-defined]
        yield c


PATH = ACTION_PATH.format(adapter_id="qq-main")


class TestActionEndpoint:
    async def test_send_text_roundtrip(self, client):
        resp = await client.post(
            PATH,
            json={"action": "message.send_text", "params": {"chat_id": "1", "text": "你好"}},
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is True
        assert body["result"]["sent"] is True
        assert body["result"]["chars"] == 2
        assert len(client.plugin.sent) == 1
        assert client.plugin.sent[0].text == "你好"

    async def test_session_context_roundtrip(self, client):
        resp = await client.post(
            PATH,
            json={"action": "session.context", "params": {"session_id": "qq:group:99"}},
        )
        body = await resp.json()
        assert body["ok"] is True
        assert body["result"]["platform"] == "qq"
        assert body["result"]["group_id"] == "99"
        assert body["result"]["is_group"] is True

    async def test_unsupported_action_is_200_with_ok_false(self, client):
        """**关键**：不支持的动作不能回 4xx —— 执行部会把它当可重试错误。"""
        resp = await client.post(
            PATH, json={"action": "qq.send_like", "params": {"user_id": 1}}
        )
        assert resp.status == 200, "业务性「不支持」是正常回答，不是 HTTP 错误"
        body = await resp.json()
        assert body["ok"] is False
        assert "qq.send_like" in body["error"]

    async def test_action_error_is_200_with_ok_false(self, client):
        resp = await client.post(
            PATH, json={"action": "message.send_text", "params": {"chat_id": "", "text": "x"}}
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is False
        assert "chat_id" in body["error"]

    async def test_bad_json_is_400(self, client):
        resp = await client.post(PATH, data="not json", headers={"Content-Type": "application/json"})
        assert resp.status == 400
        body = await resp.json()
        assert body["ok"] is False

    async def test_non_object_body_is_400(self, client):
        resp = await client.post(PATH, json=["a", "b"])
        assert resp.status == 400

    async def test_missing_action_is_400(self, client):
        resp = await client.post(PATH, json={"params": {}})
        assert resp.status == 400
        body = await resp.json()
        assert "action" in body["error"]

    async def test_bad_params_type_is_400(self, client):
        resp = await client.post(PATH, json={"action": "message.send_text", "params": "x"})
        assert resp.status == 400

    async def test_wrong_adapter_id_rejects(self, client):
        """路径 id 不匹配 → 400（不跨适配器转发）。"""
        resp = await client.post(
            ACTION_PATH.format(adapter_id="other"),
            json={"action": "message.send_text", "params": {"chat_id": "1", "text": "x"}},
        )
        assert resp.status == 400
        body = await resp.json()
        assert "other" in body["error"]

    async def test_health_lists_actions(self, client):
        resp = await client.get("/v1/adapter/health")
        body = await resp.json()
        assert body["ok"] is True
        assert body["adapter_id"] == "qq-main"
        assert "message.send_text" in body["actions"]

    async def test_empty_params_defaults_to_object(self, client):
        """``params`` 省略时按空对象处理：``session.context`` 之类不需要参数。"""
        resp = await client.post(PATH, json={"action": "message.send_text"})
        body = await resp.json()
        assert body["ok"] is False, "缺 chat_id 应当失败"
        assert "chat_id" in body["error"]


class TestActionServerLifecycle:
    async def test_port_zero_is_disabled(self):
        server = ActionServer(
            PlatformActionHandler(FakePlatform()), adapter_id="x", port=0
        )
        assert not server.enabled
        assert await server.start() == 0
        assert server.base_url == ""
        assert "未启用" in server.describe()
        await server.stop()

    async def test_start_stop_real_port(self):
        server = ActionServer(
            PlatformActionHandler(FakePlatform()), adapter_id="x", port=0
        )
        # 手工设一个可用端口：用 0 探一个再传进来（aiohttp 的 0 是随机，
        # 但本类的 0 表达「不启用」，所以这里必须显式给一个数）。
        import socket

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        server = ActionServer(
            PlatformActionHandler(FakePlatform()), adapter_id="x", port=port
        )
        actual = await server.start()
        assert actual == port
        assert server.base_url == f"http://127.0.0.1:{port}"
        assert str(port) in server.describe()

        # 真的能连
        import aiohttp

        async with aiohttp.ClientSession() as session:
            async with session.get(f"{server.base_url}/v1/adapter/health") as resp:
                body = await resp.json()
                assert body["ok"] is True

        await server.stop()
        assert server.base_url == ""

    async def test_start_is_idempotent(self):
        import socket

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        server = ActionServer(
            PlatformActionHandler(FakePlatform()), adapter_id="x", port=port
        )
        first = await server.start()
        second = await server.start()
        assert first == second
        await server.stop()
        # 二次 stop 是幂等的
        await server.stop()
