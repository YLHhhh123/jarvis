"""宿主侧的**真实**宿主能力客户端：把动作打成 ``HostCall`` 帧发给内核。

``host_api`` 早就留好了注入口（``set_client()``），缺的一直是实现。
本模块就是那个实现：

```text
插件  host_api.call("host.list_commands")
  │
  ├─ host_api 校验目录 + supports
  ▼
HostCapabilityClient.call()
  │  打包成 HostCall 帧
  ▼
宿主 stdout ──(JSON Lines)──> 内核（**终点**，不再往外转）
  │
  │  读循环拿到 HostResult（同一个 request_id）
  ▼
返回 result  /  抛 HostCapabilityMissing（带内核给的原因）
```

# 与 ``platform_client`` 的三处相同、一处根本不同

相同的三处：帧往返、``request_id`` 唯一（uuid4）、等待有上限。
**不同的是终点**：平台动作要经过执行部再到适配器（三层），宿主能力到内核
就结束（一层）。所以这里的超时可以更短 —— 但**刻意没有更短**：

内核处理 `host.list_commands` 是读一份内存表（微秒），可 `media.download`
是**真的下载**（内核要转给执行部，执行部可能要几秒）。同一个客户端同时
服务这两类动作，超时只能按最慢的那个定。

# 三条必须守住的性质

1. **``supports()`` 必须如实**。与 `platform_client` 同一条口径：宿主不知道
   内核实现了哪几个动作（那是内核版本的知识），所以这里的语义是「本宿主是否
   具备宿主能力通道」—— 有通道就报 ``True``，具体动作做不做得了由内核在
   调用时回答。这让「内核不认识这个动作」变成一条带名字的明确错误，而不是
   让插件静默走降级路径去用一个错的默认值。

2. **``request_id`` 唯一**。并发调用靠它配对。用 uuid4 而不是递增计数：
   递增计数在两个宿主进程之间会撞。

3. **等待有上限**。老内核不认识 ``host_call``，那时永远不会回。超时后抛
   ``HostCapabilityMissing`` 并说清「是等待超时，不是动作被拒」——
   这两者的排查方向完全不同（一个查版本，一个查配置）。

# 与 ``host_api.UNSUPPORTED`` 的关系

``command.dispatch_in_group`` 是**明确不做**的动作，它连帧都不该发。
`host_api.call` 在到达本客户端之前就会拦下它（见那边的注释），所以本模块
不需要为此写分支 —— 但如果有人绕过 `host_api.call` 直接调本客户端，
内核会回一条「不认识这个动作」，那也是正确的。
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Protocol

import host_api
import frames_v5 as v5

__all__ = [
    "DEFAULT_ACTION_TIMEOUT",
    "HostCapabilityClient",
    "FrameSender",
    "install_into",
]

#: 单次动作等待上限（秒）。
#:
#: # 为什么是 30 而不是 5
#:
#: 三个动作是内存查询（微秒），但 ``media.download`` 要内核转给执行部、
#: 执行部真的去下载（默认上限 30 秒）。同一个客户端不能按最快的那三个定
#: 超时 —— 那会让下载永远在拿到结果前先超时。30 与 ``platform_client``
#: 一致，也让「插件侧只需记一个数」。
DEFAULT_ACTION_TIMEOUT = 30.0


class _Pending:
    """一个在途调用：future + 它所属的事件循环。

    # 为什么需要 ``loop``

    ``call`` 与 ``deliver`` 在**不同线程**上执行：前者在插件的事件循环线程
    （``AsyncRunner``），后者在宿主的读线程（主线程）。跨线程直接
    ``future.set_result`` 是未定义行为 —— 在 Windows 上它要么静默丢结果，
    要么在下一次事件循环迭代里炸「Future attached to a different loop」。
    所以连同 future 一起记下它所属的 loop，交付时走
    ``loop.call_soon_threadsafe``。
    """

    __slots__ = ("future", "loop")

    def __init__(
        self,
        future: "asyncio.Future[v5.HostResult]",
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.future = future
        self.loop = loop


class FrameSender(Protocol):
    """发一帧出去。由 ``host.FrameWriter.write`` 满足。"""

    def __call__(self, frame: Any) -> None: ...


class HostCapabilityClient:
    """把 ``host_api`` 的动作变成 ``HostCall`` 帧。

    # 参数
    - ``send``：把帧写出去（``host.FrameWriter.write``）。
    - ``timeout``：单次等待上限（秒）。
    - ``actions``：宿主**声称**支持的动作。``None`` = 全部支持（默认）。
      这个集合只影响 ``supports()`` 的答案，不影响真实调用 —— 真实调用
      永远问内核。
    """

    def __init__(
        self,
        send: FrameSender,
        *,
        timeout: float = DEFAULT_ACTION_TIMEOUT,
        actions: frozenset[str] | None = None,
    ) -> None:
        self._send = send
        self._timeout = timeout
        self._actions = actions
        #: request_id → 在途调用。由读循环在收到 HostResult 时兑现。
        self._pending: dict[str, _Pending] = {}
        #: 统计（排障用）。
        self.stats: dict[str, int] = {
            "calls": 0,
            "ok": 0,
            "failed": 0,
            "timeouts": 0,
        }

    # -- 协议要求的两个方法 ------------------------------------------------ #

    def supports(self, action: str) -> bool:
        """本宿主能不能把该动作送出去。

        # 为什么默认「都支持」

        与 `platform_client.supports` 同因：宿主**不知道**内核实现了哪几个，
        所以它只能回答「我有通道」这一层。真正的「做不做得了」在内核回答时
        变成一条带原因的异常 —— 那比「宿主猜错方向、插件静默降级」好得多。

        想收紧时传 ``actions=`` 显式列出：那是宿主自己知道的事实。
        """
        # 目录外的动作一律不支持：``host_api.call`` 会先抛 KeyError，
        # 但有人会直接问 ``supports("typo.action")``。
        if not host_api.is_host_action(action):
            return False
        if self._actions is None:
            return True
        return action in self._actions

    async def call(self, action: str, /, **params: Any) -> Any:
        """发一个动作并等结果。失败抛 ``HostCapabilityMissing``。"""
        self.stats["calls"] += 1
        request_id = f"hc-{uuid.uuid4().hex}"

        loop = asyncio.get_running_loop()
        future: asyncio.Future[v5.HostResult] = loop.create_future()
        self._pending[request_id] = _Pending(future, loop)

        frame = v5.HostCall(
            request_id=request_id,
            action=action,
            params=dict(params),
        )
        try:
            self._send(frame)
        except Exception as exc:  # noqa: BLE001 - 写管道失败就是通道断了
            self._pending.pop(request_id, None)
            raise _missing(
                action,
                detail=f"宿主写帧失败（通道可能已关闭）: {exc}",
                params=params,
            ) from exc

        try:
            result = await asyncio.wait_for(future, timeout=self._timeout)
        except asyncio.TimeoutError:
            self.stats["timeouts"] += 1
            self._pending.pop(request_id, None)
            raise _missing(
                action,
                detail=(
                    f"等待内核回应超时（{self._timeout:.0f}s）。"
                    f"常见原因：内核版本太老、不认识 host_call 帧"
                    f"（宿主能力是协议 v5 才有的）"
                ),
                params=params,
            ) from None
        except asyncio.CancelledError:
            self._pending.pop(request_id, None)
            raise

        if result.ok:
            self.stats["ok"] += 1
            return result.result

        self.stats["failed"] += 1
        raise _missing(
            action,
            detail=result.error or "内核没有给出失败原因",
            params=params,
        )

    # -- 读循环用 ---------------------------------------------------------- #

    def deliver(self, frame: v5.HostResult) -> bool:
        """读循环收到 ``HostResult`` 时调这个。**可以跨线程调**。

        返回 ``True`` 表示有人在等它；``False`` 表示无人认领
        （请求已超时，或对端回了一个不属于本进程的 id）。
        """
        pending = self._pending.pop(frame.request_id, None)
        if pending is None:
            return False
        if pending.future.done():
            # 已经超时取消了。不是错误，丢掉即可。
            return False
        try:
            pending.loop.call_soon_threadsafe(_set_result, pending.future, frame)
        except RuntimeError:
            # 循环已关闭（宿主正在收尾）。没有人在等，丢掉是正确行为。
            return False
        return True

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def fail_all_pending(self, reason: str) -> int:
        """通道关闭时把还在等的调用全部叫醒。

        不叫醒的话，插件的调用会一直等到超时（默认 30 秒）。内核已经明确
        退出了，让插件再多等 30 秒只是延迟它看到真相。
        """
        n = 0
        for request_id, pending in list(self._pending.items()):
            if not pending.future.done():
                try:
                    pending.loop.call_soon_threadsafe(
                        _set_exception,
                        pending.future,
                        RuntimeError(f"宿主能力通道已关闭: {reason}"),
                    )
                except RuntimeError:
                    # 循环已关：没有等待者能收到，也不算失败。
                    pass
                n += 1
            self._pending.pop(request_id, None)
        return n


def _missing(action: str, *, detail: str, params: Any) -> "host_api.HostCapabilityMissing":
    """造一条带参数的 ``HostCapabilityMissing``。

    集中在这里是为了让三条失败路径（写失败 / 超时 / 内核报错）的异常形状
    完全一致 —— 插件侧只需要写一个 ``except``。
    """
    try:
        declared = host_api.spec(action).params
    except KeyError:
        declared = host_api.UNSUPPORTED_PARAMS.get(action, ())
    return host_api.HostCapabilityMissing(
        action,
        params=declared,
        detail=detail,
        attempted=dict(params) if isinstance(params, dict) else {},
        remedy=(
            host_api.UNSUPPORTED[action]
            if action in host_api.UNSUPPORTED
            else "先查 host_api.supports(动作名) 再走降级路径；不要假设它一定可用。"
        ),
    )


def _set_result(future: "asyncio.Future[v5.HostResult]", frame: v5.HostResult) -> None:
    """在 `future` 自己的循环里兑现它。**必须在那个循环的线程上执行**。"""
    if not future.done():
        future.set_result(frame)


def _set_exception(
    future: "asyncio.Future[v5.HostResult]", exc: BaseException
) -> None:
    """同上，注入异常。"""
    if not future.done():
        future.set_exception(exc)


def install_into(
    send: FrameSender,
    *,
    timeout: float = DEFAULT_ACTION_TIMEOUT,
    actions: frozenset[str] | None = None,
) -> HostCapabilityClient:
    """造一个客户端并注入 ``host_api``。返回它（读循环要拿到）。"""
    client = HostCapabilityClient(send, timeout=timeout, actions=actions)
    host_api.set_client(client)
    return client
