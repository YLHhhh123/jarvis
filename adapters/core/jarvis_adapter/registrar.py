"""``AdapterRegistrar``：向 Nexus 报到并维持心跳。

为什么放在框架层而不是每个插件自己实现
--------------------------------------
「注册」是所有适配器的**共同义务**，不是平台特性。QQ 与 Telegram 的差别
在「怎么收发消息」，不在「怎么告诉 Nexus 我活着」。把它放进插件，等于让
每个插件作者都写一遍 —— 而其中一定有人忘、有人把间隔写成 5 秒、有人
在 ``stop()`` 里漏掉 unregister。

放进框架还有一个更硬的理由：**插件作者不需要知道 Nexus 有注册表这回事**。
他实现 ``start`` / ``stop`` / ``send`` 三个方法，在线状态自动就有了。

设计要求：注册失败不能让适配器起不来
------------------------------------
这是本模块最重要的一条约束。Nexus 可能没起（单独调试插件的常见场景），
可能刚重启（60 秒的冷启动窗口），可能被防火墙挡着。这些情况下适配器
**必须照常收消息** —— 它的本职工作是收发消息，不是报到。

所以：首次注册失败只 ``warn``，不抛；后续心跳失败也只 ``warn``，并按
退避重试。心跳任务本身包在 ``try/except`` 里，任何异常都不允许逃出来
（逃出去会变成「task 静默死掉，状态永远停在最后一次成功」——比报错更难查）。

为什么阈值与间隔由服务端回
--------------------------
注册响应里带 ``heartbeat_interval_secs`` 与 ``liveness_ttl_ms``。适配器
优先用服务端给的值，服务端没给（老版本 Nexus / mock）才用本地默认。
理由：阈值与间隔必须是**一份**知识。让适配器把 30 秒写死在代码里，
某天服务端把阈值调到 60 秒，所有适配器都还在按老节奏发 —— 不坏，
但没人知道该改什么。

时间为什么可注入
----------------
心跳节奏靠 ``sleep``，测试里真等 30 秒不可接受。所以 ``sleep`` 与 ``clock``
都是构造参数：测试传一个「立刻返回但记账」的假 sleep，就能在毫秒内
验证「第 N 次心跳发生在什么时候」。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from .brain import BrainClient
from .errors import BrainError
from .plugin import AdapterPlugin

logger = logging.getLogger(__name__)

#: 默认心跳间隔（秒）。与服务端 ``DEFAULT_HEARTBEAT_SECS`` 对齐。
#:
#: 为什么是 30：服务端阈值 90 秒 = 3 个周期，容忍连丢两次。太密没有收益
#: （状态变化的分辨率由阈值决定，不由心跳频率决定），太稀会误判。
DEFAULT_HEARTBEAT_INTERVAL = 30.0

#: 首次注册失败后的重试退避（秒）。
#:
#: 为什么不是「失败就等一个完整周期」：Nexus 冷启动窗口通常只有几秒，
#: 等 30 秒意味着前 30 秒的状态是空的。1/2/4 秒的短退避能把这个窗口压到
#: 7 秒以内，而它对「Nexus 真的没起」这个场景的代价只是三条 warn 日志。
#: 三次之后回到正常周期 —— 长期不存在的服务不该被无限密集地敲。
REGISTER_RETRY_BACKOFF: tuple[float, ...] = (1.0, 2.0, 4.0)

#: 心跳连续失败多少次之后打一条 error（而不是 warn）。
#:
#: 为什么需要这个阈值：一次心跳失败是网络抖动，值得 warn；连着 5 次
#: （约 2.5 分钟）都失败，说明 Nexus 那边真的出事了，应该有人来看。
#: 用 error 级别是为了让它在默认日志配置下**一定可见**。
ESCALATE_AFTER_FAILURES = 5


class AdapterRegistrar:
    """向 Nexus 注册自己并维持心跳。

    典型用法（框架内部已经接好，插件作者不用写）::

        registrar = AdapterRegistrar(brain)
        await registrar.start()          # 首次注册失败只 warn，不抛
        try:
            ...                          # 插件照常跑
        finally:
            await registrar.stop()       # 尽力 unregister，然后停心跳

    生命周期：``start`` 可以重复调用（幂等），``stop`` 也可以（幂等）。
    重复 ``start`` 不会起第二个心跳任务 —— 那会让心跳频率翻倍。
    """

    def __init__(
        self,
        brain: BrainClient,
        *,
        interval: float = DEFAULT_HEARTBEAT_INTERVAL,
        version: str = "",
        display_name: str = "",
        platform: str = "",
        active_sessions: Callable[[], int] | None = None,
        actions: Callable[[str], list[str]] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        retry_sleep: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """
        参数
        ----
        brain:
            用来发注册请求的客户端。注册**不重试**（下一轮心跳就是重试）。
        interval:
            心跳间隔（秒）。服务端在注册响应里给了 ``heartbeat_interval_secs``
            时，**以服务端为准**（见 :attr:`effective_interval`）。
        version / display_name / platform:
            上报的身份信息。空值时按插件名兜底（见 :meth:`_payload_for`）。
        active_sessions:
            取「当前会话数」的回调。``None`` = 恒报 0。
            为什么是回调而不是字段：会话数每时每刻在变，每次心跳都要读最新值。
            传一个数字进去，它从构造那一刻起就再也不会变。
        sleep:
            **心跳**的等待（测试用）。``None`` = ``asyncio.sleep``。
        retry_sleep:
            **首次注册退避**的等待（测试用）。``None`` = ``asyncio.sleep``。

            # 为什么与 ``sleep`` 分开两个参数
            两者的语义完全不同：心跳的 sleep 是「周期」，首次注册的 sleep 是
            「退避」。合成一个参数时，测试注入一个「立刻返回」的假 sleep 会让
            心跳循环以最大速度空转（它等 0 秒就发下一轮），直接把事件循环
            饿死 —— 这不是理论风险，是本模块第一版测试里真实发生的挂死。
            分开之后，测试可以精确地「首次注册不真等、心跳完全由我放行」。
        clock:
            可注入的单调时钟（测试用，单位秒）。``None`` = ``time.monotonic``。
        """
        if interval <= 0:
            raise ValueError(f"interval 必须为正数，收到 {interval}")

        self._brain = brain
        self._interval = interval
        self._version = version
        self._display_name = display_name
        self._platform = platform
        self._active_sessions = active_sessions
        #: 取「某个插件支持哪些平台动作」的回调。``None`` = 一个都不报。
        #:
        #: # 为什么不直接用 plugin 对象上的属性
        #
        # 动作表由 ``actions.PlatformActionHandler`` 算出来（它知道哪些动作
        # 是框架派生的、哪些是平台额外提供的）。注册器只负责「把这个列表
        # 原样报上去」，不该复制那份推导逻辑。
        self._actions = actions
        self._sleep = sleep or asyncio.sleep
        self._retry_sleep = retry_sleep or asyncio.sleep
        self._clock = clock or time.monotonic

        #: 服务端下发的间隔（秒）。``None`` = 还没注册成功过，用本地默认。
        self._server_interval: float | None = None
        #: 服务端下发的过期阈值（毫秒）。只用于日志与诊断。
        self._server_ttl_ms: int | None = None
        #: 已注册的插件 id 集合。unregister 时要逐个下线。
        self._registered: dict[str, dict[str, Any]] = {}
        #: 心跳任务。``None`` = 还没 start 或已经 stop。
        self._task: asyncio.Task[None] | None = None
        self._stopped = False
        #: 连续失败次数（成功后清零）。用来决定日志级别。
        self._consecutive_failures = 0
        #: 统计，测试与诊断用。
        self.stats: dict[str, int] = {
            "registered": 0,
            "heartbeats": 0,
            "failures": 0,
            "unregistered": 0,
        }

    # -- 只读属性 ---------------------------------------------------------- #

    @property
    def effective_interval(self) -> float:
        """实际使用的心跳间隔。

        服务端给了就用服务端的 —— 见模块头「为什么阈值与间隔由服务端回」。
        """
        return self._server_interval if self._server_interval is not None else self._interval

    @property
    def registered_ids(self) -> list[str]:
        """已注册（且没被 unregister）的插件 id。"""
        return sorted(self._registered)

    @property
    def running(self) -> bool:
        """心跳任务是否在跑。"""
        return self._task is not None and not self._task.done()

    # -- 生命周期 ---------------------------------------------------------- #

    async def start(self, plugins: Iterable[AdapterPlugin] | None = None) -> None:
        """开始心跳。首次注册失败**只 warn，不抛**。

        参数
        ----
        plugins:
            要注册的插件列表。``None`` = 用 :meth:`attach` 时记下的那批。
            显式传参是为了让「只想注册其中几个」的场景不必先 attach 再改。

        返回值
        ------
        ``None``。这是刻意的：调用方（`main._run`）不该因为注册失败而
        走另一条分支 —— 那会让「Nexus 没起」变成一条与「正常启动」平行的
        代码路径，而它其实只是「少了一个可选功能」。
        """
        if self.running:
            # 幂等：重复 start 不起第二个心跳任务（那会让频率翻倍）。
            logger.debug("registrar 已在运行，忽略重复 start")
            return
        self._stopped = False
        if plugins is not None:
            self.attach(plugins)

        # 首次注册：短退避重试，全部失败也只 warn。
        await self._register_initial()

        self._task = asyncio.create_task(self._heartbeat_loop(), name="adapter-registrar")
        logger.info(
            "适配器注册已启动：%d 个插件，心跳 %ss",
            len(self._registered),
            self.effective_interval,
        )

    async def stop(self) -> None:
        """尽力 unregister，然后停心跳。

        **先停心跳再 unregister**：反过来的话，最后一个心跳可能紧跟着
        unregister 发出，把刚删掉的记录又加回来（服务端 register 是 upsert）。
        顺序在这里是正确性，不是整洁。
        """
        self._stopped = True
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # pragma: no cover - 心跳循环自己不该抛
                logger.exception("心跳任务退出时抛了异常（已忽略）")

        for adapter_id in list(self._registered):
            try:
                removed = await self._brain.unregister_adapter(adapter_id)
                self.stats["unregistered"] += 1
                logger.info("适配器已下线 id=%s removed=%s", adapter_id, removed)
            except BrainError as exc:
                # 下线失败不是错误：服务端 90 秒后自然会清掉。
                logger.warning("适配器下线失败 id=%s（服务端会在 TTL 后清理）: %s", adapter_id, exc)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("适配器下线出现未预期异常 id=%s（已忽略）", adapter_id)
            finally:
                self._registered.pop(adapter_id, None)

    def attach(self, plugins: Iterable[AdapterPlugin]) -> None:
        """记下要注册的插件（不立即注册）。

        为什么是**同步**方法：它只往一个 dict 里塞几条记录，没有任何 I/O。
        做成 ``async`` 会逼调用方多写一个 ``await``，而那个 ``await`` 什么
        都没等 —— 本模块第一版就是 ``async def attach``，`start()` 里漏了
        ``await``，于是插件一条都没注册上，现象是「注册表永远空，但日志
        一片正常」。这类错误同步函数从类型上就杜绝了。

        抽出来的理由：``start(plugins)`` 与「启动后追加一个插件」共用同一段
        「从插件对象推导注册信息」的逻辑，避免两处各写一遍。
        """
        for plugin in plugins:
            self._registered[plugin.name] = self._payload_for(plugin)

    # -- 内部 -------------------------------------------------------------- #

    def _payload_for(self, plugin: AdapterPlugin) -> dict[str, Any]:
        """从插件对象推导一条注册请求。

        # 为什么 voice_input 一律 True

        框架在 ``media.enrich()`` 里对所有平台做统一的语音转写 —— 只要有
        音频附件就送去 STT，与平台无关。所以「能收语音」对所有插件都成立。

        反过来说，如果哪天某个平台真的收不到音频（比如只支持文本的
        协议），那也该由框架在 attach 时按插件能力标记，而不是让每个插件
        自己声明一个恒为 True 的字段 —— 那只是多一个可以写错的地方。
        """
        return {
            "id": plugin.name,
            "platform": self._platform or plugin.name,
            "display_name": self._display_name or plugin.description or plugin.name,
            "version": self._version or plugin.version,
            "voice_input": True,
            "voice_output": bool(plugin.supports_voice),
            "active_sessions": self._active_sessions() if self._active_sessions else 0,
            # 这个适配器支持哪些平台动作（platform_api.CATALOG 里的键）。
            #
            # 空数组 = 老适配器 / 没开动作端点，执行部永远不会选中它 ——
            # 那正是「向后兼容」的落点：老适配器的行为一字不变。
            "actions": list(self._actions(plugin.name)) if self._actions else [],
        }

    async def _register_all(self, *, initial: bool) -> None:
        """把全部已 attach 的插件注册一遍（幂等，就是心跳）。"""
        for adapter_id, base_payload in list(self._registered.items()):
            payload = dict(base_payload)
            if self._active_sessions is not None:
                payload["active_sessions"] = self._active_sessions()
            try:
                data = await self._brain.register_adapter(payload)
            except BrainError as exc:
                self.stats["failures"] += 1
                self._consecutive_failures += 1
                self._log_failure(initial, adapter_id, exc)
                continue
            except asyncio.CancelledError:
                raise
            except Exception:
                # 未知异常也不能让注册带崩启动流程（与 pipeline 同一条口径）。
                self.stats["failures"] += 1
                self._consecutive_failures += 1
                logger.exception("适配器注册出现未预期异常 id=%s（已忽略）", adapter_id)
                continue

            self.stats["registered"] += 1
            self._consecutive_failures = 0
            self._absorb_server_hints(data)

    def _absorb_server_hints(self, data: dict[str, Any]) -> None:
        """吸收服务端下发的节奏参数（有就用，没有就保持本地默认）。"""
        raw_interval = data.get("heartbeat_interval_secs")
        if isinstance(raw_interval, (int, float)) and raw_interval > 0:
            new = float(raw_interval)
            if self._server_interval is None:
                logger.info("采用服务端心跳间隔 %ss（本地默认 %ss）", new, self._interval)
            self._server_interval = new
        raw_ttl = data.get("liveness_ttl_ms")
        if isinstance(raw_ttl, int) and raw_ttl > 0:
            self._server_ttl_ms = raw_ttl
            logger.debug(
                "服务端过期阈值 %sms（约 %.1f 个心跳周期）",
                raw_ttl,
                raw_ttl / 1000.0 / self.effective_interval,
            )

    def _log_failure(self, initial: bool, adapter_id: str, exc: Exception) -> None:
        """注册失败的日志。级别随连续失败次数升级。

        为什么首次失败不报错：见模块头 —— Nexus 没起是**正常**的调试形态。
        为什么连续失败要升到 error：一次是抖动，连着 5 次是事故。
        """
        if initial and self._consecutive_failures <= len(REGISTER_RETRY_BACKOFF):
            # 首次注册的前几次失败按「Nexus 可能还没起」处理。
            logger.warning(
                "适配器注册失败 id=%s（Nexus 可能未启动；适配器照常运行，稍后重试）: %s",
                adapter_id,
                exc,
            )
        elif self._consecutive_failures >= ESCALATE_AFTER_FAILURES:
            logger.error(
                "适配器心跳连续失败 %d 次 id=%s（Nexus 侧可能已不可用）: %s",
                self._consecutive_failures,
                adapter_id,
                exc,
            )
        else:
            logger.warning("适配器心跳失败 id=%s: %s", adapter_id, exc)

    async def _heartbeat_loop(self) -> None:
        """周期心跳。**任何异常都不许逃出去**。

        逃出去的后果：task 静默结束，``self._task.done()`` 变 True 但没人
        检查它，界面上的状态就永远停在最后一次成功 —— 那比「界面报错」
        危险得多，因为没人会去看。
        """
        while not self._stopped:
            try:
                # 先睡再发：``start()`` 里已经注册过一次了。立刻再发一遍是
                # 纯浪费，而它会让「首次注册」在日志里出现两次。
                await self._sleep(self.effective_interval)
                if self._stopped:
                    return
                self.stats["heartbeats"] += 1
                await self._register_all(initial=False)
            except asyncio.CancelledError:
                # 正常停止路径：``stop()`` 会 cancel。
                return
            except Exception:
                # 兜底：不能让循环因为一次意外退出。这一条几乎不该命中
                # （``_register_all`` 自己已经包了），但它是最后一道闸。
                logger.exception("心跳循环出现未预期异常（继续下一轮）")
                await asyncio.sleep(0)  # 让出一次调度，避免紧循环打满 CPU

    # -- 重试辅助 ---------------------------------------------------------- #

    async def _register_initial(self) -> bool:
        """首次注册：立刻试一次，失败则按 1/2/4 秒退避重试。

        为什么首次要短退避，而心跳循环不退避：两者面对的故障不同。
        首次注册面对的是「Nexus 还在冷启动」（通常几秒），短退避能把这段
        窗口压过去；心跳面对的是「长期可用性」，密集重试没有意义
        （下一轮心跳本身就是重试）。

        返回「是否至少成功一次」。**返回值不改变调用方的分支** ——
        ``start()`` 无论成败都继续起心跳。留这个返回值只是为了测试能断言。
        """
        delays = (0.0, *REGISTER_RETRY_BACKOFF)
        for idx, delay in enumerate(delays):
            if delay:
                await self._retry_sleep(delay)
            before = self.stats["failures"]
            await self._register_all(initial=True)
            if self.stats["failures"] == before:
                return True
            if idx < len(delays) - 1:
                logger.debug("首次注册未全部成功，%.0fs 后重试（第 %d 次）", delays[idx + 1], idx + 1)
        return False


__all__ = [
    "AdapterRegistrar",
    "DEFAULT_HEARTBEAT_INTERVAL",
    "ESCALATE_AFTER_FAILURES",
    "REGISTER_RETRY_BACKOFF",
]
