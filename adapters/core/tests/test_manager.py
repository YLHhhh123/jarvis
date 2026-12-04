"""``manager.py``：插件发现 / 配置校验 / 生命周期。

用真实临时目录 + 真实 ``plugin.toml``（不 mock 文件系统），因为
「目录扫描 + 合成包 + 相对导入」这三件事的坑全在真实文件布局上。
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

import pytest

from jarvis_adapter.errors import ConfigError, PluginLoadError, PluginNotFoundError
from jarvis_adapter.manager import (
    PluginInfo,
    PluginManager,
    mask_secrets,
    read_manifest,
    validate_config,
)
from jarvis_adapter.message import IncomingMessage
from jarvis_adapter.plugin import AdapterPlugin

#: 一个「记录调用」的标准插件体。``{class_name}``/``{name}``/``{desc}`` 由
#: :func:`write_plugin` 填充；``{body}`` 是子类可以覆盖的方法。
PLUGIN_TEMPLATE = """\
from jarvis_adapter import AdapterPlugin, OutgoingMessage

class {class_name}(AdapterPlugin):
    name = "{name}"
    version = "1.2.3"
    description = "{desc}"

    def __init__(self) -> None:
        super().__init__()
        self.events: list[str] = []
        self.sent: list[OutgoingMessage] = []

    async def start(self) -> None:
        self.events.append("start")

    async def stop(self) -> None:
        self.events.append("stop")

    async def send(self, msg: OutgoingMessage) -> None:
        self.sent.append(msg)
"""


def write_plugin(
    base: Path,
    dir_name: str,
    *,
    name: str | None = None,
    schema: str = "",
    desc: str = "测试插件",
    extra_files: dict[str, str] | None = None,
    toml_override: str | None = None,
    source: str | None = None,
) -> Path:
    """在 ``base/dir_name`` 造一个插件目录。

    ``source`` 给定时整份替换 ``adapter.py``（用于 start 抛异常、stop 卡住等
    定制行为），此时 toml 的 ``entry`` 仍指向 ``SimpleAdapter``，所以自定义
    源码里的类名必须也叫 ``SimpleAdapter``。
    """
    plugin_name = name or dir_name
    plugin_dir = base / dir_name
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.toml").write_text(
        toml_override
        if toml_override is not None
        else textwrap.dedent(
            f"""\
            name = "{plugin_name}"
            version = "1.2.3"
            description = "{desc}"
            entry = "adapter:SimpleAdapter"
            """
        )
        + (f"\n[config_schema]\n{schema}\n" if schema else ""),
        encoding="utf-8",
    )
    (plugin_dir / "adapter.py").write_text(
        source
        if source is not None
        else PLUGIN_TEMPLATE.format(
            class_name="SimpleAdapter", name=plugin_name, desc=desc
        ),
        encoding="utf-8",
    )
    for fname, content in (extra_files or {}).items():
        path = plugin_dir / fname
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return plugin_dir


def manager_for(tmp_path: Path, **kwargs: Any) -> PluginManager:
    """造一个只管 ``tmp_path`` 下目录插件的管理器。

    默认关掉 entry_points：CI 环境里可能真装了些 ``Jarvis.adapters`` 包，
    会让断言变得不可重复。
    """
    return PluginManager(
        plugin_dirs=kwargs.pop("plugin_dirs", [tmp_path]),
        on_message=kwargs.pop("on_message", None),
        builtin_dir=kwargs.pop("builtin_dir", tmp_path / "__no_builtin__"),
        include_entry_points=kwargs.pop("include_entry_points", False),
        **kwargs,
    )


# --------------------------------------------------------------------------- #
# 发现
# --------------------------------------------------------------------------- #


class TestDiscover:
    def test_discovers_directory_plugin(self, tmp_path: Path) -> None:
        write_plugin(tmp_path, "simple")
        infos = manager_for(tmp_path).discover()

        assert len(infos) == 1
        info = infos[0]
        assert isinstance(info, PluginInfo)
        assert info.name == "simple"
        assert info.version == "1.2.3"
        assert info.description == "测试插件"
        assert info.source == "directory"
        assert issubclass(info.cls, AdapterPlugin)

    def test_missing_name_in_toml_raises(self, tmp_path: Path) -> None:
        """``plugin.toml`` 缺 name：该目录被跳过记 ERROR，且直读 manifest 抛错。"""
        bad = tmp_path / "broken"
        bad.mkdir()
        (bad / "plugin.toml").write_text('version = "1.0.0"\n', encoding="utf-8")
        (bad / "adapter.py").write_text("", encoding="utf-8")

        assert manager_for(tmp_path).discover() == []

        with pytest.raises(PluginLoadError) as exc:
            read_manifest(bad)
        assert "name" in str(exc.value)

    def test_bad_entry_skipped(self, tmp_path: Path) -> None:
        bad = tmp_path / "badentry"
        bad.mkdir()
        (bad / "plugin.toml").write_text(
            'name = "badentry"\nentry = "adapter:Missing"\n', encoding="utf-8"
        )
        (bad / "adapter.py").write_text("x = 1\n", encoding="utf-8")
        assert manager_for(tmp_path).discover() == []

    def test_missing_module_file_skipped(self, tmp_path: Path) -> None:
        d = tmp_path / "nomodule"
        d.mkdir()
        (d / "plugin.toml").write_text(
            'name = "nomodule"\nentry = "adapter:SimpleAdapter"\n', encoding="utf-8"
        )
        assert manager_for(tmp_path).discover() == []

    def test_no_toml_skipped(self, tmp_path: Path) -> None:
        (tmp_path / "notaplugin").mkdir()
        assert manager_for(tmp_path).discover() == []

    def test_import_error_skipped(self, tmp_path: Path) -> None:
        """插件 import 期就抛异常：不能让整个 discover 崩掉。"""
        write_plugin(
            tmp_path,
            "importerr",
            source="raise ImportError('缺少依赖 aiohttp-foo')\n",
        )
        assert manager_for(tmp_path).discover() == []

    def test_name_mismatch_toml_vs_class_skipped(self, tmp_path: Path) -> None:
        """toml 与类属性名字不一致必须跳过——否则配置节永远对不上。"""
        write_plugin(tmp_path, "mismatch", name="mismatch")
        toml = (tmp_path / "mismatch" / "plugin.toml").read_text(encoding="utf-8")
        (tmp_path / "mismatch" / "plugin.toml").write_text(
            toml.replace('name = "mismatch"', 'name = "other"'), encoding="utf-8"
        )
        assert manager_for(tmp_path).discover() == []

    def test_duplicate_names_first_wins(self, tmp_path: Path) -> None:
        """两个目录声明同一个 name：排序后先扫到的那个优先。"""
        dirs = tmp_path / "plugins"
        write_plugin(dirs, "a_dir", name="dup", desc="第一个")
        write_plugin(dirs, "b_dir", name="dup", desc="第二个")

        infos = manager_for(tmp_path, plugin_dirs=[dirs]).discover()
        assert len(infos) == 1
        assert infos[0].description == "第一个"

    def test_builtin_priority_over_directory(self, tmp_path: Path) -> None:
        """内置优先于目录：随手放的目录不该顶掉框架自带实现。"""
        builtin = tmp_path / "builtin"
        write_plugin(builtin, "qq", name="qq", desc="内置的")
        dirs = tmp_path / "plugins"
        write_plugin(dirs, "qq", name="qq", desc="目录的")

        mgr = PluginManager(
            plugin_dirs=[dirs], builtin_dir=builtin, include_entry_points=False
        )
        infos = mgr.discover()
        assert len(infos) == 1
        assert infos[0].source == "builtin"
        assert infos[0].description == "内置的"

    def test_relative_import_inside_plugin(self, tmp_path: Path) -> None:
        """插件里 ``from .helper import X`` 必须能跑（合成包的 __path__ 生效）。"""
        write_plugin(
            tmp_path,
            "relimp",
            extra_files={"helper.py": "VALUE = 42\n"},
            source=textwrap.dedent(
                """\
                from jarvis_adapter import AdapterPlugin, OutgoingMessage
                from .helper import VALUE

                class SimpleAdapter(AdapterPlugin):
                    name = "relimp"

                    async def start(self) -> None:
                        assert VALUE == 42

                    async def stop(self) -> None: ...

                    async def send(self, msg: OutgoingMessage) -> None: ...
                """
            ),
        )
        infos = manager_for(tmp_path).discover()
        assert [i.name for i in infos] == ["relimp"]

    def test_nested_module_entry(self, tmp_path: Path) -> None:
        """``entry = "pkg.adapter:Class"`` 同样要能加载。"""
        plugin_dir = write_plugin(
            tmp_path,
            "nested",
            extra_files={
                "pkg/__init__.py": "",
                "pkg/adapter.py": textwrap.dedent(
                    """\
                    from jarvis_adapter import AdapterPlugin, OutgoingMessage

                    class NestedAdapter(AdapterPlugin):
                        name = "nested"
                        async def start(self) -> None: ...
                        async def stop(self) -> None: ...
                        async def send(self, msg: OutgoingMessage) -> None: ...
                    """
                ),
            },
        )
        (plugin_dir / "plugin.toml").write_text(
            'name = "nested"\nentry = "pkg.adapter:NestedAdapter"\n', encoding="utf-8"
        )
        infos = manager_for(tmp_path).discover()
        assert [i.name for i in infos] == ["nested"]

    def test_reload_picks_up_changed_code(self, tmp_path: Path) -> None:
        """改了插件文件再 discover 必须拿到新代码（模块缓存已清）。"""
        plugin_dir = write_plugin(tmp_path, "evolving")
        mgr = manager_for(tmp_path)
        mgr.discover()
        assert mgr.find("evolving").version == "1.2.3"

        toml = (plugin_dir / "plugin.toml").read_text(encoding="utf-8")
        (plugin_dir / "plugin.toml").write_text(
            toml.replace('version = "1.2.3"', 'version = "2.0.0"'), encoding="utf-8"
        )
        mgr.discover()
        assert mgr.find("evolving").version == "2.0.0"

    def test_missing_plugin_dir_warns_only(self, tmp_path: Path) -> None:
        mgr = manager_for(tmp_path, plugin_dirs=[tmp_path / "nope"])
        assert mgr.discover() == []


# --------------------------------------------------------------------------- #
# 配置校验
# --------------------------------------------------------------------------- #


class TestValidateConfig:
    def test_required_missing_raises(self) -> None:
        schema = {"bot_token": {"type": "string", "required": True}}
        with pytest.raises(ConfigError) as exc:
            validate_config("telegram", {}, schema)
        msg = str(exc.value)
        assert "telegram" in msg  # 说清哪个插件
        assert "bot_token" in msg  # 说清哪个键

    def test_required_empty_string_counts_as_missing(self) -> None:
        with pytest.raises(ConfigError):
            validate_config("x", {"token": ""}, {"token": {"type": "string", "required": True}})

    def test_default_filled(self) -> None:
        schema = {
            "bind": {"type": "string", "default": "0.0.0.0"},
            "port": {"type": "integer", "required": True},
        }
        result = validate_config("webhook", {"port": 9100}, schema)
        assert result["bind"] == "0.0.0.0"
        assert result["port"] == 9100

    def test_no_default_no_key(self) -> None:
        """非必填又没默认：不塞键，插件自己 .get() 兜底。"""
        assert "opt" not in validate_config("x", {}, {"opt": {"type": "string"}})

    def test_integer_coerced_from_string(self) -> None:
        """环境变量只能给字符串，框架负责转换。"""
        result = validate_config("x", {"port": "9100"}, {"port": {"type": "integer"}})
        assert result["port"] == 9100
        assert isinstance(result["port"], int)

    def test_boolean_coerced(self) -> None:
        schema = {"flag": {"type": "boolean"}}
        assert validate_config("x", {"flag": "true"}, schema)["flag"] is True
        assert validate_config("x", {"flag": "0"}, schema)["flag"] is False
        assert validate_config("x", {"flag": True}, schema)["flag"] is True

    def test_bad_type_raises(self) -> None:
        with pytest.raises(ConfigError) as exc:
            validate_config("x", {"port": "abc"}, {"port": {"type": "integer"}})
        assert "port" in str(exc.value)

    def test_bool_rejected_for_integer(self) -> None:
        """``True`` 是 int 的子类，不该被静默当成 1。"""
        with pytest.raises(ConfigError):
            validate_config("x", {"n": True}, {"n": {"type": "integer"}})

    def test_secret_is_string(self) -> None:
        schema = {"token": {"type": "secret", "required": True}}
        assert validate_config("x", {"token": "abc"}, schema)["token"] == "abc"

    def test_unknown_keys_preserved(self) -> None:
        """schema 没声明的键保留：插件可以有「文档没写但自己用」的键。"""
        result = validate_config(
            "x", {"schema_key": "a", "extra": "b"}, {"schema_key": {"type": "string"}}
        )
        assert result["extra"] == "b"

    def test_does_not_mutate_input(self) -> None:
        cfg = {"port": "9100"}
        validate_config("x", cfg, {"port": {"type": "integer"}})
        assert cfg == {"port": "9100"}

    def test_mask_secrets(self) -> None:
        schema = {
            "bot_token": {"type": "secret", "secret": True},
            "port": {"type": "integer"},
        }
        masked = mask_secrets({"bot_token": "abc", "port": 1, "password": "p"}, schema)
        assert masked["bot_token"] == "***"
        assert masked["port"] == 1
        # 兜底：常见敏感键名即使 schema 忘了标也打码
        assert masked["password"] == "***"

    def test_mask_keeps_empty_distinguishable(self) -> None:
        """``***`` 与 ``""`` 要能区分「配了」和「没配」。"""
        assert mask_secrets({"bot_token": ""}, {"bot_token": {"secret": True}})[
            "bot_token"
        ] == ""


# --------------------------------------------------------------------------- #
# 生命周期
# --------------------------------------------------------------------------- #


class TestLifecycle:
    async def test_load_start_stop(self, tmp_path: Path) -> None:
        write_plugin(tmp_path, "simple")
        mgr = manager_for(tmp_path)
        mgr.discover()

        plugin = mgr.load("simple", {})
        assert plugin.is_attached is True
        assert plugin.ctx.plugin_name == "simple"
        assert plugin.events == []

        await mgr.start_all()
        assert plugin.events == ["start"]
        assert mgr.started_names == ["simple"]

        await mgr.stop_all()
        assert plugin.events == ["start", "stop"]
        assert plugin.is_attached is False
        assert mgr.started_names == []

    async def test_start_failure_does_not_block_others(self, tmp_path: Path) -> None:
        """一个插件 start 抛异常 → 记日志跳过，其他照常启动。"""
        write_plugin(tmp_path, "good")
        write_plugin(
            tmp_path,
            "bad",
            source=textwrap.dedent(
                """\
                from jarvis_adapter import AdapterPlugin, OutgoingMessage

                class SimpleAdapter(AdapterPlugin):
                    name = "bad"
                    async def start(self) -> None:
                        raise RuntimeError("端口 6221 被占用")
                    async def stop(self) -> None: ...
                    async def send(self, msg: OutgoingMessage) -> None: ...
                """
            ),
        )
        mgr = manager_for(tmp_path)
        mgr.discover()
        good = mgr.load("good", {})
        bad = mgr.load("bad", {})

        await mgr.start_all()

        assert mgr.started_names == ["good"]
        assert good.is_attached is True
        assert bad.is_attached is False  # 起不来的被 detach，防止半死状态 emit

        await mgr.stop_all()
        assert good.events == ["start", "stop"]

    async def test_stop_timeout_does_not_block(self, tmp_path: Path) -> None:
        """stop 卡死 → 超时告警强制继续，其他插件正常停。"""
        write_plugin(
            tmp_path,
            "stuck",
            source=textwrap.dedent(
                """\
                import asyncio
                from jarvis_adapter import AdapterPlugin, OutgoingMessage

                class SimpleAdapter(AdapterPlugin):
                    name = "stuck"
                    async def start(self) -> None: ...
                    async def stop(self) -> None:
                        await asyncio.sleep(60)
                    async def send(self, msg: OutgoingMessage) -> None: ...
                """
            ),
        )
        write_plugin(tmp_path, "normal")

        mgr = manager_for(tmp_path, stop_timeout=0.05)
        mgr.discover()
        mgr.load("stuck", {})
        normal = mgr.load("normal", {})
        await mgr.start_all()

        await mgr.stop_all()  # 不能挂在这里

        assert normal.events == ["start", "stop"]
        assert mgr.started_names == []

    async def test_stop_exception_does_not_block(self, tmp_path: Path) -> None:
        write_plugin(
            tmp_path,
            "boom",
            source=textwrap.dedent(
                """\
                from jarvis_adapter import AdapterPlugin, OutgoingMessage

                class SimpleAdapter(AdapterPlugin):
                    name = "boom"
                    async def start(self) -> None: ...
                    async def stop(self) -> None:
                        raise RuntimeError("stop 炸了")
                    async def send(self, msg: OutgoingMessage) -> None: ...
                """
            ),
        )
        write_plugin(tmp_path, "normal")

        mgr = manager_for(tmp_path)
        mgr.discover()
        mgr.load("boom", {})
        normal = mgr.load("normal", {})
        await mgr.start_all()
        await mgr.stop_all()

        assert normal.events == ["start", "stop"]
        assert mgr.started_names == []

    async def test_load_unknown_plugin_raises(self, tmp_path: Path) -> None:
        mgr = manager_for(tmp_path)
        mgr.discover()
        with pytest.raises(PluginNotFoundError):
            mgr.load("nope", {})

    async def test_load_validates_config(self, tmp_path: Path) -> None:
        write_plugin(
            tmp_path,
            "needtoken",
            schema='bot_token = { type = "string", required = true, secret = true }',
        )
        mgr = manager_for(tmp_path)
        mgr.discover()
        with pytest.raises(ConfigError) as exc:
            mgr.load("needtoken", {})
        assert "bot_token" in str(exc.value)

        plugin = mgr.load("needtoken", {"bot_token": "x"})
        assert plugin.ctx.config["bot_token"] == "x"

    async def test_config_defaults_in_context(self, tmp_path: Path) -> None:
        write_plugin(
            tmp_path,
            "withdefault",
            schema='bind = { type = "string", default = "0.0.0.0" }\n'
            'port = { type = "integer", required = true }',
        )
        mgr = manager_for(tmp_path)
        mgr.discover()
        plugin = mgr.load("withdefault", {"port": "8080"})
        assert plugin.ctx.config["bind"] == "0.0.0.0"
        assert plugin.ctx.config["port"] == 8080  # 字符串被转成 int

    async def test_double_start_ignored(self, tmp_path: Path) -> None:
        write_plugin(tmp_path, "simple")
        mgr = manager_for(tmp_path)
        mgr.discover()
        plugin = mgr.load("simple", {})
        await mgr.start_all()
        await mgr.start_all()
        assert plugin.events == ["start"]  # 幂等，不重复 start

    async def test_restart_failed(self, tmp_path: Path) -> None:
        """启动失败的插件可以被单独拉回来（运维脚本用）。"""
        write_plugin(
            tmp_path,
            "flaky",
            source=textwrap.dedent(
                """\
                from jarvis_adapter import AdapterPlugin, OutgoingMessage

                ATTEMPTS = 0

                class SimpleAdapter(AdapterPlugin):
                    name = "flaky"
                    async def start(self) -> None:
                        global ATTEMPTS
                        ATTEMPTS += 1
                        if ATTEMPTS == 1:
                            raise RuntimeError("第一次失败")
                    async def stop(self) -> None: ...
                    async def send(self, msg: OutgoingMessage) -> None: ...
                """
            ),
        )
        mgr = manager_for(tmp_path)
        mgr.discover()
        mgr.load("flaky", {})
        await mgr.start_all()
        assert mgr.started_names == []

        await mgr.restart_failed()
        assert mgr.started_names == ["flaky"]


# --------------------------------------------------------------------------- #
# emit 通路
# --------------------------------------------------------------------------- #


class TestEmitWiring:
    async def test_emit_reaches_handler(self, tmp_path: Path) -> None:
        received: list[Any] = []

        async def on_message(msg: Any) -> None:
            received.append(msg)

        write_plugin(tmp_path, "simple")
        mgr = manager_for(tmp_path, on_message=on_message)
        mgr.discover()
        plugin = mgr.load("simple", {})
        await mgr.start_all()

        msg = IncomingMessage(platform="simple", channel_id="c", user_id="u", text="hi")
        await plugin.emit(msg)
        assert received == [msg]


# --------------------------------------------------------------------------- #
# manifest 解析
# --------------------------------------------------------------------------- #


class TestManifest:
    def test_parse_full(self, tmp_path: Path) -> None:
        d = write_plugin(
            tmp_path, "p", schema='token = { type = "secret", required = true }'
        )
        m = read_manifest(d)
        assert m.name == "p"
        assert m.entry_module == "adapter"
        assert m.entry_attr == "SimpleAdapter"
        assert m.schema["token"]["type"] == "secret"

    def test_bad_toml_syntax(self, tmp_path: Path) -> None:
        d = tmp_path / "p"
        d.mkdir()
        (d / "plugin.toml").write_text("this is not toml {{{\n", encoding="utf-8")
        with pytest.raises(PluginLoadError):
            read_manifest(d)

    def test_missing_entry(self, tmp_path: Path) -> None:
        d = tmp_path / "p"
        d.mkdir()
        (d / "plugin.toml").write_text('name = "p"\n', encoding="utf-8")
        with pytest.raises(PluginLoadError) as exc:
            read_manifest(d)
        assert "entry" in str(exc.value)

    def test_entry_without_colon(self, tmp_path: Path) -> None:
        d = tmp_path / "p"
        d.mkdir()
        (d / "plugin.toml").write_text('name = "p"\nentry = "adapter"\n', encoding="utf-8")
        with pytest.raises(PluginLoadError):
            read_manifest(d)

    def test_unknown_schema_type(self, tmp_path: Path) -> None:
        d = tmp_path / "p"
        d.mkdir()
        (d / "plugin.toml").write_text(
            'name = "p"\nentry = "a:B"\n\n[config_schema]\nx = { type = "float" }\n',
            encoding="utf-8",
        )
        with pytest.raises(PluginLoadError) as exc:
            read_manifest(d)
        assert "float" in str(exc.value)

    def test_invalid_name_in_toml(self, tmp_path: Path) -> None:
        d = tmp_path / "p"
        d.mkdir()
        (d / "plugin.toml").write_text(
            'name = "Bad-Name"\nentry = "a:B"\n', encoding="utf-8"
        )
        with pytest.raises(PluginLoadError):
            read_manifest(d)
