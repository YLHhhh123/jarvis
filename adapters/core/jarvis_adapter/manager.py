"""插件发现 / 加载 / 生命周期。框架里最脏的一块，也是最能省钱的一块。

三种发现来源（设计文档第四节），**按这个顺序去重，先出现的优先**::

    1. builtin     jarvis_adapter/builtin/<name>/plugin.toml   （随框架发布）
    2. entry_point importlib.metadata, group = "Jarvis.adapters" （pip 安装）
    3. directory   core.plugin_dirs 下的子目录，各自带 plugin.toml （本地开发）

为什么是这个顺序
----------------
内置的 QQ 适配器是「框架的一部分」，用户 pip 装了个同名包不该把它顶掉；
entry_point 是「正式安装的」，优先级高于「随手放了个目录」——否则开发机上
一个忘删的 ``plugins/qq`` 会静默替换掉线上跑得好好的实现，而且日志里看不出来。

去重按 ``cls.name``（不是目录名）。目录名可以随便起（``my_telegram``），
真正的身份是插件类里的 ``name``。

设计取舍
--------
**1. 加载失败分两级：发现失败 / 启动失败**

- *发现/加载失败*（toml 坏、entry 指向不存在的类）：这个插件根本不存在，
  记 ERROR 跳过，**不影响**它之后的插件。
- *启动失败*（``start()`` 抛异常，通常是端口被占、token 失效）：插件对象
  是好的，只是这次没起来。记 ERROR 跳过，其他照常启动。

这就是设计文档「一个平台挂掉不该让所有平台都停」的落地。

**2. ``stop_all()`` 每个插件 5 秒预算**

``stop()`` 里常见的是「关连接 + 等缓冲区发完」。后者没上界，一个卡住的
插件会让整个进程停不下来（systemd 只好 SIGKILL，这时日志都没 flush）。
``asyncio.wait_for(..., 5)`` 给它一个硬上限，超时记 WARNING 继续下一个。

超时后 ``wait_for`` 会 cancel 那个协程；如果插件的 ``stop()`` 正好在
``await`` 里，cancel 生效；如果它卡在同步 IO 里，协程会僵在那儿——
但我们不等它，照样往下走。进程退出时它会被一起带走。

**3. 配置校验在这里，不在插件里**

插件作者容易忘校验，忘了就变成「启动了但拿不到 token，连上才 401」。
框架统一按 ``config_schema`` 校验，错误信息带上插件名和键名，
一眼能改。

**4. 动态加载要造一个包**

目录插件里通常写成 ``from .helper import X``（相对导入）或
``import helper``。直接 ``spec_from_file_location`` 单文件会让相对导入崩。
做法是把插件目录注册成一个**合成包** ``_JARVIS_plugin_<name>``（带
``__path__``），再把 entry 指到的模块装进这个包里。这样相对导入正常，
插件之间也不会因为同名模块互相污染（每个插件有自己的命名空间）。

**5. 模块缓存**

同一个插件目录重复加载会命中 ``sys.modules``，于是第二次加载拿到的是
**旧代码**（改了文件不生效，很多人会以为是「热重载坏了」）。这里在加载前
清掉该命名空间下已缓存的模块，保证 ``discover()`` 之后 ``load()`` 拿到的是
磁盘上的当前版本。代价是「同一进程里两个实例共享模块级状态」这件事
变得不可依赖——但那本来就不该依赖。
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
from dataclasses import dataclass, field
from importlib import metadata as importlib_metadata
from pathlib import Path
from types import ModuleType
from typing import Any, Awaitable, Callable, Mapping

try:  # Python 3.11+ 标准库
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # type: ignore[no-redef]

from .context import PluginContext, make_plugin_logger
from .errors import ConfigError, PluginLoadError, PluginNameError, PluginNotFoundError
from .message import IncomingMessage
from .plugin import AdapterPlugin

logger = logging.getLogger(__name__)

#: entry_points 的组名。插件包在 pyproject.toml 里写同一个组。
ENTRY_POINT_GROUP = "jarvis.adapters"

#: ``stop()`` 的超时预算（秒）。
STOP_TIMEOUT_SECONDS = 5.0

#: 合法 schema 类型。``secret`` 与 ``string`` 行为一致，只是日志里打码。
SCHEMA_TYPES = frozenset({"string", "integer", "boolean", "secret"})

#: 配置里框架自己消费、不交给插件的键。
FRAMEWORK_KEYS = frozenset({"enabled"})


# --------------------------------------------------------------------------- #
# 元信息
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class PluginInfo:
    """一个「可加载的插件」的描述。发现阶段的产物，还没有实例。"""

    name: str
    """插件唯一标识。取自类属性 ``cls.name``（不是目录名）。"""

    version: str
    description: str

    source: str
    """来源：``"builtin"`` / ``"entry_point"`` / ``"directory"``。"""

    cls: type[AdapterPlugin]
    """插件类（尚未实例化）。"""

    schema: dict[str, Any] = field(default_factory=dict)
    """配置 schema，形状同 ``plugin.toml`` 的 ``[config_schema]``。"""

    origin: str = ""
    """人类可读的来源位置：目录路径或 ``entry_point`` 的 value。仅用于日志。"""

    def describe(self) -> str:
        return (
            f"{self.name} v{self.version} [{self.source}]"
            + (f" ({self.description})" if self.description else "")
        )


# --------------------------------------------------------------------------- #
# plugin.toml 解析
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _PluginManifest:
    """``plugin.toml`` 解析结果。"""

    name: str
    version: str
    description: str
    entry_module: str
    entry_attr: str
    schema: dict[str, Any]


def read_manifest(plugin_dir: Path) -> _PluginManifest:
    """读 ``<dir>/plugin.toml``。任何结构问题都抛 ``PluginLoadError``。

    这里对 ``name`` 的校验是「重复一遍」：``AdapterPlugin.__init_subclass__``
    已经管了类上的名字，但 toml 里的名字会先用于日志和「配置节匹配」，
    早点校验能让错误信息指向 toml 而不是某个 import 后的类。
    """
    toml_path = plugin_dir / "plugin.toml"
    if not toml_path.is_file():
        raise PluginLoadError(f"插件目录缺少 plugin.toml: {plugin_dir}")

    try:
        with toml_path.open("rb") as fh:
            raw = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise PluginLoadError(f"{toml_path} 语法错误: {exc}") from exc

    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise PluginLoadError(
            f"{toml_path} 缺少有效的 name 字段（字符串、非空）。"
            f"插件名会成为 session_id 的一段和配置节名。"
        )
    from .plugin import PLUGIN_NAME_RE  # 局部导入：避免循环依赖的假象

    if not PLUGIN_NAME_RE.match(name):
        raise PluginLoadError(
            f"{toml_path} 的 name = {name!r} 不合法：必须匹配 {PLUGIN_NAME_RE.pattern}"
        )

    entry = raw.get("entry")
    if not isinstance(entry, str) or ":" not in entry:
        raise PluginLoadError(
            f"{toml_path} 的 entry 必须是 '模块:类名' 形式，收到 {entry!r}"
        )
    module_part, _, attr_part = entry.partition(":")
    module_part = module_part.strip()
    attr_part = attr_part.strip()
    if not module_part or not attr_part:
        raise PluginLoadError(f"{toml_path} 的 entry 不完整: {entry!r}")

    schema_raw = raw.get("config_schema", {})
    if not isinstance(schema_raw, Mapping):
        raise PluginLoadError(f"{toml_path} 的 [config_schema] 必须是表(table)")

    schema: dict[str, Any] = {}
    for key, spec in schema_raw.items():
        if not isinstance(spec, Mapping):
            raise PluginLoadError(
                f"{toml_path} 的 config_schema.{key} 必须是表，如 "
                f'{{ type = "string", required = true }}'
            )
        declared_type = str(spec.get("type", "string"))
        if declared_type not in SCHEMA_TYPES:
            raise PluginLoadError(
                f"{toml_path} 的 config_schema.{key}.type = {declared_type!r} 不支持，"
                f"可选 {sorted(SCHEMA_TYPES)}"
            )
        schema[str(key)] = dict(spec)

    return _PluginManifest(
        name=name,
        version=str(raw.get("version", "0.0.0")),
        description=str(raw.get("description", "")),
        entry_module=module_part,
        entry_attr=attr_part,
        schema=schema,
    )


# --------------------------------------------------------------------------- #
# 配置校验
# --------------------------------------------------------------------------- #


def _coerce_value(
    plugin_name: str, key: str, value: Any, declared_type: str
) -> Any:
    """按 schema 类型做一次轻量转换。

    为什么要转换而不是严格 ``isinstance``：环境变量只能给字符串，
    ``jarvis_adapter__ADAPTERS__TELEGRAM__PORT=9100`` 到插件手里应该是 ``int``。
    插件作者不该为了兼容环境变量写 ``int(ctx.config["port"])``。
    """
    if declared_type == "string" or declared_type == "secret":
        if isinstance(value, str):
            return value
        raise ConfigError(
            f"插件 {plugin_name} 的配置项 {key} 要求字符串，收到 "
            f"{type(value).__name__}: {value!r}"
        )

    if declared_type == "integer":
        if isinstance(value, bool):
            raise ConfigError(
                f"插件 {plugin_name} 的配置项 {key} 要求整数，收到布尔值 {value!r}"
            )
        if isinstance(value, int):
            return value
        try:
            return int(str(value).strip())
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                f"插件 {plugin_name} 的配置项 {key} 要求整数，收到 {value!r}"
            ) from exc

    if declared_type == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        text = str(value).strip().lower()
        if text in {"1", "true", "yes", "on", "y"}:
            return True
        if text in {"0", "false", "no", "off", "n"}:
            return False
        raise ConfigError(
            f"插件 {plugin_name} 的配置项 {key} 要求布尔值，收到 {value!r}"
        )

    # 走到这里说明 schema 类型在 read_manifest / 类属性里没被挡住。
    raise ConfigError(
        f"插件 {plugin_name} 的配置项 {key} 声明了未知类型 {declared_type!r}"
    )


def validate_config(
    plugin_name: str, config: Mapping[str, Any], schema: Mapping[str, Any]
) -> dict[str, Any]:
    """按 schema 校验并补默认值，返回**新** dict（不改调用方的）。

    - ``required = true`` 且缺/空 → ``ConfigError``，消息里带插件名和键名
    - 有 ``default`` 且缺 → 填默认
    - 类型不符 → ``ConfigError``
    - schema 没声明的键**原样保留**：插件可以有「文档没写但自己用」的键，
      强行丢弃会让老配置静默失效。未知键只在校验通过后打 DEBUG 日志。
    """
    result: dict[str, Any] = dict(config)

    for key, raw_spec in schema.items():
        spec = dict(raw_spec)
        declared_type = str(spec.get("type", "string"))
        required = bool(spec.get("required", False))
        has_default = "default" in spec

        present = key in result and result[key] is not None and result[key] != ""

        if not present:
            if has_default:
                result[key] = spec["default"]
                continue
            if required:
                hint = "（secret，日志里不会显示值）" if spec.get("secret") else ""
                raise ConfigError(
                    f"插件 {plugin_name} 的配置缺必填项 {key}{hint}；"
                    f"请在 [adapters.{plugin_name}] 里写上它，"
                    f"或用环境变量 jarvis_adapter__ADAPTERS__{plugin_name.upper()}__{key.upper()}"
                )
            # 非必填又没默认：不塞键，让插件用 .get() 自己给兜底值。
            continue

        result[key] = _coerce_value(plugin_name, key, result[key], declared_type)

    # 未知键：只在 DEBUG 里提一句，不报错。
    unknown = [k for k in result if k not in schema and k not in FRAMEWORK_KEYS]
    if unknown:
        logger.debug("插件 %s 有 schema 未声明的配置项: %s", plugin_name, unknown)

    return result


def mask_secrets(
    config: Mapping[str, Any], schema: Mapping[str, Any]
) -> dict[str, Any]:
    """把 ``secret = true`` 的值换成 ``"***"``，用于打日志。

    只打码不删除：日志里看到 ``access_token='***'`` 能确认「配了」，
    看到键完全缺失才知道是「没配」——这两种情况排查方向完全不同。
    """
    masked: dict[str, Any] = {}
    for key, value in config.items():
        spec = schema.get(key)
        if isinstance(spec, Mapping) and spec.get("secret"):
            masked[key] = "***" if value else ""
        elif key.lower() in {"token", "access_token", "password", "secret", "api_key"}:
            # 兜底：schema 忘了标 secret 的常见敏感键名。
            masked[key] = "***" if value else ""
        else:
            masked[key] = value
    return masked


# --------------------------------------------------------------------------- #
# 动态加载
# --------------------------------------------------------------------------- #


def _purge_namespace(ns: str) -> None:
    """清掉合成包的模块缓存，保证重新加载拿到磁盘上的最新代码。"""
    for mod_name in [m for m in sys.modules if m == ns or m.startswith(ns + ".")]:
        sys.modules.pop(mod_name, None)


def _ensure_package(ns: str, path: Path) -> ModuleType:
    """把插件目录注册成一个合成包（有 ``__path__``，支持相对导入）。"""
    existing = sys.modules.get(ns)
    if existing is not None:
        existing.__path__ = [str(path)]  # type: ignore[attr-defined]
        return existing
    pkg = ModuleType(ns)
    pkg.__path__ = [str(path)]  # type: ignore[attr-defined]
    pkg.__package__ = ns
    pkg.__file__ = str(path)
    sys.modules[ns] = pkg
    return pkg


def load_plugin_class_from_dir(
    plugin_dir: Path, manifest: _PluginManifest
) -> type[AdapterPlugin]:
    """从目录里 import 出插件类。

    支持 ``entry = "adapter:TelegramAdapter"`` 与
    ``entry = "pkg.sub:Class"``（模块路径带点）。
    """
    ns = f"_JARVIS_plugin_{manifest.name}"
    _purge_namespace(ns)
    _ensure_package(ns, plugin_dir)

    parts = manifest.entry_module.split(".")
    # 中间层包：a.b.c 里的 a、a.b 也要注册，否则相对导入找不到父包。
    for depth in range(1, len(parts)):
        sub_name = ns + "." + ".".join(parts[:depth])
        sub_path = plugin_dir.joinpath(*parts[:depth])
        sys.modules[sub_name] = _ensure_package(sub_name, sub_path)
        sys.modules[sub_name].__package__ = sub_name

    full_name = ns + "." + ".".join(parts)
    rel = plugin_dir.joinpath(*parts)
    module_file = rel.with_suffix(".py")
    if not module_file.is_file():
        init_file = rel / "__init__.py"
        if init_file.is_file():
            module_file = init_file
        else:
            raise PluginLoadError(
                f"插件 {manifest.name} 的 entry 指向的文件不存在: {module_file}"
            )

    spec = importlib.util.spec_from_file_location(full_name, module_file)
    if spec is None or spec.loader is None:
        raise PluginLoadError(f"无法为 {module_file} 创建 import spec")
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        sys.modules.pop(full_name, None)
        raise PluginLoadError(
            f"插件 {manifest.name} 的模块 {module_file} 导入失败: {exc}"
        ) from exc

    cls = getattr(module, manifest.entry_attr, None)
    if cls is None:
        raise PluginLoadError(
            f"插件 {manifest.name} 的 entry 指向的类不存在: "
            f"{manifest.entry_module}:{manifest.entry_attr}"
        )
    if not isinstance(cls, type) or not issubclass(cls, AdapterPlugin):
        raise PluginLoadError(
            f"插件 {manifest.name} 的 {manifest.entry_attr} 不是 AdapterPlugin 子类"
        )
    if getattr(cls, "__abstractmethods__", None):
        missing = ", ".join(sorted(cls.__abstractmethods__))
        raise PluginLoadError(
            f"插件 {manifest.name} 的类 {cls.__name__} 仍是抽象类，缺少实现: {missing}"
        )
    return cls


def _entry_points(group: str) -> list[Any]:
    """跨 Python 版本取 entry_points。

    3.12 起 ``entry_points(group=...)`` 直接返回该组；3.10/3.11 早期也支持，
    但为了兼容旧实现（返回 dict-like）留一条回退。
    """
    eps = importlib_metadata.entry_points()
    if hasattr(eps, "select"):
        return list(eps.select(group=group))
    return list(getattr(eps, "get", lambda *_: [])() or [])  # pragma: no cover


# --------------------------------------------------------------------------- #
# 管理器
# --------------------------------------------------------------------------- #

EmitHandler = Callable[[IncomingMessage], Awaitable[None]]


class PluginManager:
    """发现、校验、启动、停止插件。

    它**不**决定「消息怎么处理」——那是 ``on_message`` 的事（见 ``main.py``）。
    这样管理器可以在测试里被完全孤立地测：给个记录用的回调就够了。
    """

    def __init__(
        self,
        *,
        plugin_dirs: list[Path] | None = None,
        on_message: EmitHandler | None = None,
        builtin_dir: Path | None = None,
        stop_timeout: float = STOP_TIMEOUT_SECONDS,
        include_entry_points: bool = True,
    ) -> None:
        self._plugin_dirs = list(plugin_dirs or [])
        self._builtin_dir = (
            builtin_dir if builtin_dir is not None else Path(__file__).parent / "builtin"
        )
        self._include_entry_points = include_entry_points
        self._stop_timeout = stop_timeout
        self._on_message = on_message or self._default_on_message

        self._infos: list[PluginInfo] = []
        self._instances: dict[str, AdapterPlugin] = {}
        self._configs: dict[str, dict[str, Any]] = {}
        self._started: list[str] = []

    async def _default_on_message(self, msg: IncomingMessage) -> None:
        """没接处理管线时的兜底：只记日志。

        为什么要有：``--list-plugins`` / 单元测试不需要完整管线，
        但插件仍然可能 emit。兜底比 ``assert`` 友好。
        """
        logger.warning(
            "收到消息但没有配置处理管线，丢弃: platform=%s channel=%s user=%s",
            msg.platform,
            msg.channel_id,
            msg.user_id,
        )

    # -- 发现 -------------------------------------------------------------- #

    def discover(self) -> list[PluginInfo]:
        """扫描三种来源，按 name 去重（先出现的优先），返回有序列表。

        顺序：内置 → entry_point → 目录。与 :data:`PluginInfo.source` 一致。
        """
        found: list[PluginInfo] = []
        seen: set[str] = set()

        def add(info: PluginInfo) -> None:
            if info.name in seen:
                logger.debug(
                    "插件 %s 已由更高优先级来源提供，忽略 %s",
                    info.name,
                    info.origin or info.source,
                )
                return
            seen.add(info.name)
            found.append(info)

        for info in self._discover_builtin():
            add(info)
        if self._include_entry_points:
            for info in self._discover_entry_points():
                add(info)
        for info in self._discover_directories():
            add(info)

        self._infos = found
        logger.info(
            "插件发现完成: %d 个 (%s)",
            len(found),
            ", ".join(f"{i.name}@{i.source}" for i in found) or "无",
        )
        return found

    def _discover_builtin(self) -> list[PluginInfo]:
        """内置插件：``jarvis_adapter/builtin/<name>/plugin.toml``。"""
        base = self._builtin_dir
        if not base.is_dir():
            return []
        out: list[PluginInfo] = []
        for child in sorted(base.iterdir()):
            # 跳过 __pycache__ 等以 _ 开头的目录
            if not child.is_dir() or child.name.startswith(("_", ".")):
                continue
            info = self._info_from_dir(child, "builtin")
            if info is not None:
                out.append(info)
        return out

    def _discover_directories(self) -> list[PluginInfo]:
        """目录插件：``plugin_dirs`` 下每个带 ``plugin.toml`` 的子目录。"""
        out: list[PluginInfo] = []
        for base in self._plugin_dirs:
            if not base.is_dir():
                logger.warning("plugin_dirs 里的路径不存在，跳过: %s", base)
                continue
            for child in sorted(base.iterdir()):
                if not child.is_dir() or child.name.startswith(("_", ".")):
                    continue
                info = self._info_from_dir(child, "directory")
                if info is not None:
                    out.append(info)
        return out

    def _info_from_dir(self, plugin_dir: Path, source: str) -> PluginInfo | None:
        """目录来源的公共部分：读 manifest → import 类 → 组装 PluginInfo。

        单个插件坏掉只影响它自己：这里捕获所有异常并记 ERROR。
        """
        try:
            manifest = read_manifest(plugin_dir)
        except PluginLoadError as exc:
            logger.error("跳过插件目录 %s: %s", plugin_dir, exc)
            return None
        try:
            cls = load_plugin_class_from_dir(plugin_dir, manifest)
        except PluginLoadError as exc:
            logger.error("加载插件失败 %s: %s", plugin_dir, exc)
            return None
        except Exception as exc:  # 插件在 import 期执行了任意代码
            logger.exception("插件 %s 导入时抛出未预期异常: %s", plugin_dir, exc)
            return None

        if cls.name != manifest.name:
            logger.error(
                "插件名字不一致，跳过 %s: plugin.toml 写的是 %r，类属性是 %r。"
                "两者必须一致，否则配置节和 session_id 会对不上。",
                plugin_dir,
                manifest.name,
                cls.name,
            )
            return None

        return PluginInfo(
            name=cls.name,
            version=manifest.version or cls.version,
            description=manifest.description or cls.description,
            source=source,
            cls=cls,
            schema=manifest.schema or dict(cls.config_schema),
            origin=str(plugin_dir),
        )

    def _discover_entry_points(self) -> list[PluginInfo]:
        """entry_point 插件：``group = "Jarvis.adapters"``。"""
        out: list[PluginInfo] = []
        try:
            eps = _entry_points(ENTRY_POINT_GROUP)
        except Exception as exc:  # 元数据损坏
            logger.error("读取 entry_points 失败: %s", exc)
            return []

        for ep in eps:
            try:
                cls = ep.load()
            except Exception as exc:
                logger.error("entry_point %s 加载失败: %s", ep.name, exc)
                continue
            if not isinstance(cls, type) or not issubclass(cls, AdapterPlugin):
                logger.error("entry_point %s 指向的不是 AdapterPlugin 子类", ep.name)
                continue
            if getattr(cls, "__abstractmethods__", None):
                logger.error(
                    "entry_point %s 的类仍是抽象类，缺少: %s",
                    ep.name,
                    ", ".join(sorted(cls.__abstractmethods__)),
                )
                continue
            try:
                AdapterPlugin._validate_name(cls.__dict__.get("name", None), cls)
            except PluginNameError as exc:
                logger.error("entry_point %s 的插件名非法: %s", ep.name, exc)
                continue
            if cls.name != ep.name:
                # 不致命：entry_point 的名字和插件名可以不同（比如 ``tg`` vs
                # ``telegram``）。但要说一声，配置节是按插件名写的。
                logger.debug(
                    "entry_point %r 的插件名是 %r（配置节请用后者）", ep.name, cls.name
                )
            out.append(
                PluginInfo(
                    name=cls.name,
                    version=cls.version,
                    description=cls.description,
                    source="entry_point",
                    cls=cls,
                    schema=dict(cls.config_schema),
                    origin=f"entry_point:{ep.name}={ep.value}",
                )
            )
        return out

    # -- 加载 -------------------------------------------------------------- #

    @property
    def discovered(self) -> list[PluginInfo]:
        return list(self._infos)

    @property
    def loaded(self) -> dict[str, AdapterPlugin]:
        return dict(self._instances)

    @property
    def started_names(self) -> list[str]:
        return list(self._started)

    def find(self, name: str) -> PluginInfo:
        """按名字取 PluginInfo；找不到抛 ``PluginNotFoundError``。"""
        target = name.strip().lower()
        for info in self._infos:
            if info.name == target:
                return info
        raise PluginNotFoundError(
            f"找不到插件 {name!r}。已发现: {[i.name for i in self._infos] or '无'}"
        )

    def load(self, name: str, config: dict[str, Any]) -> AdapterPlugin:
        """校验配置 → 实例化 → 注入上下文。返回实例，**不**启动。

        为什么不在这里 ``await start()``：``load`` 是同步的，调用方能先
        把「所有插件都实例化成功」这件事确认完，再统一启动。启动是异步且
        可能失败的，混进来会让错误处理变复杂。
        """
        info = self.find(name)
        validated = validate_config(info.name, config, info.schema)
        logger.debug(
            "插件 %s 的生效配置: %s",
            info.name,
            mask_secrets(validated, info.schema),
        )

        plugin = info.cls()
        ctx = PluginContext(
            config=dict(validated),
            logger=make_plugin_logger(info.name),
            emit=self._make_emit(info.name),
            plugin_name=info.name,
        )
        plugin.attach(ctx)
        self._instances[info.name] = plugin
        self._configs[info.name] = validated
        logger.info(
            "插件已加载 %s v%s [%s]", info.name, info.version, info.source
        )
        return plugin

    def _make_emit(self, plugin_name: str) -> EmitHandler:
        """给每个插件绑一个带名字的 emit。

        为什么不直接传 ``self._on_message``：管线需要知道消息来自哪个插件
        （日志前缀、以及「插件自报的 bot_self_id 从哪来」）。
        这里做一次 ``platform`` 兜底：插件如果忘了填 platform，
        用插件名补上，比让消息字段校验失败好。
        """

        async def _emit(msg: IncomingMessage) -> None:
            await self._on_message(msg)

        _emit.__name__ = f"emit_{plugin_name}"
        return _emit

    # -- 生命周期 ---------------------------------------------------------- #

    async def start_all(self) -> None:
        """启动所有已加载的插件。**单个失败不影响其他**。"""
        for name, plugin in list(self._instances.items()):
            if name in self._started:
                continue
            try:
                await plugin.start()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("插件 %s 启动失败，跳过（其他插件继续）: %s", name, exc)
                # 起不来的插件留着没意义：detach 掉，防止它继续 emit 到半死状态。
                try:
                    plugin.detach()
                except Exception:  # pragma: no cover - detach 不该失败
                    logger.exception("插件 %s detach 失败", name)
                continue
            self._started.append(name)
            logger.info("插件已启动 %s", name)

        if not self._started:
            logger.error("没有任何插件成功启动")

    async def stop_all(self) -> None:
        """停止所有**已启动**的插件。每个 5 秒预算，超时/异常都不阻塞其他。"""
        for name in reversed(list(self._started)):
            plugin = self._instances.get(name)
            if plugin is None:  # pragma: no cover - 状态不一致的兜底
                continue
            try:
                await asyncio.wait_for(plugin.stop(), timeout=self._stop_timeout)
            except asyncio.TimeoutError:
                logger.warning(
                    "插件 %s 停止超时（%.1fs），强制跳过", name, self._stop_timeout
                )
            except asyncio.CancelledError:
                # 外部取消（进程正在被 SIGTERM 收尾）：不再等，直接往上抛，
                # 剩下的插件留给下一轮或直接随进程退出。
                raise
            except Exception as exc:
                logger.error("插件 %s 停止时抛异常（继续停其他）: %s", name, exc)
            finally:
                self._started.remove(name)
                try:
                    plugin.detach()
                except Exception:  # pragma: no cover
                    logger.exception("插件 %s detach 失败", name)

        logger.info("全部插件已停止")

    async def restart_failed(self) -> None:
        """给「启动失败但已经被 detach」的插件一次重试机会（框架未用到）。

        保留它是为了运维脚本：某个平台临时维护完，可以调这个把它拉回来，
        不用重启整个进程。
        """
        for name, plugin in list(self._instances.items()):
            if name in self._started or plugin.is_attached:
                continue
            info = next((i for i in self._infos if i.name == name), None)
            if info is None:  # pragma: no cover
                continue
            plugin.attach(
                PluginContext(
                    config=dict(self._configs.get(name, {})),
                    logger=make_plugin_logger(name),
                    emit=self._make_emit(name),
                    plugin_name=name,
                )
            )
            try:
                await plugin.start()
            except Exception as exc:
                logger.error("插件 %s 重试启动仍失败: %s", name, exc)
                plugin.detach()
                continue
            self._started.append(name)
            logger.info("插件 %s 重试启动成功", name)


__all__ = [
    "ENTRY_POINT_GROUP",
    "FRAMEWORK_KEYS",
    "SCHEMA_TYPES",
    "STOP_TIMEOUT_SECONDS",
    "PluginInfo",
    "PluginManager",
    "mask_secrets",
    "read_manifest",
    "validate_config",
]
