"""account-bind 的单元测试。

七块：

1. 账号 id 提取 —— 三套平台规则（aiocqhttp / weixin_oc / qq_official）
2. 绑定表 —— 双向对称、幂等、拒绝环、待确认、验证码、TTL、序列化
3. 好感度 key —— global / group / separate_groups 三种口径
4. 好感度账本 —— 累计、冷却、等级、迁移合并、序列化
5. 会话合并判定 —— 三条约束（别名 / 私聊 / 平台安全）
6. 钩子 —— `Modified{ident}` 与 `Modified{system_append}`，以及各种不合并的路径
7. 工具层 —— 三条绑定路径、解绑权限、好感度查询

本插件是 `complete`：全部用例在**没有任何平台客户端**的情况下跑通。
"""

from __future__ import annotations

import json
import sys
import tempfile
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

ab = sup.load_plugin_module(HERE, alias="account_bind")


class HookCtx:
    def __init__(self, hook_name: str, payload: dict) -> None:
        self.hook = hook_name
        self.payload = payload


class ExtractIdsTest(unittest.TestCase):
    def test_aiocqhttp_at_and_digits(self):
        ids = ab.extract_account_ids("aiocqhttp", "看看 123456789", at_ids=["987654321"])
        self.assertEqual(ids, ["987654321", "123456789"])

    def test_aiocqhttp_requires_five_digits(self):
        self.assertEqual(ab.extract_account_ids("aiocqhttp", "编号 1234"), [])

    def test_aiocqhttp_dedupes(self):
        ids = ab.extract_account_ids("aiocqhttp", "123456", at_ids=["123456"])
        self.assertEqual(ids, ["123456"])

    def test_weixin_keeps_alnum(self):
        ids = ab.extract_account_ids("weixin_oc", "wxid_abc123")
        self.assertIn("wxid_abc123", ids)

    def test_qq_official_extracts_openid(self):
        ids = ab.extract_account_ids(
            "qq_official", "把 <@ABCDEF0123456789ABCD> 拉进来"
        )
        self.assertEqual(ids, ["ABCDEF0123456789ABCD"])

    def test_qq_official_drops_fake_ids(self):
        ids = ab.extract_account_ids(
            "qq_official", "@all 和 qq_official 和 unknown_selfid", at_ids=["all"]
        )
        self.assertEqual(ids, [])

    def test_qq_official_keeps_digits(self):
        ids = ab.extract_account_ids("qq_official", "QQ 123456789")
        self.assertEqual(ids, ["123456789"])

    def test_unknown_platform_uses_default(self):
        ids = ab.extract_account_ids("telegram", "123456")
        self.assertEqual(ids, ["123456"])

    def test_empty(self):
        self.assertEqual(ab.extract_account_ids("aiocqhttp"), [])
        self.assertEqual(ab.extract_account_ids("", ""), [])

    def test_none_at_items_skipped(self):
        self.assertEqual(ab.extract_account_ids("aiocqhttp", "", at_ids=[None, "123456"]), ["123456"])


class PlatformTableTest(unittest.TestCase):
    def test_binding_support(self):
        for platform in ("aiocqhttp", "telegram", "weixin_oc", "qq_official"):
            with self.subTest(platform=platform):
                self.assertTrue(ab.platform_supports_binding(platform))
        self.assertFalse(ab.platform_supports_binding("cli"))

    def test_session_merge_support(self):
        self.assertTrue(ab.platform_supports_session_merge("aiocqhttp"))
        self.assertTrue(ab.platform_supports_session_merge("telegram"))
        self.assertFalse(ab.platform_supports_session_merge("weixin_oc"))
        self.assertFalse(ab.platform_supports_session_merge("qq_official"))

    def test_case_insensitive(self):
        self.assertTrue(ab.platform_supports_binding("AIOCQHTTP"))


class BindingTableTest(unittest.TestCase):
    def setUp(self) -> None:
        self.now = {"t": 1000.0}
        self.table = ab.BindingTable(
            clock=lambda: self.now["t"], code_factory=lambda: "1234"
        )

    def test_bind_and_canonical(self):
        result = self.table.bind("1", "2")
        self.assertTrue(result["ok"])
        self.assertTrue(result["changed"])
        self.assertEqual(self.table.canonical("2"), "1")
        self.assertEqual(self.table.canonical("1"), "1")
        self.assertEqual(self.table.canonical("3"), "3")

    def test_bidirectional_symmetry(self):
        self.table.bind("1", "2")
        self.assertEqual(self.table.aliases_of("1"), ["2"])
        self.assertEqual(self.table.owner_of("2"), "1")

    def test_idempotent(self):
        self.table.bind("1", "2")
        again = self.table.bind("1", "2")
        self.assertTrue(again["ok"])
        self.assertFalse(again["changed"])
        self.assertEqual(self.table.aliases_of("1"), ["2"])

    def test_self_bind_rejected(self):
        result = self.table.bind("1", "1")
        self.assertFalse(result["ok"])
        self.assertIn("自己", result["reason"])

    def test_empty_rejected(self):
        self.assertFalse(self.table.bind("", "2")["ok"])
        self.assertFalse(self.table.bind("1", "")["ok"])

    def test_alias_cannot_bind_others(self):
        self.table.bind("1", "2")
        result = self.table.bind("2", "3")
        self.assertFalse(result["ok"])
        self.assertIn("已经是", result["reason"])

    def test_already_bound_target_rejected(self):
        self.table.bind("1", "2")
        result = self.table.bind("9", "2")
        self.assertFalse(result["ok"])
        self.assertIn("已被绑定", result["reason"])

    def test_is_alias_and_is_owner(self):
        self.table.bind("1", "2")
        self.assertTrue(self.table.is_alias("2"))
        self.assertFalse(self.table.is_alias("1"))
        self.assertTrue(self.table.is_owner("1"))
        self.assertFalse(self.table.is_owner("9"))

    def test_counts(self):
        self.table.bind("1", "2")
        self.table.bind("1", "3")
        self.assertEqual(self.table.owner_count(), 1)
        self.assertEqual(self.table.alias_count(), 2)

    def test_unbind(self):
        self.table.bind("1", "2")
        self.assertTrue(self.table.unbind("1", "2"))
        self.assertFalse(self.table.unbind("1", "2"))
        self.assertEqual(self.table.canonical("2"), "2")

    def test_unbind_cleans_empty_owner(self):
        self.table.bind("1", "2")
        self.table.unbind("1", "2")
        self.assertEqual(self.table.owner_count(), 0)

    def test_unbind_all(self):
        self.table.bind("1", "2")
        self.table.bind("1", "3")
        self.assertEqual(sorted(self.table.unbind_all("1")), ["2", "3"])
        self.assertEqual(self.table.canonical("2"), "2")

    def test_pending_flow(self):
        record = self.table.start_pending("1", "2")
        self.assertEqual(record.code, "1234")
        found = self.table.find_pending_for("2")
        self.assertIsNotNone(found)
        self.assertEqual(found.owner, "1")

    def test_confirm_with_correct_code(self):
        self.table.start_pending("1", "2")
        result = self.table.confirm_pending("2", "1234")
        self.assertTrue(result["ok"])
        self.assertEqual(result["owner"], "1")
        self.assertEqual(self.table.canonical("2"), "1")
        self.assertEqual(len(self.table.pending), 0)

    def test_confirm_without_code(self):
        """确认制：不带验证码也通过（原实现的兼容分支）。"""
        self.table.start_pending("1", "2")
        result = self.table.confirm_pending("2", "")
        self.assertTrue(result["ok"])

    def test_confirm_wrong_code(self):
        self.table.start_pending("1", "2")
        result = self.table.confirm_pending("2", "9999")
        self.assertFalse(result["ok"])
        self.assertIn("验证码", result["reason"])
        self.assertEqual(self.table.canonical("2"), "2")

    def test_confirm_expired(self):
        self.table.start_pending("1", "2")
        self.now["t"] += ab.PENDING_TTL + 1
        result = self.table.confirm_pending("2", "1234")
        self.assertFalse(result["ok"])
        self.assertIn("没有找到", result["reason"])

    def test_confirm_no_pending(self):
        result = self.table.confirm_pending("2", "1234")
        self.assertFalse(result["ok"])

    def test_confirm_already_alias(self):
        self.table.bind("9", "2")
        result = self.table.confirm_pending("2", "")
        self.assertFalse(result["ok"])
        self.assertIn("已经是", result["reason"])

    def test_confirm_missing_alias(self):
        self.assertFalse(self.table.confirm_pending("", "")["ok"])

    def test_prune_pending(self):
        self.table.start_pending("1", "2")
        self.table.start_pending("3", "4")
        self.now["t"] += ab.PENDING_TTL + 1
        self.assertEqual(sorted(self.table.prune_pending()), ["1", "3"])
        self.assertEqual(self.table.pending, {})

    def test_cancel_pending(self):
        self.table.start_pending("1", "2")
        self.assertTrue(self.table.cancel_pending("1"))
        self.assertFalse(self.table.cancel_pending("1"))

    def test_json_roundtrip(self):
        self.table.bind("1", "2")
        self.table.start_pending("3", "4")
        restored = ab.BindingTable.from_dict(
            self.table.to_dict(), clock=lambda: 1000.0, code_factory=lambda: "1234"
        )
        self.assertEqual(restored.canonical("2"), "1")
        self.assertIsNotNone(restored.find_pending_for("4"))

    def test_from_dict_garbage(self):
        for value in (None, [], "x", {"bindings": "bad", "pending": []}):
            with self.subTest(value=value):
                table = ab.BindingTable.from_dict(value)
                self.assertEqual(table.owner_count(), 0)

    def test_from_dict_rebuilds_reverse_table(self):
        """文件里只有 bindings 时，反向表必须重建出来。"""
        table = ab.BindingTable.from_dict({"bindings": {"1": ["2", "3"]}})
        self.assertEqual(table.canonical("3"), "1")

    def test_from_dict_skips_bad_pending(self):
        table = ab.BindingTable.from_dict({"pending": {"1": {"no_target": 1}}})
        self.assertEqual(table.pending, {})

    def test_file_roundtrip(self):
        self.table.bind("1", "2")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "bindings.json"
            self.assertTrue(self.table.save(path))
            loaded = ab.BindingTable(clock=lambda: 1000.0)
            self.assertTrue(loaded.load(path))
            self.assertEqual(loaded.canonical("2"), "1")

    def test_load_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(ab.BindingTable().load(Path(tmp) / "nope.json"))

    def test_load_bad_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "b.json"
            path.write_bytes(b"not json")
            self.assertFalse(ab.BindingTable().load(path))


class AffectionKeyTest(unittest.TestCase):
    def test_global_default(self):
        self.assertEqual(ab.affection_key("1", "g"), "1")

    def test_group_scope(self):
        self.assertEqual(
            ab.affection_key("1", "g", scope=ab.SCOPE_GROUP), "g:1"
        )

    def test_separate_groups_wins(self):
        self.assertEqual(
            ab.affection_key("1", "g", scope=ab.SCOPE_GLOBAL, separate_groups=["g"]), "g:1"
        )

    def test_private_placeholder(self):
        self.assertEqual(ab.affection_key("1", ""), "1")

    def test_empty_owner(self):
        self.assertEqual(ab.affection_key("", "g"), "")


class LevelTest(unittest.TestCase):
    def test_boundaries(self):
        self.assertEqual(ab.level_of(0), 1)
        self.assertEqual(ab.level_of(99), 1)
        self.assertEqual(ab.level_of(100), 2)
        self.assertEqual(ab.level_of(250), 3)

    def test_bad_input(self):
        self.assertEqual(ab.level_of("abc"), 1)
        self.assertEqual(ab.level_of(-5), 1)


class AffectionLedgerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.now = {"t": 1000.0}
        self.ledger = ab.AffectionLedger(clock=lambda: self.now["t"], cooldown=60.0)

    def test_first_add(self):
        result = self.ledger.add("1")
        self.assertTrue(result["ok"])
        self.assertEqual(result["delta"], 1)
        self.assertEqual(result["points"], 1)

    def test_mention_adds_more(self):
        result = self.ledger.add("1", mention=True)
        self.assertEqual(result["delta"], 2)

    def test_cooldown_blocks(self):
        self.ledger.add("1")
        second = self.ledger.add("1")
        self.assertFalse(second["ok"])
        self.assertEqual(second["delta"], 0)
        self.assertGreater(second["cooldown_left"], 0)

    def test_cooldown_expires(self):
        self.ledger.add("1")
        self.now["t"] += 61
        self.assertTrue(self.ledger.add("1")["ok"])

    def test_cooldown_is_per_key(self):
        self.ledger.add("1")
        self.assertTrue(self.ledger.add("2")["ok"])

    def test_reset_cooldown(self):
        self.ledger.add("1")
        self.ledger.reset_cooldown()
        self.assertTrue(self.ledger.add("1")["ok"])

    def test_empty_owner(self):
        result = self.ledger.add("")
        self.assertFalse(result["ok"])

    def test_level_grows(self):
        for _ in range(100):
            self.ledger.set_points("1", "", 100)
            break
        self.assertEqual(self.ledger.level("1"), 2)

    def test_set_points(self):
        self.ledger.set_points("1", "", 250)
        self.assertEqual(self.ledger.points("1"), 250)
        self.assertEqual(self.ledger.level("1"), 3)

    def test_record(self):
        self.ledger.add("1")
        record = self.ledger.record("1")
        self.assertEqual(record["points"], 1)
        self.assertIsNone(self.ledger.record("9"))

    def test_group_scope_separates(self):
        ledger = ab.AffectionLedger(
            scope=ab.SCOPE_GROUP, clock=lambda: 1000.0, cooldown=0.0
        )
        ledger.add("1", "g1")
        ledger.add("1", "g2")
        self.assertEqual(ledger.points("1", "g1"), 1)
        self.assertEqual(ledger.points("1", "g2"), 1)

    def test_separate_groups_isolate(self):
        ledger = ab.AffectionLedger(
            separate_groups=["special"], clock=lambda: 1000.0, cooldown=0.0
        )
        ledger.add("1", "special")
        ledger.add("1", "other")
        self.assertEqual(ledger.points("1", "special"), 1)
        # other 走全局 key，与 special 无关
        self.assertEqual(ledger.points("1", "other"), 1)
        self.assertEqual(len(ledger.entries), 2)

    def test_migrate_global_merges(self):
        ledger = ab.AffectionLedger(scope=ab.SCOPE_GLOBAL, clock=lambda: 1000.0)
        ledger.entries = {
            "g1:1": {"points": 10, "updated": 100},
            "g2:1": {"points": 5, "updated": 200},
            "1": {"points": 1, "updated": 50},
        }
        audit = ledger.migrate_global()
        self.assertEqual(ledger.entries["1"]["points"], 16)
        self.assertEqual(ledger.entries["1"]["updated"], 200)
        self.assertEqual(set(audit), {"g1:1", "g2:1"})

    def test_migrate_global_keeps_separate(self):
        ledger = ab.AffectionLedger(
            scope=ab.SCOPE_GLOBAL, separate_groups=["keep"], clock=lambda: 1000.0
        )
        ledger.entries = {"keep:1": {"points": 7, "updated": 1}}
        ledger.migrate_global()
        self.assertIn("keep:1", ledger.entries)

    def test_migrate_group_scope_noop(self):
        ledger = ab.AffectionLedger(scope=ab.SCOPE_GROUP, clock=lambda: 1000.0)
        ledger.entries = {"g:1": {"points": 3, "updated": 1}}
        self.assertEqual(ledger.migrate_global(), {})
        self.assertIn("g:1", ledger.entries)

    def test_json_roundtrip(self):
        self.ledger.add("1")
        restored = ab.AffectionLedger.from_dict(
            self.ledger.to_dict(), clock=lambda: 1000.0
        )
        self.assertEqual(restored.points("1"), 1)

    def test_from_dict_migrates(self):
        restored = ab.AffectionLedger.from_dict(
            {"g:1": {"points": 4, "updated": 1}}, scope=ab.SCOPE_GLOBAL, clock=lambda: 1000.0
        )
        self.assertEqual(restored.points("1"), 4)
        self.assertNotIn("g:1", restored.entries)

    def test_from_dict_garbage(self):
        for value in (None, [], "x", {"1": "bad"}):
            with self.subTest(value=value):
                self.assertEqual(
                    ab.AffectionLedger.from_dict(value).entries, {}
                )

    def test_file_roundtrip(self):
        self.ledger.add("1")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "affection.json"
            self.assertTrue(self.ledger.save(path))
            loaded = ab.AffectionLedger(clock=lambda: 1000.0)
            self.assertTrue(loaded.load(path))
            self.assertEqual(loaded.points("1"), 1)

    def test_load_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(ab.AffectionLedger().load(Path(tmp) / "nope.json"))


class RenderTest(unittest.TestCase):
    def test_affection_block(self):
        text = ab.render_affection_block("1", "g", 150)
        self.assertIn("主号 1", text)
        self.assertIn("Lv.2", text)
        self.assertIn("本群", text)

    def test_affection_block_private(self):
        self.assertIn("当前对话", ab.render_affection_block("1", "", 10))

    def test_affection_text(self):
        text = ab.render_affection_text("1", "g", 250)
        self.assertIn("Lv.3", text)
        self.assertIn("❤️", text)

    def test_binding_text_empty(self):
        text = ab.render_binding_text("1", [])
        self.assertIn("还没有绑定", text)

    def test_binding_text_with_aliases(self):
        text = ab.render_binding_text("1", ["2", "3"])
        self.assertIn("小号：2、3", text)


class SessionMergeTest(unittest.TestCase):
    def test_merge_allowed(self):
        decision = ab.decide_session_merge(
            platform="aiocqhttp", uid="2", owner="1", is_private=True
        )
        self.assertTrue(decision["merge"])
        self.assertEqual(decision["canonical"], "1")

    def test_not_alias(self):
        decision = ab.decide_session_merge(
            platform="aiocqhttp", uid="2", owner="2", is_private=True
        )
        self.assertFalse(decision["merge"])
        self.assertEqual(decision["reason"], "not_alias")

    def test_not_private(self):
        decision = ab.decide_session_merge(
            platform="aiocqhttp", uid="2", owner="1", is_private=False
        )
        self.assertFalse(decision["merge"])
        self.assertEqual(decision["reason"], "not_private_chat")
        # 但仍然给出 canonical（好感度照旧归主号）
        self.assertEqual(decision["canonical"], "1")

    def test_platform_unsafe(self):
        for platform in ("weixin_oc", "qq_official"):
            with self.subTest(platform=platform):
                decision = ab.decide_session_merge(
                    platform=platform, uid="2", owner="1", is_private=True
                )
                self.assertFalse(decision["merge"])
                self.assertEqual(decision["reason"], "platform_unsafe")
                self.assertEqual(decision["canonical"], "1")


class MentionTest(unittest.TestCase):
    def test_match_by_id(self):
        self.assertTrue(ab.has_mention_bot(self_id="42", at_ids=["42"]))

    def test_match_all(self):
        self.assertTrue(ab.has_mention_bot(self_id="42", at_ids=["all"]))

    def test_match_by_name_case_insensitive(self):
        self.assertTrue(
            ab.has_mention_bot(self_id="Hutao_Bot", at_names=["hutao_bot"])
        )

    def test_no_match(self):
        self.assertFalse(ab.has_mention_bot(self_id="42", at_ids=["7"]))

    def test_empty(self):
        self.assertFalse(ab.has_mention_bot(self_id=""))
        self.assertFalse(ab.has_mention_bot(self_id="42"))


class CommandTest(unittest.TestCase):
    def test_command(self):
        self.assertTrue(ab.is_command_text("/绑定 123"))
        self.assertTrue(ab.is_command_text("  /好感"))

    def test_not_command(self):
        self.assertFalse(ab.is_command_text("你好"))
        self.assertFalse(ab.is_command_text(""))


class MergeHookTest(unittest.TestCase):
    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(ab)
        self.plugin = self.shell.instance
        self.plugin.enabled = True
        self.plugin.bindings = ab.BindingTable()

    def tearDown(self) -> None:
        platform_api.reset_client()

    def _call(self, payload: dict):
        coro = plugin_api.invoke(
            self.plugin.merge_session, HookCtx("on_turn_begin", payload)
        )
        return plugin_api.run_sync(coro)

    def test_merges_private_alias(self):
        self.plugin.bindings.bind("1", "2")
        outcome = self._call(
            {"ident": {"platform": "aiocqhttp", "sender_id": "2", "session_id": "qq:2"}}
        )
        self.assertIsInstance(outcome, plugin_api.Modified)
        self.assertEqual(outcome.payload["ident"]["session_id"], "1")
        self.assertEqual(outcome.payload["ident"]["canonical_id"], "1")

    def test_merges_when_group_equals_sender(self):
        self.plugin.bindings.bind("1", "2")
        outcome = self._call(
            {"ident": {"platform": "telegram", "sender_id": "2", "group_id": "2"}}
        )
        self.assertIsInstance(outcome, plugin_api.Modified)

    def test_no_merge_in_group(self):
        self.plugin.bindings.bind("1", "2")
        outcome = self._call(
            {"ident": {"platform": "aiocqhttp", "sender_id": "2", "group_id": "999"}}
        )
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_no_merge_on_unsafe_platform(self):
        self.plugin.bindings.bind("1", "2")
        outcome = self._call(
            {"ident": {"platform": "qq_official", "sender_id": "2"}}
        )
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_not_alias_continues(self):
        outcome = self._call({"ident": {"platform": "aiocqhttp", "sender_id": "9"}})
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_unsupported_platform_continues(self):
        self.plugin.bindings.bind("1", "2")
        outcome = self._call({"ident": {"platform": "cli", "sender_id": "2"}})
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_no_ident_continues(self):
        self.assertIsInstance(self._call({"user_text": "hi"}), plugin_api.Continue)

    def test_disabled(self):
        self.plugin.enabled = False
        self.plugin.bindings.bind("1", "2")
        self.assertIsInstance(
            self._call({"ident": {"platform": "aiocqhttp", "sender_id": "2"}}),
            plugin_api.Continue,
        )

    def test_hook_priority(self):
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            record = plugin_api.PluginRecord(
                plugin_id=ab.PLUGIN_ID,
                capabilities=frozenset({plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS}),
                cls=ab.AccountBindPlugin,
            )
            registry.declare(record)
            plugin_api._scan_members(registry, record, ab.AccountBindPlugin)
        merges = registry.hooks_for("on_turn_begin")
        self.assertEqual(len(merges), 1)
        self.assertEqual(merges[0].priority, 1000000)
        affection = registry.hooks_for("on_llm_request")
        self.assertEqual(affection[0].priority, -160)


class AffectionHookTest(unittest.TestCase):
    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(ab)
        self.plugin = self.shell.instance
        self.plugin.enabled = True
        self.plugin.affection_enabled = True
        self.plugin.inject_affection = True
        self.plugin.bindings = ab.BindingTable()
        self.plugin.affection = ab.AffectionLedger(clock=lambda: 1000.0)

    def tearDown(self) -> None:
        platform_api.reset_client()

    def _call(self, payload: dict):
        coro = plugin_api.invoke(
            self.plugin.inject_affection_hook, HookCtx("on_llm_request", payload)
        )
        return plugin_api.run_sync(coro)

    def test_injects_for_owner(self):
        self.plugin.affection.set_points("1", "", 150)
        outcome = self._call({"ident": {"platform": "aiocqhttp", "sender_id": "1"}})
        self.assertIsInstance(outcome, plugin_api.Modified)
        self.assertIn("Lv.2", outcome.payload["system_append"])

    def test_injects_for_alias_using_owner_points(self):
        self.plugin.bindings.bind("1", "2")
        self.plugin.affection.set_points("1", "", 250)
        outcome = self._call({"ident": {"platform": "aiocqhttp", "sender_id": "2"}})
        self.assertIn("主号 1", outcome.payload["system_append"])
        self.assertIn("Lv.3", outcome.payload["system_append"])

    def test_no_points_continues(self):
        outcome = self._call({"ident": {"platform": "aiocqhttp", "sender_id": "1"}})
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_disabled_injection(self):
        self.plugin.affection.set_points("1", "", 150)
        self.plugin.inject_affection = False
        self.assertIsInstance(
            self._call({"ident": {"platform": "aiocqhttp", "sender_id": "1"}}),
            plugin_api.Continue,
        )

    def test_disabled_affection(self):
        self.plugin.affection.set_points("1", "", 150)
        self.plugin.affection_enabled = False
        self.assertIsInstance(
            self._call({"ident": {"platform": "aiocqhttp", "sender_id": "1"}}),
            plugin_api.Continue,
        )

    def test_no_ident(self):
        self.assertIsInstance(self._call({}), plugin_api.Continue)

    def test_no_sender(self):
        self.assertIsInstance(self._call({"ident": {"platform": "aiocqhttp"}}), plugin_api.Continue)

    def test_unsupported_platform(self):
        self.plugin.affection.set_points("1", "", 150)
        self.assertIsInstance(
            self._call({"ident": {"platform": "cli", "sender_id": "1"}}),
            plugin_api.Continue,
        )

    def test_group_scope_uses_group_key(self):
        self.plugin.affection.separate_groups = ["g1"]
        self.plugin.affection.set_points("1", "g1", 120)
        outcome = self._call(
            {"ident": {"platform": "aiocqhttp", "sender_id": "1", "group_id": "g1"}}
        )
        self.assertIn("Lv.2", outcome.payload["system_append"])


class PluginTest(unittest.TestCase):
    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(ab)
        self.plugin = self.shell.instance
        self.plugin.enabled = True
        self.plugin.affection_enabled = True
        self.plugin.bindings = ab.BindingTable()
        self.plugin.affection = ab.AffectionLedger(clock=lambda: 1000.0)

    def tearDown(self) -> None:
        platform_api.reset_client()

    def test_tools_registered(self):
        for expected in (
            "account_bind_request",
            "account_bind_confirm",
            "account_bind_direct",
            "account_unbind",
            "account_bind_list",
            "account_canonical",
            "account_affection",
            "account_add_affection",
            "account_affection_scope",
            "account_capabilities",
        ):
            self.assertIn(expected, self.shell.tool_names())

    def test_admin_direct_bind(self):
        result = self.shell.call(
            "account_bind_request",
            {"owner": "1", "target": "2", "is_admin": True},
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["direct"])
        self.assertEqual(self.plugin.bindings.canonical("2"), "1")

    def test_user_bind_requires_confirm(self):
        result = self.shell.call("account_bind_request", {"owner": "1", "target": "2"})
        self.assertTrue(result["ok"])
        self.assertFalse(result["direct"])
        self.assertIn("验证码", result["text"])
        self.assertEqual(self.plugin.bindings.canonical("2"), "2")

    def test_confirm_completes_bind(self):
        request = self.shell.call("account_bind_request", {"owner": "1", "target": "2"})
        result = self.shell.call(
            "account_bind_confirm", {"alias": "2", "code": request["code"]}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["owner"], "1")

    def test_confirm_wrong_code(self):
        self.shell.call("account_bind_request", {"owner": "1", "target": "2"})
        result = self.shell.call("account_bind_confirm", {"alias": "2", "code": "0000"})
        self.assertFalse(result["ok"])
        self.assertIn("验证码", result["error"])

    def test_bind_self_rejected(self):
        result = self.shell.call("account_bind_request", {"owner": "1", "target": "1"})
        self.assertFalse(result["ok"])

    def test_bind_requires_ids(self):
        self.assertFalse(self.shell.call("account_bind_request", {"owner": "", "target": "2"})["ok"])

    def test_alias_cannot_bind(self):
        self.plugin.bindings.bind("1", "2")
        result = self.shell.call(
            "account_bind_request", {"owner": "2", "target": "3", "is_admin": True}
        )
        self.assertFalse(result["ok"])
        self.assertIn("小号", result["error"])

    def test_direct_bind_tool(self):
        result = self.shell.call("account_bind_direct", {"owner": "1", "alias": "2"})
        self.assertTrue(result["ok"])
        again = self.shell.call("account_bind_direct", {"owner": "1", "alias": "2"})
        self.assertFalse(again["changed"])

    def test_direct_bind_rejects_self(self):
        result = self.shell.call("account_bind_direct", {"owner": "1", "alias": "1"})
        self.assertFalse(result["ok"])

    def test_unbind(self):
        self.plugin.bindings.bind("1", "2")
        result = self.shell.call("account_unbind", {"owner": "1", "alias": "2"})
        self.assertTrue(result["ok"])
        self.assertFalse(self.plugin.bindings.is_alias("2"))

    def test_unbind_unknown(self):
        result = self.shell.call("account_unbind", {"owner": "1", "alias": "9"})
        self.assertFalse(result["ok"])

    def test_alias_cannot_unbind(self):
        self.plugin.bindings.bind("1", "2")
        result = self.shell.call("account_unbind", {"owner": "2", "alias": "3"})
        self.assertFalse(result["ok"])
        self.assertIn("小号", result["error"])

    def test_admin_can_unbind_from_alias_side(self):
        self.plugin.bindings.bind("1", "2")
        result = self.shell.call(
            "account_unbind", {"owner": "2", "alias": "3", "is_admin": True}
        )
        # 管理员以 alias 身份操作时 canonical 仍是 1，3 不在这名下
        self.assertFalse(result["ok"])

    def test_bind_list_owner(self):
        self.plugin.bindings.bind("1", "2")
        result = self.shell.call("account_bind_list", {"user_id": "1"})
        self.assertEqual(result["owner"], "1")
        self.assertEqual(result["aliases"], ["2"])

    def test_bind_list_alias(self):
        self.plugin.bindings.bind("1", "2")
        result = self.shell.call("account_bind_list", {"user_id": "2"})
        self.assertEqual(result["owner"], "1")
        self.assertTrue(result["is_alias"])

    def test_canonical_tool(self):
        self.plugin.bindings.bind("1", "2")
        result = self.shell.call("account_canonical", {"uid": "2"})
        self.assertEqual(result["canonical"], "1")
        self.assertTrue(result["is_alias"])

    def test_canonical_requires_uid(self):
        self.assertFalse(self.shell.call("account_canonical", {"uid": ""})["ok"])

    def test_affection_query(self):
        self.plugin.bindings.bind("1", "2")
        self.plugin.affection.set_points("1", "", 250)
        result = self.shell.call("account_affection", {"user_id": "2"})
        self.assertEqual(result["owner"], "1")
        self.assertEqual(result["points"], 250)
        self.assertEqual(result["level"], 3)
        self.assertIn("Lv.3", result["text"])

    def test_affection_empty(self):
        result = self.shell.call("account_affection", {"user_id": "9"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["points"], 0)
        self.assertIn("还没有好感度记录", result["text"])

    def test_affection_disabled(self):
        self.plugin.affection_enabled = False
        result = self.shell.call("account_affection", {"user_id": "1"})
        self.assertFalse(result["ok"])

    def test_add_affection(self):
        result = self.shell.call("account_add_affection", {"user_id": "1"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["delta"], 1)
        self.assertEqual(self.plugin.affection.points("1"), 1)

    def test_add_affection_for_alias_credited_to_owner(self):
        self.plugin.bindings.bind("1", "2")
        result = self.shell.call("account_add_affection", {"user_id": "2"})
        self.assertEqual(result["owner"], "1")
        self.assertEqual(self.plugin.affection.points("1"), 1)

    def test_add_affection_skips_commands(self):
        result = self.shell.call(
            "account_add_affection", {"user_id": "1", "text": "/绑定 123"}
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["skipped"], "command")

    def test_add_affection_mention(self):
        result = self.shell.call(
            "account_add_affection", {"user_id": "1", "mention_bot": True}
        )
        self.assertEqual(result["delta"], 2)

    def test_add_affection_cooldown(self):
        self.shell.call("account_add_affection", {"user_id": "1", "now": 1000.0})
        second = self.shell.call("account_add_affection", {"user_id": "1", "now": 1010.0})
        self.assertFalse(second["ok"])
        self.assertGreater(second["cooldown_left"], 0)

    def test_add_affection_cooldown_expired(self):
        self.shell.call("account_add_affection", {"user_id": "1", "now": 1000.0})
        third = self.shell.call("account_add_affection", {"user_id": "1", "now": 1100.0})
        self.assertTrue(third["ok"])

    def test_affection_scope(self):
        result = self.shell.call("account_affection_scope", {})
        self.assertEqual(result["scope"], "global")
        self.assertEqual(result["points_per_level"], 100)

    def test_capabilities_declares_no_required_actions(self):
        result = self.shell.call("account_capabilities", {})
        self.assertEqual(result["required_actions"], [])
        self.assertIn("weixin_oc", result["supported_platforms"])
        self.assertNotIn("weixin_oc", result["session_merge_platforms"])

    def test_everything_works_without_platform(self):
        """本插件 complete 的核心证据：默认（不支持任何动作）客户端下全流程可用。"""
        self.assertFalse(platform_api.supports("session.context"))
        self.shell.call("account_bind_direct", {"owner": "1", "alias": "2"})
        self.shell.call("account_add_affection", {"user_id": "2"})
        result = self.shell.call("account_affection", {"user_id": "2"})
        self.assertEqual(result["points"], 1)


class ManifestTest(unittest.TestCase):
    def test_manifest(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(tuple(data["requires_actions"]), ab.REQUIRED_ACTIONS)
        self.assertEqual(data["status"], "complete")

    def test_capabilities_declared(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertIn("hooks", data["capabilities"])
        self.assertIn("tools", data["capabilities"])


if __name__ == "__main__":
    unittest.main()
