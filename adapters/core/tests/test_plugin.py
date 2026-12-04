"""``plugin.py``：类契约、名字校验、上下文注入。"""

from __future__ import annotations

import pytest

from jarvis_adapter.context import PluginContext, make_plugin_logger
from jarvis_adapter.errors import PluginNameError
from jarvis_adapter.message import IncomingMessage, OutgoingMessage
from jarvis_adapter.plugin import PLUGIN_NAME_RE, AdapterPlugin


def _ctx() -> PluginContext:
    async def _emit(msg: IncomingMessage) -> None:
        return None

    return PluginContext(
        config={"k": "v"},
        logger=make_plugin_logger("t"),
        emit=_emit,
        plugin_name="t",
    )


class _Good(AdapterPlugin):
    name = "good_one"
    version = "1.0.0"

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def send(self, msg: OutgoingMessage) -> None: ...


class TestNameValidation:
    def test_valid_name_ok(self) -> None:
        assert _Good.name == "good_one"
        assert PLUGIN_NAME_RE.match("good_one")

    def test_uppercase_rejected(self) -> None:
        with pytest.raises(PluginNameError) as exc:

            class _Bad(AdapterPlugin):
                name = "Telegram"

                async def start(self) -> None: ...
                async def stop(self) -> None: ...
                async def send(self, msg: OutgoingMessage) -> None: ...

        assert "Telegram" in str(exc.value)

    def test_leading_digit_rejected(self) -> None:
        with pytest.raises(PluginNameError):

            class _Bad(AdapterPlugin):
                name = "1tg"

                async def start(self) -> None: ...
                async def stop(self) -> None: ...
                async def send(self, msg: OutgoingMessage) -> None: ...

    def test_leading_underscore_rejected(self) -> None:
        with pytest.raises(PluginNameError):

            class _Bad(AdapterPlugin):
                name = "_tg"

                async def start(self) -> None: ...
                async def stop(self) -> None: ...
                async def send(self, msg: OutgoingMessage) -> None: ...

    def test_dash_rejected(self) -> None:
        with pytest.raises(PluginNameError):

            class _Bad(AdapterPlugin):
                name = "my-tg"

                async def start(self) -> None: ...
                async def stop(self) -> None: ...
                async def send(self, msg: OutgoingMessage) -> None: ...

    def test_empty_name_rejected(self) -> None:
        """忘了填 name 是最常见的复制粘贴事故——必须启动前就炸。"""
        with pytest.raises(PluginNameError) as exc:

            class _Forgot(AdapterPlugin):
                async def start(self) -> None: ...
                async def stop(self) -> None: ...
                async def send(self, msg: OutgoingMessage) -> None: ...

        assert "没有声明 name" in str(exc.value)

    def test_explicit_empty_string_rejected(self) -> None:
        with pytest.raises(PluginNameError) as exc:

            class _Empty(AdapterPlugin):
                name = ""

                async def start(self) -> None: ...
                async def stop(self) -> None: ...
                async def send(self, msg: OutgoingMessage) -> None: ...

        assert "空字符串" in str(exc.value)

    def test_non_str_name_rejected(self) -> None:
        with pytest.raises(PluginNameError):

            class _Bad(AdapterPlugin):
                name = 123  # type: ignore[assignment]

                async def start(self) -> None: ...
                async def stop(self) -> None: ...
                async def send(self, msg: OutgoingMessage) -> None: ...

    def test_abstract_intermediate_class_allowed_without_name(self) -> None:
        """半成品基类不该被强制起名——否则框架就没法提供公共父类。"""

        class _Base(AdapterPlugin):
            async def send(self, msg: OutgoingMessage) -> None: ...

        class _Concrete(_Base):
            name = "concrete"

            async def start(self) -> None: ...
            async def stop(self) -> None: ...

        assert _Concrete.name == "concrete"

    def test_abstract_methods_enforced(self) -> None:
        with pytest.raises(TypeError):

            class _Incomplete(AdapterPlugin):  # type: ignore[abstract]
                name = "incomplete"

                async def start(self) -> None: ...

            _Incomplete()  # noqa: F841


class TestContext:
    def test_ctx_before_attach_raises(self) -> None:
        plugin = _Good()
        with pytest.raises(RuntimeError) as exc:
            _ = plugin.ctx
        assert "还没启动" in str(exc.value)

    def test_attach_then_ctx(self) -> None:
        plugin = _Good()
        assert plugin.is_attached is False
        ctx = _ctx()
        plugin.attach(ctx)
        assert plugin.is_attached is True
        assert plugin.ctx is ctx
        assert plugin.ctx.config == {"k": "v"}

    def test_detach_clears(self) -> None:
        plugin = _Good()
        plugin.attach(_ctx())
        plugin.detach()
        assert plugin.is_attached is False
        with pytest.raises(RuntimeError):
            _ = plugin.ctx

    def test_attach_twice_is_allowed(self) -> None:
        """重启一个插件时复用实例是合法的。"""
        plugin = _Good()
        first, second = _ctx(), _ctx()
        plugin.attach(first)
        plugin.attach(second)
        assert plugin.ctx is second

    async def test_emit_forwards_to_ctx(self) -> None:
        received: list[IncomingMessage] = []

        async def _emit(msg: IncomingMessage) -> None:
            received.append(msg)

        plugin = _Good()
        plugin.attach(
            PluginContext(
                config={},
                logger=make_plugin_logger("good_one"),
                emit=_emit,
                plugin_name="good_one",
            )
        )
        msg = IncomingMessage(platform="good_one", channel_id="c", user_id="u", text="t")
        await plugin.emit(msg)
        assert received == [msg]

    async def test_emit_without_attach_raises(self) -> None:
        plugin = _Good()
        msg = IncomingMessage(platform="p", channel_id="c", user_id="u", text="t")
        with pytest.raises(RuntimeError):
            await plugin.emit(msg)


class TestLogger:
    def test_prefix_applied(self, caplog: pytest.LogCaptureFixture) -> None:
        log = make_plugin_logger("telegram")
        with caplog.at_level("INFO"):
            log.info("连接成功")
        assert "[telegram] 连接成功" in caplog.text

    def test_different_plugins_different_prefix(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("INFO"):
            make_plugin_logger("qq").info("a")
            make_plugin_logger("tg").info("b")
        assert "[qq] a" in caplog.text
        assert "[tg] b" in caplog.text


class TestRepr:
    def test_repr_contains_name(self) -> None:
        assert "good_one" in repr(_Good())
