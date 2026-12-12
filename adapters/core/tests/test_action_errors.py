"""平台动作层的**错误契约**测试。

# 这一组是怎么来的

不是设计出来的，是**实测发现的**。用假平台把 24 个动作逐个跑一遍，发现两处
真实缺陷：

1. `telegram.set_my_commands` 传 `commands="start"`（应当是个对象数组）时，
   参数翻译函数抛裸 `TypeError: string indices must be integers, not 'str'`。
   整条链路上没有任何一处把它翻译成平台错误 —— 执行部收到的是 Python 内部
   实现细节，看不出是哪个动作、缺什么、该怎么降级。

2. 平台没实现 `call_action` 时，默认实现抛的是「不支持动作 **send_like**」——
   那是**原生方法名**，既不在 `platform_api.CATALOG` 里，也不是插件写过的
   字符串。插件用 `exc.action == "qq.send_like"` 做降级判断永远不命中，
   日志里也搜不到它。

两条都属「单元测试全绿、真调用时错误信息没法用」。本文件钉住它们。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_CORE_ROOT = Path(__file__).resolve().parent.parent
if str(_CORE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CORE_ROOT))

from jarvis_adapter.actions import (  # noqa: E402
    ACTION_PARAMS,
    PLATFORM_ACTION_GROUPS,
    TELEGRAM_ACTIONS,
    QQ_ACTIONS,
    PlatformActionError,
    PlatformActionHandler,
    PlatformCapabilityMissing,
)
from jarvis_adapter.message import OutgoingMessage  # noqa: E402
from jarvis_adapter.plugin import AdapterPlugin  # noqa: E402


class BarePlatform(AdapterPlugin):
    """**没有** `call_action` / `send_media`：最保守的平台。"""

    name = "bareplat"
    version = "1.0.0"

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[OutgoingMessage] = []

    async def start(self):  # pragma: no cover
        pass

    async def stop(self):  # pragma: no cover
        pass

    async def send(self, msg: OutgoingMessage) -> None:
        self.sent.append(msg)


class NativePlatform(BarePlatform):
    """实现了 `call_action` / `send_media`：能跑平台专属动作。"""

    name = "qq"
    supports_media = True

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, dict]] = []

    async def call_action(self, name: str, params):
        self.calls.append((name, dict(params)))
        return {"role": "admin"}


def sample_params(action: str) -> dict:
    """按 `ACTION_PARAMS` 造一份合法参数。"""
    out = {}
    for key in ACTION_PARAMS.get(action, ()):
        if key == "commands":
            out[key] = [{"command": "start", "description": "开始"}]
        elif key in ("times", "message_id", "ext_status", "status"):
            out[key] = 1
        else:
            out[key] = f"v-{key}"
    return out


class TestEveryMappedActionIsExecutable:
    """24 个动作在映射表里，就必须真的能跑到 `call_action`。"""

    @pytest.mark.parametrize("action", sorted(QQ_ACTIONS))
    async def test_qq_action_reaches_native_call(self, action):
        plugin = NativePlatform()
        handler = PlatformActionHandler(plugin)
        assert action in handler.supported_actions(), f"{action} 没被声称支持"
        await handler.call(action, sample_params(action))
        assert plugin.calls, f"{action} 没有真正发到平台"
        native, _payload = plugin.calls[0]
        assert native == QQ_ACTIONS[action][0]

    @pytest.mark.parametrize("action", sorted(TELEGRAM_ACTIONS))
    async def test_telegram_action_reaches_native_call(self, action):
        plugin = NativePlatform()
        plugin.name = "telegram"
        handler = PlatformActionHandler(plugin)
        await handler.call(action, sample_params(action))
        assert plugin.calls
        assert plugin.calls[0][0] == TELEGRAM_ACTIONS[action][0]

    def test_every_group_action_declares_its_params(self):
        """映射表里的每个动作都必须有必填参数声明，否则校验形同虚设。"""
        for group in PLATFORM_ACTION_GROUPS.values():
            for action in group:
                assert action in ACTION_PARAMS, f"{action} 没有在 ACTION_PARAMS 里声明"


class TestMalformedParamsAreTranslated:
    """**缺陷 1**：参数形状错误必须变成 `PlatformActionError`，不能漏出裸异常。"""

    async def test_set_my_commands_with_a_string_is_translated(self):
        plugin = NativePlatform()
        plugin.name = "telegram"
        handler = PlatformActionHandler(plugin)
        with pytest.raises(PlatformActionError) as ctx:
            await handler.call("telegram.set_my_commands", {"commands": "start"})
        msg = str(ctx.value)
        # 必须说清三件事：哪个动作、为什么、该怎么改
        assert "telegram.set_my_commands" in msg
        assert "参数形状" in msg
        assert "commands" in msg
        # 不能是裸 TypeError 冒上来
        assert not isinstance(ctx.value.__cause__, str)

    async def test_wrong_shape_does_not_reach_the_platform(self):
        """翻译失败的调用**一条都不该发到平台**。"""
        plugin = NativePlatform()
        plugin.name = "telegram"
        handler = PlatformActionHandler(plugin)
        with pytest.raises(PlatformActionError):
            await handler.call("telegram.set_my_commands", {"commands": 42})
        assert plugin.calls == []

    async def test_missing_required_param_is_action_error(self):
        plugin = NativePlatform()
        handler = PlatformActionHandler(plugin)
        with pytest.raises(PlatformActionError) as ctx:
            await handler.call("qq.send_like", {"user_id": "1"})  # 缺 times
        assert "times" in str(ctx.value)


class TestActionNameIsRebasedToCatalogName:
    """**缺陷 2**：错误里的动作名必须是 CATALOG 的键，不是原生方法名。"""

    async def test_missing_call_action_reports_catalog_name(self):
        plugin = BarePlatform()  # 没实现 call_action
        plugin.name = "qq"
        handler = PlatformActionHandler(plugin)
        with pytest.raises(PlatformCapabilityMissing) as ctx:
            await handler.call("qq.send_like", {"user_id": "1", "times": 3})
        assert ctx.value.action == "qq.send_like", (
            f"上报的是原生名 {ctx.value.action!r}，插件按 CATALOG 名判断会对不上"
        )
        assert "qq.send_like" in str(ctx.value)

    async def test_native_failure_inside_transport_is_rebased(self):
        """平台内部抛的 `PlatformCapabilityMissing(native)` 也要改名。"""

        class Picky(BarePlatform):
            name = "qq"

            async def call_action(self, name, params):
                raise PlatformCapabilityMissing(
                    name, platform="qq", missing="上游不认这个原生方法"
                )

        handler = PlatformActionHandler(Picky())
        with pytest.raises(PlatformCapabilityMissing) as ctx:
            await handler.call("qq.get_stranger_info", {"user_id": "1"})
        assert ctx.value.action == "qq.get_stranger_info"

    async def test_generic_action_failure_keeps_its_name(self):
        """通用动作本来就是 CATALOG 名，不该被改写。"""

        class Boom(BarePlatform):
            name = "qq"

            async def send(self, msg):
                raise RuntimeError("网络断了")

        handler = PlatformActionHandler(Boom())
        with pytest.raises(PlatformActionError) as ctx:
            await handler.call("message.send_text", {"chat_id": "1", "text": "x"})
        assert "message.send_text" in str(ctx.value)
        assert "网络断了" in str(ctx.value), "原始原因必须一字不差地留着"


class TestUnsupportedPlatformSaysWhatIsMissing:
    """不支持时必须回答「缺什么」+「插件该怎么降级」。"""

    async def test_image_on_platform_without_media_transport(self):
        handler = PlatformActionHandler(BarePlatform())
        with pytest.raises(PlatformCapabilityMissing) as ctx:
            await handler.call("message.send_image", {"chat_id": "1", "image": "http://x/y.png"})
        assert ctx.value.missing, "没说缺什么"
        assert ctx.value.hint, "没说插件该怎么降级"

    async def test_unknown_action_lists_what_the_platform_can_do(self):
        plugin = NativePlatform()
        handler = PlatformActionHandler(plugin)
        with pytest.raises(PlatformCapabilityMissing) as ctx:
            await handler.call("qq.no_such_action", {})
        assert "qq.no_such_action" in str(ctx.value)
