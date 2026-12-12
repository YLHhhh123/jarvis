"""平台动作的**生产装配**测试。

# 为什么这几条必须存在

``actions.py`` / ``action_server.py`` 的单元测试全绿，插件侧的 `platform_api`
也全绿，但 49 个插件仍然是 partial —— 因为**中间那段装配从来没被接上**：

- `main.py` 不实例化 `ActionServer` → 没有监听端口；
- `AdapterRegistrar` 没传 `actions=` → 注册请求里 `actions` 恒为空数组；
- 执行部看到空数组 = 「老适配器」= **永不选中**；
- 插件于是拿到「没有在线适配器支持 message.send_text」，等到超时。

这三条都是「单元测试全绿、生产一条消息都发不出」的典型。本文件钉的就是
这段装配：**注册请求里的 actions 必须来自真实 handler**，且端点必须真的
能收 HTTP 并按路径选对插件。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

_CORE_ROOT = Path(__file__).resolve().parent.parent
if str(_CORE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CORE_ROOT))

from jarvis_adapter.action_server import ACTION_PATH, make_action_app  # noqa: E402
from jarvis_adapter.actions import GENERIC_ACTIONS, SUPPORTED_FRAMEWORK_ACTIONS  # noqa: E402
from jarvis_adapter.config import ActionsConfig, load_config  # noqa: E402
from jarvis_adapter.main import ActionRegistry  # noqa: E402
from jarvis_adapter.message import OutgoingMessage  # noqa: E402
from jarvis_adapter.plugin import AdapterPlugin  # noqa: E402
from jarvis_adapter.registrar import AdapterRegistrar  # noqa: E402


class FakePlugin(AdapterPlugin):
    """最小平台：记录 send 收到什么。"""

    name = "fakeplat"
    version = "1.0.0"

    def __init__(self, name: str | None = None) -> None:
        super().__init__()
        if name is not None:
            self.name = name
        self.sent: list[OutgoingMessage] = []

    async def start(self) -> None:  # pragma: no cover
        pass

    async def stop(self) -> None:  # pragma: no cover
        pass

    async def send(self, msg: OutgoingMessage) -> None:
        self.sent.append(msg)


# --------------------------------------------------------------------------- #
# ActionsConfig：配置必须能被读到
# --------------------------------------------------------------------------- #


class TestActionsConfig:
    def test_default_is_disabled(self):
        """缺省不启用。开端口是运维决策，升级不该悄悄多一个对外服务。"""
        cfg = ActionsConfig()
        assert cfg.enabled is False
        assert cfg.port == 0
        assert "未启用" in cfg.describe()

    def test_port_enables_and_describes_real_address(self):
        cfg = ActionsConfig(port=8788, host="0.0.0.0")
        assert cfg.enabled is True
        assert "0.0.0.0:8788" in cfg.describe()

    def test_bad_port_rejected(self):
        with pytest.raises(ValueError) as ctx:
            ActionsConfig(port=70000)
        assert "port" in str(ctx.value)

    def test_core_config_has_actions_section(self):
        assert hasattr(load_config(None), "core")
        assert isinstance(load_config(None).core.actions, ActionsConfig)

    def test_toml_section_is_parsed(self, tmp_path):
        """``[core.actions] port`` 必须真的读进来 —— 否则上面那条永远走缺省。"""
        p = tmp_path / "c.toml"
        p.write_bytes(
            b"[core.actions]\nport = 9911\nhost = \"127.0.0.1\"\n"
        )
        cfg = load_config(p)
        assert cfg.core.actions.port == 9911
        assert cfg.core.actions.enabled is True


# --------------------------------------------------------------------------- #
# ActionRegistry：注册清单必须来自真实 handler
# --------------------------------------------------------------------------- #


class TestActionRegistry:
    def test_unregistered_plugin_reports_no_actions(self):
        """没登记 = 空数组 = 执行部永不选中。这是「老适配器」语义。"""
        reg = ActionRegistry(port=0)
        assert reg.actions_for("qq") == []

    def test_registered_plugin_reports_framework_actions(self):
        reg = ActionRegistry(port=0)
        reg.register(FakePlugin("qq"))
        got = reg.actions_for("qq")
        # 「不依赖平台额外实现」的动作必须报上去，否则执行部无从选中。
        # 带媒体的两个不在内：它们要 `supports_media`（缺省 False），
        # 而 `FakePlugin` 没声明 —— 不能替平台声称它支持。
        for action in GENERIC_ACTIONS:
            assert action in got, f"{action} 没被上报，执行部永远不会选中本适配器"

    def test_plugin_without_call_action_does_not_claim_native_actions(self):
        """没实现 `call_action` 的平台不能声称支持 `qq.*` —— 否则执行部
        选中它、调用时才失败，插件看到的是「发不出去」而不是「不支持」。"""
        reg = ActionRegistry(port=0)
        reg.register(FakePlugin("qq"))
        got = set(reg.actions_for("qq"))
        assert "qq.send_like" not in got, "平台没实现 call_action，却声称支持原生动作"

    def test_multiple_plugins_get_separate_handlers(self):
        """一个进程挂多平台时，动作清单按插件分开（各自一张映射表）。"""
        reg = ActionRegistry(port=0)
        reg.register(FakePlugin("qq"))
        reg.register(FakePlugin("telegram"))
        assert reg.handler_for("qq") is not reg.handler_for("telegram")
        # 两个 fake 都没实现 call_action，所以清单都只剩通用动作
        assert set(reg.actions_for("qq")) == set(GENERIC_ACTIONS)

    def test_register_is_idempotent_by_name(self):
        """同名重复注册覆盖（热重载场景），不能长出第二个 handler。"""
        reg = ActionRegistry(port=0)
        first = reg.register(FakePlugin("qq"))
        second = reg.register(FakePlugin("qq"))
        assert first is not second
        assert reg.handler_for("qq") is second

    async def test_disabled_registry_starts_nothing(self):
        reg = ActionRegistry(port=0)
        reg.register(FakePlugin("qq"))
        assert await reg.start() == 0
        assert reg.base_url == ""
        await reg.stop()  # 幂等

    def test_describe_reports_counts(self):
        reg = ActionRegistry(port=0)
        reg.register(FakePlugin("qq"))
        assert "未启用" in reg.describe()


# --------------------------------------------------------------------------- #
# 注册请求：这组是整条链路的**真正断点**
# --------------------------------------------------------------------------- #


class _FakeBrain:
    """只记录注册请求体，不联网。"""

    def __init__(self) -> None:
        self.registered: list[dict[str, Any]] = []

    async def register_adapter(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.registered.append(dict(payload))
        return {}

    async def unregister_adapter(self, adapter_id: str) -> bool:
        return True


class TestRegistrarCarriesActions:
    async def test_registration_reports_actions_from_registry(self):
        """**核心断言**：注册请求里的 `actions` 必须非空。

        这条红了 = 插件永远发不出消息，即使所有单元测试都绿。
        """
        brain = _FakeBrain()
        reg = ActionRegistry(port=1)  # enabled=True 才会把 actions 接上
        reg.register(FakePlugin("qq"))

        registrar = AdapterRegistrar(brain, actions=reg.actions_for)
        await registrar.start([reg.handler_for("qq")._plugin])
        await registrar.stop()

        assert brain.registered, "一次注册都没有"
        first = brain.registered[0]
        assert first["actions"], (
            "注册请求的 actions 是空数组 —— 执行部会把它当老适配器，永不选中"
        )
        assert "message.send_text" in first["actions"]

    async def test_without_actions_callback_registration_is_empty(self):
        """不传 actions= 就是老行为。这条钉住「为什么必须传」。"""
        brain = _FakeBrain()
        registrar = AdapterRegistrar(brain)
        await registrar.start([FakePlugin("qq")])
        await registrar.stop()
        assert brain.registered
        assert brain.registered[0]["actions"] == []


# --------------------------------------------------------------------------- #
# 多插件端点：按路径 adapter_id 选路
# --------------------------------------------------------------------------- #


@pytest.fixture
async def multi_client():
    reg = ActionRegistry(port=1)
    qq = FakePlugin("qq")
    tg = FakePlugin("telegram")
    reg.register(qq)
    reg.register(tg)
    app = make_action_app(reg, adapter_id="")
    async with TestClient(TestServer(app)) as c:
        c.qq = qq  # type: ignore[attr-defined]
        c.tg = tg  # type: ignore[attr-defined]
        c.reg = reg  # type: ignore[attr-defined]
        yield c


class TestMultiPluginEndpoint:
    async def test_routes_to_the_plugin_named_in_path(self, multi_client):
        """``/v1/adapter/telegram/action`` 必须落到 telegram 那个插件。"""
        resp = await multi_client.post(
            ACTION_PATH.format(adapter_id="telegram"),
            json={"action": "message.send_text", "params": {"chat_id": "9", "text": "hi"}},
        )
        body = await resp.json()
        assert resp.status == 200 and body["ok"] is True
        assert len(multi_client.tg.sent) == 1
        assert len(multi_client.qq.sent) == 0, "消息串到别的平台了"

    async def test_unknown_plugin_is_400(self, multi_client):
        resp = await multi_client.post(
            ACTION_PATH.format(adapter_id="nope"),
            json={"action": "message.send_text", "params": {"chat_id": "1", "text": "x"}},
        )
        assert resp.status == 400
        body = await resp.json()
        assert body["ok"] is False
        assert "nope" in body["error"]

    async def test_unsupported_action_is_200_ok_false(self, multi_client):
        """不支持的动作回 200 —— 4xx 会被执行部当成可重试错误。

        而且错误里必须是**CATALOG 动作名**（`qq.send_like`），不能是原生方法名
        （`send_like`）：插件按动作名做降级判断，原生名它一个都不认识。
        """
        resp = await multi_client.post(
            ACTION_PATH.format(adapter_id="qq"),
            json={"action": "qq.send_like", "params": {"user_id": "1", "times": 1}},
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is False
        assert "qq.send_like" in body["error"], (
            f"错误里没有 CATALOG 动作名，插件无法据此降级: {body['error']}"
        )

    async def test_health_lists_every_plugin(self, multi_client):
        resp = await multi_client.get("/v1/adapter/health")
        body = await resp.json()
        assert body["ok"] is True
        assert body["multi"] is True
        assert sorted(body["plugins"]) == ["qq", "telegram"]
        assert "message.send_text" in body["actions"]["qq"]

    async def test_bad_json_is_400(self, multi_client):
        resp = await multi_client.post(
            ACTION_PATH.format(adapter_id="qq"), data=b"{not json"
        )
        assert resp.status == 400
