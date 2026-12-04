"""配置加载：TOML 文件 + 环境变量覆盖。

设计取舍
--------
1. 用 ``frozen dataclass`` 承载配置：加载完即不可变。运行期改配置是最常见的
   事故来源（改了一半、热加载到一半），这里直接不给这个口子。
2. 优先级 **环境变量 > TOML 文件 > 内置默认值**。容器 / systemd 场景里改
   环境变量比重写配置文件省事，而且不会把 access_token 落到磁盘上。
3. TOML 解析优先用标准库 ``tomllib``（Python 3.11+），3.10 及以下回退 ``tomli``。
   目标是 3.11+，回退分支只是为了不让老环境直接崩。
4. 所有数值都做一次范围校验。配置写错（比如 port=0、max_concurrency=0）
   应该在启动时报错，而不是在第一条消息进来时才暴露。

注意 ``slots=True`` 的副作用
---------------------------
加了 ``slots=True`` 以后，**类属性会被替换成 member descriptor**，
``ServerConfig.port`` 取到的不再是 ``6221`` 而是一个 descriptor 对象。
因此所有默认值必须放在模块级常量里，不能在 ``load_config`` 里用
``ServerConfig.port`` 去取默认值——那会得到 descriptor 并在比较时抛
``TypeError``。这条是踩过的坑，写在这里防止以后再犯。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

try:  # Python 3.11+ 的标准库
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - 3.11 以下才有意义
    import tomli as tomllib  # type: ignore[no-redef]


# --------------------------------------------------------------------------- #
# 默认值（模块级常量：见上面关于 slots 的说明）
# --------------------------------------------------------------------------- #

DEFAULT_BIND = "0.0.0.0"
DEFAULT_PORT = 6221
DEFAULT_PATH = "/ws"
DEFAULT_ACCESS_TOKEN = ""

DEFAULT_JARVIS_BASE_URL = "http://127.0.0.1:8787"
DEFAULT_TIMEOUT_SECONDS = 180.0
DEFAULT_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_RETRY_BACKOFF: tuple[float, ...] = (0.5, 1.0)

DEFAULT_GROUP_PREFIX = "/"
DEFAULT_GROUP_RESPOND_ALL = False
DEFAULT_MAX_REPLY_CHARS = 1500
DEFAULT_MAX_CONCURRENCY = 8
DEFAULT_HEARTBEAT_TIMEOUT_SECONDS = 300.0
DEFAULT_STRIP_GROUP_PREFIX = True

DEFAULT_LOG_LEVEL = "INFO"
DEFAULT_LOG_FILE = ""


# --------------------------------------------------------------------------- #
# 配置节
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ServerConfig:
    """WebSocket 服务端配置（反向 WS，等 NapCat 连进来）。"""

    bind: str = DEFAULT_BIND
    port: int = DEFAULT_PORT
    path: str = DEFAULT_PATH
    access_token: str = DEFAULT_ACCESS_TOKEN

    def __post_init__(self) -> None:
        if not (1 <= self.port <= 65535):
            raise ValueError(f"server.port 超出范围: {self.port}")
        if not self.path.startswith("/"):
            raise ValueError(f"server.path 必须以 / 开头: {self.path!r}")


@dataclass(frozen=True, slots=True)
class JarvisConfig:
    """Jarvis HTTP 客户端配置。"""

    base_url: str = DEFAULT_JARVIS_BASE_URL
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS
    max_retries: int = DEFAULT_MAX_RETRIES
    # 指数退避序列，长度应与 max_retries 对齐；不够长时复用最后一个值
    retry_backoff: tuple[float, ...] = DEFAULT_RETRY_BACKOFF

    def __post_init__(self) -> None:
        if not self.base_url:
            raise ValueError("Jarvis.base_url 不能为空")
        # 在这里统一去掉尾斜杠，而不是只在 load_config 里做：手写
        # ``JarvisConfig(base_url="http://x/")`` 同样要生成合法的 URL，
        # 否则会拼出 ``http://x//v1/chat``（有的框架会 404）。
        if self.base_url.endswith("/"):
            object.__setattr__(self, "base_url", self.base_url.rstrip("/"))
        if self.timeout_seconds <= 0:
            raise ValueError("Jarvis.timeout_seconds 必须为正数")
        if self.connect_timeout_seconds <= 0:
            raise ValueError("Jarvis.connect_timeout_seconds 必须为正数")
        if self.max_retries < 0:
            raise ValueError("Jarvis.max_retries 不能为负")

    def backoff_for(self, attempt: int) -> float:
        """第 ``attempt`` 次重试前应该等多久（attempt 从 0 开始）。"""
        if not self.retry_backoff:
            return 0.0
        idx = min(attempt, len(self.retry_backoff) - 1)
        return self.retry_backoff[idx]


@dataclass(frozen=True, slots=True)
class BehaviorConfig:
    """行为策略。这些开关直接决定「bot 会不会在你群里刷屏」。"""

    group_prefix: str = DEFAULT_GROUP_PREFIX
    group_respond_all: bool = DEFAULT_GROUP_RESPOND_ALL
    max_reply_chars: int = DEFAULT_MAX_REPLY_CHARS
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    # 多久收不到任何事件就认为连接假死（秒）。NapCat 心跳 30s，5 分钟足够宽容。
    heartbeat_timeout_seconds: float = DEFAULT_HEARTBEAT_TIMEOUT_SECONDS
    # 命中群前缀时是否把前缀从正文里去掉再发给 Jarvis
    strip_group_prefix: bool = DEFAULT_STRIP_GROUP_PREFIX

    def __post_init__(self) -> None:
        if self.max_reply_chars < 1:
            raise ValueError("behavior.max_reply_chars 至少为 1")
        if self.max_concurrency < 1:
            raise ValueError("behavior.max_concurrency 至少为 1")
        if self.heartbeat_timeout_seconds <= 0:
            raise ValueError("behavior.heartbeat_timeout_seconds 必须为正数")


@dataclass(frozen=True, slots=True)
class LoggingConfig:
    """日志配置。``file`` 为空表示只输出到 stdout。"""

    level: str = DEFAULT_LOG_LEVEL
    file: str = DEFAULT_LOG_FILE


@dataclass(frozen=True, slots=True)
class AppConfig:
    """整份配置。"""

    server: ServerConfig = ServerConfig()
    jarvis: JarvisConfig = JarvisConfig()
    behavior: BehaviorConfig = BehaviorConfig()
    logging: LoggingConfig = LoggingConfig()

    def describe(self) -> str:
        """打日志用的一行摘要。token 只报是否设置，不打印内容。"""
        return (
            f"bind={self.server.bind}:{self.server.port}{self.server.path} "
            f"token={'set' if self.server.access_token else 'none'} "
            f"jarvis={self.jarvis.base_url} "
            f"group_prefix={self.behavior.group_prefix!r} "
            f"respond_all={self.behavior.group_respond_all} "
            f"concurrency={self.behavior.max_concurrency}"
        )


# --------------------------------------------------------------------------- #
# 类型转换
# --------------------------------------------------------------------------- #


def _as_str(value: Any, default: str) -> str:
    if value is None:
        return default
    return str(value)


def _as_int(value: Any, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"无法解析为整数: {value!r}") from exc


def _as_float(value: Any, default: float) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"无法解析为浮点数: {value!r}") from exc


def _as_bool(value: Any, default: bool) -> bool:
    """TOML 给 bool，环境变量给字符串，两种都要认。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "y"}:
        return True
    if text in {"0", "false", "no", "off", "n", ""}:
        return False
    raise ValueError(f"无法解析为布尔值: {value!r}")


def _section(raw: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = raw.get(name)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"配置节 [{name}] 必须是一个表(table)")
    return value


# 环境变量名 -> (配置节, 字段)
_ENV_MAP: dict[str, tuple[str, str]] = {
    "ADAPTER_BIND": ("server", "bind"),
    "ADAPTER_PORT": ("server", "port"),
    "ADAPTER_PATH": ("server", "path"),
    "ADAPTER_ACCESS_TOKEN": ("server", "access_token"),
    "JARVIS_BASE_URL": ("jarvis", "base_url"),
    "JARVIS_TIMEOUT_SECONDS": ("jarvis", "timeout_seconds"),
    "JARVIS_CONNECT_TIMEOUT_SECONDS": ("jarvis", "connect_timeout_seconds"),
    "JARVIS_MAX_RETRIES": ("jarvis", "max_retries"),
    "GROUP_PREFIX": ("behavior", "group_prefix"),
    "GROUP_RESPOND_ALL": ("behavior", "group_respond_all"),
    "MAX_REPLY_CHARS": ("behavior", "max_reply_chars"),
    "MAX_CONCURRENCY": ("behavior", "max_concurrency"),
    "HEARTBEAT_TIMEOUT_SECONDS": ("behavior", "heartbeat_timeout_seconds"),
    "STRIP_GROUP_PREFIX": ("behavior", "strip_group_prefix"),
    "LOG_LEVEL": ("logging", "level"),
    "LOG_FILE": ("logging", "file"),
}


def load_config(
    path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> AppConfig:
    """从 ``path`` 读取 TOML，再用环境变量覆盖，返回不可变配置对象。

    ``path`` 为 ``None`` 或文件不存在时，只用默认值 + 环境变量。
    显式指定了路径却不存在，也不算错误——部署时可能只靠环境变量。
    """
    env = os.environ if env is None else env
    raw: dict[str, Any] = {}

    if path is not None:
        p = Path(path)
        if p.is_file():
            with p.open("rb") as fh:
                raw = tomllib.load(fh)
        # 文件不存在：静默走默认值，由 describe() 在日志里体现最终生效值

    server_raw = dict(_section(raw, "server"))
    jarvis_raw = dict(_section(raw, "jarvis"))
    behavior_raw = dict(_section(raw, "behavior"))
    logging_raw = dict(_section(raw, "logging"))

    # 环境变量覆盖
    buckets = {
        "server": server_raw,
        "jarvis": jarvis_raw,
        "behavior": behavior_raw,
        "logging": logging_raw,
    }
    for env_key, (section, field_name) in _ENV_MAP.items():
        if env_key in env and env[env_key] != "":
            buckets[section][field_name] = env[env_key]

    # retry_backoff 支持 TOML 数组
    backoff_raw = jarvis_raw.pop("retry_backoff", None)
    if backoff_raw is None:
        backoff = DEFAULT_RETRY_BACKOFF
    else:
        if not isinstance(backoff_raw, (list, tuple)):
            raise ValueError("Jarvis.retry_backoff 必须是数组")
        backoff = tuple(float(x) for x in backoff_raw)

    server = ServerConfig(
        bind=_as_str(server_raw.get("bind"), DEFAULT_BIND),
        port=_as_int(server_raw.get("port"), DEFAULT_PORT),
        path=_as_str(server_raw.get("path"), DEFAULT_PATH),
        access_token=_as_str(
            server_raw.get("access_token"), DEFAULT_ACCESS_TOKEN
        ),
    )
    Jarvis = JarvisConfig(
        base_url=_as_str(jarvis_raw.get("base_url"), DEFAULT_JARVIS_BASE_URL),
        timeout_seconds=_as_float(
            jarvis_raw.get("timeout_seconds"), DEFAULT_TIMEOUT_SECONDS
        ),
        connect_timeout_seconds=_as_float(
            jarvis_raw.get("connect_timeout_seconds"),
            DEFAULT_CONNECT_TIMEOUT_SECONDS,
        ),
        max_retries=_as_int(jarvis_raw.get("max_retries"), DEFAULT_MAX_RETRIES),
        retry_backoff=backoff,
    )
    behavior = BehaviorConfig(
        group_prefix=_as_str(
            behavior_raw.get("group_prefix"), DEFAULT_GROUP_PREFIX
        ),
        group_respond_all=_as_bool(
            behavior_raw.get("group_respond_all"), DEFAULT_GROUP_RESPOND_ALL
        ),
        max_reply_chars=_as_int(
            behavior_raw.get("max_reply_chars"), DEFAULT_MAX_REPLY_CHARS
        ),
        max_concurrency=_as_int(
            behavior_raw.get("max_concurrency"), DEFAULT_MAX_CONCURRENCY
        ),
        heartbeat_timeout_seconds=_as_float(
            behavior_raw.get("heartbeat_timeout_seconds"),
            DEFAULT_HEARTBEAT_TIMEOUT_SECONDS,
        ),
        strip_group_prefix=_as_bool(
            behavior_raw.get("strip_group_prefix"), DEFAULT_STRIP_GROUP_PREFIX
        ),
    )
    logging_cfg = LoggingConfig(
        level=_as_str(logging_raw.get("level"), DEFAULT_LOG_LEVEL).upper(),
        file=_as_str(logging_raw.get("file"), DEFAULT_LOG_FILE),
    )

    return AppConfig(
        server=server, jarvis=Jarvis, behavior=behavior, logging=logging_cfg
    )
