"""qqprofile 的单元测试。

四块：

1. **状态表** —— 43 条逐条核对（改名或猜枚举号都会挂），加别名与大小写归一
2. **人格** —— 名字提取、列表渲染、按名查找
3. **头像缓存** —— ``<persona_id>.jpg`` 命名 + 人格名消毒（防目录穿越）
4. **同步决策** —— 「上次同步到的人格」为键，修掉原实现首次同步判不出的问题
5. **工具层** —— 缺能力抛异常；有客户端时参数传对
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
import plugin_api  # noqa: E402
import plugin_test_support as sup  # noqa: E402

qq = sup.load_plugin_module(HERE, alias="qqprofile")


class StatusTableTest(unittest.TestCase):
    """状态表：43 条，枚举号逐条对。"""

    def test_count_is_43(self):
        self.assertEqual(len(qq.STATUS_MAPPING), 43)

    def test_known_values(self):
        cases = {
            "在线": (10, 0),
            "Q我吧": (10, 0),
            "离开": (30, 0),
            "忙碌": (50, 0),
            "请勿打扰": (70, 0),
            "隐身": (40, 0),
            "听歌中": (10, 1028),
            "摸鱼中": (10, 1300),
            "timi中": (10, 1027),
            "睡觉中": (10, 1016),
            "我的电量": (10, 1000),
            "emo中": (10, 1401),
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(qq.STATUS_MAPPING[name], expected)

    def test_all_values_are_int_pairs(self):
        for name, params in qq.STATUS_MAPPING.items():
            with self.subTest(name=name):
                self.assertIsInstance(params, tuple)
                self.assertEqual(len(params), 2)
                self.assertIsInstance(params[0], int)
                self.assertIsInstance(params[1], int)


class ResolveStatusTest(unittest.TestCase):
    def test_exact(self):
        self.assertEqual(qq.resolve_status("摸鱼中"), (10, 1300))

    def test_whitespace_stripped(self):
        self.assertEqual(qq.resolve_status("  摸鱼中  "), (10, 1300))

    def test_internal_whitespace_removed(self):
        self.assertEqual(qq.resolve_status("请勿 打扰"), (70, 0))

    def test_alias(self):
        self.assertEqual(qq.resolve_status("摸鱼"), (10, 1300))
        self.assertEqual(qq.resolve_status("勿扰"), (70, 0))
        self.assertEqual(qq.resolve_status("睡觉"), (10, 1016))

    def test_latin_case_insensitive(self):
        self.assertEqual(qq.resolve_status("EMO中"), (10, 1401))
        self.assertEqual(qq.resolve_status("Timi中"), (10, 1027))

    def test_wrapping_quotes_stripped(self):
        self.assertEqual(qq.resolve_status("「摸鱼中」"), (10, 1300))

    def test_unknown(self):
        for value in ("", "  ", "不存在的状态", None):
            with self.subTest(value=value):
                self.assertIsNone(qq.resolve_status(value))

    def test_status_names_order_preserved(self):
        names = qq.status_names()
        self.assertEqual(names[0], "在线")
        self.assertEqual(names[-1], "我的电量")


class PersonaTest(unittest.TestCase):
    PERSONAS = [
        {"name": "胡桃", "prompt": "你是胡桃"},
        {"name": "钟离", "prompt": "你是钟离"},
        {"name": "", "prompt": "无名"},
        {"prompt": "缺名字"},
        "not-a-mapping",
    ]

    def test_names(self):
        self.assertEqual(qq.persona_names(self.PERSONAS), ["胡桃", "钟离"])

    def test_find(self):
        self.assertEqual(qq.find_persona(self.PERSONAS, "钟离")["prompt"], "你是钟离")
        self.assertIsNone(qq.find_persona(self.PERSONAS, "不存在"))
        self.assertIsNone(qq.find_persona(self.PERSONAS, ""))

    def test_render(self):
        text = qq.format_persona_list(self.PERSONAS)
        self.assertIn("【胡桃】:\n你是胡桃", text)
        self.assertIn("【钟离】:\n你是钟离", text)
        self.assertNotIn("无名", text)

    def test_render_empty(self):
        self.assertEqual(qq.format_persona_list([]), "")
        self.assertEqual(qq.format_persona_list(None), "")


class AvatarPathTest(unittest.TestCase):
    def test_basic(self):
        path = qq.avatar_cache_path(Path("x"), "胡桃")
        self.assertEqual(path.name, "胡桃.jpg")

    def test_slash_disinfected(self):
        """人格名是管理员可编辑的 —— ``../`` 不能写到目录外。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "avatar"
            path = qq.avatar_cache_path(root, "../../etc/passwd")
            self.assertEqual(path.parent, root)
            self.assertNotIn("..", str(path))

    def test_empty_name_falls_back(self):
        self.assertEqual(qq.avatar_cache_path(Path("x"), "").name, "persona.jpg")

    def test_safe_chars_kept(self):
        self.assertEqual(qq.avatar_cache_path(Path("x"), "abc-1_2").name, "abc-1_2.jpg")


class DecideSyncTest(unittest.TestCase):
    def test_first_sync(self):
        plan = qq.decide_sync(persona_id="胡桃", last_synced=None, avatar_file=None)
        self.assertTrue(plan["nickname"])
        self.assertFalse(plan["avatar"])
        self.assertEqual(plan["reason"], "首次同步")

    def test_already_synced(self):
        plan = qq.decide_sync(persona_id="胡桃", last_synced="胡桃", avatar_file=None)
        self.assertFalse(plan["nickname"])
        self.assertFalse(plan["avatar"])
        self.assertEqual(plan["reason"], "已经同步过该人格")

    def test_persona_changed(self):
        plan = qq.decide_sync(persona_id="钟离", last_synced="胡桃", avatar_file=None)
        self.assertTrue(plan["nickname"])
        self.assertEqual(plan["reason"], "人格变更")

    def test_avatar_only_when_file_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            existing = root / "胡桃.jpg"
            existing.write_bytes(b"x")
            plan = qq.decide_sync(
                persona_id="胡桃", last_synced=None, avatar_file=existing
            )
            self.assertTrue(plan["avatar"])
            self.assertEqual(plan["avatar_path"], str(existing))

            ghost = root / "钟离.jpg"
            plan = qq.decide_sync(
                persona_id="钟离", last_synced=None, avatar_file=ghost
            )
            self.assertFalse(plan["avatar"])
            self.assertEqual(plan["avatar_path"], "")

    def test_sync_name_off(self):
        plan = qq.decide_sync(
            persona_id="胡桃", last_synced=None, avatar_file=None, sync_name=False
        )
        self.assertFalse(plan["nickname"])

    def test_empty_persona(self):
        plan = qq.decide_sync(persona_id="  ", last_synced=None)
        self.assertFalse(plan["nickname"])
        self.assertIn("没有目标人格", plan["reason"])


class ImageFromContextTest(unittest.TestCase):
    def test_reply_image_priority(self):
        ctx = {"reply_image_url": "http://a/1.png", "image_url": "http://a/2.png"}
        self.assertEqual(qq.image_from_context(ctx), "http://a/1.png")

    def test_direct_image(self):
        self.assertEqual(qq.image_from_context({"image_url": "http://a/2.png"}), "http://a/2.png")

    def test_list(self):
        self.assertEqual(
            qq.image_from_context({"reply_images": ["", "http://a/3.png"]}), "http://a/3.png"
        )

    def test_none(self):
        self.assertEqual(qq.image_from_context(None), "")
        self.assertEqual(qq.image_from_context({}), "")


class ToolTest(unittest.TestCase):
    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(qq)

    def tearDown(self) -> None:
        platform_api.reset_client()

    def test_tools_registered(self):
        for expected in (
            "qqprofile_status_table",
            "qqprofile_resolve_status",
            "qqprofile_list_personas",
            "qqprofile_set_avatar",
            "qqprofile_set_nickname",
            "qqprofile_set_longnick",
            "qqprofile_set_status",
            "qqprofile_switch_persona",
            "qqprofile_sync_plan",
            "qqprofile_capabilities",
        ):
            self.assertIn(expected, self.shell.tool_names())

    def test_status_table_tool(self):
        result = self.shell.call("qqprofile_status_table")
        self.assertEqual(result["count"], 43)
        self.assertIn("摸鱼中", result["names"])

    def test_resolve_tool(self):
        result = self.shell.call("qqprofile_resolve_status", {"name": "摸鱼"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], 10)
        self.assertEqual(result["ext_status"], 1300)

    def test_resolve_tool_unknown(self):
        result = self.shell.call("qqprofile_resolve_status", {"name": "瞎写"})
        self.assertFalse(result["ok"])
        self.assertIn("暂未支持", result["error"])

    def test_capabilities(self):
        result = self.shell.call("qqprofile_capabilities")
        self.assertEqual(result["status"], "partial")
        self.assertIn("qq.set_qq_avatar", result["missing_actions"])
        self.assertEqual(len(result["complete_parts"]), 4)

    def test_set_status_raises_when_platform_missing(self):
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            self.shell.call("qqprofile_set_status", {"status_name": "摸鱼中"})
        self.assertEqual(ctx.exception.action, "qq.set_online_status")

    def test_set_status_unknown_does_not_call_platform(self):
        """状态名不认识时应该本地就拒绝，不该先去问平台。"""
        result = self.shell.call("qqprofile_set_status", {"status_name": "瞎写"})
        self.assertFalse(result["ok"])

    def test_set_status_with_client(self):
        client = sup.RecordingClient(supported=("qq.set_online_status",))
        with sup.fake_platform(client):
            result = self.shell.call("qqprofile_set_status", {"status_name": "摸鱼中"})
        self.assertTrue(result["ok"])
        self.assertEqual(
            client.params_of("qq.set_online_status"),
            [{"status": 10, "ext_status": 1300}],
        )

    def test_set_nickname(self):
        client = sup.RecordingClient(supported=("qq.set_qq_profile",))
        with sup.fake_platform(client):
            result = self.shell.call("qqprofile_set_nickname", {"nickname": "胡桃"})
        self.assertTrue(result["ok"])
        self.assertEqual(client.params_of("qq.set_qq_profile"), [{"nickname": "胡桃"}])

    def test_set_nickname_empty(self):
        result = self.shell.call("qqprofile_set_nickname", {"nickname": "  "})
        self.assertFalse(result["ok"])
        self.assertIn("昵称", result["error"])

    def test_set_longnick(self):
        client = sup.RecordingClient(supported=("qq.set_self_longnick",))
        with sup.fake_platform(client):
            result = self.shell.call("qqprofile_set_longnick", {"longnick": "今天很好"})
        self.assertTrue(result["ok"])
        self.assertEqual(
            client.params_of("qq.set_self_longnick"), [{"longnick": "今天很好"}]
        )

    def test_set_avatar_from_context(self):
        client = sup.RecordingClient(
            supported=("qq.set_qq_avatar", "session.context"),
            results={"session.context": {"reply_image_url": "http://a/x.png"}},
        )
        with sup.fake_platform(client):
            result = self.shell.call("qqprofile_set_avatar")
        self.assertTrue(result["ok"])
        self.assertEqual(client.params_of("qq.set_qq_avatar"), [{"image": "http://a/x.png"}])

    def test_set_avatar_without_image(self):
        client = sup.RecordingClient(
            supported=("qq.set_qq_avatar", "session.context"),
            results={"session.context": {}},
        )
        with sup.fake_platform(client):
            result = self.shell.call("qqprofile_set_avatar")
        self.assertFalse(result["ok"])
        self.assertIn("引用一张图片", result["error"])
        self.assertEqual(client.count("qq.set_qq_avatar"), 0)

    def test_set_avatar_caches_for_persona(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.shell.instance.avatar_dir = Path(tmp)
            client = sup.RecordingClient(
                supported=("qq.set_qq_avatar", "media.download"),
            )
            with sup.fake_platform(client):
                result = self.shell.call(
                    "qqprofile_set_avatar",
                    {"image": "http://a/x.png", "persona_id": "胡桃"},
                )
            self.assertTrue(result["ok"])
            self.assertTrue(result["cached_avatar"].endswith("胡桃.jpg"))
            self.assertEqual(
                client.params_of("media.download")[0]["url"], "http://a/x.png"
            )

    def test_set_avatar_skips_cache_for_local_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.shell.instance.avatar_dir = Path(tmp)
            client = sup.RecordingClient(supported=("qq.set_qq_avatar",))
            with sup.fake_platform(client):
                result = self.shell.call(
                    "qqprofile_set_avatar",
                    {"image": "/local/x.png", "persona_id": "胡桃"},
                )
            self.assertTrue(result["ok"])
            self.assertEqual(result.get("cached_avatar", ""), "")
            self.assertEqual(client.count("media.download"), 0)

    def test_list_personas(self):
        client = sup.RecordingClient(
            supported=("host.list_personas",),
            results={"host.list_personas": [{"name": "胡桃", "prompt": "你是胡桃"}]},
        )
        with sup.fake_platform(client):
            result = self.shell.call("qqprofile_list_personas")
        self.assertEqual(result["names"], ["胡桃"])
        self.assertIn("你是胡桃", result["rendered"])

    def test_switch_persona_unknown(self):
        client = sup.RecordingClient(
            supported=("host.list_personas",),
            results={"host.list_personas": [{"name": "胡桃"}]},
        )
        with sup.fake_platform(client):
            result = self.shell.call("qqprofile_switch_persona", {"persona_id": "钟离"})
        self.assertFalse(result["ok"])
        self.assertIn("人格不存在", result["error"])

    def test_switch_persona_syncs_nickname(self):
        client = sup.RecordingClient(
            supported=(
                "host.list_personas",
                "qq.set_qq_profile",
                "qq.set_qq_avatar",
            ),
            results={"host.list_personas": [{"name": "胡桃"}]},
        )
        with sup.fake_platform(client):
            result = self.shell.call("qqprofile_switch_persona", {"persona_id": "胡桃"})
        self.assertTrue(result["ok"])
        self.assertIn("昵称 -> 胡桃", result["synced"])
        self.assertEqual(self.shell.instance.last_synced, "胡桃")

    def test_switch_persona_twice_skips_second(self):
        client = sup.RecordingClient(
            supported=("host.list_personas", "qq.set_qq_profile"),
            results={"host.list_personas": [{"name": "胡桃"}]},
        )
        with sup.fake_platform(client):
            self.shell.call("qqprofile_switch_persona", {"persona_id": "胡桃"})
            second = self.shell.call("qqprofile_switch_persona", {"persona_id": "胡桃"})
        self.assertEqual(second["synced"], [])
        self.assertIn("已经同步过", second["skipped"])
        self.assertEqual(client.count("qq.set_qq_profile"), 1)

    def test_switch_persona_pulls_cached_avatar(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "胡桃.jpg").write_bytes(b"x")
            self.shell.instance.avatar_dir = root
            client = sup.RecordingClient(
                supported=("host.list_personas", "qq.set_qq_avatar", "qq.set_qq_profile"),
                results={"host.list_personas": [{"name": "胡桃"}]},
            )
            with sup.fake_platform(client):
                result = self.shell.call(
                    "qqprofile_switch_persona", {"persona_id": "胡桃"}
                )
            self.assertTrue(any("头像" in act for act in result["synced"]))
            self.assertTrue(
                client.params_of("qq.set_qq_avatar")[0]["image"].endswith("胡桃.jpg")
            )

    def test_sync_plan_is_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.shell.instance.avatar_dir = Path(tmp)
            result = self.shell.call("qqprofile_sync_plan", {"persona_id": "胡桃"})
        self.assertTrue(result["ok"])
        self.assertTrue(result["nickname"])
        self.assertFalse(result["avatar"])
        self.assertIsNone(self.shell.instance.last_synced)


class ManifestTest(unittest.TestCase):
    def test_manifest_matches(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(tuple(data["requires_actions"]), qq.REQUIRED_ACTIONS)
        self.assertEqual(data["status"], "partial")
        self.assertEqual(data["version"], qq.VERSION)


if __name__ == "__main__":
    unittest.main()
