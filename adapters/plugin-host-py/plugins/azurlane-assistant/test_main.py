"""``azurlane-assistant`` 的测试。

接口用本地假服务（`testing.FakeGameApi`）替身，绝不打外网。

跑法（在 ``adapters/plugin-host-py`` 下）::

    python -m unittest discover -s plugins -p "test_*.py" -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

_PLUGIN_DIR = Path(__file__).resolve().parent
# 宿主根目录：`plugin_test_support` 就在这里，要先能 import 到它。
_HOST_ROOT = _PLUGIN_DIR.parent.parent
if str(_HOST_ROOT) not in sys.path:
    sys.path.insert(0, str(_HOST_ROOT))
_SHARED = _PLUGIN_DIR.parent / "_shared"
for _p in (str(_PLUGIN_DIR), str(_SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# 用唯一模块名加载，避免不同插件的 `main` 在同一个 discover 进程里互相覆盖。
# 裸 `import main as plugin_main` 会让 `sys.modules['main']` 只有一个赢家，
# 全量跑时其余插件全部拿错模块 —— 单独跑绿、一起跑红的那类问题。
import plugin_test_support  # noqa: E402

plugin_main = plugin_test_support.load_plugin_module(_PLUGIN_DIR)
import testing  # noqa: E402


# ---------------------------------------------------------------------------
# 服务器解析
# ---------------------------------------------------------------------------


class ResolveServerTests(unittest.TestCase):
    def test_by_full_name(self) -> None:
        self.assertEqual(
            plugin_main.resolve_server("秋季旅行"), ("官网20服-秋季旅行", "120")
        )

    def test_by_name_fragment(self) -> None:
        self.assertEqual(
            plugin_main.resolve_server("秋季"), ("官网20服-秋季旅行", "120")
        )

    def test_by_numeric_id(self) -> None:
        self.assertEqual(
            plugin_main.resolve_server("120"), ("官网20服-秋季旅行", "120")
        )

    def test_numeric_as_int_does_not_crash(self) -> None:
        """原注释专门点过：配置来源可能是数字，`name.isdigit()` 会 AttributeError。"""
        self.assertEqual(plugin_main.resolve_server(120), ("官网20服-秋季旅行", "120"))

    def test_unknown_numeric_id_is_passed_through(self) -> None:
        """本地表没登记的新服也照传 —— 游戏侧可能先上了。"""
        display, server_id = plugin_main.resolve_server("999")
        self.assertEqual(server_id, "999")
        self.assertIn("ID:", display)

    def test_unknown_name_returns_none(self) -> None:
        self.assertEqual(plugin_main.resolve_server("不存在服"), (None, None))

    def test_none_and_empty(self) -> None:
        self.assertEqual(plugin_main.resolve_server(None), (None, None))
        self.assertEqual(plugin_main.resolve_server("  "), (None, None))

    def test_ios_servers_present(self) -> None:
        self.assertEqual(plugin_main.resolve_server("夏威夷"), ("ios1服-夏威夷", "201"))


# ---------------------------------------------------------------------------
# 截断
# ---------------------------------------------------------------------------


class TruncateTests(unittest.TestCase):
    def test_short_text_untouched(self) -> None:
        self.assertEqual(plugin_main.truncate_bytes("短", 100), "短")

    def test_byte_limit_not_char_limit(self) -> None:
        """中文一个字 3 字节：100 字节只放得下 33 个。"""
        text = "中" * 100
        cut = plugin_main.truncate_bytes(text, 100)
        self.assertLessEqual(len(cut.encode("utf-8")), 100)

    def test_does_not_split_multibyte(self) -> None:
        """不能出现半个汉字（decode 会产出替换符）。"""
        cut = plugin_main.truncate_bytes("中" * 100, 100, "…")
        self.assertNotIn("\ufffd", cut)
        self.assertTrue(cut.endswith("…"))

    def test_suffix_reserved_within_budget(self) -> None:
        cut = plugin_main.truncate_bytes("中" * 100, 120, "\n…（截断）")
        self.assertLessEqual(len(cut.encode("utf-8")), 120)

    def test_line_cap(self) -> None:
        lines = [f"行{i}" for i in range(10)]
        capped = plugin_main.cap_lines(lines, 3)
        self.assertEqual(len(capped), 4)  # 3 行 + 说明
        self.assertIn("还有 7 行", capped[-1])

    def test_line_cap_zero_means_unlimited(self) -> None:
        lines = [f"行{i}" for i in range(5)]
        self.assertEqual(plugin_main.cap_lines(lines, 0), lines)


# ---------------------------------------------------------------------------
# 数据整形
# ---------------------------------------------------------------------------


def full_user_payload() -> dict:
    return {
        "user_info": {
            "nickname": "老王",
            "level": 120,
            "server": "秋季旅行",
            "uid": "123456",
            "guild_name": "咸鱼舰队",
        },
        "statistics": {
            "collection_rate": "98.5%",
            "mainline_progress": "13-4",
            "coins_current": 123456,
            "oil_current": 23456,
            "food_current": 3456,
        },
        "progress_tracking": {
            "commissions": {"in_progress": 2, "completed": 8, "idle": 0},
            "research": {"in_progress": 1, "completed": 3, "idle": 2},
        },
        "combat_overview": {
            "exercise": {"today_remaining": 7},
            "daily_challenges": [
                {"daily_challenge_name": "每日一图", "daily_challenge_remaining_attempts": 1},
                {"daily_challenge_name": "已打完的", "daily_challenge_remaining_attempts": 0},
            ],
        },
    }


class FormatUserTests(unittest.TestCase):
    def test_full_payload(self) -> None:
        text = plugin_main.format_user_detail(full_user_payload())
        self.assertIn("老王", text)
        self.assertIn("Lv.120", text)
        self.assertIn("98.5%", text)
        self.assertIn("咸鱼舰队", text)
        self.assertIn("7/10", text)
        self.assertIn("每日一图", text)
        self.assertNotIn("已打完的", text, "剩余次数为 0 的副本不该进待办")

    def test_no_pending_challenges(self) -> None:
        payload = full_user_payload()
        payload["combat_overview"]["daily_challenges"] = []
        self.assertIn("已全部完成", plugin_main.format_user_detail(payload))

    def test_missing_sections_do_not_crash(self) -> None:
        """接口偶尔少给字段。宁可少显示一行，也别整个查询失败。"""
        text = plugin_main.format_user_detail({})
        self.assertIn("指挥官", text)
        self.assertIn("?", text)

    def test_no_guild_shows_none(self) -> None:
        payload = full_user_payload()
        payload["user_info"]["guild_name"] = ""
        self.assertIn("舰队: 无", plugin_main.format_user_detail(payload))


class FormatBuildTests(unittest.TestCase):
    def test_header_and_rows(self) -> None:
        lines = plugin_main.format_build_records(
            [{"roleName": "企业", "taskName": "重型池"}, {"roleName": "贝尔法斯特", "taskName": "轻型池"}],
            nickname="老王",
            uid="123",
            server="秋季旅行",
            total=99,
        )
        text = "\n".join(lines)
        self.assertIn("老王", text)
        self.assertIn("共99条", text)
        self.assertIn("企业", text)
        self.assertIn("贝尔法斯特", text)

    def test_missing_fields_use_placeholder(self) -> None:
        lines = plugin_main.format_build_records([{}])
        self.assertIn("[?]", "\n".join(lines))


# ---------------------------------------------------------------------------
# 接口客户端
# ---------------------------------------------------------------------------


class ClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = testing.FakeKbServer(with_game=True)
        self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)

    def client(self, **kwargs) -> "plugin_main.AzurlaneClient":
        return plugin_main.AzurlaneClient(host=self.server.base_url, timeout=5.0, **kwargs)

    def test_user_detail_ok(self) -> None:
        self.server.game.seed_user("123", "120", full_user_payload())
        data = self.client().user_detail("123", "120")
        self.assertEqual(data["user_info"]["nickname"], "老王")

    def test_business_error_raises_api_kind(self) -> None:
        """``code != 0`` 是业务错误（角色不存在），不是网络错误。"""
        with self.assertRaises(plugin_main.AzurlaneError) as ctx:
            self.client().user_detail("999", "120")
        self.assertEqual(ctx.exception.kind, "api")
        self.assertIn("未找到该角色", str(ctx.exception))

    def test_network_error_kind(self) -> None:
        client = plugin_main.AzurlaneClient(host="http://127.0.0.1:1", timeout=1.0)
        with self.assertRaises(plugin_main.AzurlaneError) as ctx:
            client.user_detail("1", "120")
        self.assertEqual(ctx.exception.kind, "network")

    def test_cookie_is_sent(self) -> None:
        self.server.game.seed_user("123", "120", full_user_payload())
        client = self.client(cookie="SESSDATA=abc")
        client.user_detail("123", "120")
        self.assertEqual(client.headers["Cookie"], "SESSDATA=abc")

    def test_build_pagination_collects_beyond_one_page(self) -> None:
        """``want=120`` 必须跨 3 页拉（page_size=50）。"""
        records = [{"roleName": f"船{i}", "taskName": "池"} for i in range(200)]
        self.server.game.seed_builds("123", "120", records)
        result = self.client().build_records("123", "120", want=120, page_size=50)
        self.assertEqual(len(result["records"]), 120)
        self.assertEqual(result["total"], 200)
        pages = [call["params"]["page_num"] for call in self.server.game.calls]
        self.assertEqual(pages, ["1", "2", "3"])

    def test_build_stops_when_api_runs_out(self) -> None:
        records = [{"roleName": f"船{i}", "taskName": "池"} for i in range(5)]
        self.server.game.seed_builds("123", "120", records)
        result = self.client().build_records("123", "120", want=100, page_size=50)
        self.assertEqual(len(result["records"]), 5)

    def test_build_first_page_error_raises(self) -> None:
        with self.assertRaises(plugin_main.AzurlaneError):
            self.client().build_records("999", "120", want=10)

    def test_build_respects_hard_max(self) -> None:
        records = [{"roleName": f"船{i}", "taskName": "池"} for i in range(600)]
        self.server.game.seed_builds("123", "120", records)
        result = self.client().build_records("123", "120", want=99999, page_size=50, hard_max=500)
        self.assertEqual(len(result["records"]), 500)


# ---------------------------------------------------------------------------
# 插件入口
# ---------------------------------------------------------------------------


class PluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = testing.FakeKbServer(with_game=True)
        self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)

    def make_plugin(self, **overrides) -> "plugin_main.AzurlaneAssistant":
        plugin = plugin_main.AzurlaneAssistant()
        plugin.cfg.update({"api_host": self.server.base_url})
        plugin.cfg.update(overrides)
        return plugin

    def test_server_tool(self) -> None:
        result = self.make_plugin().tool_server({"name": "秋季"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["server_id"], "120")
        self.assertIn("秋季旅行", result["text"])

    def test_server_tool_unknown(self) -> None:
        result = self.make_plugin().tool_server({"name": "不存在服"})
        self.assertFalse(result["ok"])
        self.assertIn("hint", result, "认不出时要给可用的输入形态")

    def test_user_tool_ok(self) -> None:
        self.server.game.seed_user("123", "120", full_user_payload())
        result = self.make_plugin().tool_user({"role_id": "123", "server": "秋季旅行"})
        self.assertTrue(result["ok"], result)
        self.assertIn("老王", result["text"])

    def test_user_tool_unknown_server(self) -> None:
        result = self.make_plugin().tool_user({"role_id": "123", "server": "瞎写"})
        self.assertFalse(result["ok"])
        self.assertIn("未识别服务器", result["error"])

    def test_user_tool_api_error(self) -> None:
        result = self.make_plugin().tool_user({"role_id": "999", "server": "120"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["kind"], "api")

    def test_user_tool_requires_both_args(self) -> None:
        plugin = self.make_plugin()
        self.assertFalse(plugin.tool_user({"role_id": "123"})["ok"])
        self.assertFalse(plugin.tool_user({"server": "120"})["ok"])

    def test_builds_tool_ok(self) -> None:
        self.server.game.seed_builds(
            "123", "120", [{"roleName": "企业", "taskName": "重型池"}], nickname="老王"
        )
        result = self.make_plugin().tool_builds(
            {"role_id": "123", "server": "120", "count": 5}
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["count"], 1)
        self.assertIn("企业", result["text"])

    def test_builds_empty(self) -> None:
        self.server.game.seed_builds("123", "120", [])
        result = self.make_plugin().tool_builds({"role_id": "123", "server": "120"})
        self.assertTrue(result["ok"])
        self.assertIn("未查到记录", result["text"])

    def test_builds_count_is_clamped(self) -> None:
        self.server.game.seed_builds("123", "120", [{"roleName": "x", "taskName": "y"}])
        plugin = self.make_plugin()
        plugin.tool_builds({"role_id": "123", "server": "120", "count": 99999})
        # 请求进去的 page_size 不该超过 500 的剩余量
        first = self.server.game.calls[-1]["params"]
        self.assertLessEqual(int(first["page_size"]), 500)

    def test_output_is_byte_capped(self) -> None:
        """500 条中文建造记录必须被截到字节预算内 —— 平台会拒超长消息。"""
        records = [{"roleName": "很长的船名" * 3, "taskName": "很长的池名"} for _ in range(500)]
        self.server.game.seed_builds("123", "120", records)
        plugin = self.make_plugin(max_text_bytes=1200, max_lines=200)
        result = plugin.tool_builds({"role_id": "123", "server": "120", "count": 500})
        self.assertTrue(result["ok"])
        self.assertLessEqual(len(result["text"].encode("utf-8")), 1200)
        self.assertTrue(result.get("truncated"))
        self.assertIn("截断", result["text"])

    def test_line_cap_applies_before_byte_cap(self) -> None:
        records = [{"roleName": f"船{i}", "taskName": "池"} for i in range(50)]
        self.server.game.seed_builds("123", "120", records)
        plugin = self.make_plugin(max_lines=10, max_text_bytes=100000)
        result = plugin.tool_builds({"role_id": "123", "server": "120", "count": 50})
        self.assertIn("超出显示上限", result["text"])

    def test_network_down_is_reported(self) -> None:
        plugin = self.make_plugin(api_host="http://127.0.0.1:1")
        result = plugin.tool_user({"role_id": "123", "server": "120"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["kind"], "network")


class DeclarationTests(unittest.TestCase):
    def test_tools_registered(self) -> None:
        import plugin_api

        registry = plugin_api.default_registry()
        self.assertIn("azurlane-assistant", registry.plugins)
        for name in ("azurlane_server", "azurlane_user", "azurlane_builds"):
            self.assertIn(name, registry.tools)


if __name__ == "__main__":
    unittest.main()
