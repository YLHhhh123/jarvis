"""宿主侧的**真实**平台客户端：把动作打成帧发给内核/执行部。

``platform_api`` 早就留好了注入口（``set_client()``），缺的一直是实现。
本模块就是那个实现：

```text
插件  platform_api.call("message.send_text", chat_id=..., text=...)
  │
  ├─ platform_api 校验目录 + supports
  ▼
HostPlatformClient.call()
  │  打包成 PlatformCall 帧
  ▼
宿主 stdout ──(JSON Lines)──> 内核 ──> 执行部 ──HTTP──> 适配器
  │
  │  读循环拿到 PlatformResult（同一个 request_id）
  ▼
返回 result  /  抛 PlatformCapabilityMissing（带适配器给的原因）
```

# 为什么不是「宿主直接 HTTP 调适配器」

见 ``frames_v4`` 的模块头。一句话：宿主不知道外面有几个适配器。

# 三条必须守住的性质

1. **``supports()`` 必须如实**。插件用它决定降级路径（例如 QQ 没有 at 段
   时改发纯文本）。宿主在握手时拿不到「外面有哪些适配器」，所以这里的
   语义是「**本宿主是否具备平台通道**」—— 有通道就报 True，具体动作做
   不做得了由执行部在调用时回答。这是有意的：如果这里按「猜」返回 False，
   插件会走降级路径，而那条路径往往比真实失败更糟（静默降级 vs 明确报错）。

2. **``request_id`` 唯一**。并发调用靠它配对。用 uuid4 而不是递增计数：
   递增计数在两个宿主进程之间会撞（同一个插件被起两份时），而 uuid 不会。

3. **等待有上限**。内核可能没实现这条帧（老版本），那时永远不会回。
   超时后抛 ``PlatformCapabilityMissing`` 并说清「是等待超时，不是动作被拒」
   —— 这两者的排查方向完全不同。

# 没有内核时怎么办

``HostPlatformClient`` 必须拿到一个「发帧」的回调与一个「等结果」的注册表。
两者都由 ``host.py`` 提供。测试里注入替身即可。
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Mapping, Protocol

import platform_api
import frames_v4

__all__ = [
    "DEFAULT_ACTION_TIMEOUT",
    "HostPlatformClient",
    "FrameSender",
    "install_into",
]

#: 单次动作等待上限（秒）。
#:
#: 为什么是 30 而不是 5：一次动作可能要过三层（宿主 → 内核 → 执行部 → 适配器
#: → 平台 API），而平台 API 自己可能排队。30 秒是「人还能等」的上限，
#: 同时远小于「用户以为机器人死了」的量级。
DEFAULT_ACTION_TIMEOUT = 30.0


class _Pending:
    """一个在途调用：future + 它所属的事件循环。

    # 为什么需要 ``loop``

    见 ``HostPlatformClient._pending`` 的注释：``call`` 与 ``deliver``
    在**不同线程**上执行，交付结果必须回到 future 自己的循环里。
    """

    __slots__ = ("future", "loop")

    def __init__(
        self,
        future: "asyncio.Future[frames_v4.PlatformResult]",
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.future = future
        self.loop = loop


class FrameSender(Protocol):
    """发一帧出去。由 ``host.FrameWriter.write`` 满足。"""

    def __call__(self, frame: Any) -> None: ...


class HostPlatformClient:
    """把 ``platform_api`` 的动作变成 ``PlatformCall`` 帧。

    # 参数
    - ``send``：把帧写出去（``host.FrameWriter.write``）。
    - ``timeout``：单次等待上限（秒）。
    - ``session_id``：当前会话。**每次调用都可以覆盖**（插件传 ``session_id``
      参数时用它），因为同一个宿主进程可能同时处理多个会话。
    - ``actions``：宿主**声称**支持的动作。``None`` = 全部支持（默认）。
      这个集合只影响 ``supports()`` 的答案，不影响真实调用 —— 真实调用
      永远问执行部。
    """

    def __init__(
        self,
        send: FrameSender,
        *,
        timeout: float = DEFAULT_ACTION_TIMEOUT,
        session_id: str = "",
        actions: frozenset[str] | None = None,
    ) -> None:
        self._send = send
        self._timeout = timeout
        self._session_id = session_id
        #: 当前这一轮的身份。宿主在每轮钩子调用时刷新（见 `set_ident`）。
        #:
        #: # 为什么整份存下来，而不是只存 session_id
        #:
        #: `session.context` 的契约是「回答这一轮是谁在说话、在哪个群」。
        #: 其中的 `sender_id` / `role` **不在 session_id 里** —— 那是入站
        #: 消息的属性，只有钩子载荷的 `ident` 才有。
        #:
        #: 让插件自己 `ctx.get("ident")` 再逐个传进动作参数，既啰嗦又容易漏。
        #: 漏了的表现是「动作能发出去，但 `is_admin` 永远是 False」——
        #: 一个不报错的功能缺失。所以宿主记住整份 ident，调用时自动补齐。
        self._ident: dict[str, str] = {}
        #: 当前会话的 id。宿主的钩子调用会随帧更新它。
        #:
        #: # 为什么必须是可变的
        #:
        #: 一个宿主进程会连着处理很多会话。注入时还不知道「这一刻在处理哪个」
        #: —— 那个信息只出现在每个钩子帧的 `payload.ident.session_id` 里。
        #: 所以注入时给空串，之后由 :meth:`set_session` 在每轮开头刷新。
        #:
        #: 空串的后果不是「发错人」，而是**发不出去**：执行部按 session_id
        #: 第一段选平台，空串取不到平台 → 24 个动作全部 `NoPlatform`。
        #: 这个 bug 的隐蔽之处在于每一层都「正常工作」—— 插件调了、帧发了、
        #: 执行部收到了、只是选不到人。
        self._actions = actions
        #: request_id → 在途调用。由读循环在收到 PlatformResult 时兑现。
        #:
        #: # 为什么值是一个小结构体而不是裸 future
        #:
        #: ``call()`` 跑在**插件事协程线程**（``AsyncRunner`` 的事件循环），
        #: 而 ``deliver()`` 跑在宿主的**读线程**（主线程）。跨线程直接
        #: ``future.set_result`` 是未定义行为 —— 在 Windows 上它要么静默丢
        #: 结果，要么在下一次事件循环迭代里炸出「Future attached to a
        #: different loop」。
        #:
        #: 所以连同 future 一起记下它所属的 loop，交付时走
        #: ``loop.call_soon_threadsafe``。这不是防御性编程，是正确性的必要条件。
        self._pending: dict[str, _Pending] = {}
        #: 统计（排障用）。
        self.stats: dict[str, int] = {
            "calls": 0,
            "ok": 0,
            "failed": 0,
            "timeouts": 0,
        }

    def set_ident(self, ident: Any) -> None:
        """记下这一轮的身份。宿主在每轮钩子调用时刷新它。

        只认 mapping 里的**非空字符串**；缺的字段保持缺席（不是空串）——
        「不知道 sender 是谁」与「sender 是空字符串」对插件是两件事。

        同时更新 `session_id`：它是路由依据，`ident` 里有就以它为准。
        """
        if not isinstance(ident, Mapping):
            return
        cleaned: dict[str, str] = {}
        for key in ("session_id", "sender_id", "group_id", "platform", "role"):
            value = ident.get(key)
            if isinstance(value, str) and value.strip():
                cleaned[key] = value
        self._ident = cleaned
        sid = cleaned.get("session_id")
        if sid:
            self._session_id = sid

    def set_session(self, session_id: str) -> None:
        """更新「当前会话」。宿主在每轮钩子调用时刷新它。

        # 为什么必须是可变字段

        一个宿主进程连着处理很多会话。注入时还不知道「这一刻在处理哪个」
        —— 那个信息只出现在每个钩子帧的 `payload.ident.session_id` 里。
        所以注入给空串，之后由宿主在每轮开头刷新。

        空串的后果不是「发错人」，而是**发不出去**：执行部按 session_id
        第一段选平台，空串取不到平台 → 24 个动作全部 `NoPlatform`。
        每一层都「正常工作」，只有最后一跳选不到人。
        """
        self._session_id = str(session_id or "")

    # -- 协议要求的两个方法 ------------------------------------------------ #

    def supports(self, action: str) -> bool:
        """本宿主能不能把该动作送出去。

        # 为什么默认「都支持」

        ``platform_api`` 的文档说得很清楚：``supports()`` 用来决定降级。
        而宿主**不知道**外面有没有适配器（那是执行部的知识），所以它只能
        回答「我有通道」这一层。真正的「做不做得了」在执行部回答时变成一条
        带原因的异常 —— 那比「宿主猜错方向、插件静默降级」好得多。

        想收紧时传 ``actions=`` 显式列出：那是宿主自己知道的事实
        （比如只接了 QQ 的部署可以只报 ``qq.*``）。
        """
        # 目录外的动作一律不支持：``platform_api.call`` 会先抛 KeyError，
        # 但有人会直接问 ``supports("typo.action")``。
        if action not in platform_api.CATALOG:
            return False
        if self._actions is None:
            return True
        return action in self._actions

    async def call(self, action: str, /, **params: Any) -> Any:
        """发一个动作并等结果。失败抛 ``PlatformCapabilityMissing``。"""
        self.stats["calls"] += 1

        session_id = str(params.pop("session_id", "") or self._session_id)
        # 把这一轮的其余身份补进动作参数 —— 只补**没给的**。
        #
        # 插件显式传的值永远优先（它可能有意覆盖，比如代别人发）。
        # 补的这几个都是 `session.context` 的输入：不补的话那个动作只能回答
        # 「在哪个群」，答不出「谁在说话、是不是管理员」。
        for key in ("sender_id", "group_id", "role"):
            if key not in params and key in self._ident:
                params[key] = self._ident[key]
        request_id = f"pc-{uuid.uuid4().hex}"

        loop = asyncio.get_running_loop()
        future: asyncio.Future[frames_v4.PlatformResult] = loop.create_future()
        self._pending[request_id] = _Pending(future, loop)

        frame = frames_v4.PlatformCall(
            request_id=request_id,
            action=action,
            session_id=session_id,
            params=dict(params),
        )
        try:
            self._send(frame)
        except Exception as exc:  # noqa: BLE001 - 写管道失败就是通道断了
            self._pending.pop(request_id, None)
            raise platform_api.PlatformCapabilityMissing(
                action,
                params=platform_api.spec(action).params if action in platform_api.CATALOG else (),
                detail=f"宿主写帧失败（通道可能已关闭）: {exc}",
                attempted=params,
            ) from exc

        try:
            result = await asyncio.wait_for(future, timeout=self._timeout)
        except asyncio.TimeoutError:
            self.stats["timeouts"] += 1
            self._pending.pop(request_id, None)
            raise platform_api.PlatformCapabilityMissing(
                action,
                params=platform_api.spec(action).params if action in platform_api.CATALOG else (),
                detail=(
                    f"等待内核回应超时（{self._timeout:.0f}s）。"
                    f"常见原因：内核版本太老、不认识 platform_call 帧；"
                    f"或执行部没装配 adapter 后端"
                ),
                attempted=params,
            ) from None
        except asyncio.CancelledError:
            self._pending.pop(request_id, None)
            raise

        if result.ok:
            self.stats["ok"] += 1
            return result.result

        self.stats["failed"] += 1
        raise platform_api.PlatformCapabilityMissing(
            action,
            params=platform_api.spec(action).params if action in platform_api.CATALOG else (),
            detail=result.error or "内核/适配器没有给出失败原因",
            attempted=params,
        )

    # -- 读循环用 ---------------------------------------------------------- #

    def deliver(self, frame: frames_v4.PlatformResult) -> bool:
        """读循环收到 ``PlatformResult`` 时调这个。**可以跨线程调**。

        返回 ``True`` 表示有人在等它；``False`` 表示无人认领
        （请求已超时，或对端回了一个不属于本进程的 id）。
        """
        pending = self._pending.pop(frame.request_id, None)
        if pending is None:
            return False
        if pending.future.done():
            # 已经超时取消了。不是错误，丢掉即可。
            return False
        # 回到 future 自己的循环里兑现 —— 见 `_Pending` 的注释。
        #
        # `call_soon_threadsafe` 在循环已关闭时抛 `RuntimeError`。那说明宿主
        # 正在收尾（loop 已停），此时没有人在等，丢掉是正确行为。
        try:
            pending.loop.call_soon_threadsafe(_set_result, pending.future, frame)
        except RuntimeError:
            return False
        return True

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def fail_all_pending(self, reason: str) -> int:
        """通道关闭时把还在等的调用全部叫醒。

        # 为什么必须做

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
                        RuntimeError(f"平台通道已关闭: {reason}"),
                    )
                except RuntimeError:
                    # 循环已关：没有等待者能收到，也不算失败。
                    pass
                n += 1
            self._pending.pop(request_id, None)
        return n


def _set_result(
    future: "asyncio.Future[frames_v4.PlatformResult]", frame: frames_v4.PlatformResult
) -> None:
    """在 `future` 自己的循环里兑现它。**必须在那个循环的线程上执行**。"""
    if not future.done():
        future.set_result(frame)


def _set_exception(future: "asyncio.Future[frames_v4.PlatformResult]", exc: BaseException) -> None:
    """同上，注入异常。"""
    if not future.done():
        future.set_exception(exc)


def install_into(
    send: FrameSender,
    *,
    timeout: float = DEFAULT_ACTION_TIMEOUT,
    session_id: str = "",
    actions: frozenset[str] | None = None,
) -> HostPlatformClient:
    """造一个客户端并注入 ``platform_api``。返回它（读循环要拿到）。"""
    client = HostPlatformClient(
        send,
        timeout=timeout,
        session_id=session_id,
        actions=actions,
    )
    platform_api.set_client(client)
    return client
