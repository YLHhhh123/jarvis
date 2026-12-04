"""配置加载测试：TOML 解析、环境变量覆盖、校验。

不复用真实的 config.toml，全部写临时文件，避免测试之间互相污染。
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from jarvis_qq_adapter.config import (
    DEFAULT_MAX_CONCURRENCY,
    DEFAULT_MAX_REPLY_CHARS,
    DEFAULT_JARVIS_BASE_URL,
    DEFAULT_PORT,
    AppConfig,
    BehaviorConfig,
    LoggingConfig,
    JarvisConfig,
    ServerConfig,
    load_config,
)


def write_toml(tmp_path: Path, content: str) -> Path:
    p = tmp_path / "config.toml"
    p.write_text(textwrap.dedent(content), encoding="utf-8")
    return p


# --------------------------------------------------------------------------- #
# 默认值
# --------------------------------------------------------------------------- #


def test_defaults_when_no_file_and_no_env() -> None:
    cfg = load_config(None, env={})
    assert cfg.server.port == DEFAULT_PORT
    assert cfg.jarvis.base_url == DEFAULT_JARVIS_BASE_URL
    assert cfg.behavior.max_concurrency == DEFAULT_MAX_CONCURRENCY
    assert cfg.behavior.max_reply_chars == DEFAULT_MAX_REPLY_CHARS
    assert cfg.server.access_token == ""


def test_missing_file_falls_back_to_defaults(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "nope.toml", env={})
    assert cfg.server.port == DEFAULT_PORT


def test_dataclass_defaults_are_not_descriptors() -> None:
    """slots=True 会把类属性变成 descriptor —— 这里锁死「实例字段可用」。"""
    s = ServerConfig()
    assert s.port == 6221
    assert isinstance(s.port, int)
    assert AppConfig().jarvis.timeout_seconds == 180.0


# --------------------------------------------------------------------------- #
# TOML 解析
# --------------------------------------------------------------------------- #


def test_full_toml(tmp_path: Path) -> None:
    p = write_toml(
        tmp_path,
        """
        [server]
        bind = "127.0.0.1"
        port = 7000
        path = "/ws"
        access_token = "secret-token"

        [jarvis]
        base_url = "http://10.0.0.5:8787"
        timeout_seconds = 90
        connect_timeout_seconds = 3
        max_retries = 4
        retry_backoff = [0.1, 0.2, 0.4]

        [behavior]
        group_prefix = "!"
        group_respond_all = true
        max_reply_chars = 800
        max_concurrency = 3
        heartbeat_timeout_seconds = 60
        strip_group_prefix = false

        [logging]
        level = "debug"
        file = "/tmp/adapter.log"
        """,
    )
    cfg = load_config(p, env={})

    assert cfg.server.bind == "127.0.0.1"
    assert cfg.server.port == 7000
    assert cfg.server.access_token == "secret-token"
    assert cfg.jarvis.base_url == "http://10.0.0.5:8787"
    assert cfg.jarvis.timeout_seconds == 90.0
    assert cfg.jarvis.connect_timeout_seconds == 3.0
    assert cfg.jarvis.max_retries == 4
    assert cfg.jarvis.retry_backoff == (0.1, 0.2, 0.4)
    assert cfg.behavior.group_prefix == "!"
    assert cfg.behavior.group_respond_all is True
    assert cfg.behavior.max_reply_chars == 800
    assert cfg.behavior.max_concurrency == 3
    assert cfg.behavior.heartbeat_timeout_seconds == 60.0
    assert cfg.behavior.strip_group_prefix is False
    assert cfg.logging.level == "DEBUG"  # 统一大写
    assert cfg.logging.file == "/tmp/adapter.log"


def test_partial_toml_uses_defaults_for_missing_keys(tmp_path: Path) -> None:
    p = write_toml(tmp_path, '[server]\nport = 7001\n')
    cfg = load_config(p, env={})
    assert cfg.server.port == 7001
    assert cfg.server.bind == "0.0.0.0"  # 默认
    assert cfg.jarvis.max_retries == 2


def test_empty_toml(tmp_path: Path) -> None:
    p = write_toml(tmp_path, "")
    cfg = load_config(p, env={})
    assert cfg.server.port == DEFAULT_PORT


def test_trailing_slash_in_base_url_stripped(tmp_path: Path) -> None:
    p = write_toml(tmp_path, '[jarvis]\nbase_url = "http://x:1/"\n')
    assert load_config(p, env={}).jarvis.base_url == "http://x:1"


def test_bad_toml_section_raises(tmp_path: Path) -> None:
    p = write_toml(tmp_path, 'server = "not a table"\n')
    with pytest.raises(ValueError):
        load_config(p, env={})


def test_bad_retry_backoff_type_raises(tmp_path: Path) -> None:
    p = write_toml(tmp_path, '[jarvis]\nretry_backoff = "nope"\n')
    with pytest.raises(ValueError):
        load_config(p, env={})


# --------------------------------------------------------------------------- #
# 环境变量覆盖
# --------------------------------------------------------------------------- #


def test_env_overrides_file(tmp_path: Path) -> None:
    p = write_toml(tmp_path, '[server]\nport = 7000\nbind = "1.1.1.1"\n')
    cfg = load_config(
        p,
        env={
            "ADAPTER_PORT": "7100",
            "ADAPTER_BIND": "0.0.0.0",
            "ADAPTER_ACCESS_TOKEN": "from-env",
        },
    )
    assert cfg.server.port == 7100
    assert cfg.server.bind == "0.0.0.0"
    assert cfg.server.access_token == "from-env"


def test_env_only_no_file() -> None:
    cfg = load_config(
        None,
        env={
            "JARVIS_BASE_URL": "http://env-host:9999",
            "JARVIS_TIMEOUT_SECONDS": "45",
            "JARVIS_MAX_RETRIES": "0",
            "GROUP_PREFIX": "#",
            "GROUP_RESPOND_ALL": "true",
            "MAX_REPLY_CHARS": "500",
            "MAX_CONCURRENCY": "2",
            "LOG_LEVEL": "warning",
        },
    )
    assert cfg.jarvis.base_url == "http://env-host:9999"
    assert cfg.jarvis.timeout_seconds == 45.0
    assert cfg.jarvis.max_retries == 0
    assert cfg.behavior.group_prefix == "#"
    assert cfg.behavior.group_respond_all is True
    assert cfg.behavior.max_reply_chars == 500
    assert cfg.behavior.max_concurrency == 2
    assert cfg.logging.level == "WARNING"


def test_empty_env_value_is_ignored() -> None:
    """systemd 里 ``Environment=X=`` 会给出空串，不能把配置清空。"""
    cfg = load_config(None, env={"ADAPTER_PORT": "", "GROUP_PREFIX": ""})
    assert cfg.server.port == DEFAULT_PORT
    assert cfg.behavior.group_prefix == "/"


@pytest.mark.parametrize(
    "value,expected",
    [
        ("true", True), ("TRUE", True), ("1", True), ("yes", True),
        ("on", True), ("false", False), ("0", False), ("no", False),
        ("off", False),
    ],
)
def test_bool_env_parsing(value: str, expected: bool) -> None:
    cfg = load_config(None, env={"GROUP_RESPOND_ALL": value})
    assert cfg.behavior.group_respond_all is expected


def test_bad_bool_env_raises() -> None:
    with pytest.raises(ValueError):
        load_config(None, env={"GROUP_RESPOND_ALL": "maybe"})


def test_bad_int_env_raises() -> None:
    with pytest.raises(ValueError):
        load_config(None, env={"ADAPTER_PORT": "abc"})


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("port", [0, -1, 70000])
def test_invalid_port_rejected(port: int) -> None:
    with pytest.raises(ValueError):
        ServerConfig(port=port)


def test_path_must_start_with_slash() -> None:
    with pytest.raises(ValueError):
        ServerConfig(path="ws")


def test_zero_concurrency_rejected() -> None:
    with pytest.raises(ValueError):
        BehaviorConfig(max_concurrency=0)


def test_zero_reply_chars_rejected() -> None:
    with pytest.raises(ValueError):
        BehaviorConfig(max_reply_chars=0)


def test_zero_heartbeat_rejected() -> None:
    with pytest.raises(ValueError):
        BehaviorConfig(heartbeat_timeout_seconds=0)


def test_negative_retries_rejected() -> None:
    with pytest.raises(ValueError):
        JarvisConfig(max_retries=-1)


def test_empty_base_url_rejected() -> None:
    with pytest.raises(ValueError):
        JarvisConfig(base_url="")


# --------------------------------------------------------------------------- #
# describe
# --------------------------------------------------------------------------- #


def test_describe_masks_token() -> None:
    cfg = AppConfig(server=ServerConfig(access_token="super-secret"))
    text = cfg.describe()
    assert "token=set" in text
    assert "super-secret" not in text


def test_describe_without_token() -> None:
    assert "token=none" in AppConfig().describe()


def test_config_is_frozen() -> None:
    cfg = AppConfig()
    with pytest.raises(Exception):
        cfg.server = ServerConfig()  # type: ignore[misc]


def test_logging_config_default_file_empty() -> None:
    assert LoggingConfig().file == ""
