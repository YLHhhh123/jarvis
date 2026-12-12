"""``ticket`` 的测试。

跑法（在 ``adapters/plugin-host-py`` 下）::

    python -m unittest discover -s plugins -p "test_*.py" -v

全部**不发外部 HTTP**：投递走 ``RecordingClient``（未声明的动作按协议抛
``PlatformCapabilityMissing``），不碰任何网络。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

_PLUGIN_DIR = Path(__file__).resolve().parent
_HOST_ROOT = _PLUGIN_DIR.parent.parent
_SHARED = _PLUGIN_DIR.parent / "_shared"
for _p in (str(_HOST_ROOT), str(_PLUGIN_DIR), str(_SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import platform_api  # noqa: E402
import plugin_api  # noqa: E402
import plugin_test_support  # noqa: E402

tk = plugin_test_support.load_plugin_module(_PLUGIN_DIR)


# ---------------------------------------------------------------------------
# 现场
# ---------------------------------------------------------------------------


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


class TicketCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ticket-")
        self.root = Path(self._tmp.name)
        self.plugin = tk.TicketPlugin()
        self.plugin.store = tk.TicketStore(self.root / "tickets.json").load()
        self.plugin.cfg.update(
            {
                "enabled": True,
                "ticket_group_id": "-100999",
                "max_open_tickets": 3,
                "manage_admin_only": True,
                "notify_group_on_handle": True,
                "notify_reporter_on_handle": True,
                "archive_keep_done": 200,
            }
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def submit(self, content: str = "群文件无法下载", **kw) -> dict:
        args = {"content": content, "user_id": "42", "user_name": "张三", "chat_id": "42"}
        args.update(kw)
        return call(self.plugin, "tool_submit", args)


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------


class ParseTest(unittest.TestCase):
    def test_parse_id_accepts_hash_and_fullwidth(self) -> None:
        self.assertEqual(tk.parse_id("3"), 3)
        self.assertEqual(tk.parse_id("#3"), 3)
        self.assertEqual(tk.parse_id("＃3"), 3)
        self.assertEqual(tk.parse_id(" 12 "), 12)
        for bad in ("", None, "abc", "3a", "-1"):
            with self.subTest(bad=bad):
                self.assertIsNone(tk.parse_id(bad))

    def test_parse_ids_mixed_separators(self) -> None:
        """原实现用 `re.findall(r"\\d+")`：空格、逗号、顿号混排都要认。"""
        self.assertEqual(tk.parse_ids("3 4 5"), [3, 4, 5])
        self.assertEqual(tk.parse_ids("#3，4、5"), [3, 4, 5])
        self.assertEqual(tk.parse_ids("3, 3, 3"), [3], "保序去重")

    def test_parse_ids_empty(self) -> None:
        self.assertEqual(tk.parse_ids(""), [])
        self.assertEqual(tk.parse_ids(None), [])
        self.assertEqual(tk.parse_ids("没有数字"), [])

    def test_brief_folds_whitespace(self) -> None:
        self.assertEqual(tk.brief("a\n\n  b\tc"), "a b c")

    def test_brief_truncates_with_ellipsis(self) -> None:
        out = tk.brief("字" * 100, limit=10)
        self.assertEqual(len(out), 11)
        self.assertTrue(out.endswith("…"))

    def test_brief_short_text_untouched(self) -> None:
        self.assertEqual(tk.brief("短"), "短")

    def test_normalize_range_aliases(self) -> None:
        for raw in ("全部", "all", "ALL", " all "):
            self.assertEqual(tk.normalize_range(raw), tk.RANGE_ALL)
        for raw in ("未处理", "open", "待处理"):
            self.assertEqual(tk.normalize_range(raw), tk.RANGE_OPEN)
        for raw in ("今日", "今天", "today"):
            self.assertEqual(tk.normalize_range(raw), tk.RANGE_TODAY)
        self.assertEqual(tk.normalize_range("胡说"), tk.RANGE_ALL, "非法值回退 all")

    def test_is_known_range(self) -> None:
        self.assertTrue(tk.is_known_range(""))
        self.assertTrue(tk.is_known_range("today"))
        self.assertFalse(tk.is_known_range("上周"))


class ArchiveTest(unittest.TestCase):
    def _tickets(self, spec):
        return [
            {"id": i, "status": status, "content": f"c{i}", "user_id": "42"}
            for i, status in spec
        ]

    def test_keeps_every_open_ticket(self) -> None:
        """未处理的一条都不能丢 —— 丢了用户就问不到自己的工单。"""
        rows = self._tickets([(1, "done"), (2, "open"), (3, "cancelled"), (4, "open")])
        out = tk.archive(rows, keep_done=1)
        self.assertEqual([t["id"] for t in out if t["status"] == "open"], [2, 4])

    def test_keeps_newest_closed(self) -> None:
        rows = self._tickets([(1, "done"), (2, "done"), (3, "done")])
        out = tk.archive(rows, keep_done=2)
        self.assertEqual([t["id"] for t in out], [2, 3])

    def test_zero_means_no_pruning(self) -> None:
        rows = self._tickets([(1, "done"), (2, "done")])
        self.assertEqual(len(tk.archive(rows, keep_done=0)), 2)

    def test_output_sorted_by_id(self) -> None:
        rows = self._tickets([(3, "open"), (1, "done"), (2, "open")])
        self.assertEqual([t["id"] for t in tk.archive(rows, keep_done=5)], [1, 2, 3])

    def test_does_not_mutate_input(self) -> None:
        rows = self._tickets([(1, "done")])
        tk.archive(rows, keep_done=0)
        self.assertEqual(len(rows), 1)


# ---------------------------------------------------------------------------
# 提交 / 配额
# ---------------------------------------------------------------------------


class SubmitTest(TicketCase):
    def test_submit_assigns_increasing_ids(self) -> None:
        a = self.submit("第一条")
        b = self.submit("第二条", user_id="43")
        self.assertTrue(a["ok"], a)
        self.assertEqual(a["ticket_id"], 1)
        self.assertEqual(b["ticket_id"], 2)

    def test_submit_persists_to_disk(self) -> None:
        self.submit("落盘")
        reloaded = tk.TicketStore(self.plugin.store.path).load()
        self.assertEqual(len(reloaded.tickets), 1)
        self.assertEqual(reloaded.tickets[0]["content"], "落盘")
        self.assertEqual(reloaded.next_id, 2)

    def test_empty_content_rejected(self) -> None:
        out = self.submit("   ")
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "empty_content")

    def test_too_long_rejected(self) -> None:
        self.plugin.cfg["max_content_chars"] = 10
        out = self.submit("字" * 11)
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "too_long")
        self.assertIn("10 字", out["message"])

    def test_quota_blocks_fourth_ticket(self) -> None:
        for i in range(3):
            self.assertTrue(self.submit(f"第 {i} 条")["ok"])
        out = self.submit("第四条")
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "quota_exceeded")
        self.assertEqual(out["open_count"], 3)

    def test_quota_is_per_user(self) -> None:
        for i in range(3):
            self.submit(f"甲 {i}")
        other = self.submit("乙的一条", user_id="99")
        self.assertTrue(other["ok"], "别人的配额不该被占用")

    def test_missing_identity_rejected(self) -> None:
        out = call(self.plugin, "tool_submit", {"content": "x"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "no_identity")

    def test_disabled_plugin_refuses(self) -> None:
        self.plugin.cfg["enabled"] = False
        out = self.submit("x")
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "disabled")


# ---------------------------------------------------------------------------
# 投递（平台能力）
# ---------------------------------------------------------------------------


class DeliveryTest(TicketCase):
    def test_no_platform_client_reports_missing_action(self) -> None:
        """默认客户端不支持任何动作 —— 投递必须如实报缺，而不是假装成功。"""
        platform_api.reset_client()
        out = self.submit("要投递的")
        self.assertTrue(out["ok"], "记账成功")
        self.assertFalse(out["delivered"])
        self.assertIn("message.send_text", out["delivery_note"])
        self.assertIn("投递失败", out["message"])
        self.assertEqual(len(self.plugin.store.tickets), 1, "投递失败不回滚工单")

    def test_empty_target_reports_config_problem(self) -> None:
        self.plugin.cfg["ticket_group_id"] = ""
        out = self.submit("x")
        self.assertFalse(out["delivered"])
        self.assertIn("ticket_group_id", out["delivery_note"])

    def test_delivers_when_client_supports_action(self) -> None:
        client = plugin_test_support.RecordingClient(supported={"message.send_text"})
        with plugin_test_support.fake_platform(client):
            out = self.submit("能投递")
        self.assertTrue(out["delivered"], out)
        self.assertEqual(client.count("message.send_text"), 1)
        params = client.params_of("message.send_text")[0]
        self.assertEqual(params["chat_id"], "-100999")
        self.assertIn("#1", params["text"])
        self.assertIn("能投递", params["text"])

    def test_client_exception_is_reported_not_raised(self) -> None:
        def boom(**_kw):
            raise RuntimeError("群不存在")

        client = plugin_test_support.RecordingClient(
            supported={"message.send_text"}, results={"message.send_text": boom}
        )
        with plugin_test_support.fake_platform(client):
            out = self.submit("异常路径")
        self.assertTrue(out["ok"])
        self.assertFalse(out["delivered"])
        self.assertIn("群不存在", out["delivery_note"])


# ---------------------------------------------------------------------------
# 我的 / 详情
# ---------------------------------------------------------------------------


class MineTest(TicketCase):
    def test_mine_empty(self) -> None:
        out = call(self.plugin, "tool_mine", {"user_id": "42"})
        self.assertTrue(out["ok"])
        self.assertEqual(out["open_count"], 0)
        self.assertIn("没有未处理", out["message"])

    def test_mine_lists_open_only(self) -> None:
        self.submit("甲")
        self.submit("乙")
        call(self.plugin, "tool_handle", {"ticket_ids": "1", "is_admin": True, "user_name": "管理员"})
        out = call(self.plugin, "tool_mine", {"user_id": "42"})
        self.assertEqual(out["open_count"], 1)
        self.assertEqual(out["closed_count"], 1)
        self.assertEqual([t["id"] for t in out["tickets"]], [2])

    def test_mine_needs_identity(self) -> None:
        out = call(self.plugin, "tool_mine", {})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "no_identity")


class DetailTest(TicketCase):
    def test_owner_can_view(self) -> None:
        tid = self.submit("详情正文")["ticket_id"]
        out = call(self.plugin, "tool_detail", {"ticket_id": tid, "user_id": "42"})
        self.assertTrue(out["ok"])
        self.assertIn("详情正文", out["message"])
        self.assertIn("未处理", out["message"])

    def test_other_user_forbidden(self) -> None:
        tid = self.submit("x")["ticket_id"]
        out = call(self.plugin, "tool_detail", {"ticket_id": tid, "user_id": "99"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "forbidden")

    def test_admin_can_view_any(self) -> None:
        tid = self.submit("x")["ticket_id"]
        out = call(self.plugin, "tool_detail", {"ticket_id": tid, "user_id": "99", "is_admin": True})
        self.assertTrue(out["ok"])

    def test_missing_ticket(self) -> None:
        out = call(self.plugin, "tool_detail", {"ticket_id": 999, "user_id": "42"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "not_found")

    def test_bad_id(self) -> None:
        out = call(self.plugin, "tool_detail", {"ticket_id": "abc", "user_id": "42"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "bad_id")


# ---------------------------------------------------------------------------
# 撤销 / 处理
# ---------------------------------------------------------------------------


class CancelTest(TicketCase):
    def test_cancel_frees_quota(self) -> None:
        for i in range(3):
            self.submit(f"第 {i} 条")
        tid = call(self.plugin, "tool_mine", {"user_id": "42"})["tickets"][0]["id"]
        out = call(self.plugin, "tool_cancel", {"ticket_id": tid, "user_id": "42"})
        self.assertTrue(out["ok"], out)
        after = call(self.plugin, "tool_submit", {"content": "新的", "user_id": "42"})
        self.assertTrue(after["ok"], "撤销后额度要回来")

    def test_cancel_someone_elses_ticket_forbidden(self) -> None:
        tid = self.submit("x")["ticket_id"]
        out = call(self.plugin, "tool_cancel", {"ticket_id": tid, "user_id": "99"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "forbidden")

    def test_cancel_done_ticket_refused(self) -> None:
        tid = self.submit("x")["ticket_id"]
        call(self.plugin, "tool_handle", {"ticket_ids": str(tid), "is_admin": True})
        out = call(self.plugin, "tool_cancel", {"ticket_id": tid, "user_id": "42"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "not_open")
        self.assertIn("已处理", out["message"])

    def test_cancel_twice_refused(self) -> None:
        tid = self.submit("x")["ticket_id"]
        call(self.plugin, "tool_cancel", {"ticket_id": tid, "user_id": "42"})
        again = call(self.plugin, "tool_cancel", {"ticket_id": tid, "user_id": "42"})
        self.assertFalse(again["ok"])
        self.assertEqual(again["reason"], "not_open")


class HandleTest(TicketCase):
    def test_batch_handle(self) -> None:
        for i in range(3):
            self.submit(f"第 {i} 条")
        out = call(
            self.plugin,
            "tool_handle",
            {"ticket_ids": "1 2，3", "is_admin": True, "user_name": "管理员"},
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["handled"], [1, 2, 3])
        self.assertEqual(out["skipped"], [])

    def test_handle_skips_missing_and_closed(self) -> None:
        tid = self.submit("x")["ticket_id"]
        call(self.plugin, "tool_handle", {"ticket_ids": str(tid), "is_admin": True})
        out = call(self.plugin, "tool_handle", {"ticket_ids": f"{tid} 999", "is_admin": True})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "nothing_done")
        self.assertTrue(any("不存在" in s for s in out["skipped"]))
        self.assertTrue(any("已处理" in s for s in out["skipped"]))

    def test_handle_needs_admin(self) -> None:
        self.submit("x")
        out = call(self.plugin, "tool_handle", {"ticket_ids": "1", "is_admin": False})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "forbidden")

    def test_handle_batch_cap(self) -> None:
        out = call(
            self.plugin,
            "tool_handle",
            {"ticket_ids": " ".join(str(i) for i in range(1, 22)), "is_admin": True},
        )
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "too_many")
        self.assertIn(str(tk.BATCH_MAX), out["message"])

    def test_handle_bad_ids(self) -> None:
        out = call(self.plugin, "tool_handle", {"ticket_ids": "无", "is_admin": True})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "bad_id")

    def test_handle_records_operator_and_time(self) -> None:
        tid = self.submit("x")["ticket_id"]
        call(self.plugin, "tool_handle", {"ticket_ids": str(tid), "is_admin": True, "user_name": "老王"})
        ticket = tk.find_ticket(self.plugin.store.tickets, tid)
        self.assertEqual(ticket["status"], tk.STATUS_DONE)
        self.assertEqual(ticket["handled_by"], "老王")
        self.assertTrue(ticket["handled_at"])

    def test_admin_only_can_be_turned_off(self) -> None:
        self.plugin.cfg["manage_admin_only"] = False
        tid = self.submit("x")["ticket_id"]
        out = call(self.plugin, "tool_handle", {"ticket_ids": str(tid), "is_admin": False})
        self.assertTrue(out["ok"])

    def test_receipt_sent_to_submitter_chat(self) -> None:
        tid = self.submit("x")["ticket_id"]
        client = plugin_test_support.RecordingClient(supported={"message.send_text"})
        with plugin_test_support.fake_platform(client):
            call(self.plugin, "tool_handle", {"ticket_ids": str(tid), "is_admin": True})
        targets = [p["chat_id"] for p in client.params_of("message.send_text")]
        self.assertIn("42", targets, "回执要投给提交人会话")
        self.assertIn("-100999", targets, "处理通知要投给工单群")

    def test_receipt_skipped_without_origin_chat(self) -> None:
        """没有 origin_chat_id 的工单（历史数据）不能瞎投到空会话。"""
        self.plugin.store.add(keep_done=200, user_id="42", user_name="张三", content="老工单")
        client = plugin_test_support.RecordingClient(supported={"message.send_text"})
        with plugin_test_support.fake_platform(client):
            out = call(self.plugin, "tool_handle", {"ticket_ids": "1", "is_admin": True})
        self.assertTrue(out["ok"])
        self.assertEqual([r for r in out["receipts"]], [])


# ---------------------------------------------------------------------------
# 列表 / 报告
# ---------------------------------------------------------------------------


class ListTest(TicketCase):
    def test_list_empty(self) -> None:
        out = call(self.plugin, "tool_list", {"is_admin": True})
        self.assertTrue(out["ok"])
        self.assertEqual(out["count"], 0)

    def test_list_limit_and_overflow_hint(self) -> None:
        self.plugin.cfg["list_limit"] = 2
        self.plugin.cfg["max_open_tickets"] = 10
        for i in range(4):
            self.submit(f"第 {i} 条")
        out = call(self.plugin, "tool_list", {"is_admin": True})
        self.assertEqual(out["count"], 4)
        self.assertEqual(out["shown"], 2)
        self.assertIn("还有 2 条", out["message"])

    def test_list_needs_admin(self) -> None:
        out = call(self.plugin, "tool_list", {"is_admin": False})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "forbidden")

    def test_list_excludes_closed(self) -> None:
        tid = self.submit("x")["ticket_id"]
        call(self.plugin, "tool_handle", {"ticket_ids": str(tid), "is_admin": True})
        out = call(self.plugin, "tool_list", {"is_admin": True})
        self.assertEqual(out["count"], 0)


class ReportTest(TicketCase):
    def _seed(self) -> None:
        self.submit("甲的问题")
        self.submit("乙的问题", user_id="99", user_name="李四")
        call(self.plugin, "tool_handle", {"ticket_ids": "1", "is_admin": True})

    def test_report_counts(self) -> None:
        self._seed()
        out = call(self.plugin, "tool_report", {"is_admin": True})
        self.assertTrue(out["ok"])
        self.assertIn("总计 2 条", out["report"])
        self.assertIn("未处理 1", out["report"])
        self.assertIn("已处理 1", out["report"])
        self.assertIn("处理率：100.0%", out["report"])

    def test_report_open_scope(self) -> None:
        self._seed()
        out = call(self.plugin, "tool_report", {"scope": "open", "is_admin": True})
        self.assertEqual(out["scope"], "open")
        self.assertIn("仅未处理", out["report"])
        self.assertIn("总计 1 条", out["report"])

    def test_report_today_scope(self) -> None:
        self._seed()
        out = call(self.plugin, "tool_report", {"scope": "今日", "is_admin": True})
        self.assertEqual(out["scope"], tk.RANGE_TODAY)
        self.assertIn(tk.today_text(), out["report"])

    def test_report_platform_ranking(self) -> None:
        self.submit("a", platform="qq")
        self.submit("b", platform="qq", user_id="7")
        self.submit("c", platform="telegram", user_id="8")
        out = call(self.plugin, "tool_report", {"is_admin": True})
        self.assertIn("qq 2 条", out["report"])
        self.assertIn("telegram 1 条", out["report"])

    def test_report_user_ranking(self) -> None:
        self._seed()
        out = call(self.plugin, "tool_report", {"is_admin": True})
        self.assertIn("提交排行", out["report"])

    def test_report_hides_content_when_configured(self) -> None:
        self.plugin.cfg["report_show_content"] = False
        self.submit("不该出现的正文")
        out = call(self.plugin, "tool_report", {"is_admin": True})
        self.assertNotIn("不该出现的正文", out["report"])
        self.assertIn("#1", out["report"])

    def test_report_bad_scope(self) -> None:
        out = call(self.plugin, "tool_report", {"scope": "上周", "is_admin": True})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "bad_scope")

    def test_report_needs_admin(self) -> None:
        out = call(self.plugin, "tool_report", {"is_admin": False})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "forbidden")

    def test_report_delivers_when_capable(self) -> None:
        self.submit("x")
        client = plugin_test_support.RecordingClient(supported={"message.send_text"})
        with plugin_test_support.fake_platform(client):
            out = call(self.plugin, "tool_report", {"is_admin": True})
        self.assertTrue(out["delivered"], out)
        self.assertIn("工单报告", client.params_of("message.send_text")[0]["text"])


# ---------------------------------------------------------------------------
# 状态 / 持久化 / 注册
# ---------------------------------------------------------------------------


class StatusTest(TicketCase):
    def test_status_reports_missing_delivery(self) -> None:
        platform_api.reset_client()
        out = call(self.plugin, "tool_status")
        self.assertTrue(out["ok"])
        self.assertFalse(out["can_deliver"])
        self.assertTrue(any("平台客户端" in n for n in out["notes"]))

    def test_status_reports_missing_target(self) -> None:
        self.plugin.cfg["ticket_group_id"] = ""
        out = call(self.plugin, "tool_status")
        self.assertTrue(any("ticket_group_id" in n for n in out["notes"]))

    def test_status_counts(self) -> None:
        self.submit("x")
        out = call(self.plugin, "tool_status")
        self.assertEqual(out["total"], 1)
        self.assertEqual(out["open"], 1)
        self.assertEqual(out["next_id"], 2)


class StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ticket-store-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_corrupt_file_degrades_and_backs_up(self) -> None:
        path = self.root / "tickets.json"
        path.write_bytes(b"{not json")
        store = tk.TicketStore(path).load()
        self.assertEqual(store.tickets, [])
        self.assertIn("读不出来", store.load_error)
        self.assertTrue(path.with_suffix(".json.bak").is_file(), "坏文件要留备份")

    def test_missing_file_is_empty_not_error(self) -> None:
        store = tk.TicketStore(self.root / "nope.json").load()
        self.assertEqual(store.tickets, [])
        self.assertEqual(store.load_error, "")

    def test_add_and_reload(self) -> None:
        path = self.root / "tickets.json"
        store = tk.TicketStore(path).load()
        store.add(keep_done=200, user_id="1", user_name="a", content="c")
        again = tk.TicketStore(path).load()
        self.assertEqual(len(again.tickets), 1)
        self.assertEqual(again.next_id, 2)

    def test_mutate_missing_returns_none(self) -> None:
        store = tk.TicketStore(self.root / "t.json").load()
        self.assertIsNone(store.mutate(999, keep_done=200, status="done"))

    def test_archive_applied_on_add(self) -> None:
        store = tk.TicketStore(self.root / "t.json").load()
        for i in range(5):
            t = store.add(keep_done=1, user_id="1", user_name="a", content=f"c{i}")
            store.mutate(t["id"], keep_done=1, status="done")
        # 未处理 0 条 + 已结束只留最新 1 条（id 5）
        self.assertEqual(len(store.tickets), 1)
        self.assertEqual(store.tickets[0]["id"], 5)


class RegistrationTest(unittest.TestCase):
    def test_tools_registered(self) -> None:
        registry = plugin_api.default_registry()
        self.assertIn("ticket", registry.plugins)
        expected = {
            "ticket_submit",
            "ticket_mine",
            "ticket_detail",
            "ticket_cancel",
            "ticket_handle",
            "ticket_list",
            "ticket_report",
            "ticket_status",
        }
        self.assertTrue(expected.issubset(set(registry.tools)), sorted(registry.tools))
        self.assertEqual(registry.plugins["ticket"].capabilities, frozenset({"tools"}))

    def test_every_tool_has_description_and_schema(self) -> None:
        registry = plugin_api.default_registry()
        for name, record in registry.tools.items():
            if record.plugin_id != "ticket":
                continue
            with self.subTest(tool=name):
                self.assertTrue(record.description, "description 会进提示词，不能空")
                self.assertEqual(record.schema.get("type"), "object")


if __name__ == "__main__":
    unittest.main()
