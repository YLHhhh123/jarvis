"""插件作者用的装饰器与注册表。

写插件的人只 import 这个模块，不需要碰协议细节 —— 不用知道帧长什么样，
不用知道 stdout 是协议流。

    from plugin_api import plugin, hook, tool, chat_provider

    @plugin(id="group-guard", version="0.1.0", description="群管理守门")
    class GroupGuard:
        @hook("on_llm_request")
        async def gate(self, ctx):
            return Continue()

        @tool("mute_user", "禁言某个用户", {"type": "object", "properties": {}})
        async def mute(self, args):
            return {"ok": True}

        @chat_provider
        async def complete(self, request):
            return ChatReply(content="hi")

# 注册表是可插拔的

``Registry`` 是普通类，不是单例。生产用一个全局实例（``default_registry()``），
测试用 ``Registry()`` 造隔离的新实例 —— 全局状态会让测试互相污染。

``@plugin`` / ``@hook`` / ``@tool`` / ``@chat_provider`` 默认写全局实例，
传 ``registry=`` 可覆盖。

# 装饰器只注册，不执行

装饰器不调用业务函数、不实例化插件类。实例化由 ``loader`` 做，
因为只有 loader 知道"加载失败要跳过"。

钩子与工具帧的**执行**入口在这里留好了（``Registry.bind`` +
``invoke``），但真正收发帧要等内核 v3 定稿 —— 见 README 的"待定"一节。
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence

# 钩子结论直接用协议层的类，**不另立一套**。
#
# 早期版本这里自己定义了 Continue/Modified/Blocked，结果插件作者按文档
# 写 plugin_api.Blocked、宿主按 frames_v3 判 isinstance，两边对不上，
# 拦下会静默失效。协议层（frames_v3）已经是权威定义，这里只做再导出。
#
# 依赖方向是单向的：frames_v3 → frames，本模块 → frames_v3。没有循环。
from frames_v3 import Blocked, Continue, Modified

# ---------------------------------------------------------------------------
# 能力位
# ---------------------------------------------------------------------------

#: 对话能力。``Chat`` 帧的接收方。当前唯一走通的链路。
CAP_CHAT = "chat"
#: 钩子能力。内核 v3 的 ``HookCall`` 帧，已接通。
CAP_HOOKS = "hooks"
#: 工具能力。内核 v3 的 ``ToolCall`` 帧，已接通。
CAP_TOOLS = "tools"

KNOWN_CAPABILITIES: frozenset[str] = frozenset({CAP_CHAT, CAP_HOOKS, CAP_TOOLS})


# ---------------------------------------------------------------------------
# 钩子返回值
# ---------------------------------------------------------------------------


@dataclass
class ChatReply:
    """``chat_provider`` 的返回值。

    ``usage`` / ``model`` / ``saw_finish`` 都是可选项：宿主不知道用量时
    留默认全 0 —— 全 0 表示"没数据"，不要编估算值。
    """

    content: str = ""
    usage: Mapping[str, int] | None = None
    model: str = ""
    saw_finish: bool = True


# ---------------------------------------------------------------------------
# 记录类型
# ---------------------------------------------------------------------------


@dataclass
class PluginRecord:
    """一个已声明插件的元数据 + 类对象（未实例化）。"""

    plugin_id: str
    version: str = "0.0.0"
    description: str = ""
    capabilities: frozenset[str] = KNOWN_CAPABILITIES
    cls: type | None = None
    source: str = ""
    instance: Any = None
    bound: bool = False
    #: 加载阶段的失败说明（非空表示声明成功但加载失败）
    error: str = ""

    @property
    def loaded(self) -> bool:
        return self.bound and not self.error

    def accepts(self, capability: str) -> bool:
        return capability in self.capabilities


@dataclass
class HookRecord:
    """一条钩子注册。``func`` 是声明时的函数，绑定后 ``bound`` 才有值。"""

    plugin_id: str
    hook_name: str
    attr_name: str
    func: Callable[..., Any]
    priority: int = 100
    bound: Callable[..., Any] | None = None

    def callable(self) -> Callable[..., Any]:
        """拿到实际可调用的对象：绑定过就用绑定方法，否则用原函数。"""
        return self.bound if self.bound is not None else self.func


@dataclass
class ToolRecord:
    """一条工具注册。``schema`` 是 JSON Schema，原样透给内核。"""

    plugin_id: str
    name: str
    description: str
    schema: Mapping[str, Any]
    attr_name: str
    func: Callable[..., Any] | None = None
    bound: Callable[..., Any] | None = None
    error: str = ""

    def callable(self) -> Callable[..., Any]:
        return self.bound if self.bound is not None else (self.func or _missing)


@dataclass
class ProviderRecord:
    """一条 ChatProvider 注册。"""

    plugin_id: str
    attr_name: str
    func: Callable[..., Any]
    priority: int = 100
    bound: Callable[..., Any] | None = None
    error: str = ""

    def callable(self) -> Callable[..., Any]:
        return self.bound if self.bound is not None else (self.func or _missing)


def _missing(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError("这个注册项没有可调用的实现（声明有问题，见记录里的 error）")


# ---------------------------------------------------------------------------
# 注册表
# ---------------------------------------------------------------------------


class Registry:
    """插件/钩子/工具/对话能力的注册表。

    刻意做成实例而不是模块级全局：测试需要干净的现场。
    """

    def __init__(self) -> None:
        self.plugins: dict[str, PluginRecord] = {}
        self.hooks: dict[str, list[HookRecord]] = {}
        self.tools: dict[str, ToolRecord] = {}
        self.providers: list[ProviderRecord] = []
        #: 注册过程中的问题（重复 id、非法参数等），由 loader 汇总进 Ready.notes
        self.warnings: list[str] = []

    # -- 声明 ------------------------------------------------------------

    def declare(self, record: PluginRecord) -> PluginRecord:
        if record.plugin_id in self.plugins:
            self.warnings.append(f"插件 id 重复，后一个被忽略: {record.plugin_id}")
            return self.plugins[record.plugin_id]
        self.plugins[record.plugin_id] = record
        return record

    def add_hook(self, record: HookRecord) -> HookRecord:
        bucket = self.hooks.setdefault(record.hook_name, [])
        for existing in bucket:
            if existing.plugin_id == record.plugin_id and existing.attr_name == record.attr_name:
                self.warnings.append(
                    f"钩子重复注册，忽略: {record.plugin_id}.{record.attr_name} -> {record.hook_name}"
                )
                return existing
        bucket.append(record)
        bucket.sort(key=lambda item: item.priority)
        return record

    def add_tool(self, record: ToolRecord) -> ToolRecord:
        if record.name in self.tools:
            self.warnings.append(
                f"工具名冲突，后一个被忽略: {record.name}（{record.plugin_id} 与 "
                f"{self.tools[record.name].plugin_id} 撞名）"
            )
            return self.tools[record.name]
        self.tools[record.name] = record
        return record

    def add_provider(self, record: ProviderRecord) -> ProviderRecord:
        self.providers.append(record)
        self.providers.sort(key=lambda item: item.priority)
        return record

    # -- 绑定（实例化之后） ----------------------------------------------

    def bind(self, plugin_id: str, instance: Any) -> None:
        """把实例绑到该插件的全部注册项上。

        插件方法写成 ``async def self.method(self, ...)``，绑定后就是普通协程方法。
        """
        for record in self.plugins.values():
            if record.plugin_id != plugin_id:
                continue
            record.instance = instance
            record.bound = True
            record.error = ""

        for bucket in self.hooks.values():
            for hook in bucket:
                if hook.plugin_id == plugin_id:
                    hook.bound = getattr(instance, hook.attr_name, None)
                    if hook.bound is None:
                        hook.bound = None
                        self.warnings.append(f"钩子绑定失败: {plugin_id}.{hook.attr_name} 不存在")

        for tool in self.tools.values():
            if tool.plugin_id == plugin_id:
                tool.bound = getattr(instance, tool.attr_name, None)
                if tool.bound is None:
                    tool.error = f"实例上没有方法 {tool.attr_name}"
                    self.warnings.append(f"工具绑定失败: {plugin_id}.{tool.attr_name}")

        for provider in self.providers:
            if provider.plugin_id == plugin_id:
                provider.bound = getattr(instance, provider.attr_name, None)
                if provider.bound is None:
                    provider.error = f"实例上没有方法 {provider.attr_name}"
                    self.warnings.append(f"ChatProvider 绑定失败: {plugin_id}.{provider.attr_name}")

    def mark_failed(self, plugin_id: str, message: str) -> None:
        """标记某个插件加载失败。它的注册项保留但不可用。"""
        record = self.plugins.get(plugin_id)
        if record is not None:
            record.error = message
            record.bound = False
        for tool in self.tools.values():
            if tool.plugin_id == plugin_id:
                tool.error = message
        for provider in self.providers:
            if provider.plugin_id == plugin_id:
                provider.error = message

    # -- 查询 ------------------------------------------------------------

    def loaded_ids(self) -> list[str]:
        """加载成功、可以对外宣称的插件 id。顺序稳定（声明序）。"""
        return [pid for pid, rec in self.plugins.items() if rec.loaded]

    def failed(self) -> list[tuple[str, str]]:
        return [(pid, rec.error) for pid, rec in self.plugins.items() if rec.error]

    def hooks_for(self, hook_name: str, *, capability: str | None = None) -> list[HookRecord]:
        records = list(self.hooks.get(hook_name, ()))
        if capability is None:
            return records
        return [r for r in records if self._plugin_accepts(r.plugin_id, capability)]

    def get_tool(self, name: str, *, capability: str | None = None) -> ToolRecord | None:
        record = self.tools.get(name)
        if record is None:
            return None
        if capability is not None and not self._plugin_accepts(record.plugin_id, capability):
            return None
        return record

    def usable_providers(self, *, capability: str | None = None) -> list[ProviderRecord]:
        return [
            p
            for p in self.providers
            if not p.error and self._plugin_accepts(p.plugin_id, capability or CAP_CHAT)
        ]

    def _plugin_accepts(self, plugin_id: str, capability: str) -> bool:
        record = self.plugins.get(plugin_id)
        if record is None:
            # 模块级注册（没有 @plugin 包裹）默认按全能力处理。
            return True
        if record.error:
            return False
        return record.accepts(capability)

    # -- 按 Hello.wants 过滤 ---------------------------------------------

    def describe_for(self, wants: Sequence[str]) -> dict[str, list[str]]:
        """按内核声明的 wants 说明这个宿主能提供什么。

        ``wants`` 为空表示"你有的全加载"（协议里就是这样定义的）。
        这个结果只影响 ``Ready`` 帧的措辞，不改变已经加载的插件 ——
        加载失败与能力不匹配是两件事，混在一起会让排查变难。
        """
        wanted = [w for w in wants if w]
        if not wanted:
            wanted = sorted(KNOWN_CAPABILITIES)
        offered: dict[str, list[str]] = {}
        for capability in wanted:
            if capability == CAP_CHAT:
                offered[CAP_CHAT] = [p.plugin_id for p in self.usable_providers()]
            elif capability == CAP_HOOKS:
                ids = {h.plugin_id for bucket in self.hooks.values() for h in bucket}
                offered[CAP_HOOKS] = sorted(ids)
            elif capability == CAP_TOOLS:
                offered[CAP_TOOLS] = sorted({t.plugin_id for t in self.tools.values()})
            else:
                offered[capability] = []
        return offered


_DEFAULT_REGISTRY = Registry()

#: 当前"活动"注册表。插件 import 期间由 ``use_registry()`` 临时指向 loader 的
#: 实例 —— 插件作者写 ``@plugin(...)`` 时不该知道注册表从哪来，而 loader
#: 又必须能拿到独立的实例（测试要隔离）。这个上下文就是两者的桥。
_ACTIVE_REGISTRY: Registry | None = None


def default_registry() -> Registry:
    """进程级默认注册表。没有活动注册表时装饰器写这里。"""
    return _DEFAULT_REGISTRY


def active_registry() -> Registry:
    """当前应该被写入的注册表：活动 > 默认。"""
    return _ACTIVE_REGISTRY if _ACTIVE_REGISTRY is not None else _DEFAULT_REGISTRY


def use_registry(registry: Registry) -> "_UseRegistry":
    """在 ``with`` 块里把 ``registry`` 设成活动注册表。

    loader 导入插件前调用它。没有这一层的话，插件写进默认注册表、
    宿主拿着另一个空注册表去查，症状是"插件明明 import 成功了却查不到"——
    这个 bug 我在第一次端到端跑的时候就踩到了。
    """
    return _UseRegistry(registry)


class _UseRegistry:
    def __init__(self, registry: Registry) -> None:
        self._registry = registry
        self._previous: Registry | None = None

    def __enter__(self) -> Registry:
        global _ACTIVE_REGISTRY
        self._previous = _ACTIVE_REGISTRY
        _ACTIVE_REGISTRY = self._registry
        return self._registry

    def __exit__(self, *_exc: Any) -> None:
        global _ACTIVE_REGISTRY
        _ACTIVE_REGISTRY = self._previous


def reset_default_registry() -> Registry:
    """换一个干净的全局注册表。只给测试/热重载用。"""
    global _DEFAULT_REGISTRY
    _DEFAULT_REGISTRY = Registry()
    return _DEFAULT_REGISTRY


# ---------------------------------------------------------------------------
# 装饰器标记属性
# ---------------------------------------------------------------------------

_MARK_HOOK = "__plugin_hook__"
_MARK_TOOL = "__plugin_tool__"
_MARK_PROVIDER = "__plugin_provider__"


def _mark(func: Callable[..., Any], attr: str, value: Any) -> None:
    markers = getattr(func, attr, None)
    if markers is None:
        markers = []
        setattr(func, attr, markers)
    markers.append(value)


def _resolve_registry(registry: Registry | None) -> Registry:
    # 显式传了就用传的；否则跟随活动注册表（loader 导入期会临时切换）。
    return registry if registry is not None else active_registry()


# ---------------------------------------------------------------------------
# 装饰器
# ---------------------------------------------------------------------------


def plugin(
    *,
    id: str,  # noqa: A002 - 与协议/文档里的字段名保持一致
    version: str = "0.0.0",
    description: str = "",
    capabilities: Iterable[str] | None = None,
    registry: Registry | None = None,
) -> Callable[[type], type]:
    """声明一个插件类。

    只做注册：记下元数据，扫描类里被 ``@hook`` / ``@tool`` /
    ``@chat_provider`` 标过的方法，把元数据写进注册表。**不实例化**。
    """
    if not id or not isinstance(id, str):
        raise ValueError("plugin(id=...) 必须是非空字符串")
    if not isinstance(version, str):
        raise ValueError(f"plugin(id={id!r}, version=...) 必须是字符串，收到 {type(version).__name__}")

    caps: frozenset[str] = KNOWN_CAPABILITIES
    if capabilities is not None:
        picked = frozenset(capabilities)
        unknown = picked - KNOWN_CAPABILITIES
        if unknown:
            raise ValueError(f"plugin(id={id!r}) 声明了未知能力位: {sorted(unknown)}")
        caps = picked

    def decorator(cls: type) -> type:
        reg = _resolve_registry(registry)
        record = reg.declare(
            PluginRecord(
                plugin_id=id,
                version=version,
                description=description,
                capabilities=caps,
                cls=cls,
                source=getattr(cls, "__module__", ""),
            )
        )
        # 声明成功才扫描成员：id 重复时不该把半套注册灌进去。
        if record.cls is cls:
            _scan_members(reg, record, cls)
        return cls

    return decorator


def _scan_members(reg: Registry, record: PluginRecord, cls: type) -> None:
    """扫描类成员，把带标记的方法登记进注册表。"""
    seen: set[str] = set()
    for klass in reversed(cls.__mro__):
        for attr_name, attr in vars(klass).items():
            if attr_name in seen:
                continue
            seen.add(attr_name)
            if not callable(attr):
                continue
            for hook_name, priority in getattr(attr, _MARK_HOOK, ()) or ():
                reg.add_hook(
                    HookRecord(
                        plugin_id=record.plugin_id,
                        hook_name=hook_name,
                        attr_name=attr_name,
                        func=attr,
                        priority=priority,
                    )
                )
            for tool_name, tool_desc, tool_schema in getattr(attr, _MARK_TOOL, ()) or ():
                reg.add_tool(
                    ToolRecord(
                        plugin_id=record.plugin_id,
                        name=tool_name,
                        description=tool_desc,
                        schema=tool_schema,
                        attr_name=attr_name,
                        func=attr,
                    )
                )
            for priority in getattr(attr, _MARK_PROVIDER, ()) or ():
                reg.add_provider(
                    ProviderRecord(
                        plugin_id=record.plugin_id,
                        attr_name=attr_name,
                        func=attr,
                        priority=priority,
                    )
                )


def hook(name: str, *, priority: int = 100, registry: Registry | None = None) -> Callable[[Any], Any]:
    """标记一个钩子方法。

    内核 v3 才有 ``HookCall`` 帧，所以这里**只登记**，不接协议。
    ``priority`` 小的先跑（与注册表排序一致）。
    """
    if not name or not isinstance(name, str):
        raise ValueError("hook(name=...) 必须是非空字符串")

    def decorator(func: Any) -> Any:
        if not callable(func):
            raise TypeError(f"@hook({name!r}) 只能用在可调用对象上，收到 {type(func).__name__}")
        _mark(func, _MARK_HOOK, (name, int(priority)))
        return func

    return decorator


def tool(
    name: str,
    description: str = "",
    schema: Mapping[str, Any] | None = None,
    *,
    registry: Registry | None = None,
) -> Callable[[Any], Any]:
    """标记一个工具方法。

    ``schema`` 是参数的 JSON Schema，原样透给内核；缺省给一个空对象 schema。
    内核 v3 才有 ``ToolCall`` 帧，所以这里只登记。
    """
    if not name or not isinstance(name, str):
        raise ValueError("tool(name=...) 必须是非空字符串")
    if schema is None:
        schema = {"type": "object", "properties": {}}
    if not isinstance(schema, Mapping):
        raise TypeError(f"tool({name!r}, schema=...) 必须是 dict，收到 {type(schema).__name__}")

    def decorator(func: Any) -> Any:
        if not callable(func):
            raise TypeError(f"@tool({name!r}) 只能用在可调用对象上，收到 {type(func).__name__}")
        _mark(func, _MARK_TOOL, (name, description, dict(schema)))
        return func

    return decorator


def chat_provider(func: Any = None, *, priority: int = 100, registry: Registry | None = None) -> Any:
    """标记一个 ChatProvider 方法。这是当前唯一真正接上 ``Chat`` 帧的能力。"""
    if func is not None and not callable(func):
        raise TypeError(f"@chat_provider 只能用在可调用对象上，收到 {type(func).__name__}")
    if func is not None:
        _mark(func, _MARK_PROVIDER, int(priority))
        return func

    def decorator(inner: Any) -> Any:
        if not callable(inner):
            raise TypeError(f"@chat_provider 只能用在可调用对象上，收到 {type(inner).__name__}")
        _mark(inner, _MARK_PROVIDER, int(priority))
        return inner

    return decorator


# ---------------------------------------------------------------------------
# 显式注册（不走装饰器时用）
# ---------------------------------------------------------------------------


def register_hook(
    hook_name: str,
    func: Callable[..., Any],
    *,
    plugin_id: str = "<module>",
    priority: int = 100,
    registry: Registry | None = None,
) -> HookRecord:
    return _resolve_registry(registry).add_hook(
        HookRecord(
            plugin_id=plugin_id,
            hook_name=hook_name,
            attr_name=getattr(func, "__name__", "<lambda>"),
            func=func,
            priority=priority,
        )
    )


def register_tool(
    name: str,
    func: Callable[..., Any],
    *,
    description: str = "",
    schema: Mapping[str, Any] | None = None,
    plugin_id: str = "<module>",
    registry: Registry | None = None,
) -> ToolRecord:
    return _resolve_registry(registry).add_tool(
        ToolRecord(
            plugin_id=plugin_id,
            name=name,
            description=description,
            schema=dict(schema or {"type": "object", "properties": {}}),
            attr_name=getattr(func, "__name__", "<lambda>"),
            func=func,
        )
    )


def register_chat_provider(
    func: Callable[..., Any],
    *,
    plugin_id: str = "<module>",
    priority: int = 100,
    registry: Registry | None = None,
) -> ProviderRecord:
    return _resolve_registry(registry).add_provider(
        ProviderRecord(
            plugin_id=plugin_id,
            attr_name=getattr(func, "__name__", "<lambda>"),
            func=func,
            priority=priority,
        )
    )


# ---------------------------------------------------------------------------
# 调用辅助
# ---------------------------------------------------------------------------


async def invoke(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """调用一个可能是同步、也可能是异步的插件方法。

    插件作者写 sync 是合法的（简单业务没必要 async），宿主不能因此崩。
    同步函数如果返回 awaitable 也照样 await 掉。
    """
    result = func(*args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


def run_sync(coro: Awaitable[Any]) -> Any:
    """在没有事件循环的线程里把协程跑完。

    测试与 ``python -c`` 场景用；宿主主循环本身是 asyncio，不需要这个。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)  # type: ignore[arg-type]
    raise RuntimeError("当前线程已有运行中的事件循环，不能用 run_sync；请直接 await")


def collect_plugin_summary(registry: Registry) -> tuple[list[str], list[str]]:
    """给 ``Ready`` 帧用的 ``(loaded, notes)``。

    notes 里如实写失败原因和注册告警 —— 内核侧看到的"插件不全"
    必须能在日志里对上号。
    """
    loaded = registry.loaded_ids()
    notes: list[str] = list(registry.warnings)
    for plugin_id, error in registry.failed():
        notes.append(f"插件加载失败 {plugin_id}: {error}")
    return loaded, notes
