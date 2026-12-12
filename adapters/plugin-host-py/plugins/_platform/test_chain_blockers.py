"""平台动作链路的**真实阻断**测试。

# 这一组为什么必须存在

49 个插件标着 `partial`，其中 14 个「看起来只差平台动作」。把适配器层
全部跑通之后，它们仍然发不出消息 —— 因为链路里有两处断点：

1. **宿主注入的 `session_id` 是空串**（`host.py` 的 `install_into(..., session_id="")`）。
   执行部的 `route()` 按 `session_id` 第一段选平台，空串 → `NoPlatform` →
   一个动作都发不出去。

2. **`session.context` 依赖的 `session_id` 被执行部从 params 里删掉了**
   （`backend.rs`：「适配器收到 chat_id 就够了」）。但该动作恰恰要靠它把
   `qq:group:123` 解成 `platform/scope/chat_id`。

这两条都不是插件的问题，也不是适配器的问题。本文件把它们钉成断言，
**任何一条被修好，对应的测试就会红**，提醒把插件的状态往上调。

# 为什么这些测试是「断言当前行为」而不是「断言正确行为」

因为现在**确实**坏着。写成 `assert not broken` 会把红灯藏起来；写成
`assert broken` 才能让「修好了但没人改状态」这件事被立刻发现。
每条测试的名字都带 `_blocked` / `_still_broken`，读起来就是当前事实。
"""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
CORE_DIR = HOST_DIR.parent / "core"
for _p in (str(HOST_DIR), str(HERE), str(CORE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import platform_api  # noqa: E402
import platform_client  # noqa: E402
import frames_v4  # noqa: E402


def platform_of(session_id: str) -> str | None:
    """复刻 `jarvis-exec/src/builtin/adapter/registry.rs::platform_of_session`。"""
    head = session_id.split(":")[0]
    return head or None


class _Recorder:
    """记下宿主写出的帧。"""

    def __init__(self) -> None:
        self.frames: list[frames_v4.PlatformCall] = []

    def __call__(self, frame) -> None:
        self.frames.append(frame)


class TestEmptySessionIdBlocksEverything(unittest.TestCase):
    """**P0-1**：宿主注入 `session_id=""` 时，所有动作都选不到平台。"""

    def setUp(self):
        self.rec = _Recorder()
        # 与 host.py 的 install_into 完全一致
        self.client = platform_client.HostPlatformClient(
            self.rec, timeout=0.05, session_id="", actions=None
        )
        self.previous = platform_api.set_client(self.client)

    def tearDown(self):
        platform_api.set_client(self.previous)

    def _send(self, action: str, **params):
        async def go():
            try:
                await platform_api.call(action, plugin_id="probe", **params)
            except platform_api.PlatformCapabilityMissing:
                pass
        asyncio.run(go())
        return self.rec.frames[-1]

    def test_text_send_is_blocked_by_empty_session(self):
        frame = self._send("message.send_text", chat_id="123", text="hi")
        self.assertEqual(frame.session_id, "")
        self.assertIsNone(
            platform_of(frame.session_id),
            "如果这里不再是 None，说明宿主补上了 session_id —— "
            "请把 docs/PLUGIN-STATUS.md 的 P0-1 标记为已修，并上调插件状态",
        )

    def test_every_catalog_action_is_equally_blocked(self):
        """不是某个动作的问题：**CATALOG 里的每一个**都选不到路。"""
        blocked = []
        for action in sorted(platform_api.CATALOG):
            params = {}
            spec = platform_api.spec(action)
            for name in spec.params:
                params[name] = "1"
            frame = self._send(action, **params)
            if platform_of(frame.session_id) is None:
                blocked.append(action)
        self.assertEqual(
            blocked, sorted(platform_api.CATALOG),
            "有动作能选到路了 —— 宿主的 session_id 注入可能已经修好",
        )

    def test_explicit_session_id_routes_correctly(self):
        """对照：插件显式带上 `session_id` 就能选路。

        这证明缺的不是「适配器不支持」，而是「宿主没告诉它这是哪个会话」。
        """
        frame = self._send(
            "message.send_text", chat_id="123", text="hi", session_id="qq:group:123"
        )
        self.assertEqual(frame.session_id, "qq:group:123")
        self.assertEqual(platform_of(frame.session_id), "qq")
        # 而且它不该继续留在 params 里（执行部会自己剥）
        self.assertNotIn("session_id", frame.params)


class TestSessionContextCannotWorkWithoutSessionId(unittest.TestCase):
    """**P0-2**：`session.context` 在适配器层就要求 `session_id`。"""

    def test_adapter_rejects_missing_session_id(self):
        from jarvis_adapter.actions import PlatformActionError, PlatformActionHandler

        class Fake:
            name = "qq"
            is_attached = True
            async def send(self, msg):  # pragma: no cover
                pass

        handler = PlatformActionHandler(Fake())
        # unittest 的 assertRaises 不像 pytest 那样有 `.value`；用异常变量接住
        with self.assertRaises(PlatformActionError) as ctx:
            asyncio.run(handler.call("session.context", {}))
        self.assertIn("session_id", str(ctx.exception))

    def test_adapter_succeeds_when_session_id_present(self):
        from jarvis_adapter.actions import PlatformActionHandler

        class Fake:
            name = "qq"
            is_attached = True
            async def send(self, msg):  # pragma: no cover
                pass

        handler = PlatformActionHandler(Fake())
        got = asyncio.run(
            handler.call("session.context", {"session_id": "qq:group:42"})
        )
        self.assertEqual(got["platform"], "qq")
        self.assertEqual(got["scope"], "group")
        self.assertEqual(got["chat_id"], "42")
        self.assertTrue(got["is_group"])


class TestPluginsThatWouldWorkIfRoutingWereFixed(unittest.TestCase):
    """A 组插件的真实调用形状：它们**只**缺路由，不缺动作。"""

    CASES = {
        "ticket": ("message.send_text", {"chat_id": "1", "text": "x"}),
        "kb-inbox": ("message.send_text", {"chat_id": "1", "text": "x"}),
        "webchat": ("message.send_text", {"chat_id": "1", "text": "x"}),
        "music": ("message.send_text", {"chat_id": "1", "text": "x"}),
        "tattle": ("message.send_text", {"chat_id": "1", "text": "x"}),
        "at-all": ("qq.send_group_at_all", {"group_id": "1", "text": "x"}),
        "zanwo": ("qq.send_like", {"user_id": "1", "times": 3}),
        "wx-binder": ("weixin.request_login_qr", {"bot_type": "weixin_oc"}),
    }

    def test_these_actions_all_exist_and_are_implemented(self):
        """这些动作全在 CATALOG 里，且适配器层都有实现。

        换言之：**插件侧没有缺口**。缺的是「宿主告诉执行部往哪儿发」。
        """
        import jarvis_adapter.actions as A

        executable = set(A.GENERIC_ACTIONS) | set(A.MEDIA_ACTIONS)
        for table in A.PLATFORM_ACTION_GROUPS.values():
            executable |= set(table)

        for plugin, (action, _params) in self.CASES.items():
            self.assertIn(action, platform_api.CATALOG, f"{plugin} 的动作不在 CATALOG")
            self.assertIn(
                action, executable,
                f"{plugin} 的动作 {action} 没有适配器实现 —— 那不是路由问题",
            )


if __name__ == "__main__":
    unittest.main()
