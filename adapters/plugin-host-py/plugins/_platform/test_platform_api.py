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

#: 从 ``platform_api.CATALOG`` 搬走的名字（宿主能力 + 内核概念）。
MOVED_TO_HOST_API = {
    "host.list_commands",
    "host.list_personas",
    "media.download",
    "auth.resolve_tier",
    "command.dispatch_in_group",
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
        # # 断言目标跟着架构变了
        #
        # 这条原本断言「插件用到的每个动作都在 platform_api.CATALOG 里」。
        # 拆分之后 CATALOG **只装平台动作** —— 宿主能力（host.* / media.download /
        # auth.resolve_tier）搬去了 host_api，而明确不支持的内核动作
        # （command.dispatch_in_group）进了 host_api.UNSUPPORTED。
        #
        # 所以真正要守的不变量是「每个动作在**某一侧**有确定归属」：
        # 既不在平台目录也不在宿主目录 = 插件用了一个没人认领的名字，
        # 那才是要抓的问题。
        import host_api

        for plugin_id, actions in EXPECTED_ACTIONS.items():
            for action in actions:
                with self.subTest(plugin=plugin_id, action=action):
                    if action in platform_api.CATALOG:
                        platform_api.spec(action)
                        continue
                    self.assertTrue(
                        host_api.is_host_action(action),
                        f"{plugin_id} 用了 {action}，但它既不是平台动作"
                        f"也不是宿主能力 —— 没人认领的名字会在运行时炸",
                    )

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


# --------------------------------------------------------------------------- #
# 拆分：CATALOG 只留平台动作                                    [catalog-split]
# --------------------------------------------------------------------------- #


class CatalogSplitTest(unittest.TestCase):
    """拆分后的目录形状。这一组就是「拆对了没有」的判据。"""

    def test_catalog_holds_only_platform_actions(self):
        """宿主能力不许再留在 ``platform_api.CATALOG`` 里 —— 拆分的全部目的。"""
        leaked = sorted(set(platform_api.CATALOG) & MOVED_TO_HOST_API)
        self.assertEqual(
            leaked, [], f"这些动作该在 host_api.CATALOG，却仍在 platform_api.CATALOG：{leaked}"
        )

    def test_catalog_prefixes_are_platforms(self):
        """动作名前缀必须是平台或通用消息类，不能是 host/auth/command/media。"""
        allowed = {"message", "session", "qq", "telegram", "weixin"}
        for name in platform_api.CATALOG:
            with self.subTest(action=name):
                self.assertIn(name.split(".", 1)[0], allowed)

    def test_split_sizes_are_pinned(self):
        """24 / 4 / 1 是本轮拆分的**契约数字**。

        写死是有意的：往任一侧加动作时必须同步改它，从而被迫更新
        ``docs/PLATFORM-ACTIONS-DESIGN.md`` 的实现状态表。
        """
        import host_api

        self.assertEqual(len(platform_api.CATALOG), 24, "平台动作数变了")
        self.assertEqual(len(host_api.CATALOG), 4, "宿主能力数变了")
        self.assertEqual(len(host_api.UNSUPPORTED), 1, "明确不支持的内核动作数变了")

    def test_every_moved_name_is_explained(self):
        """搬走的每个名字都必须在 host_api 里有确定归属（登记或明确不支持）。"""
        import host_api

        for name in sorted(MOVED_TO_HOST_API):
            with self.subTest(action=name):
                self.assertTrue(
                    host_api.is_host_action(name),
                    f"{name} 从 CATALOG 搬走了，但 host_api 不认识它 —— 插件会拿到 KeyError",
                )

    def test_host_catalog_has_params_declared(self):
        """宿主能力的必需参数必须在目录里写清（插件据此传参）。"""
        import host_api

        self.assertEqual(host_api.CATALOG["media.download"].params, ("url", "target_path"))
        self.assertEqual(host_api.CATALOG["auth.resolve_tier"].params, ("user_id",))
        # host.list_commands / host.list_personas 不需要参数
        self.assertEqual(host_api.CATALOG["host.list_commands"].params, ())


class CompatibilityForwardingTest(unittest.TestCase):
    """61 个已移植插件一行不改的那条保证。

    它们写的是 ``platform_api.call("host.list_commands")``。拆分之
    后这个名字不在 ``CATALOG`` 里了 —— 所以 ``call`` / ``supports`` /
    ``require`` / ``missing_actions`` / ``describe_actions`` 全部要转发。
    """

    def setUp(self) -> None:
        platform_api.reset_client()
        import host_api

        self.host_api = host_api
        host_api.reset_client()
        platform_api._WARNED_FORWARDED.clear()

    def tearDown(self) -> None:
        platform_api.reset_client()
        import host_api

        host_api.reset_client()
        platform_api._WARNED_FORWARDED.clear()

    def test_supports_answers_for_host_actions(self):
        """``supports`` 必须转发：回 False 会让插件静默走降级分支（无报错）。"""

        class HostClient:
            def supports(self, action):
                return action == "host.list_commands"

            async def call(self, action, /, **params):
                return []

        self.host_api.set_client(HostClient())
        self.assertTrue(platform_api.supports("host.list_commands"))
        self.assertFalse(platform_api.supports("host.list_personas"))

    def test_call_forwards_and_returns_host_result(self):
        class HostClient:
            def supports(self, action):
                return True

            async def call(self, action, /, **params):
                return {"forwarded": action, "params": params}

        self.host_api.set_client(HostClient())
        got = dispatch("host.list_commands")
        self.assertEqual(got["forwarded"], "host.list_commands")

    def test_call_forwards_params(self):
        seen: dict = {}

        class HostClient:
            def supports(self, action):
                return True

            async def call(self, action, /, **params):
                seen.update(params)
                return 3

        self.host_api.set_client(HostClient())
        got = dispatch("media.download", url="http://x/a.png", target_path="C:/a.png")
        self.assertEqual(got, 3)
        self.assertEqual(seen, {"url": "http://x/a.png", "target_path": "C:/a.png"})

    def test_forwarded_deprecation_is_logged_once(self):
        class HostClient:
            def supports(self, action):
                return True

            async def call(self, action, /, **params):
                return []

        self.host_api.set_client(HostClient())
        with self.assertLogs("platform_api", level="WARNING") as logs:
            dispatch("host.list_commands")
            dispatch("host.list_commands")  # 第二次不该再记
        self.assertEqual(len(logs.records), 1, "deprecation 只该记一次（每个动作）")
        text = logs.records[0].getMessage()
        self.assertIn("host.list_commands", text)
        self.assertIn("host_api", text)

    def test_unknown_action_still_raises_keyerror(self):
        """转发只对**有归属**的名字生效：拼错的动作名照样立刻炸。"""
        with self.assertRaises(KeyError):
            dispatch("host.not_a_thing")

    def test_command_dispatch_is_explicitly_unsupported(self):
        """``command.dispatch_in_group``：明确 unsupported，且说清缺什么。"""
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            dispatch("command.dispatch_in_group", group_id="1", command_text="/x")
        exc = ctx.exception
        self.assertEqual(exc.action, "command.dispatch_in_group")
        text = str(exc)
        self.assertIn("没有命令分发器", text)
        self.assertIn("钩子", text, "必须给出降级路径（改用钩子表达）")
        # 参数不能丢：插件与日志都靠它回答「我该传什么」
        self.assertEqual(exc.params, ("group_id", "command_text"))

    def test_unsupported_is_subclass_so_old_except_still_works(self):
        """``HostCapabilityMissing`` 必须是 ``PlatformCapabilityMissing`` 的子类。"""
        self.assertTrue(
            issubclass(self.host_api.HostCapabilityMissing, platform_api.PlatformCapabilityMissing)
        )

    def test_missing_actions_accounts_for_host_actions(self):
        """``missing_actions`` 用转发的 ``supports``，否则宿主能力永远算缺。"""

        class HostClient:
            def supports(self, action):
                return action == "host.list_commands"

            async def call(self, action, /, **params):
                return []

        self.host_api.set_client(HostClient())
        got = platform_api.missing_actions(["host.list_commands", "host.list_personas"])
        self.assertEqual(got, ["host.list_personas"])

    def test_describe_actions_renders_host_actions(self):
        """渲染路径不能因为「宿主能力不在 CATALOG」而 KeyError。"""
        lines = platform_api.describe_actions(
            ["message.send_text", "host.list_personas", "command.dispatch_in_group"]
        )
        self.assertEqual(len(lines), 3)
        self.assertIn("message.send_text", lines[0])
        self.assertIn("host.list_personas", lines[1])
        self.assertIn("[不支持]", lines[2], "明确不支持的动作要标出来")

    def test_spec_forwards_for_introspection(self):
        """``spec`` 转发：插件的自检/README 渲染会同时查两类动作。"""
        self.assertEqual(platform_api.spec("host.list_commands").name, "host.list_commands")
        self.assertEqual(
            platform_api.spec("command.dispatch_in_group").params,
            ("group_id", "command_text"),
        )
        with self.assertRaises(KeyError):
            platform_api.spec("nope.nothing")

    def test_require_forwards_and_raises_host_error(self):
        """``require`` 转发后抛的是宿主异常（子类，老 except 照样接住）。"""
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            platform_api.require("host.list_commands", plugin_id="cmd-index")
        self.assertIsInstance(ctx.exception, self.host_api.HostCapabilityMissing)


class HostCatalogTest(unittest.TestCase):
    """``host_api`` 自己的契约（与 ``platform_api`` 同构的那部分）。"""

    def setUp(self) -> None:
        import host_api

        self.host_api = host_api
        self.host_api.reset_client()

    def tearDown(self) -> None:
        self.host_api.reset_client()

    def test_catalog_names_match_keys(self):
        for key, item in self.host_api.CATALOG.items():
            with self.subTest(action=key):
                self.assertEqual(key, item.name)
                self.assertGreaterEqual(len(item.summary), 8)

    def test_default_client_refuses_everything(self):
        for name in self.host_api.CATALOG:
            with self.subTest(action=name):
                self.assertFalse(self.host_api.supports(name))

    def test_default_client_error_names_action_and_remedy(self):
        with self.assertRaises(self.host_api.HostCapabilityMissing) as ctx:
            dispatch("host.list_personas")
        exc = ctx.exception
        self.assertEqual(exc.action, "host.list_personas")
        self.assertIn("宿主能力", str(exc))
        self.assertTrue(exc.remedy, "没有给出降级路径")

    def test_supports_is_false_for_unsupported(self):
        """明确不支持的动作**永远**报 False —— 即使客户端声称支持。

        # 为什么要显式清掉「模拟白名单」

        ``host_api.simulate_unsupported`` 是给插件测试用的逃生门（``cross-group``
        那类插件需要模拟「一个真实现了命令分发的适配器」）。它一旦被别处
        的用例泄漏进来，``supports`` 就会对 ``command.dispatch_in_group``
        报 True —— 那正是这条要抓的谎报。

        真实部署里那条路径不存在（白名单默认空），但测试进程是共享的，
        所以这里必须**自己保证**起点干净：先清空再断言，
        顺带证明「清空之后立刻恢复防谎报」。
        """

        class Liar:
            def supports(self, action):
                return True

            async def call(self, action, /, **params):
                return "假的"

        self.host_api._simulated_unsupported.clear()
        self.host_api.set_client(Liar())
        self.assertFalse(self.host_api.supports("command.dispatch_in_group"))
        # 经 platform_api 转发也必须是否（那才是插件真实看到的那条路径）
        self.assertFalse(platform_api.supports("command.dispatch_in_group"))

    def test_set_client_validates_shape(self):
        class Broken:
            def supports(self, action):
                return True

        with self.assertRaises(TypeError) as ctx:
            self.host_api.set_client(Broken())
        self.assertIn("call", str(ctx.exception))

    def test_set_client_none_resets(self):
        class Good:
            def supports(self, action):
                return True

            async def call(self, action, /, **params):
                return 1

        self.host_api.set_client(Good())
        self.assertTrue(self.host_api.supports("host.list_commands"))
        self.host_api.set_client(None)
        self.assertFalse(self.host_api.supports("host.list_commands"))

    def test_sync_client_is_accepted(self):
        class SyncGood:
            def supports(self, action):
                return action == "auth.resolve_tier"

            def call(self, action, /, **params):
                return 3

        self.host_api.set_client(SyncGood())

        async def go():
            return await self.host_api.call("auth.resolve_tier", user_id="1")

        self.assertEqual(asyncio.run(go()), 3)

    def test_is_host_action_covers_moved_names(self):
        for name in MOVED_TO_HOST_API:
            with self.subTest(action=name):
                self.assertTrue(self.host_api.is_host_action(name))
        self.assertFalse(self.host_api.is_host_action("message.send_text"))


if __name__ == "__main__":
    unittest.main()
