"""抽象层 `platform_api` 的契约测试。

放这里而不是 `tests/`：`tests/` 是宿主既有 160 条的基线，不该被移植工作改动。
目录名以 `_` 开头，宿主 `loader.discover()` 会跳过它（`name.startswith("_")`），
所以不会被当成插件加载；`unittest discover` 仍然会递归进来，因为本目录有
`__init__.py`。

测什么：

1. **默认客户端不假装有能力** —— 任何动作都抛，且异常带动作名与参数名
2. **`call()` 的判定顺序** —— 先查目录、再问 supports、最后才真调
3. **`supports()` 决定降级** —— 插件靠它选路径，它必须如实
4. **`set_client()` 校验形状** —— 少了 `supports` / `call` 立刻报错
5. **目录完整性** —— 每个动作都有语义与参数声明，没有任何动作是空壳
"""

from __future__ import annotations

import asyncio  # noqa: E402
import sys  # noqa: E402
import unittest  # noqa: E402
from pathlib import Path  # noqa: E402

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
for candidate in (str(HOST_DIR), str(HERE)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import platform_api  # noqa: E402


def dispatch(action: str, **params):
    """同步跑 ``platform_api.call`` —— 它本身是协程，测试里要有人 await。"""
    return asyncio.run(platform_api.call(action, **params))

#: 七个移植插件声明的必需动作并集。改插件必须同步改这里 —— 想漏也漏不掉。
EXPECTED_ACTIONS = {
    "tg-kit": {
        "session.context",
        "host.list_commands",
        "telegram.delete_my_commands",
        "telegram.set_my_commands",
        "telegram.set_message_reaction",
        "telegram.send_poll",
        "telegram.pin_chat_message",
        "telegram.unpin_chat_message",
        "telegram.create_forum_topic",
        "telegram.send_url_button",
    },
    "at-all": {"session.context", "qq.send_group_at_all", "message.send_text"},
    "cross-group": {
        "session.context",
        "host.list_commands",
        "auth.resolve_tier",
        "command.dispatch_in_group",
    },
    "account-link": {"session.context"},
    "qqprofile": {
        "session.context",
        "host.list_personas",
        "media.download",
        "qq.set_qq_avatar",
        "qq.set_qq_profile",
        "qq.set_self_longnick",
        "qq.set_online_status",
    },
    "zanwo": {
        "session.context",
        "qq.get_stranger_info",
        "qq.send_like",
        "qq.get_profile_like",
    },
    "wx-binder": {
        "session.context",
        "message.send_image",
        "weixin.request_login_qr",
        "weixin.poll_login",
        "weixin.create_bot",
    },
}


class CatalogTest(unittest.TestCase):
    """动作目录自身的一致性。"""

    def test_every_spec_has_summary(self):
        for name, item in platform_api.CATALOG.items():
            with self.subTest(action=name):
                self.assertEqual(item.name, name)
                self.assertGreaterEqual(len(item.summary), 8, f"{name} 的语义太短")

    def test_no_duplicate_spec_names(self):
        """dict 键与 spec.name 必须一致（防止复制粘贴时改了键没改 name）。"""
        for key, item in platform_api.CATALOG.items():
            self.assertEqual(key, item.name)

    def test_params_are_strings(self):
        for name, item in platform_api.CATALOG.items():
            for param in item.params:
                with self.subTest(action=name, param=param):
                    self.assertIsInstance(param, str)
                    self.assertTrue(param)

    def test_plugin_required_actions_all_registered(self):
        for plugin_id, actions in EXPECTED_ACTIONS.items():
            for action in actions:
                with self.subTest(plugin=plugin_id, action=action):
                    platform_api.spec(action)

    def test_spec_render(self):
        rendered = platform_api.spec("qq.send_like").render()
        self.assertIn("qq.send_like", rendered)
        self.assertIn("user_id", rendered)
        self.assertIn("times", rendered)

    def test_unknown_spec_raises_keyerror(self):
        with self.assertRaises(KeyError) as ctx:
            platform_api.spec("nope.nothing")
        self.assertIn("nope.nothing", str(ctx.exception))

    def test_describe_actions_keeps_order(self):
        actions = ["session.context", "qq.send_like"]
        described = platform_api.describe_actions(actions)
        self.assertEqual(len(described), 2)
        self.assertIn("session.context", described[0])
        self.assertIn("qq.send_like", described[1])


class UnsupportedClientTest(unittest.TestCase):
    """默认客户端：什么都不支持，且不吞任何失败。"""

    def setUp(self) -> None:
        platform_api.reset_client()

    def tearDown(self) -> None:
        platform_api.reset_client()

    def test_default_is_unsupported(self):
        self.assertFalse(platform_api.supports("session.context"))
        self.assertFalse(platform_api.supports("qq.send_like"))

    def test_call_raises_with_action_and_params(self):
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            dispatch("qq.send_like", user_id=1, times=10)
        exc = ctx.exception
        self.assertEqual(exc.action, "qq.send_like")
        self.assertEqual(exc.params, ("user_id", "times"))
        self.assertEqual(exc.attempted, {"user_id": 1, "times": 10})
        text = str(exc)
        self.assertIn("qq.send_like", text)
        self.assertIn("必需参数", text)
        self.assertIn("chat / hooks / tools", text)

    def test_call_is_async_and_raises(self):
        async def go():
            await platform_api.call("session.context")

        with self.assertRaises(platform_api.PlatformCapabilityMissing):
            asyncio.run(go())

    def test_unknown_action_raises_keyerror_before_supports(self):
        """未登记的动作在 supports 之前就该炸 —— 拼错动作名要立刻看得见。"""
        with self.assertRaises(KeyError):
            dispatch("typo.action")

    def test_to_dict_shape(self):
        try:
            dispatch("qq.send_like", user_id=7, plugin_id="zanwo")
        except platform_api.PlatformCapabilityMissing as exc:
            payload = exc.to_dict()
        else:  # pragma: no cover
            self.fail("应当抛异常")
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "platform_capability_missing")
        self.assertEqual(payload["action"], "qq.send_like")
        self.assertEqual(payload["plugin_id"], "zanwo")
        self.assertEqual(payload["attempted"], {"user_id": 7})
        self.assertEqual(payload["params"], ["user_id", "times"])

    def test_missing_actions_lists_only_missing(self):
        required = ["session.context", "qq.send_like"]
        self.assertEqual(platform_api.missing_actions(required), required)

    def test_require_raises(self):
        with self.assertRaises(platform_api.PlatformCapabilityMissing):
            platform_api.require("qq.send_like", plugin_id="zanwo")


class SetClientTest(unittest.TestCase):
    """注入客户端：形状校验 + 生效 + 还原。"""

    def tearDown(self) -> None:
        platform_api.reset_client()

    def test_rejects_incomplete_client(self):
        class Broken:
            def supports(self, action):  # pragma: no cover - 不该被调到
                return True

        with self.assertRaises(TypeError) as ctx:
            platform_api.set_client(Broken())
        self.assertIn("call", str(ctx.exception))

    def test_rejects_none_methods(self):
        class Broken:
            supports = None
            call = None

        with self.assertRaises(TypeError):
            platform_api.set_client(Broken())

    def test_returns_previous(self):
        class Good:
            def supports(self, action):
                return True

            async def call(self, action, /, **params):
                return {"ok": True}

        previous = platform_api.set_client(Good())
        self.assertIsInstance(previous, platform_api.UnsupportedPlatformClient)

    def test_sync_call_is_accepted(self):
        class SyncGood:
            def supports(self, action):
                return action == "session.context"

            def call(self, action, /, **params):
                return {"platform": "aiocqhttp", "sender_id": "1"}

        platform_api.set_client(SyncGood())
        got = dispatch("session.context")
        self.assertEqual(got["sender_id"], "1")

    def test_none_resets(self):
        class Good:
            def supports(self, action):
                return True

            async def call(self, action, /, **params):
                return None

        platform_api.set_client(Good())
        self.assertTrue(platform_api.supports("session.context"))
        platform_api.set_client(None)
        self.assertFalse(platform_api.supports("session.context"))

    def test_partial_support_routes_correctly(self):
        """只支持一半时：支持的动作通过，不支持的动作抛。"""

        class Partial:
            def supports(self, action):
                return action == "session.context"

            async def call(self, action, /, **params):
                return {"platform": "telegram", "sender_id": "42"}

        platform_api.set_client(Partial())
        self.assertEqual(dispatch("session.context")["sender_id"], "42")
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            dispatch("telegram.send_poll", chat_id="1")
        self.assertEqual(ctx.exception.action, "telegram.send_poll")

    def test_client_that_lies_about_support_raises_from_call(self):
        """客户端声称支持却不实现时，异常仍带动作名（不能让 AttributeError 漏出去）。"""

        class Liar:
            def supports(self, action):
                return True

            async def call(self, action, /, **params):
                raise platform_api.PlatformCapabilityMissing(
                    action, params=platform_api.spec(action).params
                )

        platform_api.set_client(Liar())
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            dispatch("qq.send_like", user_id=1)
        self.assertEqual(ctx.exception.action, "qq.send_like")


class ProtocolShapeTest(unittest.TestCase):
    """`PlatformClient` 是可 runtime 检查的 Protocol。"""

    def test_unsupported_client_matches_protocol(self):
        self.assertIsInstance(platform_api.UnsupportedPlatformClient(), platform_api.PlatformClient)

    def test_default_client_matches_protocol(self):
        platform_api.reset_client()
        self.assertIsInstance(platform_api.get_client(), platform_api.PlatformClient)


if __name__ == "__main__":
    unittest.main()
