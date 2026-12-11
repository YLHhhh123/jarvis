"""account-link 的单元测试。

这是本批唯一「除了平台身份之外全部可完整实现」的插件，所以测试压得最重：

1. **验证码**：``secrets`` 生成、TTL、单次使用、重签发作废旧码、失败计数
2. **绑定表**：双向对称、重新绑定不留三角
3. **权限同步**：``grant`` 只同步 src 真有的等级；``revoke`` 只回收自己授的
   （原实现盲删 dst_id，是个真缺陷，这里用回归测试钉住）
4. **落盘**：JSON 原子写、坏文件不炸
5. **工具层**：显式给 ``platform``/``user_id`` 时完全不碰平台能力
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
for candidate in (str(HOST_DIR), str(HERE)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import platform_api  # noqa: E402
import plugin_api  # noqa: E402
import plugin_test_support as sup  # noqa: E402

link = sup.load_plugin_module(HERE, alias="account_link")


# ---------------------------------------------------------------------------
# 身份键
# ---------------------------------------------------------------------------


class IdentityKeyTest(unittest.TestCase):
    def test_identity_key(self):
        self.assertEqual(link.identity_key("telegram", 123), "telegram:123")
        self.assertEqual(link.identity_key("aiocqhttp", "456"), "aiocqhttp:456")

    def test_split_key(self):
        self.assertEqual(link.split_key("telegram:123"), ("telegram", "123"))
        self.assertEqual(link.split_key("123"), ("", "123"))

    def test_id_of(self):
        self.assertEqual(link.id_of("telegram:123"), "123")
        self.assertEqual(link.id_of("123"), "123")

    def test_same_platform(self):
        self.assertTrue(link.same_platform("telegram:1", "telegram:2"))
        self.assertFalse(link.same_platform("telegram:1", "aiocqhttp:1"))


# ---------------------------------------------------------------------------
# 验证码
# ---------------------------------------------------------------------------


class GenerateCodeTest(unittest.TestCase):
    def test_six_digits_by_default(self):
        for _ in range(20):
            code = link.generate_code()
            self.assertEqual(len(code), 6)
            self.assertTrue(code.isdigit())

    def test_leading_zero_preserved(self):
        """``f"{value:06d}"`` 的补零：0 必须是 "000000" 而不是 "0"。"""
        code = link.generate_code(rng=lambda _upper: 0)
        self.assertEqual(code, "000000")

    def test_custom_digits(self):
        self.assertEqual(len(link.generate_code(4, rng=lambda _u: 9)), 4)

    def test_zero_digits_rejected(self):
        with self.assertRaises(ValueError):
            link.generate_code(0)

    def test_uses_secrets_not_random(self):
        """原实现用 ``random``（可预测）。这里必须来自 ``secrets``。"""
        import inspect

        source = inspect.getsource(link.generate_code)
        self.assertIn("secrets", source)
        self.assertNotIn("random.", source)


class CodeStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = sup.fake_clock(start=1000.0)
        self.store = link.CodeStore(ttl=600, clock=self.clock)

    def test_issue_and_lookup(self):
        code, entry = self.store.issue("telegram:1")
        self.assertEqual(entry.source, "telegram:1")
        got = self.store.lookup(code)
        self.assertIsNotNone(got)
        self.assertEqual(got.source, "telegram:1")

    def test_reissue_invalidates_old(self):
        first, _ = self.store.issue("telegram:1")
        second, _ = self.store.issue("telegram:1")
        self.assertNotEqual(first, second)
        self.assertIsNone(self.store.lookup(first))
        self.assertIsNotNone(self.store.lookup(second))

    def test_expiry(self):
        code, _ = self.store.issue("telegram:1")
        self.clock.state["now"] += 601
        self.assertIsNone(self.store.lookup(code))

    def test_consume_is_single_use(self):
        code, _ = self.store.issue("telegram:1")
        self.assertIsNotNone(self.store.consume(code))
        self.assertIsNone(self.store.consume(code))

    def test_purge(self):
        code, _ = self.store.issue("telegram:1")
        self.clock.state["now"] += 700
        self.assertEqual(self.store.purge(), [code])
        self.assertEqual(len(self.store), 0)

    def test_issue_purges_expired(self):
        old, _ = self.store.issue("telegram:1")
        self.clock.state["now"] += 700
        self.store.issue("telegram:2")
        self.assertIsNone(self.store.lookup(old))
        self.assertEqual(len(self.store), 1)

    def test_dump_load_roundtrip_skips_expired(self):
        code, _ = self.store.issue("telegram:1")
        data = self.store.dump()
        self.assertIn(code, data)
        self.assertEqual(data[code]["from"], "telegram:1")

        fresh = link.CodeStore(ttl=600, clock=self.clock)
        fresh.load(data)
        self.assertIsNotNone(fresh.lookup(code))

        self.clock.state["now"] += 700
        stale = link.CodeStore(ttl=600, clock=self.clock)
        stale.load(data)
        self.assertEqual(len(stale), 0)

    def test_load_ignores_garbage(self):
        store = link.CodeStore(ttl=600, clock=self.clock)
        store.load({"a": "not-a-mapping", "b": {"from": "x", "ts": "bad"}, "c": None})
        self.assertEqual(len(store), 0)

    def test_failure_counter(self):
        for expected in (1, 2, 3):
            self.assertEqual(self.store.note_failure("telegram:1"), expected)
        self.store.note_success("telegram:1")
        self.assertEqual(self.store.note_failure("telegram:1"), 1)

    def test_blocked_after_max(self):
        store = link.CodeStore(max_attempts=2, clock=self.clock)
        store.note_failure("x")
        self.assertFalse(store.blocked("x"))
        store.note_failure("x")
        self.assertTrue(store.blocked("x"))


# ---------------------------------------------------------------------------
# 绑定表
# ---------------------------------------------------------------------------


class PairStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.pairs = link.PairStore()

    def test_link_is_bidirectional(self):
        self.pairs.link("telegram:1", "aiocqhttp:2")
        self.assertEqual(self.pairs.get("telegram:1"), "aiocqhttp:2")
        self.assertEqual(self.pairs.get("aiocqhttp:2"), "telegram:1")
        self.assertEqual(len(self.pairs), 2)

    def test_relink_detaches_old_partner(self):
        self.pairs.link("telegram:1", "aiocqhttp:2")
        self.pairs.link("telegram:1", "aiocqhttp:3")
        self.assertIsNone(self.pairs.get("aiocqhttp:2"))
        self.assertEqual(self.pairs.get("telegram:1"), "aiocqhttp:3")

    def test_unlink_removes_both(self):
        self.pairs.link("telegram:1", "aiocqhttp:2")
        other = self.pairs.unlink("telegram:1")
        self.assertEqual(other, "aiocqhttp:2")
        self.assertEqual(len(self.pairs), 0)

    def test_unlink_unknown(self):
        self.assertIsNone(self.pairs.unlink("nobody"))

    def test_rejects_same_identity(self):
        with self.assertRaises(ValueError):
            self.pairs.link("a:1", "a:1")

    def test_rejects_empty(self):
        with self.assertRaises(ValueError):
            self.pairs.link("", "a:1")

    def test_dump_load(self):
        self.pairs.link("t:1", "q:2")
        dumped = self.pairs.dump()
        fresh = link.PairStore()
        fresh.load(dumped)
        self.assertEqual(fresh.get("t:1"), "q:2")

    def test_load_skips_non_string(self):
        pairs = link.PairStore()
        pairs.load({"a": 1, "b": "c"})
        self.assertEqual(pairs.dump(), {"b": "c"})


# ---------------------------------------------------------------------------
# 权限同步（本插件真正的价值）
# ---------------------------------------------------------------------------


class AdminDirectoryTest(unittest.TestCase):
    def make(self) -> "link.AdminDirectory":
        return link.AdminDirectory(
            admins_id=["100"],
            tier_ids={
                "top_admin_ids": [],
                "mid_admin_ids": ["100"],
                "normal_admin_ids": ["100", "200"],
            },
        )

    def test_grant_copies_only_src_levels(self):
        """src 在中级与普通级 → 只同步这两级，绝不凭空给顶级。"""
        admins = self.make()
        acts = admins.grant("q:100", "t:777")
        self.assertTrue(acts)
        self.assertIn("777", admins.admins_id)
        self.assertIn("777", admins.tier_ids["mid_admin_ids"])
        self.assertIn("777", admins.tier_ids["normal_admin_ids"])
        self.assertEqual(admins.tier_ids["top_admin_ids"], [])
        self.assertEqual(
            sorted(admins.grants["777"]["tiers"]),
            ["mid_admin_ids", "normal_admin_ids"],
        )

    def test_grant_same_bare_id_is_noop(self):
        """跨平台同号（TG 100 与 QQ 100）在权限表里是同一个裸 id —— 无从区分，只记录不给。"""
        admins = link.AdminDirectory(admins_id=["100"])
        self.assertEqual(admins.grant("q:100", "t:100"), [])
        self.assertEqual(admins.grants, {})

    def test_grant_uses_bare_id(self):
        """admins_id / tier_ids 存的是裸 id，不是 ``platform:id``。"""
        admins = link.AdminDirectory(admins_id=["100"])
        admins.grant("q:100", "t:999")
        self.assertIn("999", admins.admins_id)
        self.assertNotIn("t:999", admins.admins_id)

    def test_grant_is_idempotent(self):
        admins = link.AdminDirectory(admins_id=["100"])
        admins.grant("q:100", "t:999")
        again = admins.grant("q:100", "t:999")
        self.assertEqual(again, [])
        self.assertEqual(admins.admins_id.count("999"), 1)

    def test_grant_non_admin_source_does_nothing(self):
        admins = link.AdminDirectory(admins_id=["100"])
        acts = admins.grant("q:555", "t:999")
        self.assertEqual(acts, [])
        self.assertNotIn("999", admins.admins_id)
        self.assertNotIn("999", admins.grants)

    def test_grant_rejects_same_id(self):
        admins = link.AdminDirectory(admins_id=["100"])
        self.assertEqual(admins.grant("q:100", "t:100"), [])

    def test_grant_requires_valid_ids(self):
        admins = link.AdminDirectory()
        with self.assertRaises(ValueError):
            admins.grant("", "t:1")

    def test_revoke_removes_only_granted(self):
        admins = link.AdminDirectory(admins_id=["100"])
        admins.grant("q:100", "t:999")
        acts = admins.revoke("t:999")
        self.assertTrue(acts)
        self.assertNotIn("999", admins.admins_id)

    def test_revoke_does_nothing_when_never_granted(self):
        """回归测试：原实现盲删 dst_id，会把一个本来合法的管理员降权。"""
        admins = link.AdminDirectory(admins_id=["100", "999"])
        acts = admins.revoke("t:999")
        self.assertEqual(acts, [])
        self.assertIn("999", admins.admins_id)

    def test_revoke_only_removes_levels_it_granted(self):
        admins = self.make()  # 100 在 mid + normal
        admins.grant("q:100", "t:777")
        # 管理员事后手工把 t:777 提到了顶层
        admins.tier_ids["top_admin_ids"].append("777")
        acts = admins.revoke("t:777")
        self.assertTrue(acts)
        self.assertIn("777", admins.tier_ids["top_admin_ids"])  # 手工授的级别保留
        self.assertNotIn("777", admins.tier_ids["mid_admin_ids"])

    def test_revoke_clears_grant_record(self):
        admins = link.AdminDirectory(admins_id=["100"])
        admins.grant("q:100", "t:999")
        admins.revoke("t:999")
        self.assertNotIn("999", admins.grants)
        # 再撤一次什么都不做
        self.assertEqual(admins.revoke("t:999"), [])

    def test_levels_and_highest_tier(self):
        admins = self.make()
        self.assertEqual(admins.levels_of("100"), ["mid_admin_ids", "normal_admin_ids"])
        self.assertEqual(admins.highest_tier("100"), 2)
        self.assertEqual(admins.levels_of("nobody"), [])
        self.assertEqual(admins.highest_tier("nobody"), 99)

    def test_roundtrip(self):
        admins = self.make()
        admins.grant("q:100", "t:999")
        restored = link.AdminDirectory.from_dict(admins.as_dict())
        self.assertEqual(restored.admins_id, admins.admins_id)
        self.assertEqual(restored.tier_ids, admins.tier_ids)
        self.assertEqual(restored.grants, admins.grants)

    def test_from_dict_tolerates_garbage(self):
        admins = link.AdminDirectory.from_dict(
            {"admins_id": "not-a-list", "tier_ids": 5, "grants": {"x": "bad"}}
        )
        self.assertEqual(admins.admins_id, [])
        self.assertEqual(admins.tier_ids, {k: [] for k in link.TIER_KEYS})
        self.assertEqual(admins.grants, {})

    def test_as_dict_shape(self):
        data = link.AdminDirectory(admins_id=["1"]).as_dict()
        self.assertEqual(set(data), {"admins_id", "tier_ids", "grants"})
        self.assertEqual(set(data["tier_ids"]), set(link.TIER_KEYS))


# ---------------------------------------------------------------------------
# 服务层（端到端：发码 → 兑换 → 权限同步 → 解绑 → 回收）
# ---------------------------------------------------------------------------


class ServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.clock = sup.fake_clock(start=2000.0)
        self.svc = link.LinkService(
            link.JsonFileStore(self.dir / "state.json"), clock=self.clock
        )
        self.svc.admins = link.AdminDirectory(
            admins_id=["100"],
            tier_ids={"top_admin_ids": [], "mid_admin_ids": ["100"], "normal_admin_ids": []},
        )
        #: QQ 侧 100 是中级超管；TG 侧用 555 当目标，避免裸 id 撞车
        self.svc.save()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def redeem(self) -> dict[str, Any]:
        issued = self.svc.issue_code("aiocqhttp:100")
        return self.svc.redeem(issued["code"], "telegram:555")

    def test_issue_code_shape(self):
        result = self.svc.issue_code("aiocqhttp:100")
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["code"]), 6)
        self.assertEqual(result["ttl_seconds"], 600)
        self.assertIn("另一个平台", result["message"])

    def test_issue_requires_platform_id(self):
        with self.assertRaises(ValueError):
            self.svc.issue_code("nocolon")

    def test_redeem_success_and_permission_sync(self):
        result = self.redeem()
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "aiocqhttp:100")
        self.assertEqual(result["target"], "telegram:555")
        self.assertTrue(result["permission_actions"])
        self.assertIn("admins_id", result["message"])
        self.assertIn("555", self.svc.admins.admins_id)
        self.assertIn("555", self.svc.admins.tier_ids["mid_admin_ids"])

    def test_redeem_binds_both_directions(self):
        self.redeem()
        self.assertEqual(self.svc.pairs.get("telegram:555"), "aiocqhttp:100")
        self.assertEqual(self.svc.pairs.get("aiocqhttp:100"), "telegram:555")

    def test_code_is_single_use(self):
        issued = self.svc.issue_code("aiocqhttp:100")
        self.assertTrue(self.svc.redeem(issued["code"], "telegram:555")["ok"])
        second = self.svc.redeem(issued["code"], "telegram:200")
        self.assertFalse(second["ok"])
        self.assertIn("无效或已过期", second["error"])

    def test_same_platform_rejected(self):
        issued = self.svc.issue_code("aiocqhttp:100")
        result = self.svc.redeem(issued["code"], "aiocqhttp:200")
        self.assertFalse(result["ok"])
        self.assertIn("同一平台", result["error"])
        # 码不该被消费掉
        self.assertIsNotNone(self.svc.codes.lookup(issued["code"]))

    def test_self_binding_rejected(self):
        issued = self.svc.issue_code("aiocqhttp:100")
        result = self.svc.redeem(issued["code"], "aiocqhttp:100")
        self.assertFalse(result["ok"])
        self.assertIn("自己", result["error"])

    def test_bad_code_increments_attempts(self):
        first = self.svc.redeem("000000", "telegram:100")
        self.assertFalse(first["ok"])
        self.assertEqual(first["attempts"], 1)

    def test_too_many_failures_blocks(self):
        for _ in range(self.svc.codes.max_attempts):
            self.svc.redeem("999999", "telegram:100")
        result = self.svc.redeem("999999", "telegram:100")
        self.assertFalse(result["ok"])
        self.assertIn("次数过多", result["error"])

    def test_expired_code(self):
        issued = self.svc.issue_code("aiocqhttp:100")
        self.clock.state["now"] += 601
        result = self.svc.redeem(issued["code"], "telegram:100")
        self.assertFalse(result["ok"])
        self.assertIn("过期", result["error"])

    def test_my_binding(self):
        self.redeem()
        mine = self.svc.my_binding("telegram:555")
        self.assertEqual(mine["bound"], "aiocqhttp:100")
        empty = self.svc.my_binding("telegram:999")
        self.assertEqual(empty["bound"], "")

    def test_unbind_revokes(self):
        self.redeem()
        result = self.svc.unbind("telegram:555")
        self.assertTrue(result["ok"])
        self.assertEqual(result["was_bound"], "aiocqhttp:100")
        self.assertNotIn("555", self.svc.admins.admins_id)
        self.assertNotIn("555", self.svc.admins.tier_ids["mid_admin_ids"])
        self.assertIsNone(self.svc.pairs.get("telegram:555"))

    def test_unbind_without_binding(self):
        result = self.svc.unbind("telegram:999")
        self.assertFalse(result["ok"])
        self.assertIn("没有绑定", result["error"])

    def test_persisted_across_instances(self):
        self.redeem()
        fresh = link.LinkService(
            link.JsonFileStore(self.dir / "state.json"), clock=self.clock
        )
        self.assertEqual(fresh.pairs.get("telegram:555"), "aiocqhttp:100")
        self.assertTrue(fresh.admins.is_admin("555"))
        self.assertIn("555", fresh.admins.tier_ids["mid_admin_ids"])

    def test_state_file_is_json_object(self):
        self.redeem()
        data = json.loads((self.dir / "state.json").read_bytes().decode("utf-8"))
        self.assertIn("codes", data)
        self.assertIn("pairs", data)
        self.assertIn("admins", data)
        self.assertIn("grants", data["admins"])

    def test_corrupt_state_file_does_not_crash(self):
        (self.dir / "bad.json").write_bytes(b"{not json")
        fresh = link.LinkService(link.JsonFileStore(self.dir / "bad.json"), clock=self.clock)
        self.assertEqual(fresh.pairs.get("x"), None)

    def test_save_is_atomic_no_tmp_left(self):
        self.redeem()
        leftovers = list(self.dir.glob("*.tmp"))
        self.assertEqual(leftovers, [])


# ---------------------------------------------------------------------------
# 工具层
# ---------------------------------------------------------------------------


class ToolTest(unittest.TestCase):
    def setUp(self) -> None:
        platform_api.reset_client()
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.shell = sup.activate(link)
        self.svc = link.LinkService(link.JsonFileStore(self.dir / "s.json"))
        self.prev = link.set_service(self.svc)

    def tearDown(self) -> None:
        link.set_service(self.prev)
        platform_api.reset_client()
        self._tmp.cleanup()

    def test_tools_registered(self):
        for expected in (
            "account_link_issue_code",
            "account_link_redeem",
            "account_link_my_binding",
            "account_link_unbind",
            "account_link_permissions",
            "account_link_capabilities",
        ):
            self.assertIn(expected, self.shell.tool_names())

    def test_capabilities_marks_partial_but_lists_complete_parts(self):
        result = self.shell.call("account_link_capabilities")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["missing_actions"], ["session.context"])
        self.assertEqual(len(result["complete_parts"]), 3)

    def test_issue_code_with_explicit_identity_needs_no_platform(self):
        """给了 platform/user_id 就不该问平台 —— 这是本插件能完整实现的那部分。"""
        result = self.shell.call(
            "account_link_issue_code", {"platform": "aiocqhttp", "user_id": "100"}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "aiocqhttp:100")
        self.assertEqual(len(result["code"]), 6)

    def test_issue_code_without_platform_raises(self):
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            self.shell.call("account_link_issue_code")
        self.assertEqual(ctx.exception.action, "session.context")

    def test_issue_code_from_context(self):
        client = sup.RecordingClient(
            supported=("session.context",),
            results={"session.context": {"platform": "telegram", "sender_id": "321"}},
        )
        with sup.fake_platform(client):
            result = self.shell.call("account_link_issue_code")
        self.assertEqual(result["source"], "telegram:321")
        self.assertEqual(client.count("session.context"), 1)

    def test_redeem_with_explicit_identities(self):
        issued = self.shell.call(
            "account_link_issue_code", {"platform": "aiocqhttp", "user_id": "100"}
        )
        result = self.shell.call(
            "account_link_redeem",
            {"code": issued["code"], "platform": "telegram", "user_id": "555"},
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["target"], "telegram:555")

    def test_redeem_requires_code(self):
        result = self.shell.call(
            "account_link_redeem", {"platform": "telegram", "user_id": "1"}
        )
        self.assertFalse(result["ok"])
        self.assertIn("用法", result["error"])

    def test_my_binding_and_unbind(self):
        issued = self.shell.call(
            "account_link_issue_code", {"platform": "aiocqhttp", "user_id": "100"}
        )
        self.shell.call(
            "account_link_redeem",
            {"code": issued["code"], "platform": "telegram", "user_id": "555"},
        )
        mine = self.shell.call(
            "account_link_my_binding", {"platform": "telegram", "user_id": "555"}
        )
        self.assertEqual(mine["bound"], "aiocqhttp:100")

        undone = self.shell.call(
            "account_link_unbind", {"platform": "telegram", "user_id": "555"}
        )
        self.assertTrue(undone["ok"])

    def test_permissions_tool(self):
        self.svc.admins = link.AdminDirectory(admins_id=["100"])
        self.svc.admins.grant("q:100", "t:999")
        result = self.shell.call("account_link_permissions", {"user_id": "999"})
        self.assertTrue(result["ok"])
        self.assertTrue(result["is_admin"])
        self.assertEqual(result["granted_by_this_plugin"]["admins"], True)

    def test_permissions_requires_user_id(self):
        result = self.shell.call("account_link_permissions", {})
        self.assertFalse(result["ok"])


class ManifestTest(unittest.TestCase):
    def test_manifest_matches(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(tuple(data["requires_actions"]), link.REQUIRED_ACTIONS)
        self.assertEqual(data["status"], "partial")
        self.assertEqual(data["version"], link.VERSION)


if __name__ == "__main__":
    unittest.main()
