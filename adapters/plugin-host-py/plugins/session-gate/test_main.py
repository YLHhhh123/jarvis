"""session-gate 的单元测试。

六块：

1. 小工具 —— 列表清洗、模式/策略归一化、模式别名、`pretty_session`
2. 会话写法 —— `normalize_spec` / `spec_from_session` / 分词匹配
3. 判定引擎 —— 三种模式、通配兜底、显式优先、并集、排序、开关、组复用、
   空白名单保护、身份缺失、default_policy
4. 规则持久化 —— 原子写、热加载、坏文件保留、导入通道、条目/组增删改
5. 三层拦截 —— `on_turn_begin`、`on_llm_request`、工具守卫各自独立生效
6. 静默出口 + 八个工具的形状

加载方式：`plugin_test_support.load_plugin_module()`（不是裸 `import main`），
注册表用 `plugin_api.use_registry(plugin_api.Registry())` 隔离。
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

import plugin_api  # noqa: E402
import plugin_test_support as sup  # noqa: E402

sg = sup.load_plugin_module(HERE, alias="session_gate")


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


class HookCtx:
    """钩子上下文的替身：宿主传的是 `_HookContext`（有 `.payload` 和 `.get`）。"""

    def __init__(self, hook: str, payload: dict) -> None:
        self.hook = hook
        self.payload = payload

    def get(self, key, default=None):
        return self.payload.get(key, default)


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


def hook_call(instance, method: str, payload: dict):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), HookCtx("", payload)))


def ident(session_id: str | None = None, **extra) -> dict:
    """构造一份 `ident`：键只在有值时出现（协议硬规则 1）。"""

    payload: dict = {}
    if session_id is not None:
        payload["session_id"] = session_id
    payload.update({k: v for k, v in extra.items() if v is not None})
    return payload


class GateCase(unittest.TestCase):
    """每个用例一份独立规则文件 + 独立插件实例。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.rules_path = Path(self._tmp.name) / "rules.json"
        # 注册表隔离（`@plugin` 装饰器在 import 期已经写过一次默认注册表，
        # 这里换一个新的，保证本类里的注册项互不干扰）。
        self._reg = plugin_api.Registry()
        self._reg_ctx = plugin_api.use_registry(self._reg)
        self._reg_ctx.__enter__()
        self.addCleanup(self._reg_ctx.__exit__, None, None, None)

    def make(self, **config) -> "sg.SessionGatePlugin":
        base = {
            "enabled": True,
            "default_policy": "deny",
            "state_path": str(self.rules_path),
            "log_blocked": False,
        }
        base.update(config)
        inst = sg.SessionGatePlugin(base)
        # 每次判定前清掉「最近会话」以外的残留，避免用例间串味。
        inst._last_session = ""
        return inst

    def entry(self, inst, **kwargs) -> dict:
        item = inst.book.add_entry(**kwargs)
        inst.book.save()
        return item


# ---------------------------------------------------------------------------
# 1. 小工具
# ---------------------------------------------------------------------------


class HelperTest(unittest.TestCase):
    def test_as_str_list_variants(self):
        self.assertEqual(sg._as_str_list(["a", " b ", "", "a"]), ["a", "b"])
        self.assertEqual(sg._as_str_list("a,b，c、d;e；f\ng\th"), ["a", "b", "c", "d", "e", "f", "g", "h"])
        for empty in (None, "", "   ", [], ()):
            with self.subTest(empty=empty):
                self.assertEqual(sg._as_str_list(empty), [])

    def test_norm_mode_aliases(self):
        for raw in ("public", "公开", "放行", "all", "PUBLIC"):
            with self.subTest(raw=raw):
                self.assertEqual(sg.norm_mode(raw), sg.MODE_PUBLIC)
        for raw in ("group", "限制组", "组"):
            with self.subTest(raw=raw):
                self.assertEqual(sg.norm_mode(raw), sg.MODE_GROUP)
        # 认不出来时退回 restrict（原插件 `_norm_mode` 的行为），不是 public。
        for raw in ("restrict", "限制", "白名单", "", None, "乱写"):
            with self.subTest(raw=raw):
                self.assertEqual(sg.norm_mode(raw), sg.MODE_RESTRICT)

    def test_norm_policy(self):
        self.assertEqual(sg.norm_policy("allow"), sg.POLICY_ALLOW)
        self.assertEqual(sg.norm_policy(" allow "), sg.POLICY_ALLOW)
        for raw in ("deny", "", None, "乱写"):
            with self.subTest(raw=raw):
                self.assertEqual(sg.norm_policy(raw), sg.POLICY_DENY)

    def test_on_off_tokens(self):
        for token in ("on", "开", "启用", "1", "true", "YES", "y"):
            with self.subTest(token=token):
                self.assertTrue(sg.is_on(token))
        for token in ("off", "关", "禁用", "0", "false", "NO", "n"):
            with self.subTest(token=token):
                self.assertTrue(sg.is_off(token))
        self.assertFalse(sg.is_on("乱写"))
        self.assertFalse(sg.is_off("乱写"))

    def test_pretty_session(self):
        self.assertEqual(sg.pretty_session("*"), "全部会话")
        self.assertEqual(sg.pretty_session("*:GroupMessage:123"), "群 123")
        self.assertEqual(sg.pretty_session("*:FriendMessage:abc"), "私聊 abc")
        self.assertEqual(sg.pretty_session("*:123"), "会话令牌 123")
        self.assertEqual(sg.pretty_session("qq:123"), "qq:123")

    def test_short_truncates(self):
        text = "x" * 2000
        out = sg.short(text, 100)
        self.assertLess(len(out), 130)
        self.assertIn("省略", out)
        self.assertEqual(sg.short("short", 100), "short")


# ---------------------------------------------------------------------------
# 2. 会话写法
# ---------------------------------------------------------------------------


class SessionSpecTest(unittest.TestCase):
    def test_normalize_spec(self):
        self.assertEqual(sg.normalize_spec("当前"), "__CURRENT__")
        self.assertEqual(sg.normalize_spec("本会话"), "__CURRENT__")
        self.assertEqual(sg.normalize_spec("*"), "*")
        self.assertEqual(sg.normalize_spec("123456"), "*:123456")
        self.assertEqual(sg.normalize_spec("群:123456"), "*:123456")
        self.assertEqual(sg.normalize_spec("群：123456"), "*:123456")
        self.assertEqual(sg.normalize_spec("私:abc"), "*:abc")
        self.assertEqual(sg.normalize_spec("qq:123456"), "qq:123456")
        # 认不出来的返回 None，调用方负责报错 —— 不静默存空串。
        for bad in ("", "   ", "没法认的写法", "群:", None):
            with self.subTest(bad=bad):
                self.assertIsNone(sg.normalize_spec(bad))

    def test_spec_from_session_webchat_uuid(self):
        # WebChat 的 umo 每条消息都带新 uuid，必须压成用户名段，否则下一条失配。
        raw = "webchat:FriendMessage:webchat!sgwhitelist!8f3a-uuid-1"
        self.assertEqual(sg.spec_from_session(raw), "*:FriendMessage:sgwhitelist")

    def test_spec_from_session_stable(self):
        self.assertEqual(sg.spec_from_session("qq:123456"), "qq:123456")
        self.assertEqual(sg.spec_from_session(""), "")

    def test_session_match_exact(self):
        self.assertTrue(sg.session_match("qq:123456", "qq:123456"))
        self.assertFalse(sg.session_match("qq:123456", "qq:999"))

    def test_session_match_wildcard(self):
        self.assertTrue(sg.session_match("*", "anything:at:all"))
        self.assertTrue(sg.session_match("*:123456", "qq:123456"))
        self.assertTrue(sg.session_match("*:123456", "tg:123456"))
        self.assertFalse(sg.session_match("*:123456", "qq:1234567"))

    def test_session_match_message_type(self):
        spec = "*:FriendMessage:sgwhitelist"
        self.assertTrue(sg.session_match(spec, "webchat:FriendMessage:webchat!sgwhitelist!uuid"))
        # 消息类型不符 -> 不匹配（这正是 `*:<类型>:<令牌>` 比 `*:<令牌>` 更严的地方）
        self.assertFalse(sg.session_match(spec, "webchat:GroupMessage:webchat!sgwhitelist!uuid"))

    def test_session_match_empty(self):
        self.assertFalse(sg.session_match("", "qq:1"))
        self.assertFalse(sg.session_match("*:1", ""))
        self.assertFalse(sg.session_match("*:", "qq:1"))


# ---------------------------------------------------------------------------
# 3. 判定引擎
# ---------------------------------------------------------------------------


class RestrictModeTest(GateCase):
    def test_whitelist_allow_and_deny(self):
        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        self.assertFalse(inst.judge("jarvis", "qq:100")["blocked"])
        blocked = inst.judge("jarvis", "qq:200")
        self.assertTrue(blocked["blocked"])
        self.assertEqual(blocked["tier"], sg.TIER_EXPLICIT)
        self.assertIn("不在白名单", blocked["reason"])

    def test_union_of_multiple_restrict_entries(self):
        """多条 restrict 同时命中取并集：任一命中即放行。"""

        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:200"])
        self.assertFalse(inst.judge("jarvis", "qq:100")["blocked"])
        self.assertFalse(inst.judge("jarvis", "qq:200")["blocked"])
        self.assertTrue(inst.judge("jarvis", "qq:300")["blocked"])

    def test_public_wins_over_restrict(self):
        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        self.entry(inst, mode="public", plugins=["jarvis"])
        # public 优先：restrict 的白名单不再起作用
        self.assertFalse(inst.judge("jarvis", "qq:999")["blocked"])
        self.assertFalse(inst.judge("jarvis", "qq:100")["blocked"])

    def test_disabled_entry_is_ignored(self):
        inst = self.make()
        item = self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        item["enabled"] = False
        # 唯一启用条目被关掉 -> 空白名单保护挂起 -> 全部放行
        self.assertFalse(inst.judge("jarvis", "qq:200")["blocked"])


class GroupModeTest(GateCase):
    def test_group_whitelist(self):
        inst = self.make()
        inst.book.add_group("核心群", ["*:100", "*:101"])
        self.entry(inst, mode="group", plugins=["jarvis"], groups=["核心群"])
        self.assertFalse(inst.judge("jarvis", "qq:100")["blocked"])
        self.assertFalse(inst.judge("jarvis", "qq:101")["blocked"])
        self.assertTrue(inst.judge("jarvis", "qq:102")["blocked"])

    def test_group_reuse_follows_group_definition(self):
        """往组里加会话，所有引用该组的条目自动生效 —— 不必逐条改。"""

        inst = self.make()
        inst.book.add_group("核心群", ["*:100"])
        self.entry(inst, mode="group", plugins=["jarvis"], groups=["核心群"])
        self.entry(inst, mode="group", plugins=["other"], groups=["核心群"])
        self.assertTrue(inst.judge("jarvis", "qq:200")["blocked"])
        self.assertTrue(inst.judge("other", "qq:200")["blocked"])
        inst.book.groups["核心群"]["sessions"].append("*:200")
        self.assertFalse(inst.judge("jarvis", "qq:200")["blocked"])
        self.assertFalse(inst.judge("other", "qq:200")["blocked"])

    def test_entry_pointing_at_missing_group_is_dropped(self):
        """引用了不存在的组就丢掉，否则判定会静默变成「什么都不允许」。"""

        inst = self.make()
        self.entry(inst, mode="group", plugins=["jarvis"], groups=["不存在的组"])
        item = inst.book.entries[-1]
        self.assertEqual(item["groups"], [])
        # 没有目标 -> 任何会话都不在白名单里 -> 拦
        self.assertTrue(inst.judge("jarvis", "qq:100")["blocked"])


class PublicModeTest(GateCase):
    def test_public_allows_everything(self):
        inst = self.make()
        self.entry(inst, mode="public", plugins=["jarvis"])
        self.assertFalse(inst.judge("jarvis", "qq:1")["blocked"])
        self.assertFalse(inst.judge("jarvis", "qq:2")["blocked"])
        # 空会话也放行 —— public 不需要会话标识
        self.assertFalse(inst.judge("jarvis", "")["blocked"])


class WildcardTest(GateCase):
    def test_wildcard_public_is_fallback(self):
        inst = self.make(default_policy="deny")
        self.entry(inst, mode="public", plugins=["*"], name="全开")
        self.assertFalse(inst.judge("jarvis", "qq:1")["blocked"])
        self.assertFalse(inst.judge("anything", "qq:1")["blocked"])

    def test_explicit_entry_overrides_wildcard(self):
        """逃生舱之后仍能单独钉住某个插件 —— 通配是兜底，不是覆盖。"""

        inst = self.make(default_policy="deny")
        self.entry(inst, mode="public", plugins=["*"], name="全开", order=9999)
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"], name="钉住")
        self.assertFalse(inst.judge("jarvis", "qq:100")["blocked"])
        self.assertTrue(inst.judge("jarvis", "qq:200")["blocked"])
        self.assertEqual(inst.judge("jarvis", "qq:200")["tier"], sg.TIER_EXPLICIT)
        # 别的插件仍吃通配条目
        self.assertFalse(inst.judge("other", "qq:200")["blocked"])
        self.assertEqual(inst.judge("other", "qq:200")["tier"], sg.TIER_WILDCARD)

    def test_wildcard_restrict(self):
        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["*"], sessions=["*:100"])
        self.assertFalse(inst.judge("a", "qq:100")["blocked"])
        self.assertTrue(inst.judge("a", "qq:200")["blocked"])
        self.assertTrue(inst.judge("b", "qq:200")["blocked"])


class DefaultPolicyTest(GateCase):
    def test_deny_blocks_uncovered(self):
        inst = self.make(default_policy="deny")
        self.entry(inst, mode="restrict", plugins=["someone"], sessions=["*:100"])
        decision = inst.judge("jarvis", "qq:100")
        self.assertTrue(decision["blocked"])
        self.assertEqual(decision["tier"], sg.TIER_DEFAULT)

    def test_allow_permits_uncovered(self):
        inst = self.make(default_policy="allow")
        self.entry(inst, mode="restrict", plugins=["someone"], sessions=["*:100"])
        decision = inst.judge("jarvis", "qq:100")
        self.assertFalse(decision["blocked"])
        self.assertEqual(decision["tier"], sg.TIER_DEFAULT)


class GuardEmptyWhitelistTest(GateCase):
    def test_suspended_when_no_enabled_entry(self):
        inst = self.make(default_policy="deny", guard_empty_whitelist=True)
        self.assertTrue(inst.suspended_reason)
        self.assertFalse(inst.active)
        # 挂起期间不拦
        self.assertFalse(inst.judge("jarvis", "qq:1")["blocked"])

    def test_not_suspended_once_entry_exists(self):
        inst = self.make(default_policy="deny", guard_empty_whitelist=True)
        self.assertTrue(inst.suspended_reason)
        self.entry(inst, mode="public", plugins=["jarvis"])
        self.assertEqual(inst.suspended_reason, "")
        self.assertTrue(inst.active)

    def test_disabled_by_config(self):
        inst = self.make(default_policy="deny", guard_empty_whitelist=False)
        self.assertEqual(inst.suspended_reason, "")
        self.assertTrue(inst.active)
        self.assertTrue(inst.judge("jarvis", "qq:1")["blocked"])

    def test_allow_policy_never_suspends(self):
        inst = self.make(default_policy="allow", guard_empty_whitelist=True)
        self.assertEqual(inst.suspended_reason, "")


class IdentityMissingTest(GateCase):
    def test_default_blocks_without_session(self):
        inst = self.make(allow_when_identity_missing=False)
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        decision = inst.judge("jarvis", "")
        self.assertTrue(decision["blocked"])
        self.assertIn("session_id", decision["reason"])

    def test_configurable_to_allow(self):
        inst = self.make(allow_when_identity_missing=True)
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        self.assertFalse(inst.judge("jarvis", "")["blocked"])


class ExemptTest(GateCase):
    def test_self_and_config_exempt(self):
        inst = self.make(exempt_plugins=["trusted"])
        self.entry(inst, mode="restrict", plugins=["jarvis", "trusted", sg.PLUGIN_ID], sessions=["*:1"])
        for name in ("trusted", sg.PLUGIN_ID):
            with self.subTest(name=name):
                decision = inst.judge(name, "qq:999")
                self.assertFalse(decision["blocked"])
                self.assertEqual(decision["tier"], sg.TIER_EXEMPT)
        # 未被豁免的那个照旧被拦
        self.assertTrue(inst.judge("jarvis", "qq:999")["blocked"])

    def test_rules_exempt(self):
        inst = self.make()
        inst.book.exempt = ["ruleside"]
        self.entry(inst, mode="restrict", plugins=["ruleside"], sessions=["*:1"])
        self.assertFalse(inst.judge("ruleside", "qq:999")["blocked"])


class OrderTest(GateCase):
    def test_order_affects_display_only_not_verdict(self):
        """排序只影响展示：判定是「并集 + public 优先」，与顺序无关。"""

        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:200"], name="后", order=50)
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"], name="前", order=1)
        names = [item["name"] for item in inst.book.sorted_entries()]
        self.assertEqual(names, ["前", "后"])
        self.assertFalse(inst.judge("jarvis", "qq:100")["blocked"])
        self.assertFalse(inst.judge("jarvis", "qq:200")["blocked"])

    def test_find_entry_by_id_name_and_substring(self):
        inst = self.make()
        item = self.entry(inst, mode="public", plugins=["jarvis"], name="核心群开放")
        self.assertIs(inst.book.find_entry(item["id"]), item)
        self.assertIs(inst.book.find_entry("核心群开放"), item)
        self.assertIs(inst.book.find_entry("核心"), item)
        self.assertIsNone(inst.book.find_entry("找不到"))


class EnabledTest(GateCase):
    def test_disabled_plugin_never_blocks(self):
        inst = self.make(enabled=False)
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        self.assertFalse(inst.active)
        self.assertFalse(inst.judge("jarvis", "qq:999")["blocked"])


# ---------------------------------------------------------------------------
# 4. 规则持久化
# ---------------------------------------------------------------------------


class RuleBookTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "rules.json"

    def test_save_and_reload(self):
        book = sg.RuleBook(self.path)
        book.add_group("核心群", ["*:100"])
        book.add_entry(mode="group", plugins=["a"], groups=["核心群"], name="条目A")
        self.assertTrue(book.save())

        fresh = sg.RuleBook(self.path)
        self.assertEqual(len(fresh.entries), 1)
        self.assertEqual(fresh.entries[0]["name"], "条目A")
        self.assertEqual(fresh.entries[0]["groups"], ["核心群"])
        self.assertEqual(fresh.groups["核心群"]["sessions"], ["*:100"])

    def test_atomic_write_leaves_no_tmp(self):
        book = sg.RuleBook(self.path)
        book.add_entry(mode="public", plugins=["a"])
        book.save()
        self.assertTrue(self.path.exists())
        self.assertFalse(self.path.with_suffix(".json.tmp").exists())

    def test_hot_reload_by_mtime(self):
        book = sg.RuleBook(self.path)
        book.add_entry(mode="public", plugins=["a"], name="第一版")
        book.save()
        book.refresh()
        self.assertEqual(len(book.entries), 1)

        # 手改文件 -> fingerprint 变了 -> 下次 refresh 读到新内容
        payload = json.loads(self.path.read_bytes().decode("utf-8"))
        payload["entries"].append(
            {"id": "e2", "name": "外部加的", "enabled": True, "order": 1,
             "mode": "restrict", "plugins": ["b"], "groups": [], "sessions": ["*:9"]}
        )
        self.path.write_bytes(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        book.refresh()
        self.assertEqual(len(book.entries), 2)
        self.assertEqual(book.entries[1]["name"], "外部加的")

    def test_broken_file_keeps_memory_state(self):
        book = sg.RuleBook(self.path)
        book.add_entry(mode="public", plugins=["a"], name="内存里的")
        book.save()
        book.refresh()
        self.assertEqual(len(book.entries), 1)

        self.path.write_bytes(b"{ not json at all")
        book.refresh()
        # 解析失败不该清空内存状态，也不能抛
        self.assertEqual(len(book.entries), 1)
        self.assertTrue(book.load_error)

    def test_bom_tolerated(self):
        self.path.write_bytes(
            '\ufeff{"entries": [{"name": "带BOM", "mode": "public", "plugins": ["a"]}]}'.encode("utf-8")
        )
        book = sg.RuleBook(self.path)
        self.assertEqual(book.entries[0]["name"], "带BOM")

    def test_non_dict_root_ignored(self):
        self.path.write_bytes(b"[1, 2, 3]")
        book = sg.RuleBook(self.path)
        self.assertEqual(book.entries, [])
        self.assertIn("不是对象", book.load_error)

    def test_import_json_makes_backup(self):
        book = sg.RuleBook(self.path)
        book.add_entry(mode="public", plugins=["old"], name="旧的")
        book.save()
        ok, backup = book.import_json(
            {"entries": [{"name": "新的", "mode": "restrict", "plugins": ["n"], "sessions": ["*:1"]}]}
        )
        self.assertTrue(ok)
        self.assertTrue(backup)
        self.assertTrue(Path(backup).exists())
        self.assertEqual(book.entries[0]["name"], "新的")
        # 备份里是旧内容
        old = json.loads(Path(backup).read_bytes().decode("utf-8"))
        self.assertEqual(old["entries"][0]["name"], "旧的")

    def test_import_json_rejects_non_object(self):
        book = sg.RuleBook(self.path)
        ok, _backup = book.import_json([1, 2])
        self.assertFalse(ok)

    def test_delete_group_blocked_by_reference(self):
        book = sg.RuleBook(self.path)
        book.add_group("g1", ["*:1"])
        book.add_entry(mode="group", plugins=["a"], groups=["g1"], name="引用它的")
        ok, refs = book.delete_group("g1")
        self.assertFalse(ok)
        self.assertEqual(refs, ["引用它的"])
        book.entries.clear()
        ok, refs = book.delete_group("g1")
        self.assertTrue(ok)
        self.assertEqual(refs, [])

    def test_add_group_rejects_duplicate(self):
        book = sg.RuleBook(self.path)
        self.assertIsNotNone(book.add_group("dup"))
        self.assertIsNone(book.add_group("dup"))

    def test_normalize_entry_defaults(self):
        item = sg.normalize_entry({}, 0, {})
        self.assertEqual(item["id"], "e00000001")
        self.assertEqual(item["name"], "条目1")
        self.assertTrue(item["enabled"])
        self.assertEqual(item["mode"], sg.MODE_RESTRICT)

    def test_normalize_entry_coerces_types(self):
        item = sg.normalize_entry(
            {"enabled": "false", "order": "7", "plugins": "a,b", "sessions": "当前，qq:1"},
            0,
            {},
        )
        self.assertFalse(item["enabled"])
        self.assertEqual(item["order"], 7)
        self.assertEqual(item["plugins"], ["a", "b"])
        self.assertEqual(item["sessions"], ["当前", "qq:1"])


class ConfigImportTest(GateCase):
    def test_rules_json_config_channel(self):
        blob = json.dumps(
            {"entries": [{"name": "来自配置", "mode": "public", "plugins": ["a"]}]},
            ensure_ascii=False,
        )
        inst = self.make(rules_json=blob)
        self.assertEqual(inst.book.entries[0]["name"], "来自配置")

    def test_bad_rules_json_ignored(self):
        inst = self.make(rules_json="{ 坏 json")
        self.assertEqual(inst.book.entries, [])

    def test_seed_entries_from_config(self):
        inst = sg.SessionGatePlugin(
            {
                "enabled": True,
                "state_path": str(self.rules_path),
                "log_blocked": False,
                "entries": [{"name": "配置seed", "mode": "public", "plugins": ["x"]}],
            }
        )
        self.assertEqual(inst.book.entries[0]["name"], "配置seed")


# ---------------------------------------------------------------------------
# 5. 三层拦截
# ---------------------------------------------------------------------------


class LayerTurnBeginTest(GateCase):
    def test_blocked_with_silent_flag(self):
        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        outcome = hook_call(inst, "gate_turn", {"user_text": "hi", "ident": ident("qq:200")})
        self.assertIsInstance(outcome, plugin_api.Blocked)
        self.assertTrue(outcome.to_json().get("silent"))

    def test_allowed_returns_continue(self):
        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        outcome = hook_call(inst, "gate_turn", {"user_text": "hi", "ident": ident("qq:100")})
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_no_ident_blocks(self):
        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        outcome = hook_call(inst, "gate_turn", {"user_text": "hi"})
        self.assertIsInstance(outcome, plugin_api.Blocked)

    def test_inactive_returns_continue(self):
        inst = self.make(enabled=False)
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        outcome = hook_call(inst, "gate_turn", {"user_text": "hi", "ident": ident("qq:200")})
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_records_stats(self):
        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        hook_call(inst, "gate_turn", {"user_text": "a", "ident": ident("qq:100")})
        hook_call(inst, "gate_turn", {"user_text": "b", "ident": ident("qq:200")})
        status = call(inst, "status")
        self.assertEqual(status["stats"]["checks"], 2)
        self.assertEqual(status["stats"]["blocks"], 1)


class LayerLlmRequestTest(GateCase):
    def test_blocks_independently_of_turn_begin(self):
        """换入口进来的请求不经过 turn_begin —— llm_request 必须自己能拦。"""

        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        outcome = hook_call(
            inst,
            "gate_request",
            {"stage": "decide", "messages": [{"role": "user", "content": "hi"}],
             "ident": ident("qq:200")},
        )
        self.assertIsInstance(outcome, plugin_api.Blocked)

    def test_allows_in_whitelist(self):
        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        outcome = hook_call(
            inst,
            "gate_request",
            {"stage": "summarize", "messages": [], "ident": ident("qq:100")},
        )
        self.assertIsInstance(outcome, plugin_api.Continue)


class LayerToolGuardTest(GateCase):
    def test_write_tools_refuse_when_blocked(self):
        """被闸门禁掉的会话不能改规则 —— 否则「限制」可以被被限制者自己解掉。"""

        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        result = call(inst, "entry", {"action": "new", "mode": "public",
                                      "plugins": "jarvis", "session_id": "qq:200"})
        self.assertFalse(result["ok"])
        self.assertIn("被闸门拦下", result["error"])
        self.assertTrue(result["guard"]["blocked"])

    def test_write_tools_allow_when_permitted(self):
        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        result = call(inst, "entry", {"action": "new", "mode": "public",
                                      "plugins": "jarvis", "session_id": "qq:100"})
        self.assertTrue(result["ok"])

    def test_clear_respects_guard(self):
        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        result = call(inst, "clear", {"session_id": "qq:200"})
        self.assertFalse(result["ok"])

    def test_guard_uses_last_hook_session(self):
        """工具没有 ident，只能退到「最近一次钩子看到的会话」。"""

        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        hook_call(inst, "gate_turn", {"user_text": "hi", "ident": ident("qq:200")})
        result = call(inst, "entry", {"action": "new", "mode": "public", "plugins": "jarvis"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["guard"]["session_source"], "last_hook")
        self.assertEqual(result["guard"]["session"], "qq:200")

    def test_inactive_gate_does_not_guard(self):
        inst = self.make(enabled=False)
        result = call(inst, "entry", {"action": "new", "mode": "public", "plugins": "jarvis"})
        self.assertTrue(result["ok"])


class TurnEndTest(GateCase):
    def test_turn_end_is_noop_continue(self):
        inst = self.make()
        outcome = hook_call(inst, "note_turn", {"reply": "", "spoken": False})
        self.assertIsInstance(outcome, plugin_api.Continue)


# ---------------------------------------------------------------------------
# 6. 静默出口 + 工具形状
# ---------------------------------------------------------------------------


class SilentOutcomeTest(unittest.TestCase):
    def test_silent_blocked_serializes_flag(self):
        outcome = sg.blocked_outcome("", silent=True)
        data = outcome.to_json()
        self.assertEqual(data["decision"], "blocked")
        self.assertTrue(data["silent"])
        self.assertIsInstance(outcome, plugin_api.Blocked)

    def test_non_silent_outcome_omits_flag(self):
        outcome = sg.blocked_outcome("说一句", silent=False)
        data = outcome.to_json()
        self.assertEqual(data["reason"], "说一句")
        self.assertNotIn("silent", data)

    def test_silent_subclass_survives_frame_encoding(self):
        import frames
        import frames_v3 as v3

        line = frames.encode_frame(
            v3.HookResult(request_id="r", outcome=sg.SilentBlocked(reason="log only"))
        )
        payload = json.loads(line)
        self.assertTrue(payload["outcome"]["silent"])
        self.assertEqual(payload["outcome"]["reason"], "log only")


class ToolShapeTest(GateCase):
    def test_status_shape(self):
        inst = self.make()
        result = call(inst, "status")
        self.assertTrue(result["ok"])
        for key in ("enabled", "active", "default_policy", "entries", "groups",
                    "exempt", "stats", "state_path", "silent_supported", "missing"):
            self.assertIn(key, result)
        self.assertFalse(result["silent_supported"])
        self.assertTrue(result["missing"])

    def test_overview(self):
        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"], name="白")
        result = call(inst, "overview", {"session_id": "qq:100"})
        self.assertTrue(result["ok"])
        self.assertFalse(result["blocked"])
        self.assertEqual(result["matched_whitelist_entries"], ["白"])

    def test_check(self):
        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        result = call(inst, "check", {"plugin": "jarvis", "session_id": "qq:200"})
        self.assertTrue(result["ok"])
        self.assertTrue(result["blocked"])
        self.assertEqual(result["tier"], sg.TIER_EXPLICIT)

    def test_check_defaults_to_target_plugin(self):
        inst = self.make()
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        result = call(inst, "check", {"session_id": "qq:200"})
        self.assertEqual(result["plugin"], "jarvis")

    def test_entry_list(self):
        inst = self.make()
        self.entry(inst, mode="public", plugins=["a"], name="甲")
        result = call(inst, "entry", {"action": "list"})
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["entries"][0]["name"], "甲")
        self.assertEqual(result["entries"][0]["mode_label"], "公开")

    def test_entry_new_requires_targets_for_restrict(self):
        inst = self.make()
        result = call(inst, "entry", {"action": "new", "mode": "restrict", "plugins": "a"})
        self.assertFalse(result["ok"])
        self.assertIn("target", result["error"])

    def test_entry_new_with_current_token(self):
        inst = self.make()
        hook_call(inst, "gate_turn", {"user_text": "x", "ident": ident("qq:555")})
        result = call(inst, "entry", {"action": "new", "mode": "restrict",
                                      "plugins": "a", "targets": "当前"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["entry"]["sessions"], ["qq:555"])
        self.assertEqual(result["ignored_targets"], [])

    def test_entry_new_current_without_session_is_refused(self):
        """拿不到会话就明确报错，而不是静默建一条「没有目标」的 restrict 条目。

        那样条目会变成「任何会话都不在白名单里」= 全拦，且排查时看不到线索。
        """

        inst = self.make()
        result = call(inst, "entry", {"action": "new", "mode": "restrict",
                                      "plugins": "a", "targets": "当前"})
        self.assertFalse(result["ok"])
        self.assertIn("可识别的 target", result["error"])
        self.assertEqual(result["ignored_targets"], ["当前"])
        self.assertEqual(call(inst, "entry", {"action": "list"})["count"], 0)

    def test_entry_toggle_mode_plugins_bind_rename_delete(self):
        inst = self.make()
        created = call(inst, "entry", {"action": "new", "mode": "restrict",
                                       "plugins": "a", "targets": "群:100", "name": "条目X"})
        self.assertTrue(created["ok"])

        toggled = call(inst, "entry", {"action": "toggle", "name": "条目X"})
        self.assertFalse(toggled["enabled"])
        toggled = call(inst, "entry", {"action": "toggle", "name": "条目X", "enabled": True})
        self.assertTrue(toggled["enabled"])

        changed = call(inst, "entry", {"action": "mode", "name": "条目X", "mode": "public"})
        self.assertEqual(changed["mode"], sg.MODE_PUBLIC)

        plugins = call(inst, "entry", {"action": "plugins", "name": "条目X", "plugins": "b,c"})
        self.assertEqual(plugins["plugins"], ["b", "c"])

        bound = call(inst, "entry", {"action": "bind", "name": "条目X", "targets": "群:200,群:300"})
        # 条目建时已有「群:100」，bind 是追加而不是替换
        self.assertEqual(bound["sessions"], ["会话令牌 100", "会话令牌 200", "会话令牌 300"])

        unbound = call(inst, "entry", {"action": "unbind", "name": "条目X", "targets": "群:200"})
        self.assertEqual(unbound["sessions"], ["会话令牌 100", "会话令牌 300"])

        renamed = call(inst, "entry", {"action": "rename", "name": "条目X", "new_name": "新名"})
        self.assertEqual(renamed["name"], "新名")

        deleted = call(inst, "entry", {"action": "delete", "name": "新名"})
        self.assertTrue(deleted["ok"])
        self.assertEqual(call(inst, "entry", {"action": "list"})["count"], 0)

    def test_entry_unknown_action(self):
        inst = self.make()
        result = call(inst, "entry", {"action": "乱写"})
        self.assertFalse(result["ok"])

    def test_group_tools(self):
        inst = self.make()
        created = call(inst, "group", {"action": "new", "name": "族", "targets": "群:1"})
        self.assertTrue(created["ok"])
        self.assertEqual(created["sessions"], ["会话令牌 1"])

        added = call(inst, "group", {"action": "add", "name": "族", "targets": "群:2"})
        self.assertEqual(added["total"], 2)

        listed = call(inst, "group", {"action": "list"})
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["groups"][0]["count"], 2)

        # 被引用时不能删
        call(inst, "entry", {"action": "new", "mode": "group", "plugins": "a",
                             "targets": "族", "name": "用族的"})
        refused = call(inst, "group", {"action": "delete", "name": "族"})
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["referenced_by"], ["用族的"])

        call(inst, "entry", {"action": "delete", "name": "用族的"})
        deleted = call(inst, "group", {"action": "delete", "name": "族"})
        self.assertTrue(deleted["ok"])

    def test_group_duplicate(self):
        inst = self.make()
        call(inst, "group", {"action": "new", "name": "族"})
        again = call(inst, "group", {"action": "new", "name": "族"})
        self.assertFalse(again["ok"])

    def test_exempt_tool(self):
        inst = self.make()
        added = call(inst, "exempt", {"action": "add", "plugins": "a,b"})
        self.assertEqual(added["added"], ["a", "b"])
        listed = call(inst, "exempt", {"action": "list"})
        self.assertIn("a", listed["rules"])
        removed = call(inst, "exempt", {"action": "remove", "plugins": "a"})
        self.assertEqual(removed["removed"], ["a"])

    def test_switch_tool(self):
        inst = self.make(enabled=False)
        self.entry(inst, mode="restrict", plugins=["jarvis"], sessions=["*:100"])
        self.assertFalse(inst.active)
        on = call(inst, "switch", {"value": "on"})
        self.assertTrue(on["active"])
        off = call(inst, "switch", {"value": "off"})
        self.assertFalse(off["active"])
        self.assertFalse(call(inst, "switch", {"value": "乱写"})["ok"])

    def test_reload_tool(self):
        inst = self.make()
        self.path_payload = {
            "entries": [{"name": "外部", "mode": "public", "plugins": ["a"]}]
        }
        inst.book.path.write_bytes(json.dumps(self.path_payload, ensure_ascii=False).encode("utf-8"))
        result = call(inst, "reload")
        self.assertTrue(result["ok"])
        self.assertEqual(result["entries"], 1)

    def test_open_all_escaping(self):
        inst = self.make(default_policy="deny", guard_empty_whitelist=True)
        self.assertTrue(inst.suspended_reason)
        result = call(inst, "open_all")
        self.assertTrue(result["ok"])
        self.assertTrue(result["active"])
        self.assertEqual(inst.suspended_reason, "")
        # 重复调用不该再建一条
        again = call(inst, "open_all")
        self.assertTrue(again.get("already"))

    def test_clear_tool(self):
        inst = self.make(guard_empty_whitelist=False)
        self.entry(inst, mode="public", plugins=["a"])
        inst.book.add_group("g", ["*:1"])
        result = call(inst, "clear", {"session_id": "qq:1"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["cleared_entries"], 1)
        self.assertEqual(result["cleared_groups"], 1)

    def test_diag_tool(self):
        inst = self.make()
        result = call(inst, "diag")
        self.assertTrue(result["ok"])
        self.assertIn("enabled=", result["text"])


class ConfigDefaultsTest(unittest.TestCase):
    def test_manifest_config_readable(self):
        """`plugin.toml` 的 `[config]` 能被正常解析（键名与代码里的一致）。"""

        raw = (HERE / "plugin.toml").read_bytes().decode("utf-8")
        import tomllib

        data = tomllib.loads(raw)
        self.assertEqual(data["id"], sg.PLUGIN_ID)
        self.assertEqual(data["capabilities"], ["hooks", "tools"])
        self.assertIn("default_policy", data["config"])
        self.assertFalse(data["config"]["enabled"])

    def test_defaults_match_source_plugin(self):
        """原插件的关键默认值：enabled=false、default_policy=deny、白名单保护开。"""

        inst = sg.SessionGatePlugin({"state_path": ""})
        self.assertFalse(inst.enabled)
        self.assertEqual(inst.default_policy, sg.POLICY_DENY)
        self.assertTrue(inst.guard_empty_whitelist)


if __name__ == "__main__":
    unittest.main()
