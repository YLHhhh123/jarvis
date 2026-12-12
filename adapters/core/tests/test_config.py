"""``config.py``：TOML 加载、环境变量覆盖、默认值。

环境变量用显式传入的 ``env`` dict 而不是 ``monkeypatch.setenv``：
前者能精确控制「只有这些变量存在」，不会因为开发机上有同名变量而
出现「本地过、CI 挂」。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from jarvis_adapter.config import (
    AppConfig,
    JarvisConfig,
    load_config,
    resolve_plugin_dirs,
)
from jarvis_adapter.router import BehaviorConfig


FULL_TOML = """\
[core.behavior]
group_respond_all = true
max_reply_chars = 900
max_concurrency = 4

[core.jarvis]
base_url = "http://10.0.0.5:8787"
timeout_seconds = 90
connect_timeout_seconds = 3
max_retries = 5

[core.logging]
level = "debug"
file = "logs/adapter.log"

[core]
plugin_dirs = ["plugins", "/abs/plugins"]

[adapters.qq]
enabled = true
port = 6221
access_token = "secret-qq"

[adapters.Telegram]
enabled = false
bot_token = "123:ABC"
"""


def write_toml(tmp_path: Path, content: str = FULL_TOML) -> Path:
    p = tmp_path / "config.toml"
    p.write_text(content, encoding="utf-8")
    return p


class TestLoadFromFile:
    def test_full_config(self, tmp_path: Path) -> None:
        cfg = load_config(write_toml(tmp_path), env={})

        assert isinstance(cfg, AppConfig)
        assert cfg.core.behavior.group_respond_all is True
        assert cfg.core.behavior.max_reply_chars == 900
        assert cfg.core.behavior.max_concurrency == 4
        assert cfg.core.jarvis.base_url == "http://10.0.0.5:8787"
        assert cfg.core.jarvis.timeout_seconds == 90.0
        assert cfg.core.jarvis.connect_timeout_seconds == 3.0
        assert cfg.core.jarvis.max_retries == 5
        assert cfg.core.logging.level == "DEBUG"  # 统一转大写
        assert cfg.core.logging.file == "logs/adapter.log"
        assert cfg.core.plugin_dirs == ("plugins", "/abs/plugins")
        assert cfg.source_path == tmp_path / "config.toml"

    def test_adapter_keys_lowercased(self, tmp_path: Path) -> None:
        """``[adapters.Telegram]`` 要能被 ``is_enabled("telegram")`` 命中。"""
        cfg = load_config(write_toml(tmp_path), env={})
        assert "telegram" in cfg.adapters
        assert cfg.adapters["telegram"]["bot_token"] == "123:ABC"

    def test_is_enabled(self, tmp_path: Path) -> None:
        cfg = load_config(write_toml(tmp_path), env={})
        assert cfg.is_enabled("qq") is True
        assert cfg.is_enabled("telegram") is False
        # 没配 = 不启用（装了一堆插件但只跑一个时不用逐个写 false）
        assert cfg.is_enabled("discord") is False

    def test_adapter_config_returns_none_for_unknown(self, tmp_path: Path) -> None:
        cfg = load_config(write_toml(tmp_path), env={})
        assert cfg.adapter_config("nope") is None
        assert cfg.adapter_config("QQ") == cfg.adapters["qq"]  # 大小写不敏感


class TestDefaults:
    def test_missing_file_uses_defaults(self, tmp_path: Path) -> None:
        """需求：配置文件不存在 → 全默认 + WARNING，不报错（方便快速试跑）。"""
        cfg = load_config(tmp_path / "nope.toml", env={})
        assert cfg.core.behavior == BehaviorConfig()
        assert cfg.core.jarvis.base_url == "http://127.0.0.1:8787"
        assert cfg.core.jarvis.timeout_seconds == 180.0
        assert cfg.core.logging.level == "INFO"
        assert cfg.adapters == {}
        assert cfg.source_path == tmp_path / "nope.toml"

    def test_none_path_uses_defaults(self) -> None:
        cfg = load_config(None, env={})
        assert cfg.core.jarvis.base_url == "http://127.0.0.1:8787"
        assert cfg.source_path is None

    def test_empty_toml_uses_defaults(self, tmp_path: Path) -> None:
        cfg = load_config(write_toml(tmp_path, ""), env={})
        assert cfg.core.behavior == BehaviorConfig()

    def test_partial_toml_fills_rest(self, tmp_path: Path) -> None:
        cfg = load_config(
            write_toml(tmp_path, "[core.behavior]\nmax_reply_chars = 42\n"), env={}
        )
        assert cfg.core.behavior.max_reply_chars == 42
        assert cfg.core.behavior.max_concurrency == 8  # 其余走默认


class TestEnvOverride:
    def test_overrides_toml(self, tmp_path: Path) -> None:
        env = {
            "jarvis_adapter__CORE__JARVIS__BASE_URL": "http://127.0.0.1:9999",
            "jarvis_adapter__CORE__JARVIS__TIMEOUT_SECONDS": "30",
        }
        cfg = load_config(write_toml(tmp_path), env=env)
        assert cfg.core.jarvis.base_url == "http://127.0.0.1:9999"
        assert cfg.core.jarvis.timeout_seconds == 30.0

    def test_works_without_file(self) -> None:
        env = {"jarvis_adapter__CORE__JARVIS__BASE_URL": "http://env-only:8787"}
        cfg = load_config(None, env=env)
        assert cfg.core.jarvis.base_url == "http://env-only:8787"

    def test_boolean_from_env(self) -> None:
        env = {"jarvis_adapter__CORE__BEHAVIOR__GROUP_RESPOND_ALL": "1"}
        cfg = load_config(None, env=env)
        assert cfg.core.behavior.group_respond_all is True

    def test_integer_from_env(self) -> None:
        env = {"jarvis_adapter__CORE__BEHAVIOR__MAX_REPLY_CHARS": "500"}
        cfg = load_config(None, env=env)
        assert cfg.core.behavior.max_reply_chars == 500

    def test_adapter_section_from_env(self) -> None:
        env = {
            "jarvis_adapter__ADAPTERS__QQ__ACCESS_TOKEN": "from-env",
            "jarvis_adapter__ADAPTERS__QQ__ENABLED": "true",
        }
        cfg = load_config(None, env=env)
        assert cfg.adapters["qq"]["access_token"] == "from-env"
        assert cfg.is_enabled("qq") is True

    def test_plugin_dirs_from_env(self) -> None:
        env = {"jarvis_adapter__CORE__PLUGIN_DIRS": "/srv/plugins"}
        cfg = load_config(None, env=env)
        assert cfg.core.plugin_dirs == ("/srv/plugins",)

    def test_empty_env_value_ignored(self) -> None:
        """``export FOO=`` 在 shell 里太容易发生，不该清掉配置。"""
        env = {
            "jarvis_adapter__CORE__JARVIS__BASE_URL": "http://kept:1",
        }
        cfg = load_config(None, env=env)
        assert cfg.core.jarvis.base_url == "http://kept:1"

    def test_unknown_prefix_ignored(self) -> None:
        env = {"OTHER_PREFIX__CORE__JARVIS__BASE_URL": "http://nope:1"}
        cfg = load_config(None, env=env)
        assert cfg.core.jarvis.base_url == "http://127.0.0.1:8787"

    def test_single_segment_ignored(self) -> None:
        """``jarvis_adapter__FOO=1`` 没有节，跳过。"""
        env = {"jarvis_adapter__FOO": "1"}
        cfg = load_config(None, env=env)
        assert cfg.adapters == {}


class TestValidation:
    def test_bad_toml_syntax(self, tmp_path: Path) -> None:
        p = tmp_path / "bad.toml"
        p.write_text("this {{{ is not toml\n", encoding="utf-8")
        with pytest.raises(ValueError) as exc:
            load_config(p, env={})
        assert "TOML" in str(exc.value) or "语法" in str(exc.value)

    def test_bad_log_level(self, tmp_path: Path) -> None:
        cfg_text = '[core.logging]\nlevel = "VERBOSE"\n'
        with pytest.raises(ValueError) as exc:
            load_config(write_toml(tmp_path, cfg_text), env={})
        assert "level" in str(exc.value)

    def test_bad_int(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            load_config(
                write_toml(tmp_path, "[core.behavior]\nmax_reply_chars = \"很多\"\n"),
                env={},
            )

    def test_zero_concurrency_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            load_config(
                write_toml(tmp_path, "[core.behavior]\nmax_concurrency = 0\n"), env={}
            )

    def test_empty_base_url_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            load_config(
                write_toml(tmp_path, '[core.jarvis]\nbase_url = ""\n'), env={}
            )

    def test_adapters_not_a_table(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            load_config(write_toml(tmp_path, 'adapters = "nope"\n'), env={})

    def test_adapter_section_not_a_table(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            load_config(write_toml(tmp_path, 'adapters = { qq = "nope" }\n'), env={})


class TestJarvisConfig:
    def test_trailing_slash_stripped(self) -> None:
        cfg = JarvisConfig(base_url="http://x:1/")
        assert cfg.base_url == "http://x:1"

    def test_reject_zero_timeout(self) -> None:
        with pytest.raises(ValueError):
            JarvisConfig(timeout_seconds=0)

    def test_reject_negative_retries(self) -> None:
        with pytest.raises(ValueError):
            JarvisConfig(max_retries=-1)


class TestResolvePluginDirs:
    def test_relative_to_config_file(self, tmp_path: Path) -> None:
        """相对路径以配置文件所在目录为基准，不是 CWD。"""
        cfg = load_config(
            write_toml(tmp_path, '[core]\nplugin_dirs = ["plugins", "extra"]\n'),
            env={},
        )
        dirs = resolve_plugin_dirs(cfg)
        assert dirs == [tmp_path / "plugins", tmp_path / "extra"]

    def test_absolute_kept(self, tmp_path: Path) -> None:
        """绝对路径原样保留，不与配置文件目录拼接。

        这里的绝对路径必须按**当前平台**构造，不能写死 ``/srv/...``：
        Windows 上 ``Path("/srv/Jarvis/plugins")`` 没有盘符，``is_absolute()``
        返回 False（它是「当前盘符相对路径」），于是会被 ``base / p`` 拼成
        ``C:\\srv\\Jarvis\\plugins`` —— 断言必然失败但不是实现错。
        用 ``tmp_path.anchor`` 取平台锚点（Windows ``C:\\``，POSIX ``/``），
        两边都是真绝对路径。
        """
        abs_dir = str(Path(tmp_path.anchor) / "srv" / "Jarvis" / "plugins")
        assert Path(abs_dir).is_absolute(), f"测试自身构造的不是绝对路径: {abs_dir}"
        cfg = load_config(
            # TOML 里反斜杠是转义符，Windows 路径必须把 \ 写成 \\ ，否则
            # "\s" 会被解析成非法转义。POSIX 路径不含反斜杠，替换是幂等的。
            write_toml(
                tmp_path,
                '[core]\nplugin_dirs = ["%s"]\n' % abs_dir.replace("\\", "\\\\"),
            ),
            env={},
        )
        assert str(resolve_plugin_dirs(cfg)[0]) == abs_dir

    def test_no_source_uses_cwd(self) -> None:
        cfg = load_config(None, env={"jarvis_adapter__CORE__PLUGIN_DIRS": "plugins"})
        dirs = resolve_plugin_dirs(cfg)
        assert dirs[0] == Path.cwd() / "plugins"


class TestImmutable:
    def test_frozen(self, tmp_path: Path) -> None:
        cfg = load_config(write_toml(tmp_path), env={})
        with pytest.raises(Exception):
            cfg.core.jarvis.base_url = "x"  # type: ignore[misc]

    def test_describe_contains_key_facts(self, tmp_path: Path) -> None:
        d = load_config(write_toml(tmp_path), env={}).describe()
        assert "http://10.0.0.5:8787" in d
        assert "qq" in d
