"""LarkAdapter：飞书/Lark 适配器插件。

职责边界（框架 vs 插件）
----------------------
框架负责：要不要回（Router）、session_id（Session）、调 Jarvis（Brain）、
长回复分段。**插件只管三件事**：

1. 起一个 HTTP 服务接飞书的回调（URL 验证挑战 + 事件推送）；
2. 把解密后的 JSON 事件转成 :class:`IncomingMessage`；
3. 把 :class:`OutgoingMessage` 通过 ``im/v1/messages`` 发出去。

所以本文件里没有任何"要不要回"的判断——那些已经在 ``convert.py`` 里
算成布尔标记了。

连接模型
--------
飞书和企微一样是**主动推**：它 POST 到我们配置的请求地址，没有长连接
（长连接那套是飞书的「WebSocket 事件订阅」，是另一条完全不同的路径，
第一版不做）。所以我们是 HTTP 服务端，``start()`` 里起 ``aiohttp.web``，
``stop()`` 里收掉。

两个必须先想清楚的点
--------------------
**1. URL 验证挑战（最容易漏、也最致命）**

飞书后台填「请求地址」并点保存时，会先发一次::

    POST /lark/event
    {"type": "url_verification", "challenge": "ajls384kdjx98XX", "token": "..."}

必须**1 秒内**回::

    {"challenge": "ajls384kdjx98XX"}

漏了这一步，后台配置**根本存不下去**，飞书只显示「请求地址校验失败」，
不给原因。所以 handler 里这件事排在**事件处理的最前面**——在去重、在事件
类型判断之前。它不是一个"事件"，它是握手。

**但验签必须排在它之前**：开了 Encrypt Key 时，连 URL 验证挑战都是加密 +
签名的（``{"encrypt": "..."}``）。先判挑战会拿到一个只有 ``encrypt`` 字段的
外层 JSON，``challenge`` 根本不在里面，于是"URL 校验失败"——而且失败得毫无
线索。所以顺序是：验签 → 解信封 → 判挑战 → 判事件类型。

**2. 先应答、后处理**

飞书要求 3 秒内应答，超时会重推同一条事件（最多 3 次，每次间隔递增）。
我们的回复来自模型，几乎必然超过 3 秒。所以：

- ``_handle_event`` **立即**返回 ``200 {}``；
- 消息通过 ``asyncio.create_task`` 丢到后台去 ``emit``。

代价：如果进程在 emit 之前崩了，这条消息就丢了（飞书已经收到 200，
不会重发）。这个代价是可接受的——反过来说，如果在 handler 里 await 完整
处理流程，飞书会因为超时重试，同一条消息会被处理三次，造成"bot 重复回复"，
那个问题更难处理。

为什么不走「被动回复」
--------------------
飞书支持在回调响应里直接带回复内容（``{"toast": ...}`` / 卡片回调），
但事件订阅的响应体只用于应答，**没有**"在响应里塞一条消息"的能力。
所以设计成"回调只收，回复走 ``send()`` 的主动发送"——这也是飞书推荐的做法。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from aiohttp import web

from jarvis_adapter.errors import AdapterError
from jarvis_adapter.message import OutgoingMessage
from jarvis_adapter.plugin import AdapterPlugin

from .api import LarkApi, LarkApiError, LarkRateLimited
from .convert import (
    MESSAGE_EVENT,
    PLATFORM,
    challenge_of,
    event_id_of,
    event_to_message,
    event_type_of,
    header_token_of,
    is_url_verification,
)
from .crypto import BodyError, CryptoError, DecryptError, LarkCrypto, SignatureError

logger = logging.getLogger(__name__)

#: 默认回调路径，与 ``plugin.toml`` 的 default 保持一致。
DEFAULT_PATH = "/lark/event"

#: ``stop()`` 等 web runner 收尾的上限（秒）。框架总预算 5 秒，这里留余量。
_SHUTDOWN_GRACE_SECONDS = 3.0

#: 事件去重表的容量上限。见 ``_handle_event`` 里的说明。
_SEEN_LIMIT = 2048

#: 后台处理任务的引用集合。
#:
#: **必须**持有引用：``asyncio.create_task`` 返回的 Task 只有弱引用，
#: 事件循环可能在它跑完之前把它回收，表现为"消息偶尔丢了"。
#: 这是 Python 官方文档明确警告的坑（"Save a reference to the result"）。
#: 处理完自己从集合里删掉，避免常驻进程无限增长。
_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


class LarkAdapter(AdapterPlugin):
    """飞书/Lark 适配器（事件订阅 + 主动发消息）。"""

    name = PLATFORM
    version = "1.0.0"
    description = "飞书/Lark 适配器（事件回调 + 主动发消息）"

    def __init__(self) -> None:
        super().__init__()
        self._crypto: LarkCrypto | None = None
        self._api: LarkApi | None = None
        self._app: web.Application | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._started = False
        self._port = 0
        self._bind = ""
        self._path = DEFAULT_PATH
        #: 本机器人的 open_id，用于判断群里的 ``mentions_me``。
        self._bot_open_id = ""
        #: 已处理过的 ``header.event_id``，用于挡掉飞书的重推。
        self._seen_event_ids: dict[str, None] = {}

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        """起回调 HTTP 服务 + 初始化 API 客户端。**不阻塞**。"""
        if self._started:
            self.ctx.logger.debug("已启动，忽略重复 start")
            return

        cfg = self.ctx.config
        app_id = str(cfg.get("app_id", "") or "").strip()
        app_secret = str(cfg.get("app_secret", "") or "").strip()
        if not app_id or not app_secret:
            raise AdapterError(
                "配置缺少 app_id / app_secret，无法调用飞书 Open API"
            )

        bind = str(cfg.get("bind", "0.0.0.0") or "0.0.0.0")
        port_raw = cfg.get("port", 8892)
        try:
            port = int(port_raw)
        except (TypeError, ValueError) as exc:
            raise AdapterError(f"配置 port={port_raw!r} 不是整数") from exc
        path = str(cfg.get("path", DEFAULT_PATH) or DEFAULT_PATH)
        if not path.startswith("/"):
            path = "/" + path

        # 加解密器在 start 里就构造：Encrypt Key 为空是合法的（不加密），
        # 但类型错（比如配成整数）要在这里立刻炸，而不是等第一条回调进来。
        try:
            crypto = LarkCrypto(
                encrypt_key=str(cfg.get("encrypt_key", "") or ""),
                verification_token=str(cfg.get("verification_token", "") or ""),
            )
        except CryptoError as exc:
            raise AdapterError(f"回调加解密配置有误: {exc}") from exc

        api = LarkApi(
            app_id=app_id,
            app_secret=app_secret,
            base_url=str(cfg.get("base_url", "") or "") or _default_base_url(),
        )

        app = web.Application()
        # 飞书后台只填一个 URL，URL 验证挑战和事件推送都打到它上面。
        app.router.add_post(path, self._handle_event)
        # 健康检查：反代/Nginx/监控探活用。不参与飞书协议。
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
        self._bot_open_id = str(cfg.get("bot_open_id", "") or "").strip()
        self._started = True

        self.ctx.logger.info(
            "飞书回调已监听 http://%s:%d%s（app_id=%s，加密=%s，base_url=%s）",
            bind,
            actual_port,
            path,
            _mask_app(app_id),
            "开" if crypto.enabled else "关",
            api._base_url,
        )
        if not crypto.enabled:
            self.ctx.logger.warning(
                "未配置 encrypt_key：飞书不会加密事件、也不会发 X-Lark-Signature。"
                "生产环境建议在飞书后台开启 Encrypt Key，否则任何人都能伪造事件"
            )
        if not self._bot_open_id:
            self.ctx.logger.info(
                "未配置 bot_open_id：群聊里的 @ 不会被识别成点名"
                "（私聊不受影响，私聊恒回）"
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
        self._bot_open_id = ""
        self._seen_event_ids.clear()

        if runner is not None:
            try:
                await asyncio.wait_for(
                    runner.cleanup(), timeout=_SHUTDOWN_GRACE_SECONDS
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "回调服务未在 %.0fs 内收尾，强制继续", _SHUTDOWN_GRACE_SECONDS
                )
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
    # 收消息
    # ------------------------------------------------------------------ #

    async def _handle_event(self, request: web.Request) -> web.Response:
        """飞书推送事件（也承担 URL 验证挑战）。

        顺序（每一步失败都要"友好地"应答，否则飞书会重推三次）：

        1. 读**原始** body（验签必须用它，不能先解析）
        2. 验签（``X-Lark-Signature`` = sha256(timestamp + nonce + key + body)）
        3. 解信封（有 ``encrypt`` 就解密）
        4. **URL 验证挑战**：原样回 ``{"challenge": ...}``
        5. 事件类型过滤 → 去重 → **立即**应答 ``200 {}`` → 后台 task 里 emit
        """
        crypto = self._crypto
        if crypto is None:
            return web.json_response(
                {"code": 503, "msg": "adapter not ready"}, status=503
            )

        try:
            raw_body = await request.text()
        except Exception as exc:  # 连接被掐等
            self.ctx.logger.warning("读取回调 body 失败: %s", exc)
            return web.json_response({"code": 400, "msg": "bad request"}, status=400)

        # 1. 验签。**只在配了 encrypt_key 时才存在签名**——没配时飞书不发
        #    这个头，把它当成攻击是错的（见 crypto 模块注释第 5 条）。
        if crypto.enabled:
            signature = request.headers.get("X-Lark-Signature", "")
            timestamp = request.headers.get("X-Lark-Request-Timestamp", "")
            nonce = request.headers.get("X-Lark-Request-Nonce", "")
            try:
                crypto.verify_signature(signature, timestamp, nonce, raw_body)
            except SignatureError as exc:
                self.ctx.logger.warning("回调签名校验失败: %s", exc)
                return web.json_response(
                    {"code": 403, "msg": "invalid signature"}, status=403
                )
            except CryptoError as exc:  # 兜底：不该漏，但不能漏给飞书看堆栈
                self.ctx.logger.warning("回调验签出错: %s", exc)
                return web.json_response({"code": 400, "msg": "crypto error"}, status=400)

        # 2. 解信封（有 encrypt 就解密，否则按明文 JSON）。
        try:
            payload = crypto.decode_body(raw_body)
        except DecryptError as exc:
            # 解密失败**必须**返回 4xx：返回 200 会让飞书以为推送成功。
            self.ctx.logger.warning("回调解密失败: %s", exc)
            return web.json_response({"code": 400, "msg": "decrypt failed"}, status=400)
        except BodyError as exc:
            self.ctx.logger.warning("回调 body 解析失败: %s", exc)
            return web.json_response({"code": 400, "msg": "bad body"}, status=400)

        # 3. **URL 验证挑战**：必须原样返回 challenge，且不能包 code/msg。
        #    漏了这一步飞书后台根本存不下去（见模块注释）。
        if is_url_verification(payload):
            challenge = challenge_of(payload)
            if not challenge:
                self.ctx.logger.warning("URL 验证请求缺少 challenge 字段")
                return web.json_response(
                    {"code": 400, "msg": "missing challenge"}, status=400
                )
            self.ctx.logger.info("回调 URL 验证通过（challenge 已原样返回）")
            # 飞书只认 {"challenge": "..."}，多余字段会被忽略，但不要加。
            return web.json_response({"challenge": challenge})

        # 4. Verification Token：应用级归属校验（签名只证明"对方知道密钥"）。
        try:
            crypto.verify_token(header_token_of(payload))
        except SignatureError as exc:
            self.ctx.logger.warning("Verification Token 校验失败: %s", exc)
            return web.json_response({"code": 403, "msg": "invalid token"}, status=403)

        # 5. 只处理消息事件。进群、撤回、已读回执等一律 200 掉。
        event_type = event_type_of(payload)
        if event_type != MESSAGE_EVENT:
            self.ctx.logger.debug("忽略非消息事件 event_type=%r", event_type)
            return web.json_response({})

        # 6. 去重：飞书在"没在 3 秒内收到 200"时会重推，event_id 不变。
        event_id = event_id_of(payload)
        if event_id:
            if event_id in self._seen_event_ids:
                self.ctx.logger.debug("重复事件 event_id=%s，已忽略", event_id)
                return web.json_response({})
            self._seen_event_ids[event_id] = None
            if len(self._seen_event_ids) > _SEEN_LIMIT:
                # 丢掉最早的四分之一。dict 保序，这样能控制内存又不至于
                # 每条都 pop（O(n) 开销摊薄到平均一次）。
                for key in list(self._seen_event_ids)[: _SEEN_LIMIT // 4]:
                    self._seen_event_ids.pop(key, None)

        msg = event_to_message(
            payload,
            command_prefix=str(self.ctx.config.get("command_prefix", "/") or ""),
            bot_open_id=self._bot_open_id,
            raw=payload,
        )
        if msg is None:
            self.ctx.logger.debug("事件未产出消息（app 发的/空文本/结构不对），已忽略")
            return web.json_response({})

        # 解出消息后立刻应答，再异步处理。理由见模块注释「先应答、后处理」。
        task = asyncio.create_task(
            self._emit_safely(msg), name=f"lark-emit-{msg.message_id or event_id or 'x'}"
        )
        # 必须持有强引用，否则事件循环可能在任务跑完前回收它。
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)
        self.ctx.logger.debug(
            "收到消息 user=%s chat=%s group=%s len=%d",
            msg.user_id,
            msg.channel_id,
            msg.is_group,
            len(msg.text),
        )
        return web.json_response({})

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
        """把一段回复发给 ``msg.channel_id``（= chat_id）。

        飞书的群和私聊**都是 chat_id**，所以这里不需要按 ``is_group`` 分叉：
        ``receive_id_type=chat_id`` 两种情况通用。这一点和企业微信不同
        （企微群聊得走另一套 webhook）。

        失败**必须抛异常**：框架会重试一次，两次都失败才放弃这段。
        """
        api = self._api
        if api is None:
            raise AdapterError("飞书适配器未启动或已停止，无法发送")

        target = (msg.channel_id or "").strip()
        if not target:
            raise AdapterError(f"OutgoingMessage.channel_id 非法: {msg.channel_id!r}")

        try:
            result = await api.send_text(
                target, msg.text, reply_to=msg.reply_to_id or ""
            )
        except LarkRateLimited as exc:
            raise AdapterError(f"发送被限流: {exc}") from exc
        except LarkApiError as exc:
            # 包一层 AdapterError：框架只认框架的异常类型做日志分类。
            raise AdapterError(f"发送飞书消息失败: {exc}") from exc

        data = result.get("data")
        message_id = ""
        if isinstance(data, dict):
            message_id = str(data.get("message_id", "") or "")
        self.ctx.logger.debug(
            "已发送 chat=%s group=%s len=%d message_id=%s",
            target,
            msg.is_group,
            len(msg.text),
            message_id or "-",
        )


def _default_base_url() -> str:
    """默认 API 根地址。延迟 import 是为了让模块顶部不依赖 api 的常量。"""
    from .api import DEFAULT_BASE_URL

    return DEFAULT_BASE_URL


def _mask_app(app_id: str) -> str:
    """app_id 不完全是秘密（``cli_xxx`` 会出现在前端），但完整打日志没必要。"""
    if not app_id:
        return "(未配置)"
    if len(app_id) <= 8:
        return app_id
    return f"{app_id[:8]}***"


__all__ = ["DEFAULT_PATH", "PLATFORM", "LarkAdapter"]
