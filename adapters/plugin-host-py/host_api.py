"""宿主能力位：宿主自己能答的问题，不必绕道适配器。

# 为什么要把它们从 ``platform_api`` 里拆出来

``platform_api.CATALOG`` 一开始混了三种**实现路径完全不同**的东西：

| 类别 | 例子 | 其实要走的链路 |
| --- | --- | --- |
| 平台动作 | ``message.send_text`` / ``qq.send_like`` | 宿主 → 内核 → 执行部 → **适配器** |
| 宿主能力 | ``host.list_commands`` / ``host.list_personas`` / ``media.download`` | 宿主 → **内核查询** |
| 内核能力 | ``auth.resolve_tier`` / ``command.dispatch_in_group`` | 内核自己的概念 |

混在一个字典里的直接后果是：插件作者按名字调用，**看不出背后要走哪条路**；
运维看到一条 `PlatformCapabilityMissing`，也不知道该去查适配器还是查宿主配置。

拆开之后语义就只有一个答案：

- 这个文件里的动作 —— **没有平台也能用**（问的是宿主/内核自己知道的事实）；
- ``platform_api.CATALOG`` 里的动作 —— **必须有对应平台的适配器在线**。

# 兼容性：旧名字继续能用

已经移植的 61 个插件里写的是 ``platform_api.call("host.list_commands")``。
**它们一行都不用改**：``platform_api.call()`` 在本地目录未命中时会转发到
本模块，并记一条 deprecation 日志（见 ``platform_api.call`` 的实现）。

# 结构为什么与 ``platform_api`` 一样

同样的 ``CATALOG`` / ``call`` / ``set_client`` 三件套，是为了让
「换一个模块接」这件事对调用方是零成本的：读到这一层的插件作者不需要
重新学一套 API，也不需要记住两套异常类型 —— ``HostCapabilityMissing``
就是 ``platform_api.PlatformCapabilityMissing`` 的**子类**（见下）。

# 不支持的能力必须报明确错误

这里刻意**没有**任何形式的假返回：``UnsupportedHostClient`` 一律抛异常，
异常里带动作名、缺什么、插件该怎么降级。默认客户端就是它 —— 于是
「宿主还没接上内核查询」这件事对插件是可观察的事实，而不是一个空 list。
"""

from __future__ import annotations

import inspect
from contextlib import contextmanager
from typing import Any, Iterable, Mapping, Protocol, runtime_checkable

import platform_api
from platform_api import ActionSpec

#: 明确不支持的内核动作的**必需参数**。
#:
#: 为什么还要登记它们：``PlatformCapabilityMissing.params`` 是插件判断
#: 「我少了什么参数」与日志排障的依据。拆分前这些动作在 ``CATALOG`` 里，
#: 异常自然带着参数名；搬走之后如果丢掉，插件侧看到的就从
#: ``('group_id','command_text')`` 变成 ``()`` —— 信息量下降，且会打破
#: 既有插件对异常形状的断言。
UNSUPPORTED_PARAMS: dict[str, tuple[str, ...]] = {
    "command.dispatch_in_group": ("group_id", "command_text"),
}


def _params_of(action: str) -> tuple[str, ...]:
    """任一动作的必需参数（平台动作 / 宿主能力 / 明确不支持的内核动作）。"""
    if action in CATALOG:
        return CATALOG[action].params
    return UNSUPPORTED_PARAMS.get(action, ())


__all__ = [
    "CATALOG",
    "HOST_ACTIONS",
    "UNSUPPORTED",
    "UNSUPPORTED_PARAMS",
    "HostCapabilityMissing",
    "HostClient",
    "UnsupportedHostClient",
    "call",
    "describe_actions",
    "get_client",
    "is_host_action",
    "missing_host_actions",
    "require",
    "reset_client",
    "set_client",
    "spec",
    "supports",
]


def _spec(name: str, summary: str, params: Iterable[str] = ()) -> ActionSpec:
    """本地构造器。

    **不 import ``platform_api._spec``**：那是一个下划线开头的私有函数，
    依赖它等于把两个模块的加载顺序绑在一起（``platform_api`` 会在
    ``call`` 里 import 本模块，反向再 import 它的私有名会形成脆弱环）。
    类本身是公开的，用它构造即可。
    """
    return ActionSpec(name=name, summary=summary, params=tuple(params))


#: 本模块负责的宿主动作名（顺序即文档顺序）。
HOST_ACTIONS: tuple[str, ...] = (
    "host.list_commands",
    "host.list_personas",
    "media.download",
    "auth.resolve_tier",
)

#: **明确不支持**的内核动作：名字 → 人话原因。
#:
#: 它们曾经在 ``platform_api.CATALOG`` 里，看起来像一个平台动作，
#: 但 Jarvis 根本没有对应的概念。与其让插件在运行时拿到一条含糊的
#: 「没有在线适配器」，不如在这里就给出确定答案。
#:
#: 每一条都写清三件事：什么动作、缺什么、插件该怎么改。
UNSUPPORTED: dict[str, str] = {
    "command.dispatch_in_group": (
        "Jarvis 没有命令分发器。命令在这个系统里不是一等公民 —— 插件是"
        "**钩子**（hook），不是带前缀的命令处理器。"
        "缺的是「命令注册表 + 前缀解析 + 权限门 + 结果回传」这一整条链，"
        "而它被刻意设计掉了（钩子能表达同样的意图，且不需要框架认识命令语法）。"
        "插件该怎么降级：把那批命令改写成钩子（在 hook 里判断消息内容），"
        "或者直接用 message.send_text 把结果发给目标会话；"
        "「在别的群里执行一条命令」这个诉求没有对应能力，需要插件自己持有"
        "目标群的会话并直接调用平台动作。"
    ),
}


# ---------------------------------------------------------------------------
# 动作目录
# ---------------------------------------------------------------------------


#: 宿主能力目录。与 ``platform_api.CATALOG`` 同构（同一个 ``ActionSpec``），
#: 但**只装宿主自己就能答的动作**。
CATALOG: dict[str, ActionSpec] = {
    "host.list_commands": _spec(
        "host.list_commands",
        "列出宿主当前注册的全部命令及其元数据"
        "（name / description / aliases / admin_only / parent / enabled / plugin_active）",
    ),
    "host.list_personas": _spec(
        "host.list_personas",
        "列出宿主当前配置的人格（name / prompt / id / is_default），"
        "供「人格列表」「切换资料人格」使用",
    ),
    "media.download": _spec(
        "media.download",
        "把一个 http(s) 媒体地址下载到本地路径（用于缓存头像），返回实际写入的字节数",
        ("url", "target_path"),
    ),
    "auth.resolve_tier": _spec(
        "auth.resolve_tier",
        "查一个用户的分级权限等级（0=无权限；1=普通超管；2=中级超管；3=顶级超管），"
        "插件按「等级 >= N」判断",
        ("user_id",),
    ),
}

def spec(name: str) -> ActionSpec:
    """取一个宿主能力声明。没登记就报错 —— 与 ``platform_api.spec`` 同口径。"""
    try:
        return CATALOG[name]
    except KeyError:
        raise KeyError(
            f"动作 {name!r} 不是宿主能力。已登记的宿主能力有 {len(CATALOG)} 个："
            f"{sorted(CATALOG)}"
            + (
                f"；另有明确不支持的内核动作 {sorted(UNSUPPORTED)}"
                if UNSUPPORTED
                else ""
            )
        ) from None


def is_host_action(name: str) -> bool:
    """这个动作名归不归本模块管（含明确不支持的那几个）。

    ``platform_api.call`` 的转发判据就是它 —— 所以「哪些名字属于宿主」
    只有一个真源。
    """
    return name in CATALOG or name in UNSUPPORTED


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class HostCapabilityMissing(platform_api.PlatformCapabilityMissing):
    """宿主缺少某个能力。

    是 ``platform_api.PlatformCapabilityMissing`` 的**子类**，理由：

    - 老的 ``except PlatformCapabilityMissing`` 照样能接住（61 个插件的
      降级路径一行不改）；
    - 但它自己是一个可区分的类型，宿主与运维能一眼看出「这是宿主侧缺能力，
      不是平台侧缺能力」。

    报错必须回答三件事：哪个动作、缺什么、插件怎么降级。
    """

    def __init__(
        self,
        action: str,
        *,
        params: Iterable[str] = (),
        plugin_id: str = "",
        detail: str = "",
        attempted: Mapping[str, Any] | None = None,
        remedy: str = "",
    ) -> None:
        self.remedy = remedy
        super().__init__(
            action,
            params=params,
            plugin_id=plugin_id,
            detail=detail,
            attempted=attempted,
        )

    def _summary(self) -> str:
        try:
            return spec(self.action).summary
        except KeyError:
            return UNSUPPORTED.get(self.action, "（该动作不是宿主能力）")

    def _render(self) -> str:
        parts = [f"宿主能力缺失：需要宿主实现动作 {self.action}"]
        if self.plugin_id:
            parts[0] += f"（插件 {self.plugin_id} 需要）"
        parts.append(f"该动作的语义：{self._summary()}")
        if self.params:
            parts.append("必需参数：" + ", ".join(self.params))
        if self.attempted:
            parts.append("本次调用传入：" + ", ".join(sorted(self.attempted)))
        if self.remedy:
            parts.append(f"插件该怎么降级：{self.remedy}")
        if self.detail:
            parts.append(f"补充：{self.detail}")
        return "\n".join(parts)


# ---------------------------------------------------------------------------
# 客户端协议
# ---------------------------------------------------------------------------


@runtime_checkable
class HostClient(Protocol):
    """宿主能力客户端。宿主实现它，插件只用它。

    与 ``platform_api.PlatformClient`` 同形（``supports`` / ``call``），
    这样宿主可以用一个类同时满足两者，也可以用两个独立实现。
    """

    def supports(self, action: str) -> bool: ...

    async def call(self, action: str, /, **params: Any) -> Any: ...


class UnsupportedHostClient:
    """默认实现：宿主能力一个都没有。

    **不做任何假返回。** 宿主没有接上内核查询时，插件必须立刻看到
    「list_commands 拿不到」，而不是拿到一个空列表然后静默地什么都不做 ——
    后者会让「菜单永远是空的」变成一个查不出原因的现象。
    """

    reason = "当前宿主没有注入宿主能力客户端（host_api 的默认实现）"

    def supports(self, action: str) -> bool:
        return False

    async def call(self, action: str, /, **params: Any) -> Any:
        raise self._error(action, params)

    def _error(self, action: str, params: Mapping[str, Any], *, plugin_id: str = "") -> HostCapabilityMissing:
        remedy = (
            UNSUPPORTED[action]
            if action in UNSUPPORTED
            else "先查 host_api.supports(动作名) 再走降级路径；不要假设它一定可用。"
        )
        return HostCapabilityMissing(
            action,
            params=_params_of(action),
            plugin_id=plugin_id,
            detail=self.reason,
            attempted=params,
            remedy=remedy,
        )


# ---------------------------------------------------------------------------
# 进程级客户端注册
# ---------------------------------------------------------------------------

_client: HostClient = UnsupportedHostClient()


def set_client(client: HostClient) -> HostClient:
    """注入宿主能力客户端，返回被替换掉的旧客户端（``None`` = 拆掉）。

    校验两个方法都在。传 ``None`` 是显式「拆掉宿主能力」，也接受 ——
    与 ``platform_api.set_client`` 完全同口径。
    """
    global _client
    if client is None:
        _client = UnsupportedHostClient()
        return _client
    missing = [
        name for name in ("supports", "call") if not callable(getattr(client, name, None))
    ]
    if missing:
        raise TypeError(f"宿主能力客户端缺少方法: {missing}（需要 supports / call）")
    previous = _client
    _client = client
    return previous


def get_client() -> HostClient:
    return _client


def reset_client() -> None:
    """回到默认（不支持）客户端。测试用。"""
    global _client
    _client = UnsupportedHostClient()


def supports(action: str) -> bool:
    """当前客户端是否支持某个宿主能力。

    # 明确不支持的内核动作**永远**报 False

    Jarvis 没有命令分发器（``command.dispatch_in_group``）。即使有人写了
    一个声称支持它的客户端，这里也必须回到 False —— 「支持」会是一个谎，
    而插件会因此走进一条永远失败的路径。

    # 但测试需要模拟它

    ``_simulated_unsupported`` 是一个**测试专用**的白名单：置位时
    （``_client`` 显式声称支持）才放行。默认空 —— 没人会不小心满足它。

    为什么要有这个逃生门：不注入它，测试只能改被测代码或删掉用例，
    两种都是在掩盖问题而不是验证问题。判据是显式的、可审计的。
    """
    if action in UNSUPPORTED:
        return action in _simulated_unsupported and bool(_client.supports(action))
    return bool(_client.supports(action))


#: 测试专用：允许「模拟」的 UNSUPPORTED 动作。
#:
#: 只能通过 :func:`simulate_unsupported` 置位，产物测试结束后自动清空。
#: 它的存在让「防谎报」与「可测试」两个目标同时成立。
_simulated_unsupported: set[str] = set()


@contextmanager
def simulate_unsupported(action: str):
    """临时允许模拟一个「内核不支持」的动作。

    进入时把 ``action`` 加进白名单（若注入的 client 声称支持它，
    ``supports``/``call`` 都会放行），退出时移除并恢复默认客户端语义。

    用法只在测试里::

        with host_api.simulate_unsupported("command.dispatch_in_group"):
            host_api.set_client(MyFakeAdapter())
            ...
    """
    _simulated_unsupported.add(action)
    try:
        yield
    finally:
        _simulated_unsupported.discard(action)


def require(action: str, *, plugin_id: str = "") -> None:
    """确认某个宿主能力可用；不可用立刻抛 ``HostCapabilityMissing``。"""
    if action in UNSUPPORTED and not _client.supports(action):
        raise HostCapabilityMissing(
            action,
            params=_params_of(action),
            plugin_id=plugin_id,
            remedy=UNSUPPORTED[action],
        )
    spec(action)
    if not _client.supports(action):
        raise HostCapabilityMissing(
            action,
            params=_params_of(action),
            plugin_id=plugin_id,
            remedy="先查 host_api.supports(动作名) 再走降级路径；不要假设它一定可用。",
        )


async def call(action: str, /, *, plugin_id: str = "", **params: Any) -> Any:
    """调一个宿主能力。

    三步与 ``platform_api.call`` 一致：动作必须登记（或明确不支持）、
    客户端必须声称支持、结果原样返回。客户端写成同步函数也认。
    """
    if action in UNSUPPORTED:
        # # 为什么先问 client 再拒
        #
        # 默认实现（`UnsupportedHostClient`）的 `supports` 恒为 False，
        # 所以正常部署里这个分支**一定**抛异常 —— 那是我们要的：
        # 内核没有命令分发器，插件应当走降级路径。
        #
        # 但测试需要模拟「一个实现了它的适配器」。如果不给这条通道，
        # 测试只能去改被测代码或删掉用例，两种都是在掩盖问题而不是验证问题。
        #
        # 判据是**显式**的：注入的 client 必须自己声称支持这个动作。
        # 没有人会"不小心"满足它 —— 默认客户端恒 False。
        if not supports(action):
            # 不用「未登记」的措辞：这个动作是**登记过的**，只是确定不做。
            raise HostCapabilityMissing(
                action,
                params=_params_of(action),
                plugin_id=plugin_id,
                attempted=params,
                remedy=UNSUPPORTED[action],
            )
        result = _client.call(action, **params)
        if inspect.isawaitable(result):
            return await result
        return result
    declared = spec(action)
    if not _client.supports(action):
        raise HostCapabilityMissing(
            action,
            params=declared.params,
            plugin_id=plugin_id,
            attempted=params,
            detail=type(_client).__name__ + " 报告不支持该能力",
            remedy="先查 host_api.supports(动作名) 再走降级路径；不要假设它一定可用。",
        )
    result = _client.call(action, **params)
    if inspect.isawaitable(result):
        return await result
    return result


# ---------------------------------------------------------------------------
# 自检辅助
# ---------------------------------------------------------------------------


def missing_host_actions(required: Iterable[str]) -> list[str]:
    """给定一组必需能力，找出当前缺的（保持声明顺序）。"""
    return [action for action in required if not supports(action)]


def describe_actions(actions: Iterable[str]) -> list[str]:
    """渲染成人类可读行。明确不支持的动作用它的原因代替语义描述。"""
    out: list[str] = []
    for action in actions:
        if action in UNSUPPORTED:
            out.append(f"{action}() —— [不支持] {UNSUPPORTED[action]}")
            continue
        out.append(spec(action).render())
    return out
