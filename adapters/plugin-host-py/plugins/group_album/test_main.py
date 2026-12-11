"""group_album 的单元测试。

本插件**不发任何网络请求**。三类覆盖：

1. 纯函数：NapCat 返回形状的三种兜底解包、相册挑选规则、ref 收集去重；
2. 兜底客户端：默认实现必须在每个方法上明确报「缺哪个 action」；
3. 假客户端：用一个内存实现跑通「列表 → 挑相册 → 逐张上传 → 部分失败」
   的完整业务链 —— 证明**业务是完整的，缺的只是平台实现**。
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

import plugin_api  # noqa: E402


def _load_main():
    name = f"port_{HERE.name}_main"
    spec = importlib.util.spec_from_file_location(name, HERE / "main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with plugin_api.use_registry(plugin_api.Registry()):
        spec.loader.exec_module(module)
    return module


ga = _load_main()


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


def _code_only(source: str) -> str:
    """去掉模块级 docstring，只留可执行代码。

    模块文档**必须**提到原插件那套 NapCat action（否则读者不知道为什么不搬），
    所以「不该出现这些符号」的断言只能针对代码。
    """
    stripped = source.lstrip()
    if not stripped.startswith('"""'):
        return source
    end = stripped.find('"""', 3)
    if end < 0:
        return source
    return stripped[end + 3 :]


class FakeAlbumClient:
    """内存里的相册后端，形状模仿 NapCat 的返回。

    `fail_refs` 里的 ref 解析会抛错，用来验「单张失败不中断」。
    """

    name = "fake-napcat"

    def __init__(self, albums=None, *, fail_refs=(), fail_upload=()) -> None:
        self.albums = (
            albums
            if albums is not None
            else [
                {"album_id": "a1", "album_name": "默认相册"},
                {"album_id": "a2", "album_name": "第二个"},
            ]
        )
        self.fail_refs = set(fail_refs)
        self.fail_upload = set(fail_upload)
        self.uploads: list[tuple] = []
        self.resolved: list[str] = []

    def list_albums(self, group_id: str):
        # 故意包一层 data —— 模拟真 NapCat 的形状，顺便测解包。
        return {"retcode": 0, "data": {"albums": self.albums}}

    def resolve_image(self, ref: str) -> str:
        self.resolved.append(ref)
        if ref in self.fail_refs:
            raise RuntimeError("get_image: file not found")
        return f"/tmp/{ref}"

    def upload(self, group_id, album_id, album_name, files):
        self.uploads.append((group_id, album_id, album_name, tuple(files)))
        if files and files[0] in self.fail_upload:
            raise RuntimeError("retcode=1200")
        return {"retcode": 0}


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------


class ParseAlbumListTest(unittest.TestCase):
    def test_plain_list(self):
        albums = [{"name": "a"}, {"name": "b"}]
        self.assertEqual(ga.parse_album_list(albums), albums)

    def test_data_albums(self):
        payload = {"retcode": 0, "data": {"albums": [{"name": "a"}]}}
        self.assertEqual(ga.parse_album_list(payload), [{"name": "a"}])

    def test_result_album_list(self):
        payload = {"result": {"album_list": [{"name": "a"}]}}
        self.assertEqual(ga.parse_album_list(payload), [{"name": "a"}])

    def test_albumList_camel(self):
        self.assertEqual(ga.parse_album_list({"data": {"albumList": [{"x": 1}]}}), [{"x": 1}])

    def test_list_key(self):
        self.assertEqual(ga.parse_album_list({"data": {"list": [{"x": 1}]}}), [{"x": 1}])

    def test_items_key(self):
        self.assertEqual(ga.parse_album_list({"data": {"items": [{"x": 1}]}}), [{"x": 1}])

    def test_values_fallback(self):
        """一个认得的内层键都没有时，退到 `list(data.values())`。"""
        payload = {"data": {"a": {"name": "one"}, "b": {"name": "two"}}}
        self.assertEqual(ga.parse_album_list(payload), [{"name": "one"}, {"name": "two"}])

    def test_filters_non_dict(self):
        self.assertEqual(ga.parse_album_list([1, "x", {"name": "ok"}]), [{"name": "ok"}])

    def test_garbage_returns_empty(self):
        for payload in (None, "x", 42, {"data": None}):
            with self.subTest(payload=payload):
                self.assertEqual(ga.parse_album_list(payload), [])


class AlbumTupleTest(unittest.TestCase):
    def test_album_id_and_name_fields(self):
        self.assertEqual(ga.album_tuple({"album_id": "1", "album_name": "n"}), ("1", "n"))

    def test_falls_back_to_id_and_name(self):
        self.assertEqual(ga.album_tuple({"id": "2", "name": "m"}), ("2", "m"))

    def test_default_name(self):
        self.assertEqual(ga.album_tuple({}, "给定"), ("", "给定"))

    def test_ultimate_fallback(self):
        self.assertEqual(ga.album_tuple({}), ("", "群相册"))


class PickAlbumTest(unittest.TestCase):
    ALBUMS = [{"album_id": "a1", "album_name": "第一"}, {"album_id": "a2", "album_name": "第二"}]

    def test_exact_name(self):
        self.assertEqual(ga.pick_album(self.ALBUMS, "第二"), ("a2", "第二"))

    def test_missing_name_returns_none(self):
        """明确点名一个不存在的相册 → None（不静默换成第一个）。"""
        self.assertIsNone(ga.pick_album(self.ALBUMS, "不存在"))

    def test_empty_wanted_uses_first(self):
        self.assertEqual(ga.pick_album(self.ALBUMS, ""), ("a1", "第一"))

    def test_default_name_used_when_wanted_empty(self):
        self.assertEqual(ga.pick_album(self.ALBUMS, "", "第二"), ("a2", "第二"))

    def test_default_name_missing_falls_back_to_first(self):
        """默认名找不到时退第一个 —— 与原 `_resolve_album` 一致（只有显式指定才报错）。"""
        self.assertEqual(ga.pick_album(self.ALBUMS, "", "不存在"), ("a1", "第一"))

    def test_no_albums(self):
        self.assertIsNone(ga.pick_album([], "任意"))


class CollectRefsTest(unittest.TestCase):
    def test_strings_dedup_keep_order(self):
        self.assertEqual(ga.collect_refs(["b", "a", "b", "", "  "]), ["b", "a"])

    def test_dict_priority_file_url_path(self):
        items = [
            {"file": "f1", "url": "u1"},
            {"url": "u2", "path": "p2"},
            {"path": "p3"},
        ]
        self.assertEqual(ga.collect_refs(items), ["f1", "u2", "p3"])

    def test_single_string(self):
        self.assertEqual(ga.collect_refs("only"), ["only"])

    def test_single_dict(self):
        self.assertEqual(ga.collect_refs({"file": "x"}), ["x"])

    def test_none_and_empty(self):
        self.assertEqual(ga.collect_refs(None), [])
        self.assertEqual(ga.collect_refs([]), [])

    def test_ignores_non_string_values(self):
        self.assertEqual(ga.collect_refs([{"file": 123}, 42, None]), [])


# ---------------------------------------------------------------------------
# 兜底客户端：必须明确报缺什么
# ---------------------------------------------------------------------------


class UnsupportedClientTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = ga.UnsupportedAlbumClient()

    def test_name(self):
        self.assertEqual(self.client.name, "unsupported")

    def test_reason_names_the_actions(self):
        self.assertIn(ga.ACTION_ALBUM_LIST, self.client.reason)
        self.assertIn(ga.ACTION_ALBUM_UPLOAD, self.client.reason)
        self.assertIn("NapCat", self.client.reason)

    def test_every_method_raises(self):
        for method, args in (
            ("list_albums", ("g",)),
            ("upload", ("g", "a", "n", ["f"])),
            ("resolve_image", ("ref",)),
        ):
            with self.subTest(method=method):
                with self.assertRaises(ga.AlbumUnsupported):
                    getattr(self.client, method)(*args)

    def test_custom_reason_kept(self):
        client = ga.UnsupportedAlbumClient("自定义原因")
        with self.assertRaises(ga.AlbumUnsupported) as ctx:
            client.list_albums("g")
        self.assertEqual(str(ctx.exception), "自定义原因")

    def test_protocol_is_satisfied(self):
        """兜底客户端也要满足协议 —— 否则业务层判断不了「有没有能力」。"""
        self.assertIsInstance(self.client, ga.AlbumClient)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


class UnsupportedToolTest(unittest.TestCase):
    """默认配置下每个工具都要给「不可用 + 原因」，不能假装成功。"""

    def setUp(self) -> None:
        self.plugin = ga.GroupAlbumPlugin(config={})

    def test_list_reports_unsupported(self):
        result = call(self.plugin, "album_list", {"group_id": "123"})
        self.assertFalse(result["ok"])
        self.assertTrue(result["unsupported"])
        self.assertIn("NapCat", result["error"])

    def test_upload_reports_unsupported(self):
        result = call(self.plugin, "album_upload", {"group_id": "123", "image_refs": ["f1"]})
        self.assertFalse(result["ok"])
        self.assertTrue(result["unsupported"])
        self.assertEqual(result["image_count"], 1)

    def test_status_says_incapable(self):
        result = call(self.plugin, "album_status")
        self.assertTrue(result["ok"])
        self.assertFalse(result["capable"])
        self.assertEqual(result["client"], "unsupported")
        self.assertEqual(
            result["missing_actions"], [ga.ACTION_ALBUM_LIST, ga.ACTION_ALBUM_UPLOAD]
        )

    def test_list_requires_group_id(self):
        result = call(self.plugin, "album_list", {"group_id": ""})
        self.assertFalse(result["ok"])
        self.assertIn("group_id", result["error"])

    def test_upload_requires_group_id(self):
        self.assertFalse(call(self.plugin, "album_upload", {"group_id": "", "image_refs": ["a"]})["ok"])

    def test_upload_requires_refs(self):
        result = call(self.plugin, "album_upload", {"group_id": "1", "image_refs": []})
        self.assertFalse(result["ok"])
        self.assertIn("没有可上传的图片", result["error"])


class FakeClientToolTest(unittest.TestCase):
    """接上假客户端后，整条业务链必须通 —— 证明确实只差平台实现。"""

    def make(self, client=None, **kwargs) -> "ga.GroupAlbumPlugin":
        """造插件；`client` 直接注入，其余 kwargs 交给 `FakeAlbumClient`。"""
        return ga.GroupAlbumPlugin(
            config={"group_album": {"default_album_name": ""}},
            client=client if client is not None else FakeAlbumClient(**kwargs),
        )

    def test_status_says_capable(self):
        result = call(self.make(), "album_status")
        self.assertTrue(result["capable"])
        self.assertEqual(result["client"], "fake-napcat")

    def test_list_albums(self):
        result = call(self.make(), "album_list", {"group_id": "123"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["albums"][0], {"album_id": "a1", "album_name": "默认相册"})

    def test_list_empty(self):
        result = call(self.make(albums=[]), "album_list", {"group_id": "123"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["albums"], [])
        self.assertIn("暂无相册", result["note"])

    def test_upload_all_ok(self):
        client = FakeAlbumClient()
        result = call(
            self.make(client=client),
            "album_upload",
            {"group_id": "1", "image_refs": ["f1", "f2"]},
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["uploaded"], 2)
        self.assertFalse(result["partial"])
        self.assertEqual(len(client.uploads), 2, "逐张上传：每张一次调用")
        self.assertEqual(result["album_id"], "a1", "没指定相册名 → 第一本")

    def test_upload_to_named_album(self):
        client = FakeAlbumClient()
        result = call(
            self.make(client=client),
            "album_upload",
            {"group_id": "1", "album_name": "第二个", "image_refs": ["f1"]},
        )
        self.assertEqual(result["album_id"], "a2")
        self.assertEqual(result["album_name"], "第二个")

    def test_upload_missing_named_album_is_error_with_choices(self):
        result = call(
            self.make(),
            "album_upload",
            {"group_id": "1", "album_name": "不存在", "image_refs": ["f1"]},
        )
        self.assertFalse(result["ok"])
        self.assertIn("未找到相册", result["error"])
        self.assertEqual(result["available"], ["默认相册", "第二个"])

    def test_upload_partial_failure(self):
        client = FakeAlbumClient(fail_refs={"bad"})
        result = call(
            self.make(client=client),
            "album_upload",
            {"group_id": "1", "image_refs": ["f1", "bad", "f3"]},
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["uploaded"], 2)
        self.assertTrue(result["partial"])
        self.assertEqual(len(result["failed"]), 1)
        self.assertIn("get_image", result["failed"][0])

    def test_upload_upload_error_counted(self):
        client = FakeAlbumClient(fail_upload={"/tmp/f2"})
        result = call(
            self.make(client=client),
            "album_upload",
            {"group_id": "1", "image_refs": ["f1", "f2"]},
        )
        self.assertEqual(result["uploaded"], 1)
        self.assertIn("retcode=1200", result["failed"][0])

    def test_upload_all_failed_is_not_ok(self):
        client = FakeAlbumClient(fail_refs={"a", "b"})
        result = call(
            self.make(client=client), "album_upload", {"group_id": "1", "image_refs": ["a", "b"]}
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["uploaded"], 0)
        self.assertEqual(len(result["failed"]), 2)

    def test_upload_uses_default_album_name_from_config(self):
        client = FakeAlbumClient()
        plugin = ga.GroupAlbumPlugin(
            config={"group_album": {"default_album_name": "第二个"}}, client=client
        )
        result = call(plugin, "album_upload", {"group_id": "1", "image_refs": ["f1"]})
        self.assertEqual(result["album_id"], "a2")
        self.assertTrue(result["ok"])

    def test_upload_no_albums(self):
        result = call(
            self.make(albums=[]),
            "album_upload",
            {"group_id": "1", "image_refs": ["f1"]},
        )
        self.assertFalse(result["ok"])
        self.assertIn("暂无相册", result["error"])

    def test_upload_dict_refs_supported(self):
        client = FakeAlbumClient()
        result = call(
            self.make(client=client),
            "album_upload",
            {"group_id": "1", "image_refs": [{"file": "f1"}, {"url": "http://x/2.jpg"}]},
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["uploaded"], 2)
        self.assertEqual(client.resolved, ["f1", "http://x/2.jpg"])

    def test_upload_outcome_text_shape(self):
        client = FakeAlbumClient(fail_refs={"bad"})
        result = call(
            self.make(client=client),
            "album_upload",
            {"group_id": "1", "image_refs": ["f1", "bad"]},
        )
        self.assertIn("上传完成：成功 1 张", result["text"])
        self.assertIn("失败 1 张", result["text"])


class UploadOneByOneTest(unittest.TestCase):
    def test_unsupported_propagates(self):
        """客户端整体不支持时报 AlbumUnsupported，而不是记成「一张失败」。"""
        with self.assertRaises(ga.AlbumUnsupported):
            ga.upload_one_by_one(
                ga.UnsupportedAlbumClient(), "g", "a", "n", ["f1"]
            )

    def test_empty_local_path_counted_as_failure(self):
        class _Empty(FakeAlbumClient):
            def resolve_image(self, ref):
                return ""

        outcome = ga.upload_one_by_one(_Empty(), "g", "a", "n", ["f1"])
        self.assertEqual(outcome.ok, 0)
        self.assertIn("解析不出本地路径", outcome.failed[0])


class RegistrationTest(unittest.TestCase):
    def test_tools_registered(self):
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            plugin_api.plugin(
                id=ga.PLUGIN_ID,
                version=ga.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_TOOLS],
            )(ga.GroupAlbumPlugin)
        self.assertEqual(
            sorted(registry.tools), ["album_list", "album_status", "album_upload"]
        )

    def test_protocol_declared(self):
        """协议必须存在且是 runtime_checkable —— 将来接真客户端靠它做 duck typing。"""
        self.assertTrue(getattr(ga.AlbumClient, "_is_runtime_protocol", False))

    def test_no_napcat_calls_in_code(self):
        """插件不该直接发 OneBot action，那是客户端实现的职责。

        只看代码：模块文档必须提到 `call_action` / `event.bot`
        （解释原实现为什么那样写），断言不能连文档一起打。
        """
        source = _code_only((HERE / "main.py").read_text(encoding="utf-8"))
        for banned in ("call_action(", "event.bot", "aiocqhttp"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)


if __name__ == "__main__":
    unittest.main()
