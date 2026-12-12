"""配置加载：TOML 文件 + 环境变量覆盖 + 结构校验。

层次::

    AppConfig
    ├─ core: CoreConfig
    │   ├─ behavior: BehaviorConfig   (group_respond_all / max_reply_chars / ...)
    │   ├─ Jarvis:    JarvisConfig      (transport / base_url / command / timeout ...)
    │   ├─ logging:  LoggingConfig    (level / file)
    │   └─ plugin_dirs: list[str]     (目录插件的扫描路径)
    └─ adapters: dict[str, dict]      (键 = 插件名)

设计取舍
--------
**1. 优先级：环境变量 > TOML > 内置默认值**

容器/systemd 场景里改环境变量比重写配置文件省事，而且 token 不必落盘。
环境变量的分隔规则是「双下划线走层级，单下划线留在字段名里」::

    jarvis_adapter__CORE__JARVIS__BASE_URL=http://10.0.0.5:8787
    jarvis_adapter__CORE__BEHAVIOR__GROUP_RESPOND_ALL=1
    JARVIS_ADAPTER__ADAPTERS__QQ__ACCESS_TOKEN=xxx

为什么用双下划线：单下划线太常见（``BASE_URL``、``ACCESS_TOKEN``），
用它分层会导致字段名被劈开。双下划线在 shell 里干净、在 TOML 键里也不会
自然出现。

**2. 配置文件不存在 → 用全默认 + 一条 WARNING，不报错**

需求明确要「方便快速试跑」：``python -m jarvis_adapter.main`` 不带任何参数
应该能起来（Jarvis 默认在本机 8787）。真正的错误（文件存在但 TOML 语法坏、
字段类型不对）照常抛。

**3. 为什么配置对象是 ``frozen``**

运行期改配置是最常见的事故源（改了一半、热加载到一半）。加载完即不可变，
想改就重启——设计文档也明确说不做热重载。

**4. ``adapters`` 里的键一律小写**

插件名本身就被约束成小写标识符（``^[a-z][a-z0-9_]*$``），但 TOML 作者
很可能写 ``[adapters.Telegram]``。这里统一转小写再做匹配，避免「配置写了
但没生效」这种最难查的问题。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

try:  # Python 3.11+ 标准库
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - 仅 3.10 及以下
    import tomli as tomllib  # type: ignore[no-redef]

import logging

from .policies import DEFAULT_POLICY_CHAIN, normalize_policy_names
from .router import DEFAULT_VOICE_REPLY, VOICE_REPLY_MODES, BehaviorConfig, GroupRule

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# 默认值（模块级常量：``slots=True`` 会让类属性变成 descriptor，不能拿类属性当默认值）
# --------------------------------------------------------------------------- #

DEFAULT_BASE_URL = "http://127.0.0.1:8787"
DEFAULT_TIMEOUT_SECONDS = 180.0
DEFAULT_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_LOG_LEVEL = "INFO"
DEFAULT_LOG_FILE = ""

#: 传输方式。``http`` 是历史形态（也是缺省），``stdio`` 是单机部署不开端口。
DEFAULT_TRANSPORT = "http"

#: 已知的传输名。与 ``transport.DEFAULT_TRANSPORT_FACTORIES`` 保持同步 ——
#: 这里手写一份的理由是配置校验不该 import 传输实现（那会把 aiohttp
#: 拖进「只读配置」的路径），代价是新增传输要改两处，注释已标注。
KNOWN_TRANSPORTS = ("http", "stdio")

#: 语音相关的默认值。
#:
#: ``stt_enabled`` 默认 **true**：语音附件本身就意味着「用户想让你听懂」。
#: 真没配 STT 时转写会失败并降级成「（转写失败）」——那是一个**可见**的
#: 降级，比静默变成占位符好。想彻底关掉的人写 ``stt_enabled = false``。
DEFAULT_STT_ENABLED = True

#: 单条语音的体积上限。与 Jarvis 侧、OpenAI 的限制一致（25 MiB）。
DEFAULT_MAX_AUDIO_BYTES = 25 * 1024 * 1024

#: 单次转写的超时。语音没有长任务，60 秒还没回就该降级了。
DEFAULT_STT_TIMEOUT_SECONDS = 60.0

#: 单次合成的超时。比转写略长：几百字的长文本合成需要更多时间。
DEFAULT_TTS_TIMEOUT_SECONDS = 90.0

#: 合成音色。空 = 交给 Jarvis / 上游的默认音色。
DEFAULT_TTS_VOICE = ""

#: 转写语言（ISO-639-1）。空 = 交给上游自动识别。
DEFAULT_STT_LANGUAGE = ""

#: 环境变量前缀。用双下划线收尾，与内部的层级分隔符一致。
ENV_PREFIX = "jarvis_adapter__"
ENV_SEP = "__"


# --------------------------------------------------------------------------- #
# 配置节
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class BrainConnection:
    """层间传输的连接参数（``[core.jarvis]`` 的 ``transport`` / ``base_url`` / ``command``）。

    为什么单独一个类型而不是把三个字段散在 ``JarvisConfig`` 里：
    ``transport.build_transport`` 只需要这三样。用一个只有三个字段的小对象
    传过去，比把整个 ``JarvisConfig`` 塞进传输层干净 —— 传输层不该知道
    ``max_retries`` 这种东西（那是 ``BrainClient`` 的策略）。

    ``base_url`` 为空是合法状态：``transport = "stdio"`` 时压根没有 HTTP 地址。
    校验放在 ``JarvisConfig.__post_init__``（按传输名分别要求），不在这里 ——
    否则单独 new 一个 ``BrainConnection()`` 就得先编一个 base_url。
    """

    transport: str = DEFAULT_TRANSPORT
    base_url: str = ""
    command: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class JarvisConfig:
    """Jarvis 客户端配置。

    向后兼容：``JarvisConfig(base_url="http://x:1")`` 照旧可用，
    ``transport`` 缺省是 ``http``。
    """

    base_url: str = DEFAULT_BASE_URL
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS
    max_retries: int = DEFAULT_MAX_RETRIES
    transport: str = DEFAULT_TRANSPORT
    """连法：``http``（历史形态）或 ``stdio``（起子进程，不占端口）。"""

    command: tuple[str, ...] = ()
    """``stdio`` 用的命令，如 ``("jarvis", "brain", "--exec-cmd", "jarvis exec")``。

    ``--exec-cmd`` 是 ``jarvis brain`` 的必需参数：它告诉决策部去哪找执行部。
    """

    def __post_init__(self) -> None:
        name = str(self.transport or DEFAULT_TRANSPORT).strip().lower()
        # 统一小写：TOML 里写 ``HTTP``、环境变量里写 ``STDIO`` 都该认。
        if name != self.transport:
            object.__setattr__(self, "transport", name)
        if name not in KNOWN_TRANSPORTS:
            raise ValueError(
                f"core.jarvis.transport = {self.transport!r} 非法，"
                f"可选 {list(KNOWN_TRANSPORTS)}"
            )

        if name == "stdio":
            if not self.command:
                raise ValueError(
                    "core.jarvis.transport = \"stdio\" 时必须给 command，例如 "
                    'command = ["jarvis", "brain", "--exec-cmd", "jarvis exec --cwd ."]'
                )
            # stdio 不需要 base_url；给了也不报错（方便同一份配置切换传输），
            # 但去掉尾斜杠，避免日志里出现 ``http://x/`` 这种半成品。
            if self.base_url.endswith("/"):
                object.__setattr__(self, "base_url", self.base_url.rstrip("/"))
        else:
            if not self.base_url.strip():
                raise ValueError("core.jarvis.base_url 不能为空")
            # 统一去尾斜杠：手写 ``JarvisConfig(base_url="http://x/")`` 同样要能拼出
            # 合法 URL，否则会得到 ``http://x//v1/chat``。
            if self.base_url.endswith("/"):
                object.__setattr__(self, "base_url", self.base_url.rstrip("/"))

        if self.timeout_seconds <= 0:
            raise ValueError("core.jarvis.timeout_seconds 必须为正数")
        if self.connect_timeout_seconds <= 0:
            raise ValueError("core.jarvis.connect_timeout_seconds 必须为正数")
        if self.max_retries < 0:
            raise ValueError("core.jarvis.max_retries 不能为负")

    def connection(self) -> BrainConnection:
        """给 ``transport.build_transport`` 的三个字段。"""
        return BrainConnection(
            transport=self.transport,
            base_url=self.base_url,
            command=self.command,
        )

    def describe_connection(self) -> str:
        """一行摘要：连法 + 目标。启动日志用。

        ``http`` 只打地址不带前缀 —— 日志里已经写着 ``Jarvis=``，
        再叠一个 ``http=`` 只会得到 ``Jarvis=http=http://...`` 这种噪音。
        """
        if self.transport == "stdio":
            return f"stdio={' '.join(self.command) or '?'}"
        return self.base_url


@dataclass(frozen=True, slots=True)
class LoggingConfig:
    """日志配置。``file`` 为空表示只输出到 stdout。"""

    level: str = DEFAULT_LOG_LEVEL
    file: str = DEFAULT_LOG_FILE

    def __post_init__(self) -> None:
        # 提前校验：写错级别名会让 logging 在配置时抛一个很难看的 KeyError。
        valid = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"}
        if self.level.upper() not in valid:
            raise ValueError(
                f"core.logging.level 非法: {self.level!r}，可选 {sorted(valid)}"
            )


@dataclass(frozen=True, slots=True)
class AudioConfig:
    """语音能力的全部配置（STT 入站转写 + TTS 出站合成）。

    为什么单独一节而不是塞进 ``BehaviorConfig``：行为配置管的是「要不要回、
    回多长、什么时候用语音」，是**策略**；这一节管的是「音频多大、超时多久、
    用什么音色」，是**参数**。策略改动频繁、参数改动稀少，分开之后
    看 ``[core.behavior]`` 的人不会被十几个数字打断。
    """

    stt_enabled: bool = DEFAULT_STT_ENABLED
    """是否对入站语音做转写。关掉 = 完全不做网络调用，``[语音]`` 原样保留。"""

    max_audio_bytes: int = DEFAULT_MAX_AUDIO_BYTES
    """单条语音的体积上限。超过就不转写，标 ``[语音（过大）]``。"""

    stt_timeout_seconds: float = DEFAULT_STT_TIMEOUT_SECONDS
    """单次转写的超时。超时按「转写失败」处理，消息照常走。"""

    stt_language: str = DEFAULT_STT_LANGUAGE
    """转写语言。空 = 交给上游自动识别（混合语言的群聊用这个）。"""

    tts_timeout_seconds: float = DEFAULT_TTS_TIMEOUT_SECONDS
    """单次合成的超时。超时降级成文字。"""

    tts_voice: str = DEFAULT_TTS_VOICE
    """合成音色。空 = 用 Jarvis / 上游的默认音色。"""

    def __post_init__(self) -> None:
        if self.max_audio_bytes <= 0:
            raise ValueError(
                f"core.audio.max_audio_bytes 必须为正数，收到 {self.max_audio_bytes}"
            )
        if self.stt_timeout_seconds <= 0:
            raise ValueError(
                f"core.audio.stt_timeout_seconds 必须为正数，"
                f"收到 {self.stt_timeout_seconds}"
            )
        if self.tts_timeout_seconds <= 0:
            raise ValueError(
                f"core.audio.tts_timeout_seconds 必须为正数，"
                f"收到 {self.tts_timeout_seconds}"
            )

    def describe(self) -> str:
        return (
            f"stt={self.stt_enabled} max_audio={self.max_audio_bytes}B "
            f"stt_timeout={self.stt_timeout_seconds}s "
            f"tts_timeout={self.tts_timeout_seconds}s "
            f"lang={self.stt_language or 'auto'} "
            f"voice={self.tts_voice or 'default'}"
        )


@dataclass(frozen=True, slots=True)
class ActionsConfig:
    """平台动作端点的配置（``[core.actions]``）。

    # 为什么这一段必须存在

    ``actions.PlatformActionHandler`` 与 ``action_server.ActionServer`` 早就写好了，
    但**没有任何生产代码实例化它们** —— 于是适配器注册时 ``actions`` 恒为空数组，
    执行部按「老适配器」处理、永不选中它，插件侧的 ``message.send_text`` 全部
    落到「没有在线适配器支持该动作」。

    症状极其隐蔽：注册显示在线、心跳正常、插件调用只会等到超时。

    # 为什么 ``port`` 缺省是 0（不启用）

    开监听端口是**运维决策**。升级框架不该悄悄多出一个对外服务。想用平台动作的
    部署在配置里写一行：

    ```toml
    [core.actions]
    port = 8788
    ```

    ``base_url`` 必须指向这个端口（执行部按它拼 URL）。两者对不上时最典型的
    现象是「注册显示在线、但动作超时」，所以 ``ActionServer.describe()`` 会把
    实际监听地址打出来。
    """

    port: int = 0
    """监听端口。``0`` = 不启用动作端点（缺省）。"""

    host: str = "127.0.0.1"
    """监听地址。缺省只听回环 —— 执行部与适配器通常同机。"""

    def __post_init__(self) -> None:
        if self.port < 0 or self.port > 65535:
            raise ValueError(f"core.actions.port 必须在 0..65535，收到 {self.port}")

    @property
    def enabled(self) -> bool:
        return self.port > 0

    def describe(self) -> str:
        if not self.enabled:
            return "动作端点未启用（core.actions.port = 0）"
        return f"动作端点 http://{self.host}:{self.port}"


@dataclass(frozen=True, slots=True)
class CoreConfig:
    """框架自身的全部配置。"""

    behavior: BehaviorConfig = field(default_factory=BehaviorConfig)
    jarvis: JarvisConfig = field(default_factory=JarvisConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    actions: ActionsConfig = field(default_factory=ActionsConfig)
    plugin_dirs: tuple[str, ...] = ()
    """目录插件的扫描路径。相对路径按**配置文件所在目录**解析（见 load_config），
    这样把整个项目挪个位置不用改配置。"""


@dataclass(frozen=True, slots=True)
class AppConfig:
    """整份配置。"""

    core: CoreConfig = field(default_factory=CoreConfig)
    adapters: dict[str, dict[str, Any]] = field(default_factory=dict)
    """插件名 -> 该插件的配置节。``enabled`` 键也在这里（框架读它决定启不启用）。"""

    source_path: Path | None = None
    """配置文件路径。``None`` 表示全靠默认值 + 环境变量。"""

    def adapter_config(self, name: str) -> dict[str, Any] | None:
        """取某个插件的配置节；没有则返回 ``None``（区别于「配了但为空」）。"""
        return self.adapters.get(name.lower())

    def is_enabled(self, name: str) -> bool:
        """插件是否启用。

        规则：**没配 = 不启用**。理由：装了一堆插件包但只想跑其中一个时，
        不该要求用户给每个不用的插件写 ``enabled = false``。想启用就显式写。
        """
        section = self.adapter_config(name)
        if section is None:
            return False
        return _as_bool(section.get("enabled", False), default=False)

    def describe(self) -> str:
        """一行摘要，启动时打日志用。"""
        b = self.core.behavior
        return (
            f"Jarvis={self.core.jarvis.describe_connection()} "
            f"timeout={self.core.jarvis.timeout_seconds}s "
            f"respond_all={b.group_respond_all} "
            f"max_reply_chars={b.max_reply_chars} "
            f"concurrency={b.max_concurrency} "
            f"voice_reply={b.voice_reply} "
            f"allow_from={len(b.allow_from)} "
            f"deny_from={len(b.deny_from)} "
            f"loop_threshold={b.loop_guard_threshold} "
            f"group_rules={len(b.group_rules)} "
            f"reply_policies={list(b.reply_policies)} "
            f"plugin_dirs={list(self.core.plugin_dirs)} "
            f"adapters={sorted(self.adapters)}"
        )


# --------------------------------------------------------------------------- #
# 类型转换（TOML 给原生类型，环境变量给字符串，两种都要认）
# --------------------------------------------------------------------------- #


def _as_bool(value: Any, default: bool = False) -> bool:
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


def _as_int(value: Any, default: int) -> int:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"无法解析为整数: {value!r}") from exc


def _as_float(value: Any, default: float) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"无法解析为浮点数: {value!r}") from exc


def _as_str(value: Any, default: str) -> str:
    if value is None:
        return default
    return str(value)


def _as_command(value: Any) -> tuple[str, ...]:
    """解析 ``core.jarvis.command``（stdio 传输的启动命令）。

    三种来源都要认：

    - TOML 数组：``command = ["jarvis", "brain", "--exec-cmd", "jarvis exec"]``
    - 环境变量：``jarvis_adapter__CORE__JARVIS__COMMAND=jarvis brain --exec-cmd ...``
    - 空：``()``（只有 http 传输会这样）

    **元素里保留空格**：``--exec-cmd "jarvis exec --cwd ."`` 是**一个**参数，
    不是七个。所以环境变量形态按 shlex 切（与 shell 同规则，引号内不切），
    TOML 数组形态则原样保留每个元素 —— 数组已经是切好的了。

    为什么环境变量不能像 ``allow_from`` 那样按空白切：``--exec-cmd`` 的值本身
    带空格，按空白切会把一条命令劈成七个参数，执行部收到成立不了的
    ``--exec-cmd jarvis``。
    """
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        import shlex

        try:
            parts = shlex.split(value)
        except ValueError as exc:
            raise ValueError(
                f"core.jarvis.command 解析失败（引号不配对？）: {value!r}（{exc}）"
            ) from exc
        return tuple(p for p in parts if p != "")
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            if isinstance(item, bool):
                raise ValueError(
                    f"core.jarvis.command 里出现布尔值 {item!r}，这里要的是命令参数"
                )
            if not isinstance(item, (str, int, float)):
                raise ValueError(
                    f"core.jarvis.command 里的元素必须是字符串，收到 "
                    f"{type(item).__name__}: {item!r}"
                )
            text = str(item)
            # 空串丢掉：``["jarvis", "", "brain"]`` 多半是手滑，传给 subprocess
            # 会变成一个空参数，报错点离真相很远。
            if text.strip():
                out.append(text)
        return tuple(out)
    raise ValueError(
        f"core.jarvis.command 必须是字符串数组或字符串，收到 {type(value).__name__}"
    )


def _section(raw: Mapping[str, Any], name: str, origin: str = "") -> Mapping[str, Any]:
    value = raw.get(name)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        where = f"（{origin}）" if origin else ""
        raise ValueError(f"配置节 [{name}] 必须是表(table){where}")
    return value


def _as_str_tuple(value: Any, key: str) -> tuple[str, ...]:
    """把「一串 id」解析成 ``tuple[str, ...]``。

    三种来源都要认：

    - TOML 数组：``allow_from = ["123", "456"]``
    - 环境变量：``jarvis_adapter__CORE__BEHAVIOR__ALLOW_FROM="123,456"``
      （环境变量只能给字符串，逗号或空白分隔都接受）
    - 单个值：``allow_from = 123``（作者偷懒）

    元素统一转 str 并去空白：QQ 号写成整数、Telegram id 写成字符串，
    两种在配置里都常见，比较时必须同一种形状，否则「配了但没生效」。
    去重保序——重复项不会让白名单变大，只会让人以为配了两条。
    """
    if value is None:
        return ()
    if isinstance(value, str):
        raw: list[Any] = value.replace(",", " ").split()
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw = list(value)
    else:
        raw = [value]

    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, bool):
            raise ValueError(f"core.behavior.{key} 里出现布尔值 {item!r}，这里要的是 id")
        if not isinstance(item, (str, int)):
            raise ValueError(
                f"core.behavior.{key} 里的元素必须是字符串或整数，收到 "
                f"{type(item).__name__}: {item!r}"
            )
        text = str(item).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
    return tuple(out)


def _as_group_rules(value: Any) -> dict[str, GroupRule]:
    """把 TOML 的嵌套 table 解析成 ``{群 id: GroupRule}``。

    TOML 里::

        [core.behavior.group_rules."-1001234567890"]
        enabled = true
        require_mention = true

    解析出来是 ``{"-1001234567890": {"enabled": True, "require_mention": True}}``。
    这里逐项校验，**键名写错要报出是哪个群、哪个键**——静默忽略一个拼错的
    ``require_mentions`` 会让「这个群怎么还在乱回」变成一个查半天的悬案。

    未知键直接报错而不是忽略：配置文件的常见故障就是拼写错误，
    静默吞掉等于把故障推迟到线上。
    """
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(
            "core.behavior.group_rules 必须是表(table)，例如 "
            '[core.behavior.group_rules."-100123"]'
        )

    allowed = {"enabled", "require_mention"}
    rules: dict[str, GroupRule] = {}
    for group_id, raw in value.items():
        gid = str(group_id).strip()
        if not gid:
            raise ValueError("core.behavior.group_rules 里出现了空的群 id")
        if not isinstance(raw, Mapping):
            raise ValueError(
                f"core.behavior.group_rules.{gid!r} 必须是表(table)，收到 "
                f"{type(raw).__name__}"
            )
        unknown = set(raw) - allowed
        if unknown:
            raise ValueError(
                f"core.behavior.group_rules.{gid!r} 含未知键 {sorted(unknown)}，"
                f"可选 {sorted(allowed)}"
            )
        try:
            enabled = _as_bool(raw.get("enabled"), True)
            require_mention = _as_bool(raw.get("require_mention"), True)
        except ValueError as exc:
            raise ValueError(
                f"core.behavior.group_rules.{gid!r} 解析失败: {exc}"
            ) from exc
        rules[gid] = GroupRule(enabled=enabled, require_mention=require_mention)
    return rules


# --------------------------------------------------------------------------- #
# 环境变量
# --------------------------------------------------------------------------- #


def _env_paths(env: Mapping[str, str], prefix: str = ENV_PREFIX) -> dict[tuple[str, ...], str]:
    """把 ``jarvis_adapter__A__B__C=v`` 拆成 ``{("a","b","c"): "v"}``。

    全小写：TOML 里的键就是小写，环境变量大写是 shell 惯例，这里对齐。
    值为空串的环境变量被忽略——``export FOO=`` 在 shell 里太容易发生，
    把它当成「显式设成空」会意外清掉配置。
    """
    out: dict[tuple[str, ...], str] = {}
    # 前缀匹配**大小写不敏感**：shell 里的环境变量习惯全大写
    # （`JARVIS_ADAPTER__CORE__...`），而测试与文档里写小写更易读。
    # 早期只做 `key.startswith(prefix)`，结果用户按惯例导出的全大写变量
    # 一个都读不到，还不报错 —— 配置静默失效是最难查的一类故障。
    lprefix = prefix.lower()
    for key, value in env.items():
        if not key.lower().startswith(lprefix) or value == "":
            continue
        tail = key[len(prefix) :]
        if not tail:
            continue
        parts = tuple(p.lower() for p in tail.split(ENV_SEP) if p)
        if len(parts) >= 2:  # 至少要「节.字段」，单段没有意义
            out[parts] = value
    return out


def _deep_set(target: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    """按路径写进嵌套 dict，中间缺的层自动建。"""
    node = target
    for part in path[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[path[-1]] = value


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #


#: ``[core.behavior]`` 认识的键。写错一个字母要立刻报错：
#: 「这个群怎么还在乱回」查半天，最后发现是 ``require_mentions`` 拼错了，
#: 这类故障的成本远高于启动时报一条错。
_BEHAVIOR_KEYS = frozenset(
    {
        "group_respond_all",
        "max_reply_chars",
        "max_concurrency",
        "voice_reply",
        "allow_from",
        "deny_from",
        "loop_guard_threshold",
        "group_rules",
        "default_group_enabled",
        "default_group_require_mention",
        "reply_policies",
    }
)


def _as_policy_names(value: Any) -> tuple[str, ...]:
    """解析 ``reply_policies``。

    未写 = 缺省链（保持旧行为）。写了就按用户给的顺序跑，
    校验交给 :func:`~jarvis_adapter.policies.normalize_policy_names`：
    归一化（小写、去中划线）与「未知名字报错并列出可选项」都在那里。

    报错文案里带上 ``core.behavior.reply_policies`` 全路径：
    这条错误是用户唯一能看到的「该写什么」，路径能让他在几十行配置里定位。
    """
    if value is None:
        return DEFAULT_POLICY_CHAIN
    try:
        return normalize_policy_names(value, field_name="core.behavior.reply_policies")
    except ValueError as exc:
        raise ValueError(f"{exc}（写在 [core.behavior] reply_policies）") from exc


def _build_behavior(raw: Mapping[str, Any]) -> BehaviorConfig:
    """把 ``[core.behavior]`` 这一段变成 :class:`BehaviorConfig`。

    单独抽出来的理由：字段从 3 个涨到 7 个之后，``load_config`` 里那一坨
    构造函数已经盖住了「读环境变量 → 叠 TOML」的主线。这里只关心
    「这一节怎么解析」。
    """
    unknown = set(raw) - _BEHAVIOR_KEYS
    if unknown:
        raise ValueError(
            f"core.behavior 含未知键 {sorted(unknown)}，可选 {sorted(_BEHAVIOR_KEYS)}"
        )

    default_rule = GroupRule(
        enabled=_as_bool(raw.get("default_group_enabled"), True),
        require_mention=_as_bool(raw.get("default_group_require_mention"), True),
    )
    return BehaviorConfig(
        group_respond_all=_as_bool(raw.get("group_respond_all"), False),
        max_reply_chars=_as_int(raw.get("max_reply_chars"), 1500),
        max_concurrency=_as_int(raw.get("max_concurrency"), 8),
        voice_reply=_as_voice_reply(raw.get("voice_reply"), DEFAULT_VOICE_REPLY),
        allow_from=_as_str_tuple(raw.get("allow_from"), "allow_from"),
        deny_from=_as_str_tuple(raw.get("deny_from"), "deny_from"),
        loop_guard_threshold=_as_int(raw.get("loop_guard_threshold"), 3),
        group_rules=_as_group_rules(raw.get("group_rules")),
        default_group_rule=default_rule,
        reply_policies=_as_policy_names(raw.get("reply_policies")),
    )


def _as_voice_reply(value: Any, default: str) -> str:
    """解析 ``voice_reply``。

    做三件归一化（都是「配置作者会写成什么」的实证）：

    - 小写：``ALWAYS`` / ``When_Input_Is_Voice`` 是手写配置的常见形态；
    - 去中划线：``when-input-is-voice`` 是从 URL/CLI 抄过来的形态；
    - 去引号与空白。

    归一之后**仍然非法**才报错，报错里列出可选值——这条错误信息是本模块
    最有用的东西，因为它是用户唯一能看到的「该写什么」。
    """
    if value is None or value == "":
        return default
    text = str(value).strip().strip("'\"").lower().replace("-", "_")
    if text not in VOICE_REPLY_MODES:
        raise ValueError(
            f"core.behavior.voice_reply = {value!r} 非法，"
            f"可选 {sorted(VOICE_REPLY_MODES)}"
        )
    return text


def _build_audio(raw: Mapping[str, Any]) -> AudioConfig:
    """把 ``[core.audio]`` 这一段变成 :class:`AudioConfig`。"""
    return AudioConfig(
        stt_enabled=_as_bool(raw.get("stt_enabled"), DEFAULT_STT_ENABLED),
        max_audio_bytes=_as_int(raw.get("max_audio_bytes"), DEFAULT_MAX_AUDIO_BYTES),
        stt_timeout_seconds=_as_float(
            raw.get("stt_timeout_seconds"), DEFAULT_STT_TIMEOUT_SECONDS
        ),
        stt_language=_as_str(raw.get("stt_language"), DEFAULT_STT_LANGUAGE),
        tts_timeout_seconds=_as_float(
            raw.get("tts_timeout_seconds"), DEFAULT_TTS_TIMEOUT_SECONDS
        ),
        tts_voice=_as_str(raw.get("tts_voice"), DEFAULT_TTS_VOICE),
    )


def load_config(
    path: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> AppConfig:
    """读 TOML → 叠环境变量 → 校验 → 返回不可变配置。

    ``path`` 为 ``None`` 或文件不存在：全默认 + 环境变量，并打一条 WARNING
    （需求要求「方便快速试跑」）。
    """
    environ = os.environ if env is None else env
    config_path = Path(path) if path is not None else None
    raw: dict[str, Any] = {}

    if config_path is not None:
        if config_path.is_file():
            with config_path.open("rb") as fh:
                try:
                    raw = tomllib.load(fh)
                except tomllib.TOMLDecodeError as exc:
                    raise ValueError(f"配置文件 {config_path} TOML 语法错误: {exc}") from exc
        else:
            logger.warning(
                "配置文件不存在，使用默认配置: %s", config_path
            )
    else:
        logger.warning("未指定配置文件，使用默认配置 + 环境变量")

    # 环境变量覆盖（在 TOML 之上）
    for parts, value in _env_paths(environ).items():
        _deep_set(raw, parts, value)

    core_raw = dict(_section(raw, "core", str(config_path or "<default>")))
    behavior_raw = dict(_section(core_raw, "behavior"))
    jarvis_raw = dict(_section(core_raw, "jarvis"))
    logging_raw = dict(_section(core_raw, "logging"))
    audio_raw = dict(_section(core_raw, "audio"))

    behavior = _build_behavior(behavior_raw)
    audio = _build_audio(audio_raw)
    Jarvis = JarvisConfig(
        base_url=_as_str(jarvis_raw.get("base_url"), DEFAULT_BASE_URL),
        timeout_seconds=_as_float(
            jarvis_raw.get("timeout_seconds"), DEFAULT_TIMEOUT_SECONDS
        ),
        connect_timeout_seconds=_as_float(
            jarvis_raw.get("connect_timeout_seconds"), DEFAULT_CONNECT_TIMEOUT_SECONDS
        ),
        max_retries=_as_int(jarvis_raw.get("max_retries"), DEFAULT_MAX_RETRIES),
        transport=_as_str(jarvis_raw.get("transport"), DEFAULT_TRANSPORT),
        command=_as_command(jarvis_raw.get("command")),
    )
    logging_cfg = LoggingConfig(
        level=_as_str(logging_raw.get("level"), DEFAULT_LOG_LEVEL).upper(),
        file=_as_str(logging_raw.get("file"), DEFAULT_LOG_FILE),
    )

    plugin_dirs_raw = core_raw.get("plugin_dirs", [])
    if isinstance(plugin_dirs_raw, str):
        # 允许写成单串（环境变量只能给串）
        plugin_dirs = (plugin_dirs_raw,) if plugin_dirs_raw else ()
    elif isinstance(plugin_dirs_raw, (list, tuple)):
        plugin_dirs = tuple(str(x) for x in plugin_dirs_raw if str(x).strip())
    else:
        raise ValueError("core.plugin_dirs 必须是字符串数组")

    adapters_raw = raw.get("adapters", {})
    if not isinstance(adapters_raw, Mapping):
        raise ValueError("配置节 [adapters] 必须是表(table)")
    adapters: dict[str, dict[str, Any]] = {}
    for name, section in adapters_raw.items():
        if not isinstance(section, Mapping):
            raise ValueError(f"配置节 [adapters.{name}] 必须是表(table)")
        adapters[str(name).lower()] = dict(section)

    actions_raw = core_raw.get("actions", {})
    if not isinstance(actions_raw, Mapping):
        raise ValueError("core.actions 必须是表(table)")
    actions = ActionsConfig(
        port=_as_int(actions_raw.get("port"), 0),
        host=_as_str(actions_raw.get("host"), "127.0.0.1"),
    )

    core = CoreConfig(
        behavior=behavior,
        jarvis=Jarvis,
        logging=logging_cfg,
        audio=audio,
        actions=actions,
        plugin_dirs=plugin_dirs,
    )
    return AppConfig(core=core, adapters=adapters, source_path=config_path)


def resolve_plugin_dirs(cfg: AppConfig) -> list[Path]:
    """把 ``core.plugin_dirs`` 解析成绝对路径。

    相对路径以**配置文件所在目录**为基准；没有配置文件时以 CWD 为基准。
    这个取舍的理由：``config.toml`` 里写 ``plugin_dirs = ["plugins"]`` 时，
    作者想的一定是「配置文件旁边的 plugins」，而不是「我从哪个目录启动的」。
    """
    base = cfg.source_path.parent if cfg.source_path is not None else Path.cwd()
    out: list[Path] = []
    for entry in cfg.core.plugin_dirs:
        p = Path(entry)
        out.append(p if p.is_absolute() else (base / p))
    return out


__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_MAX_AUDIO_BYTES",
    "DEFAULT_STT_ENABLED",
    "DEFAULT_STT_LANGUAGE",
    "DEFAULT_STT_TIMEOUT_SECONDS",
    "DEFAULT_TRANSPORT",
    "DEFAULT_TTS_TIMEOUT_SECONDS",
    "DEFAULT_TTS_VOICE",
    "ENV_PREFIX",
    "ENV_SEP",
    "KNOWN_TRANSPORTS",
    "ActionsConfig",
    "AppConfig",
    "AudioConfig",
    "BrainConnection",
    "CoreConfig",
    "GroupRule",
    "LoggingConfig",
    "JarvisConfig",
    "load_config",
    "resolve_plugin_dirs",
]
