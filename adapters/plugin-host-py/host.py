"""Jarvis 插件宿主（Python 实现）。

从 stdin 逐行读 ``PluginFrame`` JSON，分发到已加载的插件，向 stdout 写回帧。

# 三条铁律

1. **stdout 只放协议帧。** 一行日志混进去，对端就会解析出坏帧，
   而症状是"插件不生效"这种没法排查的东西。所有日志走 stderr。
2. **每帧写完立刻 flush。** 管道有缓冲，不 flush 会让内核一直等到 EOF。
3. **任何未捕获异常都以非 0 退出。** 内核看到 EOF 会重启宿主；
   带着坏状态继续跑才是真正的灾难。

# 并发模型

读线程（主线程）一个，业务协程跑在独立的事件循环线程里。
这样一个慢的 ChatProvider 不会卡住握手与 Bye —— 内核超时杀进程时
宿主仍然是可响应的。同一个 loop 里多个请求并发跑，靠 ``request_id`` 区分。

# 流式为什么批量刷出

逐 token 一帧会让序列化 + 写管道的开销占掉 LLM 延迟的 27%
（见 ``examples/isolation_cost.rs``）。所以每 ``chunk_size``（默认 20）个
token 才写一帧 ``ChatChunk``。人眼分辨不出"每 20 字"和"每 1 字"。

用法::

    python host.py --plugins-dir plugins
    python host.py --config host.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import signal
import sys
import threading
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import frames as frames_mod
import frames_v3 as v3
import frames_v4 as v4
import frames_v5 as v5
import host_api
import host_client
import platform_api
import platform_client
import plugin_api
from frames import (
    PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    Bye,
    Chat,
    ChatChunk,
    ChatDone,
    ChatErr,
    ChatOk,
    Frame,
    FrameError,
    Hello,
    Ready,
    WireUsage,
    decode_frame,
    encode_line,
    probe_protocol_version,
)
from loader import PluginLoader
from plugin_api import ChatReply, Registry

HERE = Path(__file__).resolve().parent

#: 正常退出。
EXIT_OK = 0
#: 命令行参数错。
EXIT_USAGE = 2
#: 协议层不可恢复（版本不匹配、stdout 写不动）。
EXIT_PROTOCOL = 3
#: 内部错误（未捕获异常）。
EXIT_SOFTWARE = 70

#: 连续多少个坏帧之后放弃。给内核发来的垃圾留一点余量，
#: 但不允许无限刷屏 —— 那通常意味着管道被别的程序接上了。
MAX_CONSECUTIVE_BAD_FRAMES = 10

#: 单个钩子的超时。钩子卡住会堵住整条管道（HookCall 是同步处理的），
#: 所以必须有上限。超时按"放行"处理，见 ``on_hook_call``。
HOOK_TIMEOUT_SECONDS = 10.0

#: 单个工具的超时。工具可能要查外部服务，给得比钩子宽。
TOOL_TIMEOUT_SECONDS = 60.0


# ---------------------------------------------------------------------------
# 日志：一律 stderr
# ---------------------------------------------------------------------------


def log(message: str) -> None:
    """写 stderr。**绝不要**改成 stdout。"""
    try:
        sys.stderr.write(message + "\n")
        sys.stderr.flush()
    except Exception:  # pragma: no cover - stderr 自己坏了就没救了
        pass


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


@dataclass
class HostConfig:
    """宿主配置。缺省值就是"能直接跑起来"的那一套。"""

    plugins_dir: Path = field(default_factory=lambda: HERE / "plugins")
    host_id: str = ""
    chunk_size: int = 20
    #: 声明本宿主能提供什么。空 = 全给。
    capabilities: tuple[str, ...] = ()
    #: 收到 Bye 后等待在跑请求收尾的秒数。
    drain_timeout: float = 5.0

    def resolved_host_id(self) -> str:
        if self.host_id:
            return self.host_id
        hostname = os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "unknown"
        return f"py-host:{os.getpid()}@{hostname}"


def load_config(path: Path | str | None) -> HostConfig:
    """读 JSON 配置。文件不存在就抛 ``FileNotFoundError``（显式指定的路径不该被猜）。"""
    cfg = HostConfig()
    if path is None:
        return cfg
    p = Path(path)
    data = json.loads(p.read_bytes().decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"配置文件顶层必须是对象: {p}")

    if "plugins_dir" in data:
        raw = data["plugins_dir"]
        if not isinstance(raw, str) or not raw:
            raise ValueError("plugins_dir 必须是非空字符串")
        candidate = Path(raw)
        cfg.plugins_dir = candidate if candidate.is_absolute() else (p.parent / candidate)
    if "host_id" in data:
        if not isinstance(data["host_id"], str):
            raise ValueError("host_id 必须是字符串")
        cfg.host_id = data["host_id"]
    if "chunk_size" in data:
        value = data["chunk_size"]
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ValueError("chunk_size 必须是正整数")
        cfg.chunk_size = value
    if "capabilities" in data:
        raw = data["capabilities"]
        if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
            raise ValueError("capabilities 必须是字符串数组")
        unknown = set(raw) - plugin_api.KNOWN_CAPABILITIES
        if unknown:
            raise ValueError(f"capabilities 里有未知能力位: {sorted(unknown)}")
        cfg.capabilities = tuple(raw)
    if "drain_timeout" in data:
        value = data["drain_timeout"]
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
            raise ValueError("drain_timeout 必须是非负数字")
        cfg.drain_timeout = float(value)
    return cfg


# ---------------------------------------------------------------------------
# 写帧：带锁 + 每帧 flush
# ---------------------------------------------------------------------------


class FrameWriter:
    """把帧写到 stdout。线程安全，每帧 flush。

    为什么持有锁：多个业务协程会并发产出 ``ChatChunk``，两次写交错会
    产出半行 JSON —— 对端只会看到坏帧。锁是这里唯一正确的做法。
    """

    def __init__(self, stream: Any | None = None) -> None:
        self._stream = stream if stream is not None else getattr(sys.stdout, "buffer", sys.stdout)
        self._lock = threading.Lock()
        self.count = 0

    def write(self, frame: Frame) -> None:
        payload = encode_line(frame)
        with self._lock:
            try:
                self._stream.write(payload)
                flush = getattr(self._stream, "flush", None)
                if flush is not None:
                    flush()
            except (BrokenPipeError, OSError) as exc:
                # 对端死了。继续跑没有任何意义，直接上抛让顶层收摊。
                raise EOFError(f"写 stdout 失败，对端可能已关闭: {exc}") from exc
        self.count += 1


# ---------------------------------------------------------------------------
# 异步执行器：业务协程跑在自己的线程里
# ---------------------------------------------------------------------------


class AsyncRunner:
    """一个后台线程 + 一个事件循环。``submit`` 返回 concurrent Future。"""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._serve, name="plugin-loop", daemon=True)
        self._started = False
        self._pending: set[Any] = set()
        self._pending_lock = threading.Lock()

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_forever()
        finally:
            try:
                self._loop.close()
            except Exception:  # pragma: no cover - 关闭期的噪音
                pass

    def start(self) -> None:
        if not self._started:
            self._thread.start()
            self._started = True

    def submit(self, coro: Any) -> Any:
        self.start()
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        with self._pending_lock:
            self._pending.add(future)
        future.add_done_callback(self._forget)
        return future

    def run_blocking(self, coro: Any, *, timeout: float) -> Any:
        """在 loop 里跑完协程并**阻塞**当前线程等结果。

        只给钩子用：``HookCall`` 是同步处理的（钩子是"过路检查"，
        慢钩子会堵住后续所有帧），所以要在这里等出结论再继续读 stdin。
        """
        self.start()
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout=timeout)
        except TimeoutError:
            future.cancel()
            raise

    def _forget(self, future: Any) -> None:
        with self._pending_lock:
            self._pending.discard(future)

    def pending(self) -> list[Any]:
        with self._pending_lock:
            return list(self._pending)

    def drain(self, timeout: float) -> int:
        """等在跑的请求收尾，返回仍未完成的个数。"""
        with self._pending_lock:
            futures = list(self._pending)
        for future in futures:
            try:
                future.result(timeout=timeout)
            except Exception:  # noqa: BLE001 - 收尾期的异常已经记过日志了
                pass
        with self._pending_lock:
            return len(self._pending)

    def stop(self) -> None:
        if not self._started:
            return
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
        except RuntimeError:  # pragma: no cover - loop 已关
            pass
        self._thread.join(timeout=3.0)


# ---------------------------------------------------------------------------
# 流式切分
# ---------------------------------------------------------------------------

_ASCII_WORD = re.compile(r"[A-Za-z0-9_]")


def tokenize(text: str) -> list[str]:
    """切成"token"。中文按字、英文按词、空白按原样保留。

    关键性质：``"".join(tokenize(text)) == text``。任何丢空格的切法都会
    让流式正文与非流式正文不一致 —— 那是很难查的 bug。
    """
    tokens: list[str] = []
    buf: list[str] = []
    for ch in text:
        if ch.isascii() and _ASCII_WORD.match(ch):
            buf.append(ch)
            continue
        if buf:
            tokens.append("".join(buf))
            buf.clear()
        tokens.append(ch)
    if buf:
        tokens.append("".join(buf))
    return tokens


def batch(items: Sequence[str], size: int) -> Iterable[list[str]]:
    """按 ``size`` 分组。``size <= 0`` 时全部一组。"""
    if size <= 0:
        if items:
            yield list(items)
        return
    for start in range(0, len(items), size):
        yield list(items[start : start + size])


# ---------------------------------------------------------------------------
# 宿主
# ---------------------------------------------------------------------------


class NoChatProvider(RuntimeError):
    """没有任何可用的 ChatProvider。"""


@dataclass
class ProviderOutcome:
    """一次 ChatProvider 调用的结果，流式与非流式共用。"""

    content: str = ""
    usage: WireUsage = field(default_factory=WireUsage)
    model: str = ""
    saw_finish: bool = True
    #: 上游直接给出的增量（异步生成器时才有）。``None`` 表示由宿主切分。
    deltas: list[str] | None = None


class PluginHost:
    """协议状态机。一个进程一个实例。"""

    def __init__(
        self,
        registry: Registry,
        *,
        config: HostConfig,
        writer: FrameWriter,
        runner: AsyncRunner | None = None,
    ) -> None:
        self.registry = registry
        self.config = config
        self.writer = writer
        self.runner = runner if runner is not None else AsyncRunner()
        self.ready_sent = False
        self.bye_sent = False
        self.bad_frames = 0
        self.stopping = False
        #: 内核在 Hello 里声明的 wants
        self.wants: tuple[str, ...] = ()
        #: 平台客户端。``None`` = 还没装（握手之前）。
        #:
        #: # 为什么在握手时装
        #
        # 装太早的话，``platform_api`` 会报告「支持」而实际没有对端 ——
        # 插件在模块导入期问一次 ``supports()`` 就会拿到一个后来变假的答案。
        # 握手之后才装，意味着「内核在」与「平台通道在」是同一件事。
        self.platform: platform_client.HostPlatformClient | None = None
        #: 宿主能力客户端。``None`` = 还没装（握手之前，或内核版本 < 5）。
        #:
        #: 与 ``platform`` 同一套理由：装太早会让 ``host_api.supports()``
        #: 报一个后来变假的 True。它**只在 v5 及以上注入** —— 老内核不认识
        #: ``host_call``，注进去只会让插件的调用等到超时。
        self.capabilities_client: host_client.HostCapabilityClient | None = None

    # -- 帧分发 ----------------------------------------------------------

    def handle(self, frame: Frame) -> None:
        """处理一个已解码的帧。**同步**处理控制帧，业务帧丢给 loop。"""
        if isinstance(frame, Hello):
            self.on_hello(frame)
            return
        if isinstance(frame, Chat):
            self.on_chat(frame)
            return
        if isinstance(frame, Bye):
            self.on_bye(frame)
            return
        # --- 内核 v3：钩子与工具 ---
        if isinstance(frame, v3.HookList):
            self.on_hook_list(frame)
            return
        if isinstance(frame, v3.HookCall):
            self.on_hook_call(frame)
            return
        if isinstance(frame, v3.ToolList):
            self.on_tool_list(frame)
            return
        if isinstance(frame, v3.ToolCall):
            self.on_tool_call(frame)
            return
        # --- 内核 v4：平台动作的结果 ---
        #
        # 这是**唯一**一个「宿主发出请求、内核回结果」的方向。它必须在
        # 「不该由内核发来的帧」那条兜底之前处理，否则会被当成协议违规。
        if isinstance(frame, v4.PlatformResult):
            self.on_platform_result(frame)
            return
        # --- 内核 v5：宿主能力的结果 ---
        #
        # 与 `PlatformResult` 同一条理由：它是「宿主发出请求、内核回结果」
        # 的方向，必须在「不该由内核发来的帧」那条兜底之前处理。
        if isinstance(frame, v5.HostResult):
            self.on_host_result(frame)
            return
        # 内核可能比宿主新。已知帧类型里出现"宿主不该收到"的（Ready/ChatOk/...）
        # 说明对面接错了管道 —— 记日志但不自杀，让内核自己发现请求没回。
        log(f"[warn] 忽略不应由内核发来的帧: {frame.TYPE}")
        self.note_bad_frame()

    def note_bad_frame(self) -> None:
        self.bad_frames += 1
        if self.bad_frames >= MAX_CONSECUTIVE_BAD_FRAMES:
            raise ProtocolFatal(
                f"连续收到 {self.bad_frames} 个无法处理的帧，停止运行（对端可能接错了管道）"
            )

    def note_good_frame(self) -> None:
        self.bad_frames = 0

    # -- Hello -----------------------------------------------------------

    def on_hello(self, frame: Hello) -> None:
        version = frame.protocol_version
        self.wants = tuple(frame.wants)
        log(f"[hello] 内核协议版本={version} wants={list(frame.wants) or '(全部)'}")

        if version not in SUPPORTED_PROTOCOL_VERSIONS:
            # 版本不匹配是握手阶段就该暴露的问题，别拖到某个字段解析失败。
            detail = (
                f"协议版本不匹配：内核={version}，本宿主支持="
                f"{sorted(SUPPORTED_PROTOCOL_VERSIONS)}（PROTOCOL_VERSION={PROTOCOL_VERSION}）"
            )
            log(f"[fatal] {detail}")
            self.writer.write(
                Ready(
                    protocol_version=PROTOCOL_VERSION,
                    host_id=self.config.resolved_host_id(),
                    loaded=[],
                    notes=[detail],
                )
            )
            self.ready_sent = True
            raise ProtocolFatal(detail)

        loaded, notes = plugin_api.collect_plugin_summary(self.registry)
        offered = self.registry.describe_for(list(frame.wants))
        if self.config.capabilities:
            capped = set(self.config.capabilities)
            offered = {k: v for k, v in offered.items() if k in capped}
        # 把"能提供什么"也写进 notes：内核只看 loaded 会误以为宿主什么都能干。
        notes = list(notes)
        for capability, plugin_ids in sorted(offered.items()):
            # v3 的钩子与工具帧已经定稿，不再是「待实现」。
            # 留一条正常的能力摘要即可 —— 早期版本这里写「帧协议待内核 v3」，
            # 那个提示现在已经过期，会让运维以为钩子还不能用。
            if not plugin_ids:
                notes.append(f"能力 {capability} 没有可用插件")

        self.writer.write(
            Ready(
                protocol_version=PROTOCOL_VERSION,
                host_id=self.config.resolved_host_id(),
                loaded=loaded,
                notes=notes,
            )
        )
        self.ready_sent = True
        self.note_good_frame()
        log(f"[ready] 已加载 {len(loaded)} 个插件: {loaded}")

        # ---- 平台通道：握手成功后才注入 ----
        #
        # 顺序在这里是语义：``Ready`` 已经写出去了，说明对端真的在。
        # 反过来（先注入再写 Ready）会让插件在模块导入期问到的
        # ``platform_api.supports()`` 变成一个「内核其实没起」的假答案。
        #
        # 版本 < 4 的内核不认识 ``platform_call``：注入它只会让插件的调用
        # 等到超时。所以只在 v4 及以上注入 —— 老内核上 ``platform_api``
        # 保持默认（``UnsupportedPlatformClient``），插件拿到的是立刻抛的
        # 「没有平台通道」，而不是等 30 秒。
        if version >= v4.PROTOCOL_V4:
            self.platform = platform_client.install_into(
                self.writer.write,
                session_id="",
                actions=None,
            )
            log("[platform] 平台动作通道已注入（platform_api.set_client）")
        else:
            self.platform = None
            log(
                f"[platform] 内核协议版本 {version} < 4，不注入平台客户端"
                f"（插件调用会立刻报「没有平台通道」，而不是等超时）"
            )

        # ---- 宿主能力通道：v5 及以上才注入 ----
        #
        # # 为什么与平台通道分开判断
        #
        # 两个能力位是**独立演进**的：内核可能到了 v4（有平台动作）但还没到
        # v5（没有宿主能力）。用一个版本号判两件事，会在那种部署里把
        # `host_api` 的调用送进一条永远等不到回应的路。
        #
        # 老内核不注入时 `host_api` 保持默认（`UnsupportedHostClient`），
        # 插件拿到的是一条立刻抛的「没有宿主通道」—— 与等 30 秒超时相比，
        # 那是天壤之别：前者能立刻降级，后者把整轮对话挂住。
        if version >= v5.PROTOCOL_V5:
            self.capabilities_client = host_client.install_into(
                self.writer.write,
                actions=None,
            )
            log("[host] 宿主能力通道已注入（host_api.set_client）")
        else:
            self.capabilities_client = None
            log(
                f"[host] 内核协议版本 {version} < 5，不注入宿主能力客户端"
                f"（插件调用会立刻报「没有宿主通道」，而不是等超时）"
            )

    # -- Chat ------------------------------------------------------------

    def on_chat(self, frame: Chat) -> None:
        if not self.ready_sent:
            # 先到 Chat 后到 Hello：说明内核实现有问题，但别静默——
            # 回一条 chat_err 让它知道这轮不会被处理。
            log(f"[warn] 握手前收到 Chat({frame.request_id})，按未握手处理")
        self.note_good_frame()
        self.runner.submit(self._chat_task(frame))

    async def _chat_task(self, request: Chat) -> None:
        """一个 Chat 请求的完整生命周期。任何异常都变成 ``ChatErr``。"""
        try:
            outcome = await self._call_provider(request)
        except NoChatProvider as exc:
            log(f"[chat:{request.request_id}] 失败: {exc}")
            self.safe_write(ChatErr(request_id=request.request_id, kind="network", message=str(exc)))
            return
        except asyncio.CancelledError:
            log(f"[chat:{request.request_id}] 被取消")
            self.safe_write(
                ChatErr(request_id=request.request_id, kind="timeout", message="请求被取消（宿主关闭）")
            )
            raise
        except Exception as exc:  # noqa: BLE001 - 插件业务异常不该杀宿主
            detail = f"{type(exc).__name__}: {exc}"
            log(f"[chat:{request.request_id}] 插件抛异常: {detail}")
            for line in traceback.format_exc().rstrip().splitlines():
                log(f"    {line}")
            self.safe_write(
                ChatErr(request_id=request.request_id, kind="panic", message=detail or "插件未给出错误信息")
            )
            return

        if request.stream:
            self._emit_stream(request, outcome)
        else:
            self.safe_write(
                ChatOk(
                    request_id=request.request_id,
                    content=outcome.content,
                    usage=outcome.usage,
                    model=outcome.model,
                )
            )
            log(f"[chat:{request.request_id}] ok，{len(outcome.content)} 字")

    def _emit_stream(self, request: Chat, outcome: ProviderOutcome) -> None:
        """批量刷出增量，然后发收尾帧。"""
        size = self.config.chunk_size
        deltas = outcome.deltas if outcome.deltas is not None else tokenize(outcome.content)
        emitted = 0
        for group in batch(deltas, size):
            delta = "".join(group)
            if not delta:
                continue
            self.safe_write(ChatChunk(request_id=request.request_id, delta=delta))
            emitted += 1
        self.safe_write(
            ChatDone(
                request_id=request.request_id,
                content=outcome.content,
                usage=outcome.usage,
                model=outcome.model,
                saw_finish=outcome.saw_finish,
                frames=emitted,
            )
        )
        log(f"[chat:{request.request_id}] stream done，{emitted} 帧 / {len(outcome.content)} 字")

    async def _call_provider(self, request: Chat) -> ProviderOutcome:
        providers = self.registry.usable_providers()
        if not providers:
            raise NoChatProvider(
                "没有可用的 ChatProvider：插件目录里没有声明 @chat_provider 的插件，或全部加载失败"
            )

        errors: list[str] = []
        payload = {
            "request_id": request.request_id,
            "messages": [{"role": m.role, "content": m.content} for m in request.messages],
            "json_mode": request.json_mode,
            "stream": request.stream,
        }
        for provider in providers:
            try:
                return await self._invoke_provider(provider, payload, request)
            except Exception as exc:  # noqa: BLE001 - 换下一个 provider
                detail = f"{provider.plugin_id}.{provider.attr_name}: {type(exc).__name__}: {exc}"
                log(f"[chat:{request.request_id}] provider 失败，尝试下一个: {detail}")
                for line in traceback.format_exc().rstrip().splitlines():
                    log(f"    {line}")
                errors.append(detail)
        raise RuntimeError("所有 ChatProvider 都失败: " + "; ".join(errors))

    async def _invoke_provider(
        self, provider: Any, payload: Mapping[str, Any], request: Chat
    ) -> ProviderOutcome:
        result = await plugin_api.invoke(provider.callable(), payload)

        # 异步生成器：上游自己流式产出增量，宿主原样收集后批量转发。
        if hasattr(result, "__aiter__"):
            deltas: list[str] = []
            async for delta in result:
                if not isinstance(delta, str):
                    raise TypeError(f"provider 的流式产出必须是 str，收到 {type(delta).__name__}")
                deltas.append(delta)
            return ProviderOutcome(content="".join(deltas), deltas=deltas)

        # 同步生成器：迭代消费，语义同上。
        if hasattr(result, "__iter__") and not isinstance(result, (str, bytes, Mapping)):
            collected: list[str] = []
            for delta in result:
                if not isinstance(delta, str):
                    raise TypeError(f"provider 的流式产出必须是 str，收到 {type(delta).__name__}")
                collected.append(delta)
            return ProviderOutcome(content="".join(collected), deltas=collected)

        if isinstance(result, str):
            result = ChatReply(content=result)

        if not isinstance(result, ChatReply):
            raise TypeError(
                f"provider 必须返回 ChatReply / str / 增量序列，收到 {type(result).__name__}"
            )
        return ProviderOutcome(
            content=result.content,
            usage=_usage_from(result.usage),
            model=result.model,
            saw_finish=result.saw_finish,
            deltas=None,
        )

    def safe_write(self, frame: Frame) -> None:
        """写帧并把"对端已死"翻译成停止信号。"""
        try:
            self.writer.write(frame)
        except EOFError as exc:
            log(f"[fatal] {exc}")
            self.stopping = True
            raise ProtocolFatal(str(exc)) from exc

    # -- 钩子（内核 v3） -------------------------------------------------

    def on_hook_list(self, frame: "v3.HookList") -> None:
        """回答"你挂了哪些钩子"。

        空列表是**显式的降级信号**：v2 老宿主不认识这个帧，内核据此认为
        "没有钩子"，而不是整轮报错。
        """
        specs: list[Any] = []
        for hook_name in sorted(self.registry.hooks):
            records = self.registry.hooks_for(hook_name)
            if not records:
                continue
            # 同一钩子挂多个插件时，用其中最小的 priority 作为整体顺序。
            priority = min((r.priority for r in records), default=0)
            specs.append(v3.HookSpec(hook=hook_name, priority=priority))
        self.safe_write(v3.HookListOk(request_id=frame.request_id, hooks=specs))
        self.note_good_frame()
        log(f"[hook-list:{frame.request_id}] {len(specs)} 个钩子: {[s.hook for s in specs]}")

    def on_hook_call(self, frame: "v3.HookCall") -> None:
        """同步处理：钩子是"过路检查"，必须快速返回，不能拖住后续帧。"""
        self.note_good_frame()
        # # 先把「这一轮是哪个会话」记到平台客户端上
        #
        # 插件在钩子里调 `message.send_text` 时不会、也不该自己传 session_id
        # —— 它拿到的 `ctx` 是钩子载荷，不是会话对象。
        #
        # 而执行部按 session_id 第一段选平台（`qq:group:123` → `qq`）。
        # 注入时给的是空串（那时还不知道在处理谁），如果不在这里刷新，
        # 24 个平台动作会全部 `NoPlatform` —— 每一层都「正常工作」，
        # 只有最后一跳选不到人。这个 bug 在单测里看不出来。
        self._note_session_from(frame.payload)
        records = self.registry.hooks_for(frame.hook)
        if not records:
            # 没挂这个钩子 = 放行。这是最常见的情况，不该记成失败。
            self.safe_write(v3.HookResult(request_id=frame.request_id, outcome=v3.Continue()))
            log(f"[hook:{frame.hook}] 无插件，放行")
            return
        try:
            outcome = self.runner.run_blocking(
                self._run_hooks(records, frame.hook, frame.payload), timeout=HOOK_TIMEOUT_SECONDS
            )
        except TimeoutError:
            # 钩子超时按放行处理：拦下会让用户看到莫名的拒绝，
            # 而超时的原因可能在宿主侧。记日志，别让用户背锅。
            log(f"[hook:{frame.hook}] 超时 {HOOK_TIMEOUT_SECONDS}s，按放行处理")
            outcome = v3.Continue()
        except Exception as exc:  # noqa: BLE001
            log(f"[hook:{frame.hook}] 插件抛异常，按放行处理: {type(exc).__name__}: {exc}")
            for line in traceback.format_exc().rstrip().splitlines():
                log(f"    {line}")
            outcome = v3.Continue()
        self.safe_write(v3.HookResult(request_id=frame.request_id, outcome=outcome))
        log(f"[hook:{frame.hook}] -> {outcome.DECISION}")

    def _note_session_from(self, payload: Any) -> None:
        """从钩子载荷的 `ident` 里取会话 id，刷新到平台客户端。

        载荷形状（见 `docs/PLUGIN-HOOKS.md`）：

        ```json
        {"user_text": "...", "ident": {"session_id": "qq:group:123", ...}}
        ```

        取不到就**保持原值** —— 一次取不到不该把之前记下的会话清成空串
        （那会让后续调用突然选不到平台）。
        """
        if self.platform is None:
            return
        if not isinstance(payload, dict):
            return
        ident = payload.get("ident")
        if not isinstance(ident, dict):
            return
        # 传整份 ident 而不是只传 session_id。
        #
        # `session.context` 需要 `sender_id` / `role` 才答得出「谁在说话、
        # 是不是管理员」，而那些字段只在 ident 里。只传 session_id 的话
        # 插件得自己从 `ctx.get("ident")` 抠出来再传进动作参数 ——
        # 漏了不报错，只是 `is_admin` 永远是 False。
        self.platform.set_ident(ident)

    async def _run_hooks(
        self, records: Sequence[Any], hook_name: str, payload: Any
    ) -> "v3.HookOutcome":
        """按 priority 顺序跑钩子。

        ``Blocked`` 立刻短路（拦住就没什么好改的了）；``Modified`` 记住改动并
        继续跑后续钩子 —— 后面的钩子看到的是改过的 payload；跑完如果没人拦，
        返回**最后一次改动**（而不是 ``Continue``，那会把改动丢掉）。
        """
        current = payload
        last_modified: "v3.Modified | None" = None
        for record in records:
            result = await plugin_api.invoke(record.callable(), _HookContext(hook_name, current))
            if result is None:
                continue
            if isinstance(result, Mapping):
                result = v3.HookOutcome.from_json(dict(result), "hook_result")

            # 插件作者的 import 来源（plugin_api）与协议层（frames_v3）是同形两套类，
            # 都要认 —— 否则作者照文档写 plugin_api.Modified 会静默失效。
            if isinstance(result, (v3.Blocked, plugin_api.Blocked)):
                # 必须把 `silent` 一起带过去。原样重建成 `Blocked(reason=...)`
                # 会把静默拍平成「说一句话」—— 插件的意图在这里被丢掉，
                # 而上面那条 isinstance 分支明明认出了它。
                return v3.Blocked(
                    reason=result.reason,
                    silent=getattr(result, "silent", False),
                )
            if isinstance(result, (v3.Modified, plugin_api.Modified)):
                current = result.payload
                last_modified = v3.Modified(payload=current)
                continue
            if isinstance(result, (v3.Continue, plugin_api.Continue)):
                continue
            raise TypeError(
                f"钩子 {hook_name} 必须返回 Continue/Modified/Blocked，收到 {type(result).__name__}"
            )
        return last_modified if last_modified is not None else v3.Continue()

    # -- 工具（内核 v3） -------------------------------------------------

    # -- 平台动作（内核 v4） ---------------------------------------------

    def on_platform_result(self, frame: "v4.PlatformResult") -> None:
        """宿主发出去的动作有结果了。**同步**处理：只兑现一个 future。"""
        self.note_good_frame()
        delivered = self.platform is not None and self.platform.deliver(frame)
        if delivered:
            log(
                f"[platform:{frame.request_id}] -> ok={frame.ok}"
                + (f" error={frame.error[:120]}" if frame.error else "")
            )
        else:
            # 无人认领：请求已超时，或对端回了一个本进程没发过的 id。
            # 不是错误，记 debug 级就够（超时是常见路径）。
            log(f"[platform:{frame.request_id}] 无人认领的结果（可能已超时），已丢弃")

    # -- 宿主能力（内核 v5） ---------------------------------------------

    def on_host_result(self, frame: "v5.HostResult") -> None:
        """宿主发出去的能力调用有结果了。**同步**处理：只兑现一个 future。

        # 为什么必须同步且极快

        它跑在读线程上。这里做任何慢操作（写盘、等 IO）都会让下一条
        `HookCall` 排在后面 —— 而钩子是「过路检查」，慢一个就拖住整轮。
        实现上只有一次字典 pop 与一次 `call_soon_threadsafe`。
        """
        self.note_good_frame()
        delivered = self.capabilities_client is not None and self.capabilities_client.deliver(
            frame
        )
        if delivered:
            log(
                f"[host:{frame.request_id}] -> ok={frame.ok}"
                + (f" error={frame.error[:120]}" if frame.error else "")
            )
        else:
            # 无人认领：请求已超时，或对端回了一个本进程没发过的 id。
            # 不是错误，记 debug 级就够（超时是常见路径）。
            log(f"[host:{frame.request_id}] 无人认领的结果（可能已超时），已丢弃")

    def on_tool_list(self, frame: "v3.ToolList") -> None:
        specs = [
            v3.WireToolSpec(
                name=record.name,
                description=record.description,
                parameters=dict(record.schema)
                if isinstance(record.schema, Mapping)
                else {"type": "object", "properties": {}},
            )
            for record in self.registry.tools.values()
            if not record.error
        ]
        self.safe_write(v3.ToolListOk(request_id=frame.request_id, tools=specs))
        self.note_good_frame()
        log(f"[tool-list:{frame.request_id}] {len(specs)} 个工具: {[s.name for s in specs]}")

    def on_tool_call(self, frame: "v3.ToolCall") -> None:
        """工具调用丢给 loop（可能慢），失败也回一条 ``ok=false``。"""
        self.note_good_frame()
        self.runner.submit(self._tool_task(frame))

    async def _tool_task(self, frame: "v3.ToolCall") -> None:
        record = self.registry.get_tool(frame.tool)
        if record is None:
            self.safe_write(
                v3.ToolResult(
                    request_id=frame.request_id,
                    ok=False,
                    error=f"没有名为 {frame.tool!r} 的工具（可用: {sorted(self.registry.tools)}）",
                )
            )
            return
        arguments = frame.arguments
        if arguments is None:
            arguments = {}
        try:
            result = await asyncio.wait_for(
                plugin_api.invoke(record.callable(), arguments), timeout=TOOL_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            log(f"[tool:{frame.tool}] 超时 {TOOL_TIMEOUT_SECONDS}s")
            self.safe_write(
                v3.ToolResult(request_id=frame.request_id, ok=False, error=f"工具超时（{TOOL_TIMEOUT_SECONDS}s）")
            )
            return
        except Exception as exc:  # noqa: BLE001 - 工具失败是正常回答
            detail = f"{type(exc).__name__}: {exc}"
            log(f"[tool:{frame.tool}] 失败: {detail}")
            for line in traceback.format_exc().rstrip().splitlines():
                log(f"    {line}")
            self.safe_write(v3.ToolResult(request_id=frame.request_id, ok=False, error=detail))
            return

        content = self._tool_content(result)
        self.safe_write(v3.ToolResult(request_id=frame.request_id, ok=True, content=content))
        log(f"[tool:{frame.tool}] ok，{len(content)} 字")

    @staticmethod
    def _tool_content(result: Any) -> str:
        """把工具返回值转成 ``content`` 字符串。

        dict / list 转 JSON（模型读 JSON 比读 repr 准），str 原样，
        bytes 用 repr 兜住（不让它悄悄变成 b'...' 的二进制乱码）。
        """
        if isinstance(result, str):
            return result
        if isinstance(result, (bytes, bytearray)):
            return repr(bytes(result))
        if result is None:
            return ""
        try:
            return json.dumps(result, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(result)

    # -- Bye -------------------------------------------------------------

    def on_bye(self, frame: Bye) -> None:
        log(f"[bye] 内核要求退出，原因={frame.reason!r}")
        self.stopping = True

    def shutdown(self, *, reason: str, notify: bool) -> int:
        """收尾：等在跑的请求，可选发 Bye，停 loop。返回退出码。"""
        remaining = self.runner.drain(self.config.drain_timeout)
        if remaining:
            log(f"[shutdown] {remaining} 个请求在 {self.config.drain_timeout}s 内没跑完，直接放弃")
        # 两条通道上的等待者都要叫醒。
        #
        # # 为什么不叫醒只是「慢一点」而不是「错」
        #
        # 内核已经退出（或正在退出），那些请求永远不会有结果。不叫醒的话，
        # 插件的协程会挂到自己的超时（默认 30 秒），而这 30 秒里
        # `self.runner.stop()` 之后的事件循环已经不会再跑业务协程 ——
        # 那段时间纯粹是在等一个不可能到来的帧。
        for name, client in (
            ("平台", self.platform),
            ("宿主能力", self.capabilities_client),
        ):
            if client is None:
                continue
            n = client.fail_all_pending(reason)
            if n:
                log(f"[shutdown] {name}通道上 {n} 个在途调用已叫醒（{reason}）")
        if notify and not self.bye_sent:
            try:
                self.writer.write(Bye(reason=reason))
                self.bye_sent = True
            except EOFError:
                log("[shutdown] 对端已关闭，Bye 发不出去（正常）")
        self.runner.stop()
        return EXIT_OK


class ProtocolFatal(RuntimeError):
    """协议层不可恢复：版本不匹配、对端关闭、垃圾帧刷屏。"""


class _HookContext:
    """传给钩子的上下文对象。

    插件作者写 ``async def gate(self, ctx)``，然后 ``ctx.hook`` /
    ``ctx.payload``。用对象而不是裸 dict：钩子名和 payload 是两个不同
    维度的信息，混在一个 dict 里容易和 payload 自己的键撞名。
    """

    __slots__ = ("hook", "payload")

    def __init__(self, hook: str, payload: Any) -> None:
        self.hook = hook
        self.payload = payload

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"HookContext(hook={self.hook!r}, payload_keys={list(self.payload) if isinstance(self.payload, Mapping) else type(self.payload).__name__})"

    def get(self, key: str, default: Any = None) -> Any:
        """便捷读取：``ctx.get("messages")``。"""
        if isinstance(self.payload, Mapping):
            return self.payload.get(key, default)
        return default


def _usage_from(raw: Mapping[str, int] | None) -> WireUsage:
    if not raw:
        return WireUsage()
    def pick(key: str) -> int:
        value = raw.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return 0
        return int(value)

    return WireUsage(
        prompt_tokens=pick("prompt_tokens"),
        completion_tokens=pick("completion_tokens"),
        reasoning_tokens=pick("reasoning_tokens"),
        cache_hit_tokens=pick("cache_hit_tokens"),
    )


# ---------------------------------------------------------------------------
# 主循环
# ---------------------------------------------------------------------------


def serve(
    host: PluginHost,
    *,
    stdin: Any | None = None,
    max_frames: int | None = None,
) -> int:
    """读循环。返回退出码。"""
    stream = stdin if stdin is not None else sys.stdin.buffer
    handled = 0
    try:
        for raw in iter(stream.readline, b""):
            if host.stopping:
                break
            line = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
            if not line.strip():
                continue
            try:
                frame = frames_mod.parse_line(line)
            except FrameError as exc:
                # 坏帧要报出来。静默跳过会让"插件不生效"变成无法排查的问题。
                log(f"[frame-error] {exc}")
                preview = line.strip()
                log(f"    原始行: {preview[:300]}{'...' if len(preview) > 300 else ''}")
                host.note_bad_frame()
                continue
            if frame is None:
                continue
            host.handle(frame)
            handled += 1
            if max_frames is not None and handled >= max_frames:
                break
        else:
            log("[eof] stdin 关闭")
    except ProtocolFatal as exc:
        log(f"[fatal] {exc}")
        return _fatal_shutdown(host, str(exc))
    except KeyboardInterrupt:
        log("[signal] KeyboardInterrupt")
        return host.shutdown(reason="shutdown", notify=True)
    except Exception as exc:  # noqa: BLE001 - 顶层兜底
        log(f"[fatal] 未捕获异常: {type(exc).__name__}: {exc}")
        for line in traceback.format_exc().rstrip().splitlines():
            log(f"    {line}")
        try:
            host.shutdown(reason="crashed", notify=False)
        except Exception:  # pragma: no cover
            pass
        return EXIT_SOFTWARE

    if host.stopping:
        return host.shutdown(reason="shutdown", notify=False)
    # stdin 走到 EOF：内核把管道关了。发 Bye 说明"我这边干净退出"。
    return host.shutdown(reason="shutdown", notify=True)


def _fatal_shutdown(host: PluginHost, message: str) -> int:
    try:
        host.shutdown(reason="crashed", notify=False)
    except Exception:  # pragma: no cover
        pass
    log(f"[fatal] 以退出码 {EXIT_PROTOCOL} 结束: {message}")
    return EXIT_PROTOCOL


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="host.py",
        description="Jarvis 插件宿主：JSON Lines over stdio 的 Python 侧实现",
    )
    parser.add_argument("--config", type=Path, default=None, help="JSON 配置文件路径")
    parser.add_argument("--plugins-dir", type=Path, default=None, help="插件目录（覆盖配置）")
    parser.add_argument("--host-id", type=str, default=None, help="写进 Ready 帧的宿主标识")
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=None,
        help=f"流式每帧多少个 token（默认 20）",
    )
    parser.add_argument(
        "--max-frames",
        type=int,
        default=None,
        help="处理这么多帧后退出（调试/测试用）",
    )
    parser.add_argument(
        "--print-protocol",
        action="store_true",
        help="打印支持的帧类型与协议版本后退出",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.print_protocol:
        info = {
            "protocol_version": PROTOCOL_VERSION,
            "supported_versions": sorted(SUPPORTED_PROTOCOL_VERSIONS),
            "frames": sorted(frames_mod.FRAME_TYPES),
            "capabilities": sorted(plugin_api.KNOWN_CAPABILITIES),
        }
        sys.stdout.write(json.dumps(info, ensure_ascii=False, indent=2) + "\n")
        return EXIT_OK

    try:
        config = load_config(args.config)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        log(f"[usage] 配置文件读不了: {exc}")
        return EXIT_USAGE
    if args.plugins_dir is not None:
        config.plugins_dir = args.plugins_dir
    if args.host_id is not None:
        config.host_id = args.host_id
    if args.chunk_size is not None:
        if args.chunk_size <= 0:
            log("[usage] --chunk-size 必须为正整数")
            return EXIT_USAGE
        config.chunk_size = args.chunk_size

    registry = plugin_api.Registry()

    loader = PluginLoader(config.plugins_dir, registry=registry, log=log)
    results = loader.load_all()
    loaded, notes = loader.summary()
    log(
        f"[load] 目录={config.plugins_dir} 总数={len(results)} 成功={len(loaded)} "
        f"失败={len(results) - len(loaded)}"
    )
    for note in notes:
        log(f"[load-note] {note}")

    writer = FrameWriter()
    host = PluginHost(registry, config=config, writer=writer)

    def _on_signal(signum: int, _frame: Any) -> None:
        log(f"[signal] 收到 {signum}，准备退出")
        host.stopping = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):  # pragma: no cover - 非主线程/平台不支持
            pass

    log(f"[start] pid={os.getpid()} host_id={config.resolved_host_id()} 等 Hello")
    code = serve(host, max_frames=args.max_frames)
    log(f"[exit] code={code} 共写出 {writer.count} 帧")
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:  # pragma: no cover
        sys.exit(EXIT_PROTOCOL)
