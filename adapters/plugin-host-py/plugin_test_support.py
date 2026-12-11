"""插件测试的共用工具（不属于宿主，宿主代码一行没改）。

三件事：

1. ``load_plugin_module`` —— 按路径加载插件 ``main.py``，给每个插件一个唯一
   模块名。**不能用 ``import main``**：七个插件目录里都有 ``main.py``，
   ``unittest discover`` 在同一个进程里跑完全部用例，第二个 ``import main``
   会拿到第一个的模块对象（sys.modules 命中），于是七个插件互相串味。
2. ``activate`` —— 把插件类重放进一个**隔离的** ``Registry``，返回
   ``(registry, Shell)``。全局注册表会让用例互相污染，而 loader 生产路径
   本来就是"每个 loader 一个 registry"。
3. ``RecordingClient`` —— 假的平台客户端。记下每次 ``call`` 的动作与参数，
   未声明的动作**按协议抛 ``PlatformCapabilityMissing``**（而不是返回 None），
   这样"缺能力"这条路径在测试里和在真正宿主里走的是同一段代码。
"""

from __future__ import annotations

import importlib.util
import inspect
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

HOST_DIR = Path(__file__).resolve().parent
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

import platform_api  # noqa: E402
import plugin_api  # noqa: E402


# ---------------------------------------------------------------------------
# 加载插件模块
# ---------------------------------------------------------------------------


def load_plugin_module(plugin_dir: Path | str, alias: str | None = None) -> Any:
    """按文件路径加载 ``<plugin_dir>/main.py``，返回模块对象。

    模块名形如 ``jarvis_test_tg_kit``，互不冲突。
    """
    directory = Path(plugin_dir).resolve()
    entry = directory / "main.py"
    if not entry.is_file():
        raise FileNotFoundError(f"插件入口不存在: {entry}")
    name = f"jarvis_test_{alias or directory.name}".replace("-", "_").replace(".", "_")

    existing = sys.modules.get(name)
    if existing is not None:
        return existing

    spec = importlib.util.spec_from_file_location(name, entry)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法为 {entry} 建立 import 规格")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    inserted = str(directory)
    added = inserted not in sys.path
    if added:
        sys.path.insert(0, inserted)
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    finally:
        if added:
            try:
                sys.path.remove(inserted)
            except ValueError:
                pass
    return module


# ---------------------------------------------------------------------------
# 隔离注册表 + 调用壳
# ---------------------------------------------------------------------------


class Shell:
    """在一个隔离注册表里跑插件的工具方法。"""

    def __init__(self, module: Any, plugin_id: str, cls: type, capabilities: Iterable[str]) -> None:
        self.registry = plugin_api.Registry()
        self.plugin_id = plugin_id
        self.cls = cls
        with plugin_api.use_registry(self.registry):
            record = plugin_api.PluginRecord(
                plugin_id=plugin_id,
                version=getattr(module, "VERSION", "0.0.0"),
                capabilities=frozenset(capabilities),
                cls=cls,
                source=getattr(module, "__name__", ""),
            )
            self.registry.declare(record)
            plugin_api._scan_members(self.registry, record, cls)
        self.instance = cls()
        self.registry.bind(plugin_id, self.instance)

    def tool_names(self) -> list[str]:
        return sorted(name for name, rec in self.registry.tools.items() if rec.plugin_id == self.plugin_id)

    def call(self, tool_name: str, args: Mapping[str, Any] | None = None) -> Any:
        """同步调用一个工具，返回它的结果（异常照原样抛）。"""
        record = self.registry.tools.get(tool_name)
        if record is None:
            raise KeyError(f"插件 {self.plugin_id} 没有工具 {tool_name!r}；有: {self.tool_names()}")
        func = record.callable()
        coro = plugin_api.invoke(func, dict(args or {}))
        return plugin_api.run_sync(coro)


def activate(
    module: Any,
    plugin_id: str | None = None,
    cls: type | None = None,
    capabilities: Iterable[str] | None = None,
) -> Shell:
    """按插件的 ``@plugin`` 元数据建隔离现场，返回调用壳。"""
    pid = plugin_id or getattr(module, "PLUGIN_ID")
    klass = cls
    if klass is None:
        record = plugin_api.default_registry().plugins.get(pid)
        if record is None or record.cls is None:
            raise RuntimeError(f"模块里没有找到 id={pid!r} 的 @plugin 类")
        klass = record.cls
    caps = list(capabilities) if capabilities is not None else [plugin_api.CAP_TOOLS]
    return Shell(module, pid, klass, caps)


# ---------------------------------------------------------------------------
# 假平台客户端
# ---------------------------------------------------------------------------


class RecordingClient:
    """记录型假客户端。

    ``supported`` 是它声称支持的动作；``results`` 给出每个动作的返回值
    （常量，或 ``( **params ) -> value`` 的可调用对象，可以返回 awaitable）。
    未声明的动作**抛 ``PlatformCapabilityMissing``** —— 与
    ``platform_api.call`` 的契约一致。
    """

    def __init__(
        self,
        supported: Iterable[str] = (),
        results: Mapping[str, Any] | None = None,
    ) -> None:
        self.supported = set(supported)
        self.results: dict[str, Any] = dict(results or {})
        self.calls: list[tuple[str, dict[str, Any]]] = []

    # -- PlatformClient --------------------------------------------------
    def supports(self, action: str) -> bool:
        return action in self.supported

    async def call(self, action: str, /, **params: Any) -> Any:
        self.calls.append((action, dict(params)))
        if action not in self.supported:
            raise platform_api.PlatformCapabilityMissing(
                action,
                params=platform_api.spec(action).params if action in platform_api.CATALOG else (),
                detail="RecordingClient 未声明支持该动作",
                attempted=params,
            )
        handler = self.results.get(action)
        if callable(handler):
            value = handler(**params)
        else:
            value = handler
        if inspect.isawaitable(value):
            return await value
        return value

    # -- 断言辅助 --------------------------------------------------------
    def actions(self) -> list[str]:
        return [action for action, _params in self.calls]

    def params_of(self, action: str) -> list[dict[str, Any]]:
        return [params for name, params in self.calls if name == action]

    def count(self, action: str) -> int:
        return len(self.params_of(action))

    def reset(self) -> None:
        self.calls.clear()


@contextmanager
def fake_platform(client: Any) -> Iterator[Any]:
    """临时把 ``client`` 装成平台客户端，退出时恢复默认（不支持）。"""
    previous = platform_api.set_client(client)
    try:
        yield client
    finally:
        platform_api.set_client(previous)


def unsupported_platform() -> Iterator[None]:
    """确保当前是"没有平台能力"的默认客户端。"""
    platform_api.reset_client()
    return None


# ---------------------------------------------------------------------------
# 便捷：常用假上下文
# ---------------------------------------------------------------------------


def tg_context(**overrides: Any) -> dict[str, Any]:
    base = {
        "platform": "telegram",
        "chat_id": "-1001234567890#42",
        "group_id": "-1001234567890#42",
        "sender_id": "123456789",
        "message_id": 777,
        "reply_message_id": None,
        "is_private": False,
        "is_admin": False,
        "role": "member",
    }
    base.update(overrides)
    return base


def qq_context(**overrides: Any) -> dict[str, Any]:
    base = {
        "platform": "aiocqhttp",
        "chat_id": "987654321",
        "group_id": "987654321",
        "sender_id": "111222333",
        "self_id": "999888777",
        "message_id": 42,
        "role": "admin",
        "is_admin": True,
        "at_ids": [],
        "message_text": "",
    }
    base.update(overrides)
    return base


def fake_clock(start: float = 1000.0, step: float = 0.0) -> Callable[[], float]:
    """可推进的假时钟。每次调用前进 ``step`` 秒。"""
    state = {"now": float(start)}

    def clock() -> float:
        value = state["now"]
        state["now"] += step
        return value

    clock.state = state  # type: ignore[attr-defined]
    clock.advance = lambda seconds: state.__setitem__("now", state["now"] + seconds)  # type: ignore[attr-defined]
    return clock
