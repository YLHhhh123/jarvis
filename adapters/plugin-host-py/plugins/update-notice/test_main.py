"""update-notice 的单元测试。

六块：

1. 群选择 —— 群号 / 序号 / 群名 / 「当前」四级优先，全选，越界，限额
2. 公告解析 —— 版本号抠取、`|` 分隔更新项、行内前缀、各类错误
3. 渲染 —— 编号/前缀两种、作者、页脚、预览、历史
4. 权限 —— 分级 / is_admin 降级、门槛
5. 待发 —— TTL、追加更新项、取消、勾选
6. 发送 —— 缺能力抛异常、逐群容错、部分群被移除时如实说明
"""

from __future__ import annotations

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
import plugin_test_support as sup  # noqa: E402

un = sup.load_plugin_module(HERE, alias="update_notice")


def group(umo: str, group_id: str = "", name: str = "", *, enabled: bool = True) -> "un.Group":
    return un.Group(umo=umo, group_id=group_id or umo, name=name, enabled=enabled)


class MatchGroupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.groups = [
            group("g1", "114514", "测试群"),
            group("g2", "223344", "另一个群"),
        ]

    def test_by_group_id(self):
        self.assertEqual(un.match_group("223344", self.groups).umo, "g2")

    def test_by_index(self):
        self.assertEqual(un.match_group("1", self.groups).umo, "g1")

    def test_by_name(self):
        self.assertEqual(un.match_group("测试群", self.groups).umo, "g1")

    def test_by_current_umo(self):
        self.assertEqual(
            un.match_group("当前", self.groups, current_umo="g2").umo, "g2"
        )

    def test_by_current_group_id(self):
        self.assertEqual(
            un.match_group("本群", self.groups, current_group_id="114514").umo, "g1"
        )

    def test_current_missing(self):
        self.assertIsNone(un.match_group("当前", self.groups))

    def test_index_out_of_range(self):
        self.assertIsNone(un.match_group("9", self.groups))

    def test_group_id_wins_over_index(self):
        """群号恰好是数字时，群号优先于序号。"""
        groups = [group("g0", "1", "第一个"), group("g1", "2", "第二个")]
        self.assertEqual(un.match_group("1", groups).umo, "g0")

    def test_unknown(self):
        self.assertIsNone(un.match_group("zzz", self.groups))


class ResolveTargetsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.groups = [
            group("g1", "1"),
            group("g2", "2"),
            group("g3", "3", enabled=False),
        ]

    def test_single(self):
        targets, error = un.resolve_targets("1", self.groups)
        self.assertEqual(error, "")
        self.assertEqual([g.umo for g in targets], ["g1"])

    def test_multiple(self):
        targets, error = un.resolve_targets("1,2", self.groups)
        self.assertEqual(error, "")
        self.assertEqual([g.umo for g in targets], ["g1", "g2"])

    def test_all_word(self):
        targets, _ = un.resolve_targets("全选", self.groups)
        self.assertEqual(len(targets), 2)  # g3 被禁用，不算

    def test_all_star(self):
        targets, _ = un.resolve_targets("*", self.groups)
        self.assertEqual(len(targets), 2)

    def test_dedupes(self):
        targets, error = un.resolve_targets("1,1,1", self.groups)
        self.assertEqual(error, "")
        self.assertEqual(len(targets), 1)

    def test_unknown_token_fails_whole(self):
        targets, error = un.resolve_targets("1,zzz", self.groups)
        self.assertEqual(targets, [])
        self.assertIn("未识别", error)

    def test_empty_selection(self):
        targets, error = un.resolve_targets("", self.groups)
        self.assertEqual(targets, [])
        self.assertIn("请指定", error)

    def test_no_live_groups(self):
        targets, error = un.resolve_targets("1", [group("g", "1", enabled=False)])
        self.assertEqual(targets, [])
        self.assertIn("还没有任何", error)

    def test_limit(self):
        many = [group(f"g{i}", str(i)) for i in range(10)]
        targets, error = un.resolve_targets("全选", many, limit=3)
        self.assertEqual(targets, [])
        self.assertIn("最多发 3 个", error)

    def test_disabled_group_not_targetable(self):
        targets, error = un.resolve_targets("3", self.groups)
        self.assertEqual(targets, [])
        self.assertIn("未识别", error)


class ParseNoticeTest(unittest.TestCase):
    def test_basic(self):
        parsed = un.parse_notice("114514 面板改版")
        self.assertEqual(parsed["selector"], "114514")
        self.assertEqual(parsed["title"], "面板改版")
        self.assertEqual(parsed["version"], "")
        self.assertEqual(parsed["items"], [])

    def test_version_hash(self):
        parsed = un.parse_notice("114514 面板改版 #v1.2")
        self.assertEqual(parsed["version"], "1.2")
        self.assertEqual(parsed["title"], "面板改版")

    def test_version_fullwidth_hash(self):
        parsed = un.parse_notice("1 标题 ＃2.0.1")
        self.assertEqual(parsed["version"], "2.0.1")

    def test_items_pipe(self):
        parsed = un.parse_notice("1 标题 | 新增目录 | 补说明")
        self.assertEqual(parsed["items"], ["新增目录", "补说明"])

    def test_items_fullwidth_pipe_and_semicolon(self):
        parsed = un.parse_notice("1 标题｜甲；乙")
        self.assertEqual(parsed["items"], ["甲", "乙"])

    def test_item_prefix_stripped(self):
        parsed = un.parse_notice("1 标题 | - 甲 | 2. 乙 | (3) 丙")
        self.assertEqual(parsed["items"], ["甲", "乙", "丙"])

    def test_newline_items(self):
        parsed = un.parse_notice("1 标题\n- 甲\n- 乙")
        self.assertEqual(parsed["items"], ["甲", "乙"])

    def test_title_only_no_items(self):
        parsed = un.parse_notice("1 只有标题")
        self.assertTrue(parsed["title"])

    def test_selector_only_is_error(self):
        self.assertIsInstance(un.parse_notice("114514"), str)

    def test_empty(self):
        self.assertIsInstance(un.parse_notice(""), str)
        self.assertIsInstance(un.parse_notice("   "), str)

    def test_blank_items_dropped(self):
        parsed = un.parse_notice("1 标题 |  | 甲 |  ")
        self.assertEqual(parsed["items"], ["甲"])


class RenderNoticeTest(unittest.TestCase):
    def _render(self, **over):
        kwargs = dict(
            title="标题",
            version="1.2",
            items=["甲", "乙"],
            author="小明",
            now=1787104800,
        )
        kwargs.update(over)
        return un.render_notice(**kwargs)

    def test_structure(self):
        text = self._render()
        self.assertIn("📢 更新公告  v1.2", text)
        self.assertIn("标题", text)
        self.assertIn("更新内容：", text)
        self.assertIn("  1. 甲", text)
        self.assertIn("—— 小明", text)

    def test_numbered_off(self):
        text = self._render(numbered=False, item_prefix="  - ")
        self.assertIn("  - 甲", text)
        self.assertNotIn("1. 甲", text)

    def test_no_version(self):
        self.assertNotIn("v", self._render(version="").splitlines()[1].replace("更新公告", ""))

    def test_no_items(self):
        self.assertNotIn("更新内容", self._render(items=[]))

    def test_no_title(self):
        text = self._render(title="")
        self.assertNotIn("标题", text)

    def test_footer(self):
        self.assertIn("尾", self._render(footer="尾"))

    def test_author_default(self):
        self.assertIn("管理员", self._render(author=""))

    def test_custom_rule(self):
        self.assertIn("====", self._render(rule="===="))


class RenderMiscTest(unittest.TestCase):
    def test_group_list_empty(self):
        self.assertIn("还没有任何", un.render_group_list([]))

    def test_group_list_entries(self):
        text = un.render_group_list([group("g1", "1", "群A"), group("g2", "2")])
        self.assertIn("可发公告的群（2 个）", text)
        self.assertIn("群A（1）", text)

    def test_group_list_skips_disabled(self):
        text = un.render_group_list([group("g1", "1", enabled=False)])
        self.assertIn("还没有任何", text)

    def test_preview(self):
        text = un.render_preview(target_count=2, names="A、B", text="正文", ttl_seconds=900)
        self.assertIn("待发布公告（2 个群）", text)
        self.assertIn("发往：A、B", text)
        self.assertIn("15 分钟", text)
        self.assertIn("正文", text)
        self.assertIn("确认发送", text)

    def test_history_empty(self):
        self.assertIn("还没有发布", un.render_history([]))

    def test_history_entries(self):
        text = un.render_history(
            [
                {"ts": "2026-08-30 10:00", "title": "甲", "version": "1.0", "targets": "A", "ok": 1},
                {"ts": "2026-08-30 11:00", "title": "乙", "targets": "B", "ok": 0, "failed": ["B"]},
            ]
        )
        self.assertIn("最近 2 条", text)
        self.assertIn("v1.0", text)
        self.assertIn("失败 1", text)
        # 倒序：乙 在前
        self.assertLess(text.index("乙"), text.index("甲"))


class TierTest(unittest.TestCase):
    def test_resolve_from_tier(self):
        self.assertEqual(un.resolve_tier(tier=2), 2)

    def test_resolve_clamps(self):
        self.assertEqual(un.resolve_tier(tier=9), 3)
        self.assertEqual(un.resolve_tier(tier=-3), 0)

    def test_resolve_bad_tier_falls_back(self):
        self.assertEqual(un.resolve_tier(tier="abc", is_admin=True), 3)

    def test_resolve_from_admin(self):
        self.assertEqual(un.resolve_tier(is_admin=True), 3)
        self.assertEqual(un.resolve_tier(is_admin=False), 0)

    def test_check_pass(self):
        self.assertEqual(un.check_tier(3, need=1), "")

    def test_check_deny(self):
        text = un.check_tier(0, need=2)
        self.assertIn("权限不足", text)
        self.assertIn("中级超管", text)

    def test_check_disabled(self):
        self.assertIn("已关闭", un.check_tier(3, enabled=False))


class PendingStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.now = {"t": 1000.0}
        self.store = un.PendingStore(clock=lambda: self.now["t"], ttl=60)

    def _notice(self) -> "un.PendingNotice":
        return un.PendingNotice(targets=["g1"], names="A", title="t")

    def test_put_and_get(self):
        self.store.put("k", self._notice())
        self.assertIsNotNone(self.store.get("k"))

    def test_ttl_expiry(self):
        self.store.put("k", self._notice())
        self.now["t"] += 61
        self.assertIsNone(self.store.get("k"))
        self.assertNotIn("k", self.store.pending)

    def test_drop(self):
        self.store.put("k", self._notice())
        self.assertTrue(self.store.drop("k"))
        self.assertFalse(self.store.drop("k"))

    def test_select_and_read(self):
        self.store.select("k", ["g1", "g2"])
        self.assertEqual(self.store.selected("k"), ["g1", "g2"])

    def test_selection_expires(self):
        self.store.select("k", ["g1"])
        self.now["t"] += 61
        self.assertEqual(self.store.selected("k"), [])

    def test_clear_selection(self):
        self.store.select("k", ["g1"])
        self.assertTrue(self.store.clear_selection("k"))
        self.assertFalse(self.store.clear_selection("k"))

    def test_ttl_floor(self):
        self.assertEqual(un.PendingStore(ttl=1).ttl, 30)

    def test_notice_roundtrip(self):
        notice = self._notice()
        restored = un.PendingNotice.from_dict(notice.to_dict())
        self.assertEqual(restored.targets, ["g1"])
        self.assertEqual(restored.title, "t")

    def test_notice_from_dict_garbage(self):
        for value in (None, [], "x", {"names": "A"}):
            with self.subTest(value=value):
                self.assertIsNone(un.PendingNotice.from_dict(value))

    def test_notice_expired(self):
        notice = self._notice()
        notice.expires_at = 1000.0
        self.assertTrue(notice.expired(1000.0))
        self.assertFalse(notice.expired(999.0))


class HistoryTest(unittest.TestCase):
    def test_add_and_trim(self):
        history = un.NoticeHistory(limit=2)
        for index in range(4):
            history.add({"title": str(index)})
        self.assertEqual(len(history.records), 2)
        self.assertEqual(history.records[-1]["title"], "3")

    def test_roundtrip(self):
        history = un.NoticeHistory(limit=5)
        history.add({"title": "a"})
        restored = un.NoticeHistory.from_dict(history.to_dict(), limit=5)
        self.assertEqual(restored.records, history.records)

    def test_from_dict_list_shape(self):
        restored = un.NoticeHistory.from_dict([{"title": "a"}], limit=5)
        self.assertEqual(len(restored.records), 1)

    def test_from_dict_garbage(self):
        for value in (None, "x", 42):
            with self.subTest(value=value):
                self.assertEqual(un.NoticeHistory.from_dict(value).records, [])


class PluginTest(unittest.TestCase):
    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(un)
        self.plugin = self.shell.instance
        self.plugin.enabled = True
        self.plugin.min_tier = 0
        self.plugin.require_confirm = True
        self.plugin.send_interval = 0.0
        self.plugin.groups = [
            un.Group(umo="g1", group_id="1", name="群A", enabled=True),
            un.Group(umo="g2", group_id="2", name="群B", enabled=True),
        ]
        self.plugin.pending_store = un.PendingStore(ttl=900)
        self.plugin.history = un.NoticeHistory(limit=20)
        self.client = sup.RecordingClient(
            supported=("message.send_text",),
            results={"message.send_text": {"message_id": "m1"}},
        )
        self._platform = sup.fake_platform(self.client)
        self._platform.__enter__()

    def tearDown(self) -> None:
        self._platform.__exit__(None, None, None)
        platform_api.reset_client()

    def test_tools_registered(self):
        for expected in (
            "notice_groups",
            "notice_bind_group",
            "notice_unbind_group",
            "notice_draft",
            "notice_append_item",
            "notice_confirm",
            "notice_cancel",
            "notice_select_groups",
            "notice_history",
            "notice_parse",
            "notice_capabilities",
        ):
            self.assertIn(expected, self.shell.tool_names())

    def test_groups_tool(self):
        result = self.shell.call("notice_groups", {})
        self.assertEqual(result["count"], 2)
        self.assertIn("群A", result["text"])

    def test_bind_group(self):
        result = self.shell.call(
            "notice_bind_group",
            {"umo": "g3", "group_id": "3", "name": "新群", "platform": "aiocqhttp"},
        )
        self.assertTrue(result["ok"])
        self.assertFalse(result["updated"])
        self.assertEqual(result["count"], 3)

    def test_bind_group_updates_existing(self):
        result = self.shell.call(
            "notice_bind_group", {"umo": "g1", "group_id": "1", "name": "改名了"}
        )
        self.assertTrue(result["updated"])
        self.assertEqual(self.plugin.groups[0].name, "改名了")

    def test_bind_requires_umo_and_group_id(self):
        self.assertFalse(self.shell.call("notice_bind_group", {"umo": ""})["ok"])
        self.assertFalse(self.shell.call("notice_bind_group", {"umo": "g"})["ok"])

    def test_bind_without_name_reports_missing_action(self):
        result = self.shell.call("notice_bind_group", {"umo": "g9", "group_id": "9"})
        self.assertIn("qq.get_group_info", result["missing"])

    def test_unbind(self):
        result = self.shell.call("notice_unbind_group", {"token": "1"})
        self.assertTrue(result["ok"])
        self.assertEqual(len(self.plugin.live_groups()), 1)

    def test_unbind_unknown(self):
        self.assertFalse(self.shell.call("notice_unbind_group", {"token": "zzz"})["ok"])

    def test_unbind_requires_token(self):
        self.assertFalse(self.shell.call("notice_unbind_group", {"token": ""})["ok"])

    def test_draft_preview(self):
        result = self.shell.call(
            "notice_draft", {"targets": "全选", "title": "改版", "version": "1.2", "items": ["甲"]}
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["preview"])
        self.assertFalse(result["sent"])
        self.assertIn("待发布公告（2 个群）", result["preview_text"])
        self.assertIn("尚未发送", result["note"])
        # 预览阶段一条都没发
        self.assertEqual(self.client.count("message.send_text"), 0)

    def test_draft_requires_content(self):
        result = self.shell.call("notice_draft", {"targets": "全选"})
        self.assertFalse(result["ok"])

    def test_draft_bad_target(self):
        result = self.shell.call("notice_draft", {"targets": "zzz", "title": "x"})
        self.assertFalse(result["ok"])
        self.assertIn("未识别", result["error"])

    def test_draft_denied_by_tier(self):
        self.plugin.min_tier = 2
        result = self.shell.call(
            "notice_draft", {"targets": "全选", "title": "x", "tier": 0}
        )
        self.assertFalse(result["ok"])
        self.assertIn("权限不足", result["error"])

    def test_append_item(self):
        self.shell.call(
            "notice_draft", {"targets": "全选", "title": "x", "user_key": "u1"}
        )
        result = self.shell.call(
            "notice_append_item", {"items": "乙|丙", "user_key": "u1"}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["items"], ["乙", "丙"])

    def test_append_without_pending(self):
        result = self.shell.call("notice_append_item", {"items": "甲"})
        self.assertFalse(result["ok"])

    def test_append_empty(self):
        self.shell.call("notice_draft", {"targets": "全选", "title": "x", "user_key": "u1"})
        result = self.shell.call("notice_append_item", {"items": "  ", "user_key": "u1"})
        self.assertFalse(result["ok"])

    def test_confirm_sends(self):
        self.shell.call(
            "notice_draft", {"targets": "全选", "title": "改版", "user_key": "u1"}
        )
        result = self.shell.call("notice_confirm", {"user_key": "u1"})
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["sent"]), 2)
        self.assertEqual(self.client.count("message.send_text"), 2)
        params = self.client.params_of("message.send_text")[0]
        self.assertEqual(params["chat_id"], "g1")
        self.assertIn("改版", params["text"])

    def test_confirm_drops_pending(self):
        self.shell.call("notice_draft", {"targets": "全选", "title": "x", "user_key": "u1"})
        self.shell.call("notice_confirm", {"user_key": "u1"})
        self.assertFalse(self.shell.call("notice_confirm", {"user_key": "u1"})["ok"])

    def test_confirm_without_pending(self):
        result = self.shell.call("notice_confirm", {"user_key": "nope"})
        self.assertFalse(result["ok"])
        self.assertIn("没有待确认", result["error"])

    def test_confirm_all_targets_removed(self):
        self.shell.call("notice_draft", {"targets": "全选", "title": "x", "user_key": "u1"})
        self.plugin.groups = []
        result = self.shell.call("notice_confirm", {"user_key": "u1"})
        self.assertFalse(result["ok"])

    def test_confirm_notes_removed_targets(self):
        self.shell.call("notice_draft", {"targets": "全选", "title": "x", "user_key": "u1"})
        self.plugin.groups = [un.Group(umo="g1", group_id="1", name="群A", enabled=True)]
        result = self.shell.call("notice_confirm", {"user_key": "u1"})
        self.assertTrue(result["ok"])
        self.assertIn("已从可发范围移除", result["summary"])

    def test_confirm_raises_without_platform(self):
        platform_api.reset_client()
        self.shell.call("notice_draft", {"targets": "全选", "title": "x", "user_key": "u1"})
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            self.shell.call("notice_confirm", {"user_key": "u1"})
        self.assertEqual(ctx.exception.action, "message.send_text")

    def test_confirm_partial_failure(self):
        calls = {"n": 0}

        def flaky(**_params):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("第二个群挂了")
            return {"message_id": "m"}

        client = sup.RecordingClient(
            supported=("message.send_text",), results={"message.send_text": flaky}
        )
        with sup.fake_platform(client):
            self.shell.call("notice_draft", {"targets": "全选", "title": "x", "user_key": "u1"})
            result = self.shell.call("notice_confirm", {"user_key": "u1"})
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["sent"]), 1)
        self.assertEqual(len(result["failed"]), 1)

    def test_no_confirm_mode_sends_directly(self):
        self.plugin.require_confirm = False
        result = self.shell.call(
            "notice_draft", {"targets": "全选", "title": "x", "user_key": "u1"}
        )
        self.assertTrue(result["sent"])
        self.assertFalse(result["preview"])
        self.assertEqual(self.client.count("message.send_text"), 2)

    def test_cancel(self):
        self.shell.call("notice_draft", {"targets": "全选", "title": "x", "user_key": "u1"})
        result = self.shell.call("notice_cancel", {"user_key": "u1"})
        self.assertTrue(result["ok"])
        self.assertIn("待发公告已取消", result["text"])

    def test_cancel_nothing(self):
        result = self.shell.call("notice_cancel", {"user_key": "nope"})
        self.assertFalse(result["ok"])

    def test_select_groups(self):
        result = self.shell.call(
            "notice_select_groups", {"selector": "1", "user_key": "u1"}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 1)
        self.assertEqual(self.plugin.pending_store.selected("u1"), ["g1"])

    def test_select_groups_bad(self):
        result = self.shell.call(
            "notice_select_groups", {"selector": "zzz", "user_key": "u1"}
        )
        self.assertFalse(result["ok"])

    def test_history_empty(self):
        result = self.shell.call("notice_history", {})
        self.assertEqual(result["count"], 0)
        self.assertIn("还没有发布", result["text"])

    def test_history_after_send(self):
        self.shell.call("notice_draft", {"targets": "全选", "title": "x", "user_key": "u1"})
        self.shell.call("notice_confirm", {"user_key": "u1"})
        result = self.shell.call("notice_history", {})
        self.assertEqual(result["count"], 1)
        self.assertIn("x", result["text"])

    def test_parse_tool(self):
        result = self.shell.call(
            "notice_parse", {"raw": "1 改版 #v2.0 | 甲 | 乙"}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["notice"]["version"], "2.0")
        self.assertEqual(result["notice"]["items"], ["甲", "乙"])
        self.assertIn("v2.0", result["text"])

    def test_parse_tool_error(self):
        result = self.shell.call("notice_parse", {"raw": ""})
        self.assertFalse(result["ok"])

    def test_capabilities(self):
        result = self.shell.call("notice_capabilities", {})
        self.assertIn("message.send_text", result["required"])
        self.assertIn("qq.get_group_info", result["unimplemented_actions"])
        self.assertIn("message.send_text", result["available"])

    def test_persistence_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.plugin.data_dir = Path(tmp)
            self.plugin._save_groups()
            self.plugin._save_history()
            self.assertTrue((Path(tmp) / "groups.json").exists())
            self.assertTrue((Path(tmp) / "history.json").exists())

    def test_seed_groups_not_persisted(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.plugin.data_dir = Path(tmp)
            self.plugin._seed_umos = {"g1"}
            self.plugin._save_groups()
            saved = (Path(tmp) / "groups.json").read_text(encoding="utf-8")
            self.assertNotIn("g1", saved)
            self.assertIn("g2", saved)


class ManifestTest(unittest.TestCase):
    def test_manifest(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(tuple(data["requires_actions"]), un.REQUIRED_ACTIONS)
        self.assertEqual(data["status"], "partial")

    def test_actions_in_catalog(self):
        for action in un.REQUIRED_ACTIONS:
            with self.subTest(action=action):
                platform_api.spec(action)

    def test_missing_actions_absent_from_catalog(self):
        for action in un.MISSING_ACTIONS:
            with self.subTest(action=action):
                self.assertNotIn(action, platform_api.CATALOG)


if __name__ == "__main__":
    unittest.main()
