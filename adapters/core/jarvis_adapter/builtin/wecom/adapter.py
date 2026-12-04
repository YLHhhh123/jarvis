"""WeComAdapter：企业微信（应用消息 + 群机器人）适配器插件。

职责边界（框架 vs 插件）
-----------------------
框架负责：要不要回（Router）、session_id（Session）、调 Jarvis（Brain）、
长回复分段。**插件只管三件事**：

1. 起一个 HTTP 服务接企业微信的回调（GET 验 URL / POST 收消息）；
2. 把解密后的 XML 转成 :class:`IncomingMessage`；
3. 把 :class:`OutgoingMessage` 通过应用消息 API 发出去。

所以本文件里没有任何"要不要回"的判断——那些已经在 ``convert.py``
算成布尔标记了。

连接模型
--------
企业微信是**主动推**的模式：它 POST 到我们配置的回调 URL，没有长连接。
所以我们是 HTTP 服务端，``start()`` 里起 ``aiohttp.web``，``stop()`` 里收掉。

为什么用 aiohttp 而不是自己写 HTTP
---------------------------------
框架本来就依赖 aiohttp，复用能省一个依赖；而且回调是**低流量、高可靠**场景，
aiohttp 的成熟度足够。真正的难点不在 HTTP，而在：

- 5 秒内必须应答（企业微信超时会重试三次，重试会放大我们的负载）；
- 应答和"处理消息"必须解耦（模型可能要算 30 秒）；
- 被动回复必须是加密 XML（或空串）。

这三点在本文件里都有明确实现，见 ``_handle_message`` 的注释。

关于「先应答、后处理」的取舍
---------------------------
企业微信文档明确要求"接受回调后立即应答，业务异步处理"。所以：

- ``_handle_message`` **立即**返回 ``200 + 空串``；
- 消息通过 ``asyncio.create_task`` 丢到后台去 ``emit``。

代价：如果进程在 emit 之前崩了，这条消息就丢了（企业微信已经收到 200，
不会重发）。这个代价是可接受的——反过来说，如果在 handler 里 await
完整处理流程，企业微信会因为超时重试，同一条消息会被处理三次，
造成"bot 重复回复"，那个问题更难处理。

为什么不做「被动回复」
--------------------
企业微信支持在回调响应里直接返回加密的回复 XML（"被动回复"），但有 5 秒
时限。我们的回复来自模型，几乎必然超过 5 秒。所以设计成"回调只负责收，
回复走 ``send()`` 的主动发送"——这也是企业微信推荐的做法。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from aiohttp import web

from jarvis_adapter.errors import AdapterError
from jarvis_adapter.message import OutgoingMessage
from jarvis_adapter.plugin import AdapterPlugin

from .api import WeComApi, WeComApiError, WeComRateLimited
from .convert import (
    PLATFORM,
    CallbackXmlError,
    parse_callback_envelope,
    xml_to_message,
)
from .crypto import CryptoError, DecryptError, SignatureError, WeComCrypto

logger = logging.getLogger(__name__)

#: 默认回调路径，与 ``plugin.toml`` 的 default 保持一致。
DEFAULT_PATH = "/wecom/callback"

#: ``stop()`` 等 web runner 收尾的上限（秒）。框架总预算 5 秒，这里留余量。
_SHUTDOWN_GRACE_SECONDS = 3.0

#: 后台处理任务的引用集合。
#:
#: **必须**持有引用：``asyncio.create_task`` 返回的 Task 只有弱引用，
#: 事件循环可能在它跑完之前把它回收，表现为"消息偶尔丢了"。
#: 这是 Python 官方文档明确警告的坑（"Save a reference to the result"）。
#: 处理完自己从集合里删掉，避免常驻进程无限增长。
_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


class WeComAdapter(AdapterPlugin):
    """企业微信适配器（应用消息单聊）。"""

    name = "wecom"
    version = "1.0.0"
    description = "企业微信适配器（应用消息 + 群机器人 webhook）"

    def __init__(self) -> None:
        super().__init__()
        self._crypto: WeComCrypto | None = None
        self._api: WeComApi | None = None
        self._app: web.Application | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._started = False
        self._port = 0
        self._bind = ""
        self._path = DEFAULT_PATH
        #: 已处理过的 MsgId，用于挡掉企业微信的重试。
        self._seen_msg_ids: dict[str, None] = {}
        self._seen_limit = 2048

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        """起回调 HTTP 服务 + 初始化 API 客户端。**不阻塞**。"""
        if self._started:
            self.ctx.logger.debug("已启动，忽略重复 start")
            return

        cfg = self.ctx.config
        corp_id = str(cfg.get("corp_id", "") or "")
        corp_secret = str(cfg.get("corp_secret", "") or "")
        agent_raw = cfg.get("agent_id", 0)
        try:
            agent_id = int(agent_raw)
        except (TypeError, ValueError):
            agent_id = 0

        bind = str(cfg.get("bind", "0.0.0.0") or "0.0.0.0")
        port_raw = cfg.get("port", 8890)
        try:
            port = int(port_raw)
        except (TypeError, ValueError) as exc:
            raise AdapterError(f"配置 port={port_raw!r} 不是整数") from exc
        path = str(cfg.get("path", DEFAULT_PATH) or DEFAULT_PATH)
        if not path.startswith("/"):
            path = "/" + path

        # 加解密器在 start 里就构造：密钥格式错的话，这里立刻炸，
        # 而不是等第一条回调进来才发现（那时企业微信后台只会说"验证失败"）。
        try:
            crypto = WeComCrypto(
                token=str(cfg.get("callback_token", "") or ""),
                encoding_aes_key=str(cfg.get("encoding_aes_key", "") or ""),
                receive_id=corp_id,
            )
        except CryptoError as exc:
            raise AdapterError(f"回调加解密配置有误: {exc}") from exc

        api = WeComApi(
            corp_id=corp_id,
            corp_secret=corp_secret,
            agent_id=agent_id,
            webhook_key=str(cfg.get("webhook_key", "") or ""),
        )

        app = web.Application()
        # GET 验 URL、POST 收消息，挂在同一个路径上——企业微信后台只填一个 URL。
        app.router.add_get(path, self._verify_url)
        app.router.add_post(path, self._handle_message)
        # 健康检查：反代/Nginx/监控探活用。不参与企业微信协议。
        app.router.add_get("/healthz", self._healthz)

        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, bind, port)
        try:
            await site.start()
        except OSError as exc:
            await runner.cleanup()
            raise AdapterError(
                f"回调服务无法监听 {bind}:{port}: {exc}（端口被占用？）"
            ) from exc

        actual_port = port
        server = getattr(site, "_server", None)
        sockets = getattr(server, "sockets", None)
        if sockets:
            actual_port = sockets[0].getsockname()[1]

        self._crypto = crypto
        self._api = api
        self._app = app
        self._runner = runner
        self._site = site
        self._bind = bind
        self._port = actual_port
        self._path = path
        self._started = True

        self.ctx.logger.info(
            "企业微信回调已监听 http://%s:%d%s（corp=%s agent=%s%s）",
            bind,
            actual_port,
            path,
            _mask_corp(corp_id),
            agent_id or "未配置",
            "，群机器人 webhook 已配置" if cfg.get("webhook_key") else "",
        )

    async def _healthz(self, request: web.Request) -> web.Response:
        """健康检查。返回插件状态，不泄露任何密钥。"""
        return web.json_response(
            {"ok": True, "plugin": self.name, "version": self.version}
        )

    async def stop(self) -> None:
        """收掉 HTTP 服务与 session。**幂等**。"""
        # 先把状态摘下来：即使下面 await 被 cancel，实例也已经是"未启动"。
        runner = self._runner
        api = self._api
        self._runner = None
        self._site = None
        self._app = None
        self._api = None
        self._crypto = None
        self._started = False
        self._seen_msg_ids.clear()

        if runner is not None:
            try:
                await asyncio.wait_for(
                    runner.cleanup(), timeout=_SHUTDOWN_GRACE_SECONDS
                )
            except asyncio.TimeoutError:
                logger.warning("回调服务未在 %.0fs 内收尾，强制继续", _SHUTDOWN_GRACE_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("回调服务收尾抛异常（已忽略）", exc_info=True)

        if api is not None:
            try:
                await api.close()
            except Exception:
                logger.debug("关闭 API session 失败（已忽略）", exc_info=True)

    # ------------------------------------------------------------------ #
    # 收消息：GET 验 URL
    # ------------------------------------------------------------------ #

    async def _verify_url(self, request: web.Request) -> web.Response:
        """企业微信配置回调 URL 时的验证请求。

        ``?msg_signature=&timestamp=&nonce=&echostr=`` → 验签 + 解密 echostr
        → **原样返回明文**（不能加引号、BOM、换行，否则验证不通过）。
        """
        crypto = self._crypto
        if crypto is None:
            return web.Response(status=503, text="adapter not ready")

        params = request.query
        msg_signature = params.get("msg_signature", "")
        timestamp = params.get("timestamp", "")
        nonce = params.get("nonce", "")
        echostr = params.get("echostr", "")

        try:
            plain = crypto.verify_url(msg_signature, timestamp, nonce, echostr)
        except SignatureError as exc:
            self.ctx.logger.warning("回调 URL 验证失败（签名）: %s", exc)
            return web.Response(status=403, text="invalid signature")
        except DecryptError as exc:
            self.ctx.logger.warning("回调 URL 验证失败（解密）: %s", exc)
            return web.Response(status=400, text="decrypt failed")
        except CryptoError as exc:  # 兜底：不该漏，但不能漏给企业微信看堆栈
            self.ctx.logger.warning("回调 URL 验证失败: %s", exc)
            return web.Response(status=400, text="crypto error")

        self.ctx.logger.info("回调 URL 验证通过")
        # content_type="text/plain" 但不带 charset：aiohttp 会给它加 charset，
        # 而那会在响应头里多出 `; charset=utf-8`。企业微信只比对**响应体**，
        # 头部多一个 charset 不影响；关键是不能改 body 的内容与首尾。
        return web.Response(text=plain, content_type="text/plain")

    # ------------------------------------------------------------------ #
    # 收消息：POST 收消息
    # ------------------------------------------------------------------ #

    async def _handle_message(self, request: web.Request) -> web.Response:
        """企业微信推送消息。

        顺序（每一步失败都要"友好地"应答，否则企业微信会重试三次）：

        1. 读 body → 解析信封 → 取 ``Encrypt``
        2. 验签（用 URL 上的 msg_signature/timestamp/nonce + Encrypt）
        3. 解密 → 明文 XML
        4. 解析成字段 → **立即**应答空串
        5. 后台 task 里 emit

        第 4 步提前到第 5 步之前是刻意设计的：企业微信 5 秒超时，
        而 emit 可能触发一次完整的模型推理。
        """
        crypto = self._crypto
        if crypto is None:
            return web.Response(status=503, text="adapter not ready")

        params = request.query
        msg_signature = params.get("msg_signature", "")
        timestamp = params.get("timestamp", "")
        nonce = params.get("nonce", "")

        try:
            body = await request.text()
        except Exception as exc:  # 连接被掐等
            self.ctx.logger.warning("读取回调 body 失败: %s", exc)
            return web.Response(status=400, text="bad request")

        try:
            envelope = parse_callback_envelope(body)
        except CallbackXmlError as exc:
            self.ctx.logger.warning("回调信封解析失败: %s", exc)
            return web.Response(status=400, text="bad xml")

        encrypt = envelope["encrypt"]
        try:
            crypto.verify_signature(msg_signature, timestamp, nonce, encrypt)
        except SignatureError as exc:
            self.ctx.logger.warning("回调签名校验失败: %s", exc)
            return web.Response(status=403, text="invalid signature")

        try:
            plain_xml = crypto.decrypt(encrypt)
        except DecryptError as exc:
            # 解密失败**必须**返回 4xx：返回 200 会让企业微信以为推送成功。
            self.ctx.logger.warning("回调解密失败: %s", exc)
            return web.Response(status=400, text="decrypt failed")

        # 解出明文后立刻应答，再异步处理。理由见模块注释。
        response = web.Response(text="", content_type="text/plain")

        msg = xml_to_message(
            plain_xml,
            command_prefix=str(self.ctx.config.get("command_prefix", "/") or ""),
            expected_agent_id=str(self.ctx.config.get("agent_id", "") or ""),
            raw={
                "envelope": envelope,
                "xml": plain_xml,
            },
        )
        if msg is None:
            self.ctx.logger.debug("回调未产出消息（事件/空文本/非本应用），已忽略")
            return response

        # 去重：企业微信在"没及时收到 200"时会重试，同一 MsgId 会来多次。
        # 我们在应答前就去重，保证同一条只处理一次。
        if msg.message_id:
            if msg.message_id in self._seen_msg_ids:
                self.ctx.logger.debug("重复回调 MsgId=%s，已忽略", msg.message_id)
                return response
            self._seen_msg_ids[msg.message_id] = None
            if len(self._seen_msg_ids) > self._seen_limit:
                # 丢掉最早的四分之一。dict 保序，这样能控制内存又不至于
                # 每条都 pop（O(n) 开销摊薄到平均一次）。
                for key in list(self._seen_msg_ids)[: self._seen_limit // 4]:
                    self._seen_msg_ids.pop(key, None)

        task = asyncio.create_task(
            self._emit_safely(msg), name=f"wecom-emit-{msg.message_id or 'x'}"
        )
        # 必须持有强引用，否则事件循环可能在任务跑完前回收它。
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)
        self.ctx.logger.debug("收到消息 user=%s len=%d", msg.user_id, len(msg.text))
        return response

    async def _emit_safely(self, msg: Any) -> None:
        """后台 emit，异常不外泄。

        为什么要包一层：``create_task`` 里的异常没人 await，Python 只会在
        垃圾回收时打一条 "Task exception was never retrieved"——那条日志
        没有插件前缀，运维对不上是哪个适配器。这里显式处理，日志可读。
        """
        try:
            await self.emit(msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            # ctx 可能已经被 detach（进程正在收尾），此时退回模块 logger。
            try:
                self.ctx.logger.exception("上交消息失败（回调已应答）")
            except RuntimeError:
                logger.exception("上交消息失败（插件已停止）")

    # ------------------------------------------------------------------ #
    # 发消息
    # ------------------------------------------------------------------ #

    async def send(self, msg: OutgoingMessage) -> None:
        """把一段回复发给 ``msg.channel_id``（= userid）。

        走哪条通道由 ``is_group`` 决定：

        - ``is_group=False``（本插件的常态）→ 应用消息 ``message/send``
        - ``is_group=True`` → 群机器人 webhook（**只发不收**，见模块/README
          的已知限制；没配 ``webhook_key`` 时明确报错，而不是静默丢弃）

        失败**必须抛异常**：框架会重试一次，两次都失败才放弃这段。
        """
        api = self._api
        if api is None:
            raise AdapterError("企业微信适配器未启动或已停止，无法发送")

        if msg.is_group:
            # 群场景只能靠 webhook。它不是"发到某个群"，而是"发到 key 对应的群"，
            # 因此 channel_id 在这里没有意义——这一点必须让调用方知道。
            if not self.ctx.config.get("webhook_key"):
                raise AdapterError(
                    "收到群消息的回复，但未配置 webhook_key：企业微信群聊只能"
                    "通过群机器人 webhook 发送（且只能发不能收）。"
                    "单聊请把 is_group 置为 False"
                )
            try:
                await api.send_webhook_text(msg.text)
            except WeComApiError as exc:
                raise AdapterError(f"群机器人发送失败: {exc}") from exc
            self.ctx.logger.debug("已通过 webhook 发送 len=%d", len(msg.text))
            return

        target = (msg.channel_id or "").strip()
        if not target:
            raise AdapterError(f"OutgoingMessage.channel_id 非法: {msg.channel_id!r}")

        try:
            result = await api.send_text(to_user=target, content=msg.text)
        except WeComRateLimited as exc:
            raise AdapterError(f"发送被限流: {exc}") from exc
        except WeComApiError as exc:
            # 包一层 AdapterError：框架只认框架的异常类型做日志分类。
            raise AdapterError(f"发送应用消息失败: {exc}") from exc

        self.ctx.logger.debug(
            "已发送 to=%s len=%d msgid=%s",
            target,
            len(msg.text),
            result.get("msgid", "-"),
        )


def _mask_corp(corp_id: str) -> str:
    """corpid 不完全是秘密，但完整打日志没必要。"""
    if not corp_id:
        return "(未配置)"
    if len(corp_id) <= 8:
        return corp_id
    return f"{corp_id[:6]}***"


__all__ = ["DEFAULT_PATH", "PLATFORM", "WeComAdapter"]
