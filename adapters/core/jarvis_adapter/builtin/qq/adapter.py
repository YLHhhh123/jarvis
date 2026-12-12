"""QQAdapter：OneBot v11 反向 WebSocket 适配器插件。

职责边界（框架 vs 插件）
-----------------------
框架负责：要不要回（Router）、会话 id（Session）、调 Jarvis（Brain）、长回复分段。
**插件只管三件事**：连上 OneBot、把事件转成 :class:`IncomingMessage`、把
:class:`OutgoingMessage` 发出去。

所以本文件里**没有**任何「群里要不要回」「前缀怎么判」的业务判断——那些已经
在 ``convert.py`` 里算成布尔标记了，剩下由框架决定。

连接模型
--------
OneBot v11 的「反向 WS」是：NapCat/SnowLuma 是 **WS 客户端**，它主动连到
本进程监听的 ``/ws`` 端点。所以我们是服务端。

为什么用 ``aiocqhttp`` 而不是自己写 WS
--------------------------------------
反向 WS 的坑不在「接一个 websocket」，而在这些地方：

1. **echo 匹配**：每个 action 请求带 ``echo``，回包靠它找回对应 Future。
2. **连接身份**：``X-Self-ID`` / ``X-Client-Role`` 决定这条连接是收事件、收回包
   还是两者都收（``universal``）。多账号必须按 self_id 分开存连接。
3. **超时与断线**：action 发出后连接断了，等待中的 Future 必须失败而不是挂死。

这些 ``aiocqhttp`` 都处理好了，而且 AstrBot 生产环境跑的就是它。

关于 ``use_ws_reverse``
-----------------------
aiocqhttp 1.x 的 ``CQHttp`` **没有** ``use_ws_reverse`` 参数——它在 ``__init__``
里无条件注册 ``/ws``、``/ws/event``、``/ws/api`` 三个反向 WS 端点。传一个不存在的
关键字参数只会 ``TypeError``。旧版单体适配器（``adapters/qq``）用的也是同一个
签名，所以这里保持一致：只传 ``import_name`` / ``access_token`` / ``api_timeout_sec``。

启动不能阻塞
------------
``CQHttp.run()`` 会阻塞到进程结束。这里改用 ``server_app.run_task(...)``
（Quart 的协程版），拿到的协程丢进 ``asyncio.create_task``，``start()`` 立刻返回。
``stop()`` 通过 ``shutdown_trigger`` 让 hypercorn 优雅退出。

断线重连
--------
**插件不管重连。** WS 客户端（NapCat/SnowLuma）自己会重连，我们只是被动接受
连接。插件要做的只有两件事：连接断开时不要让进程崩（aiocqhttp 内部已处理），
以及 ``send()`` 在没有连接时**明确报错**（而不是静默丢弃，那样用户会以为
「模型没回」）。

语音（``supports_voice`` / ``send_voice``）
-------------------------------------------
支持，但**不做格式转码**。框架给的是 Jarvis 合成的 WAV，我们直接塞进 OneBot
的 ``record`` 段（``file: "base64://<...>"``），由 NapCat 自己处理。

为什么不做转码：QQ 的原生语音格式是 **SILK v3**（不是 WAV/MP3）。要把 WAV 转成
SILK 需要额外的编解码依赖（``pilk`` / ``silk-python``，后者还要 native 编译），
而收益只是「在客户端显示成语音条而不是文件」。这一版明确**不做**，代价写在
README 的已知限制里。

NapCat 侧的实测行为：它自己带 ffmpeg 转码，收到 base64 的 WAV 会尽量转成
SILK 再发；转不动时它会退化成发一个文件。两种情况用户都**收得到东西**，
不会有「消息消失了」这种失败。
"""

from __future__ import annotations

import asyncio
import base64
import logging
import socket
from typing import Any, Mapping

from jarvis_adapter.message import OutgoingMedia, OutgoingMessage
from jarvis_adapter.plugin import AdapterPlugin

from .convert import PLATFORM, event_to_message
from .onebot import (
    build_message_segments,
    build_voice_segments,
    describe_event,
    id_str,
)

logger = logging.getLogger(__name__)


def _onebot_media_ref(item: OutgoingMedia) -> str:
    """把一条出站媒体转成 OneBot ``data.file`` 的值。

    三种载体分别变成 OneBot 认的三种形态（见 ``supports_media`` 的注释）。
    ``data`` 优先：已经拿到字节时不该让它再走一次网络或磁盘。

    **本地路径原样交出去**（不做 ``file://`` 前缀）：NapCat / go-cqhttp
    都接受裸路径，而带 scheme 的写法在不同实现之间不一致。
    """
    if item.data:
        return "base64://" + base64.b64encode(item.data).decode("ascii")
    if item.path:
        return item.path
    return item.url

#: ``stop()`` 等 hypercorn 收尾的上限（秒）。框架另有 5 秒总预算，
#: 这里必须更小，否则框架超时会把我们 cancel 掉，反而拿不到干净退出。
_SHUTDOWN_GRACE_SECONDS = 3.0

#: ``start()`` 等端口开始监听的上限（秒）。
#:
#: hypercorn 是异步起来的：``run_task`` 返回协程立刻就返回了，真正的 bind 发生在
#: 协程被调度之后。不等一下的话，``start()`` 一返回就去连会 ``ConnectionRefused``；
#: 更糟的是「端口被占」这种错误要等到几秒后才在日志里出现，和插件启动日志对不上。
_LISTEN_READY_TIMEOUT = 3.0

#: 未配置 path 时的默认值，与 aiocqhttp 注册的端点一致。
DEFAULT_PATH = "/ws"


def _port_is_free(bind: str, port: int) -> bool:
    """检查端口能否 bind。**启动前**调用，而不是靠探测连接的成败判断。

    为什么需要这一步：光靠「连 127.0.0.1:port 连得上」不够——端口被**别的**
    服务占着时也连得上，于是我们会误判成「自己监听成功」，然后第一条消息
    进来才发现 `send_msg` 是发给了别人。bind 一次才是确定性的判据。

    检查完立刻 close，中间那几毫秒的竞态无法避免（谁也没法原子地「检查并监听」），
    但它把最常见的「NapCat 端口被上一次没退干净的进程占着」这类事故挡在启动阶段。
    """
    family = socket.AF_INET6 if ":" in bind else socket.AF_INET
    probe = socket.socket(family, socket.SOCK_STREAM)
    try:
        if family == socket.AF_INET6:
            probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        # 不设 SO_REUSEADDR：我们要知道的是「现在真能不能独占这个端口」。
        probe.bind((bind, port))
        return True
    except OSError:
        return False
    finally:
        probe.close()


class QQAdapter(AdapterPlugin):
    """OneBot v11 适配器（QQ）。"""

    name = "qq"
    version = "2.0.0"
    description = "OneBot v11 适配器，支持反向 WebSocket"

    def __init__(self) -> None:
        super().__init__()
        self._bot: Any = None
        """真实的 aiocqhttp ``CQHttp`` 实例（或测试里的替身）。"""

        self._serve_task: asyncio.Task[Any] | None = None
        """hypercorn 的 serve 协程。``stop()`` 里靠它判断是否还在跑。"""

        self._shutdown: asyncio.Event | None = None
        """传给 hypercorn 的 shutdown_trigger。"""

        self._self_id: str = ""
        """最近一次见到的 bot QQ 号。单账号时就是它自己；多账号时只作兜底。"""

        self._channel_self_id: dict[str, str] = {}
        """``channel_id`` → 该会话应该用哪个 self_id 发。

        为什么需要它：多账号同时在线时，``send_msg`` 不带 ``self_id`` 会让
        aiocqhttp 在多条 API 连接之间无法选择，直接抛 ``ApiNotAvailable``。
        消息是从哪条连接进来的，回复就该从哪条出去——记下来最省事。
        代价是这张表只增不减；按 channel_id 去重，量级等于「见过的群 + 私聊人
        数」，对常驻进程可以接受（一万个会话也就几百 KB）。
        """

        self._started = False
        """``start()`` 是否成功过。用于让 ``start`` / ``stop`` 幂等。"""

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #

    def _make_bot(self, access_token: str, api_timeout: float) -> Any:
        """构造 ``CQHttp``。单独一个方法是为了让测试能整段替换掉。

        ``access_token`` 交给 aiocqhttp 自己校验（它认 ``Authorization`` 头，
        同时也支持 ``Token``/``Bearer`` 两种写法）。
        """
        from aiocqhttp import CQHttp

        return CQHttp(
            import_name="jarvis_adapter.builtin.qq",
            access_token=access_token or None,
            api_timeout_sec=api_timeout,
        )

    async def start(self) -> None:
        """起反向 WS 服务端。**不阻塞**（框架 ``await`` 它）。"""
        if self._started:
            # 重复 start 幂等：框架正常不会这么做，但 restart_failed 可能。
            self.ctx.logger.debug("已启动，忽略重复 start")
            return

        cfg = self.ctx.config
        bind = str(cfg.get("bind", "0.0.0.0") or "0.0.0.0")
        port = int(cfg.get("port", 6221))
        path = str(cfg.get("path", DEFAULT_PATH) or DEFAULT_PATH)
        access_token = str(cfg.get("access_token", "") or "")
        group_prefix = str(cfg.get("group_prefix", "/") or "")
        # schema 里没有这一项，允许用户自己加；默认值与 v1 的 Jarvis 超时一致。
        api_timeout = float(cfg.get("api_timeout_seconds", 180.0) or 180.0)

        if path != DEFAULT_PATH:
            # aiocqhttp 硬编码注册 /ws、/ws/event、/ws/api，换路径要在 server_app
            # 上额外加路由。不为一个罕见需求增加复杂度，但必须说清楚，
            # 否则「配了 /qqws 但连不上」会被当成插件 bug 查半天。
            self.ctx.logger.warning(
                "配置的 path=%r 不生效：aiocqhttp 只注册 /ws、/ws/event、/ws/api；"
                "NapCat 请连 ws://<host>:%d/ws",
                path,
                port,
            )

        self._bot = self._make_bot(access_token, api_timeout)
        self._register_handlers(self._bot, group_prefix)

        # 先做一次 bind 预检：端口被占时给出确定、可读的错误，
        # 而不是启动「成功」然后发现消息发不出去。
        if not _port_is_free(bind, port):
            self._bot = None
            raise RuntimeError(
                f"端口 {bind}:{port} 已被占用，反向 WS 无法监听。"
                f"检查是否有另一个适配器实例或 NapCat 占用该端口"
            )

        self._shutdown = asyncio.Event()
        coro = self._bot.server_app.run_task(
            host=bind,
            port=port,
            shutdown_trigger=self._shutdown.wait,
        )
        self._serve_task = asyncio.create_task(coro, name="qq-reverse-ws")
        # 服务是异步起来的：监听失败（端口被占 / 权限不足）只会让这个 task 提前
        # 结束。挂一个回调把它记下来，否则会出现「Task exception was never
        # retrieved」——那条日志没有插件名，运维根本对不上是哪个适配器。
        self._serve_task.add_done_callback(self._on_serve_done)

        # 等端口真正开始监听：这样「起来之后立刻能连」是可依赖的，
        # 而不是靠调用方自己 sleep 一下再试。
        ready = await self._wait_listening(self._serve_task, bind, port)
        if not ready:
            task = self._serve_task
            shutdown = self._shutdown
            self._serve_task = None
            self._shutdown = None
            self._bot = None
            if shutdown is not None:
                shutdown.set()
            if task is not None:
                task.cancel()
            raise RuntimeError(
                f"反向 WS 未能在 {_LISTEN_READY_TIMEOUT:.0f}s 内监听 {bind}:{port}"
            )

        self._started = True
        self.ctx.logger.info(
            "反向 WS 已监听 ws://%s:%d/ws（等待 OneBot 客户端连接；token=%s）",
            bind,
            port,
            "已设置" if access_token else "未设置",
        )

    async def _wait_listening(
        self, task: asyncio.Task[Any], bind: str, port: int
    ) -> bool:
        """等 hypercorn 真正 bind 到端口。

        为什么用「连一下」而不是等某个内部事件：Hypercorn 没有暴露「listening」
        回调，而 ``asyncio.start_server`` 的内部结构在版本之间会变。TCP connect
        是最稳的判据——连得上就是真的在监听。

        ``bind`` 是 ``0.0.0.0`` 时不能直接拿它连（Linux 上连得通，Windows 上不行），
        探测地址换成回环地址；端口仍用配置的那个。

        返回 ``True`` 表示已监听；``False`` 表示超时或 serve 任务提前结束。
        """
        probe_host = "127.0.0.1" if bind in ("", "0.0.0.0", "::", "[::]") else bind
        deadline = asyncio.get_running_loop().time() + _LISTEN_READY_TIMEOUT
        while asyncio.get_running_loop().time() < deadline:
            if task.done():
                # serve 任务已经退出：端口没起来，别等满超时。
                return False
            try:
                reader, writer = await asyncio.open_connection(probe_host, port)
            except OSError:
                await asyncio.sleep(0.02)
                continue
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            del reader
            return True
        return False

    def _on_serve_done(self, task: asyncio.Task[Any]) -> None:
        """serve 协程结束时的日志。

        正常关闭（``stop()`` 触发 shutdown）在这里是 ``CancelledError`` 或
        正常返回，都不该报错。只有「意外退出」才值得 ERROR——那时 WS 已经不再
        监听，必须让人知道。
        """
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        if self._started:
            # stop() 还没被调用就已经挂了：这是真故障。
            try:
                self.ctx.logger.error("反向 WS 服务意外退出: %s", exc)
            except RuntimeError:
                # ctx 已被 detach（框架正在收尾），退回模块 logger。
                logger.error("反向 WS 服务意外退出（插件已停止）: %s", exc)

    def _register_handlers(self, bot: Any, group_prefix: str) -> None:
        """把事件处理函数挂到 bot 上。

        只注册 ``message.group`` / ``message.private``：讨论组与其它类型
        ``convert`` 也会返回 ``None``，少挂两个钩子能少走一遍分发。
        ``meta_event`` 只用于日志——它是判断「事件流还活着」的唯一信号。
        """

        async def on_message(event: Any) -> None:
            await self._dispatch(event, group_prefix)

        async def on_meta(event: Any) -> None:
            meta_type = event.get("meta_event_type") if isinstance(event, Mapping) else None
            if meta_type == "lifecycle":
                sub = event.get("sub_type") if isinstance(event, Mapping) else "?"
                self.ctx.logger.info(
                    "OneBot 生命周期 sub_type=%s self_id=%s",
                    sub,
                    event.get("self_id") if isinstance(event, Mapping) else "?",
                )
            else:
                self.ctx.logger.debug("元事件 %s", describe_event(event))

        bot.on("message.group")(on_message)
        bot.on("message.private")(on_message)
        bot.on("meta_event")(on_meta)

    async def stop(self) -> None:
        """关掉服务。**幂等**：重复调用不发第二次关闭。"""
        # 先把状态全部摘下来，保证即使下面 await 被 cancel，实例也已经是
        # 「未启动」状态——框架的 stop 有 5 秒预算，超时会直接不再等我们。
        task = self._serve_task
        shutdown = self._shutdown
        self._serve_task = None
        self._shutdown = None
        self._bot = None
        self._started = False
        self._channel_self_id.clear()

        if shutdown is not None:
            shutdown.set()

        if task is None or task.done():
            return

        try:
            await asyncio.wait_for(task, _SHUTDOWN_GRACE_SECONDS)
        except asyncio.TimeoutError:
            # 超时 = hypercorn 没在预算内收完。取消它，再给一个时间片让取消
            # 生效；不 await 结果，避免把 CancelledError 传出去。
            task.cancel()
            try:
                await asyncio.wait_for(task, 1.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            except Exception:
                logger.debug("serve 任务在取消后抛异常（已忽略）", exc_info=True)
        except asyncio.CancelledError:
            # 我们自己被取消了：把取消传下去，但要把任务也取消掉，
            # 否则它会在后台继续跑着占端口。
            task.cancel()
            raise
        except Exception:
            logger.debug("serve 任务退出时抛异常（已忽略）", exc_info=True)

    # ------------------------------------------------------------------ #
    # 收消息
    # ------------------------------------------------------------------ #

    async def _dispatch(self, event: Any, group_prefix: str) -> None:
        """一条原始事件 → ``IncomingMessage`` → 交给框架。

        任何异常都在这里收住：事件处理器抛出去会把整条 WS 连接带崩，
        一条脏数据不该让整个账号下线。
        """
        try:
            if not isinstance(event, Mapping):
                self.ctx.logger.warning(
                    "收到非映射事件 %s，已丢弃", type(event).__name__
                )
                return

            self_id = id_str(event.get("self_id"))
            if self_id:
                self._self_id = self_id

            msg = event_to_message(
                dict(event), self_id=self_id, group_prefix=group_prefix
            )
            if msg is None:
                self.ctx.logger.debug("不产出消息: %s", describe_event(event))
                return

            # 记下「这个会话该从哪个账号回」，供 send() 使用。
            if self_id:
                self._channel_self_id[msg.channel_id] = self_id

            await self.emit(msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.ctx.logger.exception(
                "处理事件失败（连接保持）: %s", describe_event(event)
            )

    # ------------------------------------------------------------------ #
    # 发消息
    # ------------------------------------------------------------------ #

    async def send(self, msg: OutgoingMessage) -> None:
        """把一段回复发出去。

        失败**必须抛异常**——框架会重试一次，两次都失败才放弃这条分段。
        这里不吞异常是刻意的：静默失败会让用户以为「模型没回」，
        而实际是发送侧的问题。

        ``msg.as_voice=True`` 时**忽略那个标记**：语音走 :meth:`send_voice`，
        框架会优先调它。这里保持只发文字，是为了让「降级成文字」这条路径
        只有一个出口（见 ``plugin.AdapterPlugin.send_voice`` 的默认实现）。
        """
        segments = build_message_segments(msg.text, msg.reply_to_id)
        await self._send_segments(msg, segments, len_hint=len(msg.text))

    async def send_voice(self, msg: OutgoingMessage, audio: bytes) -> None:
        """把合成好的音频作为 OneBot ``record`` 段发出去。

        格式说明见模块注释：**不做 SILK 转码**，WAV 原样交给 NapCat。

        失败**必须抛异常**（与 ``send`` 同约定）：框架会重试一次，
        两次都失败时降级成文字——那条路径在管线里，不在这里。

        为什么在本地把空字节挡掉：``record`` 段带一个空的 ``base64://`` 会让
        NapCat 报一个与真实原因无关的解析错，把「TTS 返回空」误诊成
        「OneBot 实现有问题」。
        """
        if not audio:
            raise ValueError("send_voice: audio 字节为空（合成结果不该是空的）")

        encoded = base64.b64encode(audio).decode("ascii")
        segments = build_voice_segments(encoded, msg.reply_to_id)
        await self._send_segments(msg, segments, len_hint=len(audio), voice=True)

    async def _send_segments(
        self,
        msg: OutgoingMessage,
        segments: list[dict[str, Any]],
        *,
        len_hint: int,
        voice: bool = False,
    ) -> None:
        """``send`` 与 ``send_voice`` 的公共部分：拼参数、选 self_id、调 action。

        抽出来而不是两份拷贝：多账号 ``self_id`` 的选择逻辑一旦分叉，
        迟早出现「文字能发、语音发不出去」这种只有语音用户才会遇到的 bug。
        """
        bot = self._bot
        if bot is None:
            raise RuntimeError("QQ 适配器未启动或已停止，无法发送")

        target = id_str(msg.channel_id)
        if not target:
            raise ValueError(f"OutgoingMessage.channel_id 非法: {msg.channel_id!r}")

        params: dict[str, Any] = {
            "message_type": "group" if msg.is_group else "private",
            "message": segments,
        }
        if msg.is_group:
            params["group_id"] = int(target)
        else:
            params["user_id"] = int(target)

        # 多账号时必须带 self_id，否则 aiocqhttp 在两条以上 API 连接时无法选择。
        # 少数实现会在 X-Self-ID 里放 ``*``（通配连接），那种值不能进 int()。
        self_id = self._channel_self_id.get(msg.channel_id) or self._self_id
        if self_id.isdigit():
            params["self_id"] = int(self_id)

        result = await bot.send_msg(**params)
        self.ctx.logger.debug(
            "已发送%s channel=%s group=%s len=%d message_id=%s",
            "语音" if voice else "",
            msg.channel_id,
            msg.is_group,
            len_hint,
            (result or {}).get("message_id") if isinstance(result, Mapping) else "-",
        )

    # ------------------------------------------------------------------ #
    # 出站媒体（图片 / 文件）
    # ------------------------------------------------------------------ #

    @property
    def supports_media(self) -> bool:
        """QQ 能发出站媒体（``image`` / ``file`` 段）。

        # 为什么这里可以直接说 True

        OneBot v11 的消息段模型对媒体是**一等公民**：图片就是
        ``{"type":"image","data":{"file": ...}}``，文件就是 ``file`` 段。
        我们已经有 ``_send_segments``（``send`` / ``send_voice`` 共用），
        所以发图与发文件不需要新的传输层 —— 只是换一种段。

        ``data.file`` 接受三种形态，与本适配器的降级规则一致：

        - ``http(s)://...`` → 交给 NapCat 自己下载（最省事，也最常用）
        - 本地绝对路径 → NapCat 与适配器同机时直接读
        - ``base64://...`` → 自包含（图片字节已在内存里时用它）
        """
        return True

    async def send_media(self, msg: OutgoingMessage) -> None:
        """发一条带媒体的消息。

        每条媒体一个段，文字（``msg.text``，通常是 caption）作为**最后**
        一个 text 段 —— 放在最前面会让部分客户端把图片和说明拆成两条。

        ``reply_to_id`` 仍然按 OneBot 的规则放在数组最前面。
        """
        if not msg.media:
            # 没有媒体的消息不该走这里（框架会走 ``send``）。真走到了说明
            # 调用方判断错了，明确报错而不是发一条空消息。
            raise ValueError("send_media 收到不含媒体的 OutgoingMessage")
        segments: list[dict[str, Any]] = []
        reply_id = id_str(msg.reply_to_id)
        if reply_id:
            segments.append({"type": "reply", "data": {"id": reply_id}})
        for item in msg.media:
            segments.append(
                {
                    "type": "image" if item.kind == "image" else "file",
                    "data": {"file": _onebot_media_ref(item)},
                }
            )
        if msg.text:
            segments.append({"type": "text", "data": {"text": msg.text}})
        await self._send_segments(msg, segments, len_hint=len(msg.text))

    # ------------------------------------------------------------------ #
    # 平台原生 action（框架层翻译好的具名请求）
    # ------------------------------------------------------------------ #

    async def call_action(self, name: str, params: Any) -> Any:
        """把框架翻译好的 OneBot action 发出去。

        # 为什么用 ``bot.call_action`` 而不是再写一层映射

        OneBot v11 的 API 就是「action 名 + 参数对象」，与
        ``actions.QQ_ACTIONS`` 里的映射一一对应。再写一层
        ``if name == "send_like": ...`` 会把同一份知识存两份，
        而两份迟早漂移。

        ``aiocqhttp`` 的 ``CQHttp.call_action(action, **params)`` 内部处理了
        echo 配对、超时、多账号连接选择 —— 那正是我们不想重写的东西。

        # 失败语义

        平台拒绝（``LikeRejected`` 之类）会从 ``call_action`` 里抛出，
        框架层统一翻译成 ``PlatformActionError`` 并保留原始原因。
        """
        bot = self._bot
        if bot is None:
            raise RuntimeError("QQ 适配器未启动或已停止，无法调用平台 action")
        caller = getattr(bot, "call_action", None)
        if not callable(caller):
            # 测试替身可能只实现了 send_msg。这是**能力缺失**而不是执行失败：
            # 换一个真 bot 就能用。
            from jarvis_adapter.actions import PlatformCapabilityMissing

            raise PlatformCapabilityMissing(
                str(name),
                platform=self.name,
                missing="本适配器拿到的 bot 对象没有 call_action（aiocqhttp 的 CQHttp 有）",
                hint="该动作在当前连接上不可用；用 message.send_text 发等价内容。",
            )
        payload = dict(params or {})
        return await caller(name, **payload)

    # ------------------------------------------------------------------ #
    # 能力声明
    # ------------------------------------------------------------------ #

    @property
    def supports_voice(self) -> bool:
        """QQ 能发语音（``record`` 段）。

        返回 ``True`` 只是声明「这条路存在」。真正的格式限制（不做 SILK 转码）
        写在 :meth:`send_voice` 与 README 里——框架据此不会跳过合成，
        而用户至少能收到 NapCat 尽力处理后的结果。
        """
        return True


__all__ = ["DEFAULT_PATH", "PLATFORM", "QQAdapter"]
