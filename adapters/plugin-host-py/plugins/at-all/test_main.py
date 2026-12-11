"""at-all 的单元测试。

四块：

1. ``parse_openid_list`` —— 配置是 string（AstrBot 的 object 类型会炸），三种分隔符
2. ``check_admin`` —— 「可信角色平台」与「只能靠 openid 白名单」两条路径
3. ``build_message`` —— 能发 At 段就发真 @，不能就降级成纯文本并**明说没提醒**
4. ``prepare_at_all`` / ``send_at_all`` —— 冷却、空文本、缺能力抛异常
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
for candidate in (str(HOST_DIR), str(HERE)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import platform_api  # noqa: E402
import plugin_api  # noqa: E402
import plugin_test_support as sup  # noqa: E402

atall = sup.load_plugin_module(HERE, alias="at_all")


class ParseOpenidTest(unittest.TestCase):
    """openid 白名单解析：逗号 / 中文逗号 / 分号 / 空白任意混排。"""

    def test_string_mixed_separators(self):
        self.assertEqual(
            atall.parse_openid_list("a,b，c d;e；f"),
            ["a", "b", "c", "d", "e", "f"],
        )

    def test_list_input(self):
        self.assertEqual(atall.parse_openid_list(["x", " y ", ""]), ["x", "y"])

    def test_empty_inputs(self):
        for value in (None, "", "   ", [], ()):
            with self.subTest(value=value):
                self.assertEqual(atall.parse_openid_list(value), [])

    def test_dedupes_preserving_order(self):
        self.assertEqual(atall.parse_openid_list("b a b a"), ["b", "a"])


class PlatformTableTest(unittest.TestCase):
    """平台能力表：哪三个属性、哪些平台有什么。"""

    def test_aiocqhttp_has_at_segment_and_trusted_role(self):
        info = atall.describe_platform("aiocqhttp")
        self.assertTrue(info["supported"])
        self.assertTrue(info["at_segment"])
        self.assertTrue(info["trusted_role"])

    def test_qq_official_degraded(self):
        info = atall.describe_platform("qq_official")
        self.assertTrue(info["supported"])
        self.assertFalse(info["at_segment"])
        self.assertFalse(info["trusted_role"])

    def test_unknown_platform_unsupported(self):
        info = atall.describe_platform("telegram")
        self.assertFalse(info["supported"])
        self.assertFalse(info["at_segment"])

    def test_case_insensitive(self):
        self.assertTrue(atall.supports_at_segment("AIOCQHTTP"))


class CheckAdminTest(unittest.TestCase):
    """权限：有可信角色就认角色，没有就只认白名单。"""

    def test_trusted_role_owner(self):
        ok, _reason = atall.check_admin({"platform": "aiocqhttp", "role": "owner"})
        self.assertTrue(ok)

    def test_trusted_role_admin(self):
        ok, _reason = atall.check_admin({"platform": "aiocqhttp", "role": "admin"})
        self.assertTrue(ok)

    def test_trusted_role_member_denied(self):
        ok, reason = atall.check_admin({"platform": "aiocqhttp", "role": "member"})
        self.assertFalse(ok)
        self.assertIn("仅管理员可用", reason)

    def test_is_admin_flag_wins_over_role(self):
        """宿主若已经算过 is_admin，就用它，不再猜 role。"""
        ok, _ = atall.check_admin({"platform": "aiocqhttp", "is_admin": True, "role": "member"})
        self.assertTrue(ok)
        ok, _ = atall.check_admin({"platform": "aiocqhttp", "is_admin": False, "role": "owner"})
        self.assertFalse(ok)

    def test_untrusted_platform_uses_allowlist(self):
        ok, _ = atall.check_admin(
            {"platform": "qq_official", "sender_id": "OPENID1", "role": "member"},
            admin_openids=["OPENID1"],
        )
        self.assertTrue(ok)

    def test_untrusted_platform_denies_with_openid_hint(self):
        ok, reason = atall.check_admin(
            {"platform": "qq_official", "sender_id": "OPENID9"},
            admin_openids=["OPENID1"],
        )
        self.assertFalse(ok)
        self.assertIn("OPENID9", reason)
        self.assertIn("白名单", reason)

    def test_empty_allowlist_tells_user_their_openid(self):
        ok, reason = atall.check_admin({"platform": "qq_official", "sender_id": "OPENID9"})
        self.assertFalse(ok)
        self.assertIn("OPENID9", reason)
        self.assertIn("admin_openids", reason)

    def test_role_in_trusted_platform_ignores_allowlist(self):
        """有可信角色时白名单不该起作用（原实现的分流语义）。"""
        ok, _ = atall.check_admin(
            {"platform": "aiocqhttp", "role": "member", "sender_id": "x"},
            admin_openids=["x"],
        )
        self.assertFalse(ok)


class BuildMessageTest(unittest.TestCase):
    """出站消息：真 @ 还是纯文本点名。"""

    def test_at_segment_platform(self):
        plan = atall.build_message("aiocqhttp", "开会了")
        self.assertEqual(plan["action"], "qq.send_group_at_all")
        self.assertTrue(plan["at_mention"])
        self.assertEqual(plan["text"], "开会了")
        self.assertEqual(plan["note"], "")

    def test_degraded_platform_prepends_mark(self):
        plan = atall.build_message("qq_official", "开会了")
        self.assertEqual(plan["action"], "message.send_text")
        self.assertFalse(plan["at_mention"])
        self.assertEqual(plan["text"], f"{atall.AT_ALL_TEXT_MARK}\n开会了")
        self.assertIn("不会收到", plan["note"])

    def test_text_stripped(self):
        self.assertEqual(atall.build_message("aiocqhttp", "  x  ")["text"], "x")


class CooldownTest(unittest.TestCase):
    """冷却：按 key 记，剩余秒数向上取整 +1。"""

    def test_first_call_allowed(self):
        clock = sup.fake_clock()
        cd = atall.Cooldown(30, clock=clock)
        self.assertEqual(cd.remaining("g1"), 0)

    def test_after_mark_blocks(self):
        clock = sup.fake_clock()
        cd = atall.Cooldown(30, clock=clock)
        cd.mark("g1")
        self.assertGreater(cd.remaining("g1"), 0)

    def test_keyed_separately(self):
        clock = sup.fake_clock()
        cd = atall.Cooldown(30, clock=clock)
        cd.mark("g1")
        self.assertGreater(cd.remaining("g1"), 0)
        self.assertEqual(cd.remaining("g2"), 0)

    def test_expires(self):
        clock = sup.fake_clock()
        cd = atall.Cooldown(30, clock=clock)
        cd.mark("g1")
        clock.state["now"] += 31
        self.assertEqual(cd.remaining("g1"), 0)

    def test_reset(self):
        clock = sup.fake_clock()
        cd = atall.Cooldown(30, clock=clock)
        cd.mark("g1")
        cd.reset()
        self.assertEqual(cd.remaining("g1"), 0)


class PrepareTest(unittest.TestCase):
    """预检：平台 / 权限 / 空文本 / 冷却 四道闸。"""

    def setUp(self) -> None:
        self.clock = sup.fake_clock()
        self.cd = atall.Cooldown(30, clock=self.clock)

    def test_unsupported_platform(self):
        plan = atall.prepare_at_all({"platform": "telegram"}, "hi", cooldown=self.cd)
        self.assertFalse(plan["ok"])
        self.assertIn("不支持当前平台", plan["message"])

    def test_no_permission(self):
        plan = atall.prepare_at_all(
            {"platform": "aiocqhttp", "role": "member", "chat_id": "1"}, "hi", cooldown=self.cd
        )
        self.assertFalse(plan["ok"])
        self.assertIn("没有权限", plan["message"])

    def test_empty_text(self):
        plan = atall.prepare_at_all(
            {"platform": "aiocqhttp", "role": "admin", "chat_id": "1"}, "   ", cooldown=self.cd
        )
        self.assertFalse(plan["ok"])
        self.assertIn("缺少消息内容", plan["message"])

    def test_ok_on_at_platform(self):
        plan = atall.prepare_at_all(
            {"platform": "aiocqhttp", "role": "admin", "chat_id": "1"}, "开会", cooldown=self.cd
        )
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["action"], "qq.send_group_at_all")
        self.assertEqual(plan["params"], {"text": "开会", "group_id": "1"})
        self.assertTrue(plan["at_mention"])

    def test_ok_on_degraded_platform(self):
        plan = atall.prepare_at_all(
            {"platform": "qq_official", "sender_id": "OP", "chat_id": "1"},
            "开会",
            admin_openids=["OP"],
            cooldown=self.cd,
        )
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["action"], "message.send_text")
        self.assertEqual(plan["params"], {"text": f"{atall.AT_ALL_TEXT_MARK}\n开会", "chat_id": "1"})
        self.assertFalse(plan["at_mention"])

    def test_cooldown_blocks_second(self):
        ctx = {"platform": "aiocqhttp", "role": "admin", "chat_id": "1"}
        self.assertTrue(atall.prepare_at_all(ctx, "a", cooldown=self.cd)["ok"])
        second = atall.prepare_at_all(ctx, "b", cooldown=self.cd)
        self.assertFalse(second["ok"])
        self.assertIn("冷却中", second["message"])
        self.assertGreater(second["cooldown_left"], 0)

    def test_consume_false_does_not_take_cooldown(self):
        ctx = {"platform": "aiocqhttp", "role": "admin", "chat_id": "1"}
        atall.prepare_at_all(ctx, "a", cooldown=self.cd, consume=False)
        self.assertTrue(atall.prepare_at_all(ctx, "a", cooldown=self.cd)["ok"])

    def test_group_key_used_for_cooldown(self):
        ctx_a = {"platform": "aiocqhttp", "role": "admin", "chat_id": "1"}
        ctx_b = {"platform": "aiocqhttp", "role": "admin", "chat_id": "2"}
        self.assertTrue(atall.prepare_at_all(ctx_a, "a", cooldown=self.cd)["ok"])
        self.assertTrue(atall.prepare_at_all(ctx_b, "a", cooldown=self.cd)["ok"])


class SendTest(unittest.TestCase):
    """真正发送：缺能力抛异常、有客户端调对动作。"""

    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(atall)

    def tearDown(self) -> None:
        platform_api.reset_client()

    def test_tools_registered(self):
        names = self.shell.tool_names()
        self.assertIn("at_all_members", names)
        self.assertIn("at_all_precheck", names)
        self.assertIn("at_all_platform_support", names)

    def test_send_raises_when_at_action_missing(self):
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            self.shell.call(
                "at_all_members", {"message": "开会", "platform": "aiocqhttp"}
            )
        self.assertEqual(ctx.exception.action, "session.context")

    def test_send_raises_with_action_detail_when_context_works(self):
        client = sup.RecordingClient(
            supported=("session.context",),
            results={"session.context": sup.qq_context()},
        )
        with sup.fake_platform(client):
            with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
                self.shell.call("at_all_members", {"message": "开会"})
        self.assertEqual(ctx.exception.action, "qq.send_group_at_all")
        self.assertIn("qq.send_group_at_all", str(ctx.exception))
        self.assertIn("group_id", ctx.exception.params)

    def test_send_success_on_at_platform(self):
        client = sup.RecordingClient(
            supported=atall.REQUIRED_ACTIONS,
            results={"session.context": sup.qq_context()},
        )
        with sup.fake_platform(client):
            result = self.shell.call("at_all_members", {"message": "开会"})
        self.assertTrue(result["ok"])
        self.assertTrue(result["at_mention"])
        self.assertEqual(
            client.params_of("qq.send_group_at_all"), [{"text": "开会", "group_id": "987654321"}]
        )

    def test_send_degraded_on_qq_official(self):
        client = sup.RecordingClient(
            supported=atall.REQUIRED_ACTIONS,
            results={
                "session.context": sup.qq_context(
                    platform="qq_official", role="member", is_admin=False, sender_id="OP1"
                )
            },
        )
        with sup.fake_platform(client):
            result = self.shell.call(
                "at_all_members", {"message": "开会", "admin_openids": ["OP1"]}
            )
        self.assertTrue(result["ok"])
        self.assertFalse(result["at_mention"])
        self.assertEqual(client.count("qq.send_group_at_all"), 0)
        self.assertEqual(
            client.params_of("message.send_text"),
            [{"text": f"{atall.AT_ALL_TEXT_MARK}\n开会", "chat_id": "987654321"}],
        )

    def test_precheck_works_without_platform(self):
        """预检本身不该因为拿不到会话而失败 —— 它只回答「能不能」。"""
        result = self.shell.call(
            "at_all_precheck", {"platform": "aiocqhttp", "role": "admin", "sender_id": "1"}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["would_send"], "qq.send_group_at_all")
        self.assertTrue(result["at_mention"])

    def test_precheck_reports_denial(self):
        result = self.shell.call(
            "at_all_precheck", {"platform": "qq_official", "sender_id": "OPX"}
        )
        self.assertFalse(result["ok"])
        self.assertIn("OPX", result["reason"])

    def test_platform_support_tool(self):
        result = self.shell.call("at_all_platform_support", {"platform": "qq_official"})
        self.assertFalse(result["at_segment"])
        self.assertTrue(result["supported"])

    def test_cooldown_shared_across_calls(self):
        client = sup.RecordingClient(
            supported=atall.REQUIRED_ACTIONS,
            results={"session.context": sup.qq_context()},
        )
        with sup.fake_platform(client):
            first = self.shell.call("at_all_members", {"message": "a"})
            second = self.shell.call("at_all_members", {"message": "b"})
        self.assertTrue(first["ok"])
        self.assertFalse(second["ok"])
        self.assertIn("冷却中", second["message"])
        self.assertEqual(client.count("qq.send_group_at_all"), 1)


class ManifestTest(unittest.TestCase):
    def test_manifest_matches_code(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(tuple(data["requires_actions"]), atall.REQUIRED_ACTIONS)
        self.assertEqual(data["status"], "partial")

    def test_actions_in_catalog(self):
        for action in atall.REQUIRED_ACTIONS:
            with self.subTest(action=action):
                platform_api.spec(action)


if __name__ == "__main__":
    unittest.main()
