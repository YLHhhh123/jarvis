"""hutao-panel 的单元测试。

六块：

1. 显示宽度 —— 全角 2 / 半角 1、`command_token` 去 `/`
2. 分组与条目 —— 解析、坏项跳过、两种条目写法、列对齐、折行
3. 匹配 —— 精确 / 前缀 / 包含 / 歧义
4. 三种视图 —— 分类目录、详情、完整清单、裁剪
5. 官方通道 —— 隐藏死命令、一行一分类、硬上限、不分页
6. 工具层 —— 渲染、查找、官方可用性检查

本插件是 `complete`：全部用例在没有任何平台客户端的情况下跑通。
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
for candidate in (str(HOST_DIR), str(HERE)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import platform_api  # noqa: E402
import plugin_test_support as sup  # noqa: E402

hp = sup.load_plugin_module(HERE, alias="hutao_panel")


def sections(*pairs: tuple[str, str]) -> list["hp.PanelSection"]:
    return [hp.PanelSection(name=name, entries=entries) for name, entries in pairs]


class DisplayWidthTest(unittest.TestCase):
    def test_ascii(self):
        self.assertEqual(hp.display_width("abc"), 3)

    def test_han(self):
        self.assertEqual(hp.display_width("中文"), 4)

    def test_mixed(self):
        self.assertEqual(hp.display_width("a中"), 3)

    def test_empty(self):
        self.assertEqual(hp.display_width(""), 0)
        self.assertEqual(hp.display_width(None), 0)

    def test_command_token(self):
        self.assertEqual(hp.command_token("/胡桃"), "胡桃")
        self.assertEqual(hp.command_token("  /群相册  "), "群相册")
        self.assertEqual(hp.command_token("无斜杠"), "无斜杠")
        self.assertEqual(hp.command_token(""), "")


class ParseSectionsTest(unittest.TestCase):
    def test_basic(self):
        got = hp.parse_sections([{"name": "A", "entries": "/a  说明"}])
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].name, "A")

    def test_list_entries_joined(self):
        got = hp.parse_sections([{"name": "A", "entries": ["/a", "/b"]}])
        self.assertEqual(got[0].entries, "/a·/b")

    def test_missing_name_or_entries(self):
        for raw in (
            {"entries": "/a"},
            {"name": "A"},
            {"name": "  ", "entries": "/a"},
            {"name": "A", "entries": "   "},
        ):
            with self.subTest(raw=raw):
                self.assertEqual(hp.parse_sections([raw]), [])

    def test_disabled_skipped(self):
        got = hp.parse_sections([{"name": "A", "entries": "/a", "enabled": False}])
        self.assertEqual(got, [])

    def test_non_mapping_skipped(self):
        self.assertEqual(hp.parse_sections([None, "x", 42]), [])

    def test_not_a_list(self):
        for value in (None, "x", {}, 42):
            with self.subTest(value=value):
                self.assertEqual(hp.parse_sections(value), [])

    def test_to_dict(self):
        section = hp.PanelSection(name="A", entries="/a")
        self.assertEqual(
            section.to_dict(), {"name": "A", "entries": "/a", "enabled": True}
        )


class ParseEntriesTest(unittest.TestCase):
    def test_by_line_with_desc(self):
        got = hp.parse_entries("/池子  查看投稿池\n/入库  投稿")
        self.assertEqual(got, [("/池子", "查看投稿池"), ("/入库", "投稿")])

    def test_by_sep_no_desc(self):
        got = hp.parse_entries("/a · /b · /c")
        self.assertEqual(got, [("/a", ""), ("/b", ""), ("/c", "")])

    def test_blank_lines_skipped(self):
        self.assertEqual(hp.parse_entries("/a\n\n\n/b"), [("/a", ""), ("/b", "")])

    def test_multi_space_desc(self):
        self.assertEqual(hp.parse_entries("/a   长  说明"), [("/a", "长  说明")])

    def test_empty(self):
        self.assertEqual(hp.parse_entries(""), [])
        self.assertEqual(hp.parse_entries(None), [])


class RenderEntriesTest(unittest.TestCase):
    def test_with_desc_aligns(self):
        text = hp.render_entries([("/a", "短"), ("/longer", "长")], width=80)
        lines = text.splitlines()
        self.assertEqual(len(lines), 2)
        # 两行的说明列起始位置相同
        self.assertEqual(lines[0].index("短"), lines[1].index("长"))

    def test_no_desc_inline(self):
        text = hp.render_entries([("/a", ""), ("/b", "")], layout="inline", width=80)
        self.assertEqual(len(text.splitlines()), 1)
        self.assertIn("·", text)

    def test_no_desc_lines(self):
        text = hp.render_entries([("/a", ""), ("/b", "")], layout="lines")
        self.assertEqual(text.splitlines(), ["  /a", "  /b"])

    def test_wrap_at_width(self):
        text = hp.render_entries(
            [("/aaaaaaaaaa", ""), ("/bbbbbbbbbb", ""), ("/cccccccccc", "")],
            layout="inline",
            width=20,
        )
        self.assertGreater(len(text.splitlines()), 1)
        for line in text.splitlines():
            self.assertLessEqual(hp.display_width(line), 20)

    def test_empty(self):
        self.assertEqual(hp.render_entries([]), "")

    def test_wrap_tokens_single_long(self):
        lines = hp.wrap_tokens(["/" + "x" * 60], width=20)
        self.assertEqual(len(lines), 1)


class MatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.items = sections(("娱乐互动", "/a"), ("游戏娱乐", "/b"), ("群与内容", "/c"))

    def test_exact(self):
        matched, status = hp.match_sections("娱乐互动", self.items)
        self.assertEqual(status, "ok")
        self.assertEqual(matched[0].name, "娱乐互动")

    def test_prefix_unique(self):
        matched, status = hp.match_sections("群", self.items)
        self.assertEqual(status, "ok")
        self.assertEqual(matched[0].name, "群与内容")

    def test_contains_unique(self):
        matched, status = hp.match_sections("内容", self.items)
        self.assertEqual(status, "ok")

    def test_ambiguous(self):
        matched, status = hp.match_sections("娱乐", self.items)
        # 「娱乐互动」前缀命中；「游戏娱乐」是包含命中 → 前缀优先且唯一
        self.assertEqual(status, "ok")

    def test_truly_ambiguous(self):
        items = sections(("AA1", "/a"), ("AA2", "/b"))
        matched, status = hp.match_sections("AA", items)
        self.assertEqual(status, "ambiguous")
        self.assertEqual(len(matched), 2)

    def test_none(self):
        matched, status = hp.match_sections("不存在", self.items)
        self.assertEqual(status, "none")
        self.assertEqual(matched, [])

    def test_empty_key(self):
        self.assertEqual(hp.match_sections("", self.items)[1], "none")

    def test_case_insensitive(self):
        items = sections(("Help", "/a"))
        self.assertEqual(hp.match_sections("help", items)[1], "ok")


class OptionsTest(unittest.TestCase):
    def test_defaults(self):
        options = hp.PanelOptions.from_config(None)
        self.assertEqual(options.title, hp.DEFAULT_TITLE)
        self.assertEqual(options.wrap_width, 46)
        self.assertEqual(options.official_limit, hp.DEFAULT_OFFICIAL_LIMIT)

    def test_overrides(self):
        options = hp.PanelOptions.from_config(
            {"panel_title": "自定义", "wrap_width": 30, "qq_official_max_chars": 300}
        )
        self.assertEqual(options.title, "自定义")
        self.assertEqual(options.wrap_width, 30)
        self.assertEqual(options.official_limit, 300)

    def test_wrap_width_floor(self):
        options = hp.PanelOptions.from_config({"wrap_width": 1})
        self.assertEqual(options.wrap_width, 20)

    def test_official_limit_clamped(self):
        self.assertEqual(
            hp.PanelOptions.from_config({"qq_official_max_chars": 10}).official_limit, 200
        )
        self.assertEqual(
            hp.PanelOptions.from_config({"qq_official_max_chars": 99999}).official_limit, 1200
        )


class CategoryViewTest(unittest.TestCase):
    def setUp(self) -> None:
        self.options = hp.PanelOptions(title="面板", intro="", footer="尾")
        self.items = sections(("A", "/a  说明"), ("B", "/b"))

    def test_lists_counts(self):
        text = hp.render_category(self.items, self.options)
        self.assertIn("A(1)", text)
        self.assertIn("B(1)", text)
        self.assertIn("共 2 个分类 · 2 条命令", text)

    def test_no_counts_option(self):
        options = hp.PanelOptions(title="面板", intro="", footer="尾", show_counts=False)
        text = hp.render_category(self.items, options)
        self.assertNotIn("A(1)", text)

    def test_hint_when_multiple(self):
        text = hp.render_category(self.items, self.options)
        self.assertIn("/胡桃 全部", text)

    def test_single_section_no_hint(self):
        text = hp.render_category(sections(("A", "/a")), self.options)
        self.assertNotIn("/胡桃 全部", text)

    def test_footer_present(self):
        self.assertIn("尾", hp.render_category(self.items, self.options))


class DetailViewTest(unittest.TestCase):
    def setUp(self) -> None:
        self.options = hp.PanelOptions(title="面板", intro="", footer="尾")

    def test_lists_entries(self):
        text = hp.render_detail(hp.PanelSection(name="A", entries="/a  说明"), self.options)
        self.assertIn("A · 1 条", text)
        self.assertIn("/a", text)
        self.assertIn("说明", text)

    def test_empty_section(self):
        text = hp.render_detail(hp.PanelSection(name="A", entries=""), self.options)
        self.assertIn("A · 0 条", text)


class FullViewTest(unittest.TestCase):
    def setUp(self) -> None:
        self.options = hp.PanelOptions(title="面板", intro="", footer="尾")

    def test_all_sections(self):
        items = sections(("A", "/a"), ("B", "/b"))
        text = hp.render_full(items, self.options)
        self.assertIn("【A】", text)
        self.assertIn("【B】", text)
        self.assertIn("完整清单 · 共 2 个分类", text)

    def test_omission_note(self):
        options = hp.PanelOptions(title="面板", intro="", footer="", max_chars=120)
        items = sections(("A", "/a  " + "x" * 50), ("B", "/b  " + "y" * 50), ("C", "/c"))
        text = hp.render_full(items, options)
        self.assertIn("已省略", text)

    def test_max_chars_respected(self):
        options = hp.PanelOptions(title="面板", intro="", footer="", max_chars=100)
        items = sections(("A", "/a  " + "x" * 100), ("B", "/b"))
        text = hp.render_full(items, options)
        self.assertLessEqual(len(text), 100 + 60)  # 允许 note 的存在


class ClipTest(unittest.TestCase):
    def test_short_passthrough(self):
        self.assertEqual(hp.clip(["a", "b"], "f", 100), "a\n\nb\n\nf")

    def test_zero_max_chars(self):
        self.assertEqual(hp.clip(["a"], "f", 0), "a\n\nf")

    def test_truncates_but_keeps_footer(self):
        text = hp.clip(["a" * 50, "b" * 50, "c" * 50], "尾", 80)
        self.assertIn("尾", text)
        self.assertNotIn("c" * 50, text)

    def test_note_replaces_footer(self):
        text = hp.clip(["a" * 50, "b" * 50], "尾", 80, note="已省略")
        self.assertIn("已省略", text)
        self.assertNotIn("尾", text)

    def test_empty_blocks(self):
        self.assertEqual(hp.clip([], "f", 100), "f")


class HardClipTest(unittest.TestCase):
    def test_short(self):
        self.assertEqual(hp.hard_clip("abc", 10), "abc")

    def test_zero_limit(self):
        self.assertEqual(hp.hard_clip("x" * 100, 0), "x" * 100)

    def test_cuts_at_newline(self):
        text = "a" * 40 + "\n" + "b" * 40
        cut = hp.hard_clip(text, 50)
        self.assertLessEqual(len(cut), 50)
        self.assertTrue(cut.endswith("…"))

    def test_cuts_mid_line_when_no_newline(self):
        cut = hp.hard_clip("x" * 100, 20)
        self.assertLessEqual(len(cut), 20)
        self.assertTrue(cut.endswith("…"))


class OfficialTest(unittest.TestCase):
    def setUp(self) -> None:
        self.options = hp.PanelOptions(title="面板", intro="", footer="尾")
        self.items = sections(
            ("娱乐互动", "/贴表情  贴表情\n/赞我  点赞"),
            ("群与内容", "/群相册  看相册"),
            ("定时转发", "/定时  定时转发"),
        )

    def test_hidden_commands_removed(self):
        visible = dict(hp._visible_official(self.items))
        self.assertNotIn("/贴表情", [cmd for cmd, _ in visible["娱乐互动"]])
        # 整组都隐藏 → 组消失
        self.assertNotIn("群与内容", visible)

    def test_overview_lines(self):
        text = hp.render_official_overview(self.items, self.options)
        self.assertIn("个分类", text)
        self.assertIn("/胡桃", text)

    def test_overview_within_limit(self):
        options = hp.PanelOptions(title="面板", intro="", footer="", official_limit=200)
        text = hp.render_official_overview(self.items, options)
        self.assertLessEqual(len(text), 200)

    def test_overview_degrades_samples(self):
        options = hp.PanelOptions(title="面板", intro="", footer="", official_limit=210)
        text = hp.render_official_overview(self.items, options)
        # 预算紧时样例数会减少，但分类名一定在
        self.assertIn("娱乐互动", text)

    def test_detail_uses_dash_separator(self):
        text = hp.render_official_detail("娱乐互动", self.items, self.options)
        self.assertIn(" —— ", text)
        self.assertNotIn("/贴表情", text)

    def test_detail_for_dead_section(self):
        text = hp.render_official_detail("群与内容", self.items, self.options)
        self.assertIn("没有可用命令", text)

    def test_detail_truncates_by_line(self):
        many = sections(("A", "\n".join(f"/c{i}  说明{i}" for i in range(60))))
        options = hp.PanelOptions(title="面板", intro="", footer="", official_limit=200)
        text = hp.render_official_detail("A", many, options)
        self.assertLessEqual(len(text), 200)
        self.assertIn("未显示", text)

    def test_full_falls_back_to_overview(self):
        many = sections(("A", "\n".join(f"/c{i}  说明{i}" for i in range(60))))
        options = hp.PanelOptions(title="面板", intro="", footer="", official_limit=200)
        text = hp.render_official_full(many, options)
        self.assertLessEqual(len(text), 200)
        self.assertIn("已改为分类总览", text)

    def test_full_when_fits(self):
        small = sections(("A", "/a  短"))
        options = hp.PanelOptions(title="面板", intro="", footer="", official_limit=1000)
        text = hp.render_official_full(small, options)
        self.assertIn("完整清单", text)
        self.assertNotIn("已改为分类总览", text)

    def test_no_pagination(self):
        """官方通道绝不出现「第 N 页」这类分页标记。"""
        many = sections(("A", "\n".join(f"/c{i}  说明{i}" for i in range(80))))
        options = hp.PanelOptions(title="面板", intro="", footer="", official_limit=300)
        for text in (
            hp.render_official_full(many, options),
            hp.render_official_detail("A", many, options),
            hp.render_official_overview(many, options),
        ):
            self.assertNotIn("第 1 页", text)
            self.assertNotIn("/下一页", text)

    def test_official_output_stable_under_space_collapse(self):
        """官方通道的输出折叠连续空格后必须**逐字不变**（不靠空格对齐）。"""
        for text in (
            hp.render_official_overview(self.items, self.options),
            hp.render_official_detail("娱乐互动", self.items, self.options),
            hp.render_official_full(self.items, self.options),
        ):
            self.assertEqual(hp.strip_alignment(text), text)

    def test_empty_panel(self):
        self.assertIn("还没有任何内容", hp.render_official_overview([], self.options))

    def test_all_hidden(self):
        items = sections(("死组", "/群相册  看相册"))
        self.assertIn("都无法使用", hp.render_official_overview(items, self.options))


class RenderPanelTest(unittest.TestCase):
    def setUp(self) -> None:
        self.options = hp.PanelOptions(title="面板", intro="", footer="尾")
        self.items = sections(("A", "/a  说明"), ("B", "/b"))

    def _render(self, arg: str, **over):
        return hp.render_panel(arg, over.pop("items", self.items), self.options, **over)

    def test_help_args(self):
        for arg in ("", "help", "?", "帮助", "菜单", "目录"):
            with self.subTest(arg=arg):
                self.assertIn("共 2 个分类", self._render(arg))

    def test_full_args(self):
        for arg in ("全部", "完整", "清单", "all", "full"):
            with self.subTest(arg=arg):
                self.assertIn("【A】", self._render(arg))

    def test_detail_arg(self):
        text = self._render("A")
        self.assertIn("A · 1 条", text)

    def test_ambiguous_arg(self):
        items = sections(("AA1", "/a"), ("AA2", "/b"))
        text = self._render("AA", items=items)
        self.assertIn("匹配到 2 个分类", text)

    def test_not_found(self):
        self.assertIn("没有找到分类", self._render("zzz"))

    def test_default_view_full(self):
        options = hp.PanelOptions(title="面板", intro="", footer="", default_view="full")
        text = hp.render_panel("", self.items, options)
        self.assertIn("【A】", text)

    def test_empty_panel(self):
        self.assertIn("还没有任何内容", self._render("", items=[]))

    def test_official_mode(self):
        text = hp.render_panel("", self.items, self.options, official=True)
        self.assertIn("个分类", text)

    def test_official_dead_section(self):
        items = sections(("群与内容", "/群相册  看相册"), ("A", "/a"))
        text = hp.render_panel("群与内容", items, self.options, official=True)
        self.assertIn("没有可用命令", text)

    def test_official_not_found(self):
        text = hp.render_panel("zzz", self.items, self.options, official=True)
        self.assertIn("没有找到分类", text)


class StripAlignmentTest(unittest.TestCase):
    def test_collapses_spaces(self):
        self.assertEqual(hp.strip_alignment("a   b\t\tc"), "a b c")

    def test_keeps_newlines(self):
        self.assertEqual(hp.strip_alignment("a\n\nb"), "a\n\nb")


class PluginTest(unittest.TestCase):
    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(hp)
        self.plugin = self.shell.instance

    def tearDown(self) -> None:
        platform_api.reset_client()

    def _items(self) -> list[dict]:
        return [
            {"name": "娱乐互动", "entries": "/贴表情  贴表情\n/赞我  点赞"},
            {"name": "搜索查询", "entries": "/搜消息  搜关键词"},
        ]

    def test_tools_registered(self):
        for expected in (
            "panel_render",
            "panel_sections",
            "panel_find",
            "panel_official_check",
            "panel_capabilities",
        ):
            self.assertIn(expected, self.shell.tool_names())

    def test_render_default(self):
        result = self.shell.call("panel_render", {"sections": self._items()})
        self.assertTrue(result["ok"])
        self.assertEqual(result["sections"], 2)
        self.assertEqual(result["commands"], 3)
        self.assertIn("个分类", result["text"])

    def test_render_with_override_sections(self):
        result = self.shell.call(
            "panel_render", {"arg": "A", "sections": [{"name": "A", "entries": "/a"}]}
        )
        self.assertIn("A · 1 条", result["text"])

    def test_render_official(self):
        result = self.shell.call(
            "panel_render", {"platform": "qq_official", "sections": self._items()}
        )
        self.assertTrue(result["official"])
        self.assertLessEqual(len(result["text"]), self.plugin.official_limit)

    def test_render_uses_config_sections_when_absent(self):
        result = self.shell.call("panel_render", {})
        self.assertGreaterEqual(result["sections"], 1)

    def test_sections_tool(self):
        result = self.shell.call("panel_sections", {"sections": self._items()})
        self.assertEqual(result["count"], 2)
        big = next(s for s in result["sections"] if s["name"] == "娱乐互动")
        self.assertEqual(big["commands"], 2)
        # /贴表情 在官方通道被隐藏
        self.assertEqual(big["official_visible"], 1)

    def test_find_tool(self):
        result = self.shell.call("panel_find", {"query": "赞", "sections": self._items()})
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["hits"][0]["command"], "/赞我")
        self.assertTrue(result["hits"][0]["official_visible"])

    def test_find_marks_hidden(self):
        result = self.shell.call("panel_find", {"query": "贴表情", "sections": self._items()})
        self.assertFalse(result["hits"][0]["official_visible"])

    def test_find_requires_query(self):
        self.assertFalse(self.shell.call("panel_find", {"query": ""})["ok"])

    def test_find_no_hits(self):
        result = self.shell.call("panel_find", {"query": "zzz", "sections": self._items()})
        self.assertEqual(result["count"], 0)

    def test_official_check(self):
        result = self.shell.call("panel_official_check", {"sections": self._items()})
        self.assertTrue(result["ok"])
        self.assertTrue(result["overview_within_limit"])
        # /贴表情 与 /搜消息 都在官方通道的隐藏名单里
        hidden = {item["command"] for item in result["hidden_commands"]}
        self.assertEqual(hidden, {"/贴表情", "/搜消息"})
        self.assertIn("不分页", result["note"])

    def test_capabilities_declares_no_required_actions(self):
        result = self.shell.call("panel_capabilities", {})
        self.assertEqual(result["required_actions"], [])
        self.assertIn("群相册", result["official_hidden_tokens"])

    def test_works_without_platform(self):
        self.assertFalse(platform_api.supports("session.context"))
        self.assertTrue(self.shell.call("panel_render", {})["ok"])

    def test_result_is_json_serializable(self):
        result = self.shell.call("panel_render", {"sections": self._items()})
        json.dumps(result, ensure_ascii=False)


class ManifestTest(unittest.TestCase):
    def test_manifest(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(tuple(data["requires_actions"]), hp.REQUIRED_ACTIONS)
        self.assertEqual(data["status"], "complete")

    def test_toml_sections_parse(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        parsed = hp.parse_sections(data["config"]["sections"])
        self.assertGreaterEqual(len(parsed), 1)
        for section in parsed:
            self.assertTrue(section.parsed())


if __name__ == "__main__":
    unittest.main()
