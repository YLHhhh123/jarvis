"""TelegramAdapter：Bot API 适配器插件（长轮询 / Webhook 双模式）。

职责边界（框架 vs 插件）
------------------------
框架负责：要不要回（Router）、会话 id（Session）、调 Jarvis（Brain）、长回复分段。
**插件只管三件事**：连上 Bot API、把 Update 转成 :class:`IncomingMessage`、
把 :class:`OutgoingMessage` 发出去。

所以本文件里**没有任何**「群里要不要回」「怎么判 @」的业务判断——那些都在
``convert.py`` 里算成布尔标记了。

两种收消息方式
--------------
**长轮询（默认）**：我们主动 ``POST /getUpdates``，服务端挂住最多 30 秒。
优点是**不需要公网 IP、不需要 HTTPS 证书、不需要域名**，家用宽带/NAT 后面
直接就能跑。缺点是有一条常驻 HTTP 请求，且同一 token 只能有一个消费者
（多实例会互相抢 update）。

**Webhook**：我们起一个 HTTP 服务，Telegram 主动 POST 过来。优点是延迟低、
可以水平扩展；缺点是**必须有公网可达的 HTTPS**（Telegram 只往 443/80/88/8443
的 https 发，且证书要有效）。

配置里二选一，默认长轮询——「先能跑起来」比「架构优雅」重要。

为什么 ``start()`` 要无条件删一次 webhook
-----------------------------------------
webhook 与 getUpdates 在 Telegram 侧是**互斥**的。上一轮部署如果配了 webhook
后来改成 polling，服务端仍然记着那个 URL，于是 getUpdates 永远返回
``409 Conflict: can't use getUpdates method while webhook is active``。
这条错误看起来像「网络被墙」，实际是配置残留。启动时先删一次，
把这个坑挡在启动阶段，成本是一次 HTTP 请求。

为什么轮询异常不退出
--------------------
Telegram 会偶发 5xx、连接重置、``retry_after``。一条异常就退出循环意味着
「网络抖一下 bot 就永久静默」，而且进程还活着，监控看不出来。
所以：记日志 → 睡 3 秒 → 继续。只有 ``CancelledError``（``stop()`` 触发）
才结束循环。

**睡 3 秒而不是 0**：异常通常成串出现（token 失效、DNS 挂了）。
不睡的话一秒能刷几百条 ERROR，日志盘会被写满，真正的第一现场反而被冲掉。
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
from typing import Any, Mapping

from jarvis_adapter.message import OutgoingMedia, OutgoingMessage
from jarvis_adapter.plugin import AdapterPlugin

from .api import (
    DEFAULT_BASE_URL,
    TelegramAPI,
    TelegramAPIError,
    TelegramNetworkError,
)
from .convert import PLATFORM, parse_channel_id, update_to_message

logger = logging.getLogger(__name__)

#: 轮询循环出错后的冷却时间（秒）。见模块注释「为什么轮询异常不退出」。
POLL_ERROR_COOLDOWN = 3.0

#: ``stop()`` 等轮询任务结束的上限（秒）。
#:
#: 框架给 ``stop()`` 总共 5 秒预算，这里必须更小——否则框架会先把我们
#: cancel 掉，反而拿不到干净的收尾日志。
STOP_GRACE_SECONDS = 3.0

#: 支持的模式。
MODE_POLLING = "polling"
MODE_WEBHOOK = "webhook"
VALID_MODES = frozenset({MODE_POLLING, MODE_WEBHOOK})


def _telegram_media_source(item: OutgoingMedia) -> str:
    """把一条出站媒体转成 Telegram 能接受的「来源」。

    Telegram 的 ``sendPhoto`` / ``sendDocument`` 接受两种**字符串**来源：
    一个 http(s) URL，或一个 ``file_id``（之前上传过的文件的句柄）。

    三种载体在这里的处理：

    - ``url`` → 原样交出去（最常见）。
    - ``path`` / ``data`` → **明确报错**，而不是当成 file_id 或路径发出去。

    # 为什么本地路径与字节要报错

    Telegram 不接受「服务器本地路径」——它取不到我们磁盘上的文件。
    要发本地文件必须 multipart 上传，而本适配器的请求层只发 JSON
    （见 ``supports_media`` 的注释）。把本地路径当 file_id 发出去，
    Telegram 会回 ``wrong file identifier/HTTP URL specified`` ——
    那条错误完全指不到「你以为它会上传」这个真实原因。

    所以这里直接说清楚：缺 multipart 上传，插件该先把文件放到一个
    URL 上，或者降级成发链接。
    """
    if item.data or item.path:
        from jarvis_adapter.actions import PlatformCapabilityMissing

        where = "原始字节" if item.data else f"本地路径 {item.path!r}"
        raise PlatformCapabilityMissing(
            "message.send_image" if item.kind == "image" else "message.send_file",
            platform="telegram",
            missing=(
                f"Telegram 适配器不支持发送{where}：Bot API 需要 multipart 上传，"
                f"而本适配器的请求层只发 JSON（限流/429/错误翻译都在那一层，"
                f"加一条 multipart 分支会让三段逻辑各多一套）"
            ),
            hint=(
                "插件该怎么降级：先用 media.download 的反向（把文件放到可访问的 URL）"
                "或直接发 message.send_text 带链接。URL 载体与 file_id 载体是支持的。"
            ),
        )
    return item.url


#: ``webhook_port`` 未配置时的默认端口。
DEFAULT_WEBHOOK_PORT = 8891


def _resolve_webhook_port(raw: Any) -> int:
    """把配置里的 ``webhook_port`` 解析成 int。

    **不能写成 ``int(raw or DEFAULT_WEBHOOK_PORT)``**：``0`` 是合法端口值
    （交给内核分配空闲端口），而它在 Python 里是假值，``or`` 会把它悄悄
    替换成默认的 8891。后果是「特意用 0 避开端口冲突」的调用方实际上仍然
    去抢固定端口，而且没有任何报错——最难查的一类故障。

    只有「真的没配」的三种情形（``None`` / 缺省 / 空串）才回落到默认值。
    非法字符串照旧让 ``int()`` 抛错：配置写错了就该在启动时炸出来。
    """
    if raw is None or raw == "":
        return DEFAULT_WEBHOOK_PORT
    return int(raw)


def _bound_port(site: Any, fallback: int) -> int:
    """读出 ``TCPSite`` **实际**绑定的端口。

    为什么需要它：配置里 ``webhook_port = 0`` 时由内核分配端口，此时
    「配置值」不是真实监听端口。把 0 写进日志或回给调用方，排查时毫无意义
    （而且无法从外面 POST 进来）。取不到就退回 fallback，不抛异常——
    这只是为了让日志准确，不该成为启动失败的新原因。
    """
    server = getattr(site, "_server", None)
    sockets = getattr(server, "sockets", None) or ()
    for sock in sockets:
        try:
            port = sock.getsockname()[1]
        except (OSError, IndexError):
            continue
        if isinstance(port, int) and port > 0:
            return port
    return fallback


class TelegramAdapter(AdapterPlugin):
    """Telegram Bot API 适配器。"""

    name = PLATFORM
    version = "1.0.0"
    description = "Telegram Bot API 适配器（长轮询 / Webhook）"

    def __init__(self) -> None:
        super().__init__()
        self._api: TelegramAPI | None = None
        """Bot API 客户端。测试里由 :meth:`_make_api` 换成桩。"""

        self._poll_task: asyncio.Task[Any] | None = None
        """长轮询循环任务。``stop()`` 取消它。"""

        self._stopping = False
        """``stop()`` 已开始。循环里用它做第二道退出判断
        （防止 cancel 落在 ``await`` 之外的那一小段代码上）。"""

        self._started = False
        """``start()`` 成功过。让 ``start`` / ``stop`` 幂等。"""

        self._bot_id = ""
        """bot 自己的 user id（字符串）。判断「回复的是不是 bot」。"""

        self._bot_username = ""
        """bot 的 username（不带 @）。判断 ``/cmd@bot`` 与 ``@bot`` 实体。"""

        self._offset = 0
        """下一批 getUpdates 的 offset（= 已处理的最大 update_id + 1）。

        存成实例字段而不是循环局部变量：将来若做「重启后不重复消费」，
        只需要把它落盘，循环代码不用动。
        """

        self._webhook_runner: Any = None
        """webhook 模式的 ``aiohttp.web.AppRunner``。"""

        self._webhook_site: Any = None
        """webhook 模式的 ``TCPSite``。"""

        self._webhook_port: int = 0
        """webhook **实际**监听端口。配置 0 时这里是内核分配的那个真实端口。"""

        self._poll_timeout = 30

    # ------------------------------------------------------------------ #
    # 构造（测试可覆盖）
    # ------------------------------------------------------------------ #

    def _make_api(self, token: str, base_url: str, sleep: Any = None) -> TelegramAPI:
        """造 ``TelegramAPI``。单独一个方法是为了让测试整段替换。

        **不传 sleep** 时用真实 ``asyncio.sleep``；测试注入假时钟时
        429 的等待才不会真的睡 ``retry_after`` 秒。
        """
        if sleep is None:
            return TelegramAPI(token, base_url=base_url)
        return TelegramAPI(token, base_url=base_url, sleep=sleep)

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        """验证 token、拿 bot 身份、起收消息通道。**不阻塞**。"""
        if self._started:
            self.ctx.logger.debug("已启动，忽略重复 start")
            return

        cfg = self.ctx.config
        token = str(cfg.get("bot_token", "") or "").strip()
        if not token:
            # schema 里 bot_token 是 required，正常走不到这里；
            # 但 entry_point 插件可能没有 schema，所以自己再挡一道。
            raise RuntimeError("配置缺少 bot_token，无法连接 Telegram Bot API")

        base_url = str(cfg.get("base_url", DEFAULT_BASE_URL) or DEFAULT_BASE_URL)
        mode = str(cfg.get("mode", MODE_POLLING) or MODE_POLLING).strip().lower()
        if mode not in VALID_MODES:
            raise RuntimeError(
                f"mode={mode!r} 不支持，可选 {sorted(VALID_MODES)}（默认 polling）"
            )

        self._poll_timeout = int(cfg.get("poll_timeout", 30) or 30)
        if self._poll_timeout < 0:
            self._poll_timeout = 0
            self.ctx.logger.warning("poll_timeout 为负，按 0（不挂起）处理")

        api = self._make_api(token, base_url)

        # 1. 验证 token + 拿身份。**这一步必须在起循环之前**：
        #    没有 bot_id/username，convert 会把所有点名判成 False，
        #    现象是「私聊能回、群里永远不理」——很难往 token 上联想。
        try:
            me = await api.get_me()
        except (TelegramAPIError, TelegramNetworkError) as exc:
            await api.close()
            raise RuntimeError(f"Telegram getMe 失败（token 或 base_url 不对）: {exc}") from exc

        if not me.get("is_bot"):
            await api.close()
            raise RuntimeError(
                f"getMe 返回的账号不是 bot（is_bot={me.get('is_bot')!r}），"
                f"bot_token 可能填成了用户账号的凭证"
            )

        self._bot_id = str(me.get("id", "") or "")
        self._bot_username = str(me.get("username", "") or "")
        if not self._bot_id:
            await api.close()
            raise RuntimeError("getMe 没有返回 id，无法判断自己发的消息")

        self._api = api
        self._stopping = False

        # 2. 清掉残留 webhook（切回 polling 时必做，见模块注释）。
        await self._clear_webhook(api, mode)

        if mode == MODE_POLLING:
            self._poll_task = asyncio.create_task(
                self._poll_loop(), name=f"{PLATFORM}-poll"
            )
            self._poll_task.add_done_callback(self._on_poll_done)
        else:
            await self._start_webhook(api, cfg)

        self._started = True
        self.ctx.logger.info(
            "Telegram 已连接: bot=@%s id=%s mode=%s base_url=%s%s",
            self._bot_username or "?",
            self._bot_id,
            mode,
            base_url,
            f" 长轮询 timeout={self._poll_timeout}s" if mode == MODE_POLLING else "",
        )

    async def _clear_webhook(self, api: TelegramAPI, mode: str) -> None:
        """删掉服务端残留的 webhook。

        polling 模式下**必须**删（否则 getUpdates 409）。
        webhook 模式下不删：那会把自己刚设的删掉——顺序是
        「先 setWebhook」，此时服务端本来就不该有别的 URL。
        """
        if mode != MODE_POLLING:
            return
        try:
            # drop_pending_updates=False：删 webhook 时不要把积压的 update
            # 一起丢掉。那些消息是用户真实发过的，切换模式不该吃掉它们。
            await api.delete_webhook(drop_pending_updates=False)
            self.ctx.logger.debug("已清理残留 webhook（若原本没有，Telegram 也返回 true）")
        except (TelegramAPIError, TelegramNetworkError) as exc:
            # 删不掉不阻止启动：多数情况是「本来就没有 webhook」，
            # 少数情况是网络问题，polling 下一轮自己会重试。
            self.ctx.logger.debug("清理 webhook 失败（继续启动）: %s", exc)

    # -- webhook ---------------------------------------------------------- #

    async def _start_webhook(self, api: TelegramAPI, cfg: Mapping[str, Any]) -> None:
        """起 HTTP 服务并通知 Telegram 往这里发。"""
        from aiohttp import web  # 局部导入：polling 模式不需要 web 栈

        path = str(cfg.get("webhook_path", "/tg/webhook") or "/tg/webhook")
        if not path.startswith("/"):
            path = "/" + path
        bind = str(cfg.get("webhook_bind", "0.0.0.0") or "0.0.0.0")
        # 端口解析统一走 _resolve_webhook_port：0 必须原样保留（内核分配）。
        port = _resolve_webhook_port(cfg.get("webhook_port", DEFAULT_WEBHOOK_PORT))
        secret = str(cfg.get("webhook_secret", "") or "")
        public_url = str(cfg.get("webhook_url", "") or "")

        app = web.Application()
        app.router.add_post(path, self._handle_webhook)
        # 健康检查：反代/监控探活别打到 webhook 路径上——那会让
        # 我们反问 Telegram 一堆不存在的 update。
        app.router.add_get(path, self._handle_health)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, bind, port)
        try:
            await site.start()
        except OSError as exc:
            await runner.cleanup()
            raise RuntimeError(
                f"webhook 监听 {bind}:{port} 失败（端口被占或无权限）: {exc}"
            ) from exc

        self._webhook_runner = runner
        self._webhook_site = site
        # 日志里报**实际**绑定的端口：配置 0 时内核会分配一个，"监听 0" 对排查毫无意义。
        self._webhook_port = _bound_port(site, port)
        self.ctx.logger.info(
            "webhook 监听 http://%s:%d%s", bind, self._webhook_port, path
        )

        if not public_url:
            # 不自动 setWebhook：公网 URL 只有部署的人知道，
            # 猜一个只会让 Telegram 那边一直重试失败。
            self.ctx.logger.warning(
                "未配置 webhook_url，本进程不自动调用 setWebhook。"
                "请自行执行：curl -X POST 'https://api.telegram.org/bot<token>/setWebhook' "
                "-d 'url=https://<你的域名>%s'",
                path,
            )
            return

        try:
            ok = await api.set_webhook(
                public_url, secret_token=secret, drop_pending_updates=False
            )
        except (TelegramAPIError, TelegramNetworkError) as exc:
            raise RuntimeError(f"setWebhook 失败: {exc}") from exc
        if not ok:
            raise RuntimeError("setWebhook 返回 false（Telegram 拒绝了该 URL）")
        self.ctx.logger.info("已设置 webhook: %s", public_url)

    async def _handle_health(self, request: Any) -> Any:
        from aiohttp import web

        return web.json_response({"ok": True, "platform": PLATFORM})

    async def _handle_webhook(self, request: Any) -> Any:
        """收一条 webhook POST。**永远回 200**。

        为什么业务失败也回 200：非 2xx 会让 Telegram 重试同一条 update，
        update_id 不变意味着我们会重复处理同一句话。宁可丢一条，也不要
        让它变成一个自我复制的死循环。
        """
        from aiohttp import web

        secret = str(self.ctx.config.get("webhook_secret", "") or "")
        if secret:
            header = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            # 用 compare_digest：普通 == 会因为「第一个字符就不同」提前返回，
            # 泄漏前缀长度。这里虽然是低频路径，但没有理由不用对的写法。
            if not hmac.compare_digest(str(header), secret):
                self.ctx.logger.warning("webhook 收到 secret 不匹配的请求，已拒绝")
                return web.json_response({"ok": False}, status=403)

        try:
            update = await request.json()
        except Exception:
            self.ctx.logger.warning("webhook 请求体不是 JSON，已忽略")
            return web.json_response({"ok": True})

        if isinstance(update, Mapping):
            await self._dispatch(update)
        return web.json_response({"ok": True})

    # -- 轮询 ------------------------------------------------------------- #

    async def _poll_loop(self) -> None:
        """``getUpdates`` 长轮询循环。只有取消才退出。"""
        api = self._api
        assert api is not None  # start() 保证

        while not self._stopping:
            try:
                updates = await api.get_updates(
                    self._offset, timeout=self._poll_timeout
                )
            except asyncio.CancelledError:
                raise
            except TelegramAPIError as exc:
                if exc.error_code == 409:
                    # 409 = webhook 还挂着。重试没用，必须删掉。
                    self.ctx.logger.error(
                        "getUpdates 409：服务端仍有 webhook 占用。"
                        "正在尝试删除并继续（%s）",
                        exc.description,
                    )
                    try:
                        await api.delete_webhook()
                    except Exception:
                        self.ctx.logger.debug("删除 webhook 失败", exc_info=True)
                    await asyncio.sleep(POLL_ERROR_COOLDOWN)
                    continue
                self.ctx.logger.error("轮询失败: %s", exc)
                await asyncio.sleep(POLL_ERROR_COOLDOWN)
                continue
            except TelegramNetworkError as exc:
                self.ctx.logger.error("轮询网络错误: %s", exc)
                await asyncio.sleep(POLL_ERROR_COOLDOWN)
                continue
            except asyncio.CancelledError:
                raise
            except Exception:
                # 兜底：任何未预期异常都不能让循环退出（进程还活着但 bot 静默，
                # 这是最难被发现的一种故障）。
                self.ctx.logger.exception("轮询出现未预期异常（循环继续）")
                await asyncio.sleep(POLL_ERROR_COOLDOWN)
                continue

            for update in updates:
                if self._stopping:
                    break
                # **先推进 offset 再处理**：即使这条 update 处理时抛异常，
                # 也已经确认过了，不会下一轮重复拿到。重复处理比漏处理危险
                # （重复 = 用户看到两条一样的回复）。
                update_id = update.get("update_id")
                try:
                    next_offset = int(update_id) + 1
                except (TypeError, ValueError):
                    self.ctx.logger.warning("update 缺少合法 update_id: %r", update_id)
                    continue
                if next_offset > self._offset:
                    self._offset = next_offset
                await self._dispatch(update)

    def _on_poll_done(self, task: asyncio.Task[Any]) -> None:
        """轮询任务结束的日志。正常取消不报。"""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        if self._started and not self._stopping:
            try:
                self.ctx.logger.error("轮询任务意外退出: %s", exc)
            except RuntimeError:
                logger.error("轮询任务意外退出（插件已停止）: %s", exc)

    # ------------------------------------------------------------------ #
    # 收消息
    # ------------------------------------------------------------------ #

    async def _dispatch(self, update: Mapping[str, Any]) -> None:
        """一条 Update → ``IncomingMessage`` → 交给框架。

        异常在这里收住：抛出去会把轮询循环或 webhook handler 带崩，
        一条脏数据不该让 bot 掉线。
        """
        try:
            msg = update_to_message(
                update,
                bot_id=self._bot_id,
                bot_username=self._bot_username,
                command_prefix=str(self.ctx.config.get("command_prefix", "/") or "/"),
            )
            if msg is None:
                return
            await self.emit(msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.ctx.logger.exception(
                "处理 Update 失败（连接保持）update_id=%r", update.get("update_id")
            )

    # ------------------------------------------------------------------ #
    # 发消息
    # ------------------------------------------------------------------ #

    async def send(self, msg: OutgoingMessage) -> None:
        """把一段回复发出去。失败**必须抛异常**（框架会重试一次）。

        ``channel_id`` 可能是 ``"-1001234567890:7"``（话题），
        拆成 ``chat_id`` + ``thread_id``；不带 ``:`` 的整体当 chat_id。
        """
        api = self._api
        if api is None:
            raise RuntimeError("Telegram 适配器未启动或已停止，无法发送")

        chat_id, thread_id = parse_channel_id(msg.channel_id)
        if not chat_id:
            raise ValueError(
                f"OutgoingMessage.channel_id 非法: {msg.channel_id!r}"
            )

        reply_to = msg.reply_to_id or ""
        result = await api.send_message(
            chat_id,
            msg.text,
            reply_to=reply_to or None,
            thread_id=thread_id,
        )
        self.ctx.logger.debug(
            "已发送 chat=%s thread=%s group=%s len=%d message_id=%s",
            chat_id,
            thread_id or "-",
            msg.is_group,
            len(msg.text),
            result.get("message_id", "-"),
        )

    # ------------------------------------------------------------------ #
    # 出站媒体（图片 / 文件）
    # ------------------------------------------------------------------ #

    @property
    def supports_media(self) -> bool:
        """Telegram 能发出站媒体，**但只支持 URL / file_id 载体**。

        # 为什么本地文件与原始字节不支持

        这两条要走 ``multipart/form-data`` 上传（``sendPhoto`` 的
        ``photo=<file>`` 形态）。本适配器的请求层（``TelegramAPI._post``）
        只发 JSON —— 它是限流、429 重试、错误翻译的唯一入口，加一条
        multipart 分支会让那三段逻辑各多一套。

        **说清楚不支持的理由，比偷偷发一条没有图的消息好。**
        调用方拿到的是 ``PlatformCapabilityMissing``，里面直接写「先把媒体
        传到某个 URL / 用 file_id，或降级成发链接」。``media.download``
        反过来可以把远端地址落到本地 —— 但 Telegram 这一侧要的是上传，
        方向相反，别混。
        """
        return True

    async def send_media(self, msg: OutgoingMessage) -> None:
        """按媒体类型选 ``sendPhoto`` / ``sendDocument`` / … 发出去。"""
        api = self._api
        if api is None:
            raise RuntimeError("Telegram 适配器未启动或已停止，无法发送")

        if not msg.media:
            raise ValueError("send_media 收到不含媒体的 OutgoingMessage")

        chat_id, thread_id = parse_channel_id(msg.channel_id)
        if not chat_id:
            raise ValueError(f"OutgoingMessage.channel_id 非法: {msg.channel_id!r}")

        for item in msg.media:
            source = _telegram_media_source(item)
            await api.send_media_message(
                chat_id,
                kind=item.kind,
                source=source,
                caption=item.caption or msg.text,
                thread_id=thread_id,
            )
        self.ctx.logger.debug(
            "已发送媒体 chat=%s thread=%s 条数=%d",
            chat_id,
            thread_id or "-",
            len(msg.media),
        )

    # ------------------------------------------------------------------ #
    # 平台原生 action
    # ------------------------------------------------------------------ #

    async def call_action(self, name: str, params: Any) -> Any:
        """把框架翻译好的 Bot API 方法发出去。

        与 QQ 那边同一条理由：Telegram 的所有方法共用一个 endpoint 与一套
        重试/限流逻辑，所以「具名方法 + 参数对象」是通用的，
        不需要为每个方法各写一个适配器方法。
        """
        api = self._api
        if api is None:
            raise RuntimeError("Telegram 适配器未启动或已停止，无法调用平台 action")
        return await api.call(str(name), dict(params or {}))

    # ------------------------------------------------------------------ #
    # 停止
    # ------------------------------------------------------------------ #

    async def stop(self) -> None:
        """停掉收消息通道。**幂等**：重复调用不做第二次收尾。"""
        # 先把状态摘下来：即使下面 await 被框架 cancel，实例也已经处于
        # 「未启动」状态，不会再发出任何请求。
        task = self._poll_task
        runner = self._webhook_runner
        api = self._api
        self._poll_task = None
        self._webhook_runner = None
        self._webhook_site = None
        self._webhook_port = 0
        self._api = None
        self._started = False

        if not self._stopping:
            self._stopping = True

        # 1. webhook 服务：先停监听，避免收尾期间还有新请求进来。
        if runner is not None:
            try:
                await asyncio.wait_for(runner.cleanup(), STOP_GRACE_SECONDS)
            except asyncio.TimeoutError:
                logger.warning("webhook 服务在 %.0fs 内未完成清理", STOP_GRACE_SECONDS)
            except Exception:
                logger.debug("webhook 清理异常（已忽略）", exc_info=True)

        # 2. 轮询任务：cancel 之后必须等它真的结束，否则会出现
        #    「Task was destroyed but it is pending」并且连接一直挂着。
        #
        #    这里用 ``asyncio.wait`` 而不是 ``await task`` / ``wait_for(task)``：
        #    被我们 cancel 掉的任务，await 它会抛出 **CancelledError**，
        #    而那与我们自己被取消是同一个异常类型——冒出去会让框架以为
        #    stop() 被中断，进而记一条误导性的警告。
        #    ``asyncio.wait`` 只等「状态变化」，不搬运子任务的异常/取消，
        #    所以能干净地区分「子任务被我们取消」与「我们被取消」。
        if task is not None and not task.done():
            task.cancel()
            done, pending = await asyncio.wait({task}, timeout=STOP_GRACE_SECONDS)
            if pending:
                logger.warning("轮询任务在 %.0fs 内未退出", STOP_GRACE_SECONDS)
            elif not task.cancelled():
                # 取一次结果，避免 "Task exception was never retrieved"。
                with contextlib.suppress(Exception):
                    task.exception()

        # 3. HTTP 会话
        if api is not None:
            try:
                await api.close()
            except Exception:
                logger.debug("关闭 HTTP 会话异常（已忽略）", exc_info=True)

        # **不重置 self._offset**。它是「已确认到下一条」的游标：
        #   1. 同一实例被重新 start（框架目前不复用实例，但 restart 逻辑将来可能这么做）
        #      时，从 0 开始意味着把 Telegram 侧所有未确认的 update 再收一遍——
        #      用户会看到重复回复。
        #   2. 排障时它是有价值的现场：日志里能看到「上次停在哪」。
        # 跨进程重启无法保留这个值（除非落盘），那是另一件事，不在 stop 的职责里。


__all__ = [
    "MODE_POLLING",
    "MODE_WEBHOOK",
    "PLATFORM",
    "POLL_ERROR_COOLDOWN",
    "STOP_GRACE_SECONDS",
    "TelegramAdapter",
    "VALID_MODES",
]
