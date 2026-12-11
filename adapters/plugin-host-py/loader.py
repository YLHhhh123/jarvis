"""插件发现与加载。

# 目录约定

    plugins/
      group-guard/
        plugin.toml        # 清单（没有就找 plugin.json）
        main.py            # 入口模块（清单里的 main 可以改名）
        其它文件…          # 插件私有，宿主不管

# 为什么清单要单独一个文件

``Ready`` 帧需要在**加载之前**就知道这个目录是什么插件 —— 清单读失败时
也要能报出"哪个目录坏了"。只靠 import 的话，import 炸了就什么都不知道。

# 单个插件失败不能拖垮宿主

每个插件在独立的 try 里走完"读清单 → import → 找类 → 实例化 → 绑定"。
任何一步抛异常，只把这个插件标成失败，写进 notes，继续下一个。
这条是本模块最重要的性质：92 个插件里坏一个是常态，不是事故。

# 为什么不用 importlib.import_module

``import_module`` 依赖 ``sys.path`` 与包结构，两个插件同名模块会互相覆盖。
这里用 ``spec_from_file_location`` 给每个插件一个唯一的模块名，
插件之间、插件与宿主之间的同名模块互不干扰。
"""

from __future__ import annotations

import importlib.util
import json
import sys
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

import plugin_api
from plugin_api import Registry, PluginRecord

#: 清单文件名，按优先级从高到低找。
MANIFEST_NAMES: tuple[str, ...] = ("plugin.toml", "plugin.json")

#: 清单缺 main 时的默认入口。
DEFAULT_MAIN = "main.py"


class LoaderError(RuntimeError):
    """加载器自身的致命错误（不是单个插件的问题）。"""


@dataclass
class LoadedPlugin:
    """一个插件的加载结果。成功与失败都保留，便于如实汇报。"""

    plugin_id: str
    path: Path
    version: str = ""
    description: str = ""
    ok: bool = False
    error: str = ""
    #: 从清单读到的能力位；空表示"不限"
    capabilities: tuple[str, ...] = ()
    instance: Any = None
    module_name: str = ""

    def as_note(self) -> str:
        return f"插件 {self.plugin_id} 加载失败: {self.error}"


@dataclass
class Manifest:
    """清单的规范化结果。"""

    plugin_id: str
    main: str = DEFAULT_MAIN
    version: str = "0.0.0"
    description: str = ""
    capabilities: tuple[str, ...] = ()
    enabled: bool = True
    raw: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 清单解析
# ---------------------------------------------------------------------------


def find_manifest(plugin_dir: Path) -> Path | None:
    for name in MANIFEST_NAMES:
        candidate = plugin_dir / name
        if candidate.is_file():
            return candidate
    return None


def read_manifest(path: Path) -> Manifest:
    """读清单。格式错、缺字段都抛 ``LoaderError``，由调用方降级成"跳过"。"""
    if not path.is_file():
        raise LoaderError(f"清单不存在: {path}")
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise LoaderError(f"清单读不出来: {path}: {exc}") from exc

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LoaderError(f"清单不是 UTF-8: {path}: {exc}") from exc

    if path.name.endswith(".toml"):
        try:
            import tomllib  # 3.11+ 标准库；3.14 一定有
        except ModuleNotFoundError as exc:  # pragma: no cover - 老 Python 兜底
            raise LoaderError(f"这个 Python 没有 tomllib，请改用 plugin.json: {path}") from exc
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise LoaderError(f"TOML 解析失败 {path}: {exc}") from exc
    else:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise LoaderError(f"JSON 解析失败 {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise LoaderError(f"清单顶层必须是表/对象: {path}")

    # 允许 [plugin] 段，也允许平铺 —— 两种写法都接受，省得作者猜。
    table = data.get("plugin") if isinstance(data.get("plugin"), dict) else data

    plugin_id = table.get("id")
    if not plugin_id or not isinstance(plugin_id, str):
        raise LoaderError(f"清单缺少字符串字段 id: {path}")

    main = table.get("main", DEFAULT_MAIN)
    if not isinstance(main, str) or not main:
        raise LoaderError(f"清单字段 main 必须是非空字符串: {path}")

    version = table.get("version", "0.0.0")
    if not isinstance(version, str):
        version = str(version)

    description = table.get("description", "")
    if not isinstance(description, str):
        description = str(description)

    enabled = table.get("enabled", True)
    if not isinstance(enabled, bool):
        raise LoaderError(f"清单字段 enabled 必须是布尔: {path}")

    caps_raw = table.get("capabilities", ())
    if caps_raw is None:
        caps_raw = ()
    if isinstance(caps_raw, str):
        caps_raw = [caps_raw]
    if not isinstance(caps_raw, (list, tuple)):
        raise LoaderError(f"清单字段 capabilities 必须是字符串数组: {path}")
    capabilities: list[str] = []
    for item in caps_raw:
        if not isinstance(item, str):
            raise LoaderError(f"清单 capabilities 里有非字符串项: {item!r} ({path})")
        if item not in plugin_api.KNOWN_CAPABILITIES:
            raise LoaderError(
                f"清单 capabilities 里有未知能力位 {item!r}（已知: "
                f"{sorted(plugin_api.KNOWN_CAPABILITIES)}）: {path}"
            )
        capabilities.append(item)

    return Manifest(
        plugin_id=plugin_id,
        main=main,
        version=version,
        description=description,
        capabilities=tuple(capabilities),
        enabled=enabled,
        raw=data,
    )


# ---------------------------------------------------------------------------
# 模块导入
# ---------------------------------------------------------------------------


def import_plugin_module(plugin_dir: Path, main: str, module_name: str) -> Any:
    """按文件路径导入插件入口模块。

    插件目录会被临时加进 ``sys.path``，这样插件 import 自己的兄弟模块能用。
    """
    entry = (plugin_dir / main).resolve()
    if not entry.is_file():
        raise LoaderError(f"入口文件不存在: {entry}")
    if not entry.is_relative_to(plugin_dir.resolve()):
        raise LoaderError(f"入口文件越出插件目录: {entry}")

    spec = importlib.util.spec_from_file_location(module_name, entry)
    if spec is None or spec.loader is None:
        raise LoaderError(f"无法为 {entry} 建立 import 规格")

    module = importlib.util.module_from_spec(spec)
    inserted = str(plugin_dir.resolve())
    added = inserted not in sys.path
    if added:
        sys.path.insert(0, inserted)
    # 先登记再执行：插件里若有循环/自引用 import，能拿到半成品而不是报"不存在"。
    previous = sys.modules.get(module_name)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        # 失败要清干净，否则下一次重载会拿到半个模块。
        if previous is None:
            sys.modules.pop(module_name, None)
        else:
            sys.modules[module_name] = previous
        raise
    finally:
        if added:
            try:
                sys.path.remove(inserted)
            except ValueError:  # pragma: no cover - 被插件自己挪走了
                pass
    return module


def _sanitize(part: str) -> str:
    return "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in part)


# ---------------------------------------------------------------------------
# 加载器
# ---------------------------------------------------------------------------


class PluginLoader:
    """扫目录、加载插件、把成功的挂进注册表。"""

    def __init__(
        self,
        plugins_dir: Path | str,
        *,
        registry: Registry | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.plugins_dir = Path(plugins_dir)
        self.registry = registry if registry is not None else plugin_api.default_registry()
        self._log = log if log is not None else (lambda _msg: None)
        self.results: list[LoadedPlugin] = []

    # -- 扫描 ------------------------------------------------------------

    def discover(self) -> list[Path]:
        """列出所有带清单的子目录（按名字排序，保证加载顺序稳定）。"""
        if not self.plugins_dir.is_dir():
            self._log(f"插件目录不存在，按空处理: {self.plugins_dir}")
            return []
        found: list[Path] = []
        for child in sorted(self.plugins_dir.iterdir(), key=lambda p: p.name):
            if not child.is_dir():
                continue
            if child.name.startswith((".", "_")):
                continue
            if find_manifest(child) is None:
                self._log(f"跳过没有清单的目录: {child.name}")
                continue
            found.append(child)
        return found

    # -- 加载 ------------------------------------------------------------

    def load_all(self) -> list[LoadedPlugin]:
        """逐个加载。任何单个插件失败都被吸收成 ``LoadedPlugin(ok=False)``。"""
        self.results = []
        for plugin_dir in self.discover():
            self.results.append(self.load_one(plugin_dir))
        return self.results

    def load_one(self, plugin_dir: Path) -> LoadedPlugin:
        """加载单个插件。这整个函数体是"失败也不外溢"的边界。"""
        result = LoadedPlugin(plugin_id=plugin_dir.name, path=plugin_dir)
        manifest: Manifest | None = None
        try:
            manifest_path = find_manifest(plugin_dir)
            if manifest_path is None:
                raise LoaderError("目录里没有 plugin.toml / plugin.json")
            manifest = read_manifest(manifest_path)
            result.plugin_id = manifest.plugin_id
            result.version = manifest.version
            result.description = manifest.description
            result.capabilities = manifest.capabilities

            if not manifest.enabled:
                result.ok = False
                result.error = "清单 enabled=false，按禁用跳过"
                self._log(f"插件 {manifest.plugin_id} 已禁用，跳过")
                return result

            module_name = f"jarvis_plugin_{_sanitize(manifest.plugin_id)}_{abs(hash(str(plugin_dir.resolve()))) & 0xFFFF:04x}"
            result.module_name = module_name

            before_plugins = set(self.registry.plugins)
            # 关键：导入期间把 loader 的注册表设为"活动"的。
            # 插件作者的装饰器不传 registry，靠这个上下文写对地方。
            with plugin_api.use_registry(self.registry):
                module = import_plugin_module(plugin_dir, manifest.main, module_name)

            # 找到声明了这个 id 的插件类（装饰器已在 import 期写进注册表）。
            record = self.registry.plugins.get(manifest.plugin_id)
            if record is None or record.plugin_id in before_plugins:
                # 没被 @plugin 声明：允许"模块级注册"的写法，但要有内容。
                if not self._has_module_level_registrations(module, manifest):
                    raise LoaderError(
                        f"清单声明了 id={manifest.plugin_id!r}，但入口模块里没有对应的 "
                        f"@plugin(id={manifest.plugin_id!r}) 类，也没有模块级 register_* 调用"
                    )
                result.ok = True
                result.instance = module
                self._log(f"插件 {manifest.plugin_id} 以模块级注册方式加载")
                return result

            if record.cls is None:
                raise LoaderError(f"插件 {manifest.plugin_id} 的注册记录没有类对象")

            instance = record.cls()
            self.registry.bind(manifest.plugin_id, instance)
            record.version = manifest.version
            record.description = manifest.description
            result.instance = instance
            result.ok = True
            self._log(
                f"插件 {manifest.plugin_id} v{manifest.version} 加载完成"
                f"（{len(record.cls.__dict__)} 个直接成员）"
            )
            return result

        except KeyboardInterrupt:  # pragma: no cover - 不该被吞
            raise
        except BaseException as exc:  # noqa: BLE001 - 这里就是要兜住一切
            detail = f"{type(exc).__name__}: {exc}"
            result.ok = False
            result.error = detail
            plugin_id = result.plugin_id
            self.registry.mark_failed(plugin_id, detail)
            self._log(f"插件 {plugin_id} 加载失败，已跳过: {detail}")
            for line in traceback.format_exc().rstrip().splitlines():
                self._log(f"    {line}")
            return result

    def _has_module_level_registrations(self, module: Any, manifest: Manifest) -> bool:
        """入口模块是否用了 ``register_hook`` / ``register_tool`` 之类的显式注册。"""
        for attr in ("register_hook", "register_tool", "register_chat_provider"):
            if hasattr(module, attr):
                return True
        # 也接受插件自建的子注册表，只要它往外暴露了 hook/tool 表。
        return bool(getattr(module, "PLUGIN_MANIFEST", None))

    # -- 汇总 ------------------------------------------------------------

    def summary(self) -> tuple[list[str], list[str]]:
        """``(loaded, notes)``，直接塞进 ``Ready`` 帧。"""
        loaded = self.registry.loaded_ids()
        notes = list(self.registry.warnings)
        for result in self.results:
            if not result.ok:
                notes.append(result.as_note())
        return loaded, notes

    @property
    def failed(self) -> list[LoadedPlugin]:
        return [r for r in self.results if not r.ok]


# ---------------------------------------------------------------------------
# 便捷入口
# ---------------------------------------------------------------------------


def load_plugins(
    plugins_dir: Path | str,
    *,
    registry: Registry | None = None,
    log: Callable[[str], None] | None = None,
) -> PluginLoader:
    """一次性加载，返回 loader（结果都在它身上）。"""
    loader = PluginLoader(plugins_dir, registry=registry, log=log)
    loader.load_all()
    return loader


def ensure_host_importable() -> None:
    """把宿主目录保证在 ``sys.path`` 里。

    插件写 ``from plugin_api import ...`` 时，宿主的模块必须能被找到。
    正常运行时 host.py 所在目录已经在 sys.path（脚本目录），
    但被其它进程以 ``-m`` / 嵌入方式拉起时不一定，所以显式补一次。
    """
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
