"""钉钉适配器：回调服务 + 解密 + 主动发消息。

# 报文有两条路

**加密回调**（配了 ``aes_key``）
    body 是 ``{"encrypt": "<base64>"}``。解密后得到 JSON 文本，
    还要验 ``signature``（SHA1）。**这条路必须验签名** ——
    不验的话谁都能构造一个合法密文。

**明文回调**（只配了 ``token``）
    body 就是业务 JSON。钉钉用 HTTP header 里的 ``sign`` 做 HMAC-SHA256
    签名，且必须查时间窗（签名本身不含随机数，可无限重放）。

# 为什么先 ACK 再处理

钉钉的回调超时是 **1 秒**（比 Slack 的 3 秒更紧）。处理一条消息要调模型，
几十秒起步。等处理完再返回一定超时，钉钉会重投 —— 用户看到重复回复。

所以这里收到就立刻返回 200，处理放到 ``asyncio.create_task``。
代价是「处理失败时钉钉不知道」，但那比重复投递好：失败由日志承担，
重复投递会污染会话历史。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Mapping

from jarvis_adapter.errors import AdapterError
from jarvis_adapter.message import IncomingMessage, OutgoingMessage
from jarvis_adapter.plugin import AdapterPlugin
from . import convert as cv
from .api import DingTalkAPI, DingTalkAPIError
from .crypto import CryptoError, DingTalkCrypto, verify_header_sign

__all__ = ["DingTalkAdapter", "PLATFORM"]

PLATFORM = "dingtalk"

DEFAULT_BASE_URL = "https://oapi.dingtalk.com"


class DingTalkAdapter(AdapterPlugin):
    """钉钉适配器。"""

    name = PLATFORM
    version = "1.0.0"
    description = "钉钉适配器（机器人回调 + 主动发消息）"

    def __init__(self) -> None:
        super().__init__()
        self._api: DingTalkAPI | None = None
        self._crypto: DingTalkCrypto | None = None
        self._started = False
        self._stopping = False

        self._robot_code = ""
        self._token = ""
        self._direct_only = False

        self._seen: dict[str, float] = {}
        self._dedupe_window = 300.0

        self._webhook_runner: Any = None
        self._webhook_site: Any = None
        self._webhook_port = 0

        self._tasks: set[asyncio.Task[Any]] = set()
        """后台处理任务。stop() 时统一取消 —— 不取消的话进程退出前
        会有一批任务在跑，日志里出现「发送时连接已关闭」的噪音。"""

    # ------------------------------------------------------------------ #
    # 构造（测试可覆盖）
    # ------------------------------------------------------------------ #

    def _make_api(
        self, app_key: str, app_secret: str, base_url: str, sleep: Any = None
    ) -> DingTalkAPI:
        kwargs: dict[str, Any] = {"base_url": base_url}
        if sleep is not None:
            kwargs["sleep"] = sleep
        return DingTalkAPI(app_key, app_secret, **kwargs)

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        if self._started:
            self.ctx.logger.debug("已启动，忽略重复 start")
            return

        cfg = self.ctx.config
        app_key = str(cfg.get("app_key", "") or "").strip()
        app_secret = str(cfg.get("app_secret", "") or "").strip()
        if not app_key or not app_secret:
            raise RuntimeError("配置缺少 app_key / app_secret，无法连接钉钉")

        base_url = str(cfg.get("base_url", DEFAULT_BASE_URL) or DEFAULT_BASE_URL)
        self._robot_code = str(cfg.get("robot_code", "") or "").strip() or app_key
        self._token = str(cfg.get("token", "") or "").strip()
        self._direct_only = bool(cfg.get("direct_only", False))

        try:
            self._dedupe_window = float(
                cfg.get("dedupe_window_seconds", 300) or 300
            )
        except (TypeError, ValueError):
            self._dedupe_window = 300.0

        aes_key = str(cfg.get("aes_key", "") or "").strip()
        if aes_key:
            try:
                self._crypto = DingTalkCrypto(
                    token=self._token,
                    encoding_aes_key=aes_key,
                    owner_key=self._robot_code,
                )
            except CryptoError as exc:
                # 密钥格式错在启动时报，而不是等第一条回调 ——
                # 否则现象是「回调一直 500」，很难定位到密钥。
                raise RuntimeError(f"aes_key 无效: {exc}") from exc

        self._api = self._make_api(app_key, app_secret, base_url)

        # 启动时先换一次 token：既能确认凭据有效，也避免首条消息时
        # 才暴露「app_secret 错了」。
        try:
            await self._api.access_token()
        except DingTalkAPIError as exc:
            raise RuntimeError(f"钉钉凭据无效: {exc}") from exc

        await self._start_webhook(cfg)
        self._started = True

    async def stop(self) -> None:
        """收尾。**必须幂等**。"""
        self._stopping = True

        for task in list(self._tasks):
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks.clear()

        if self._webhook_site is not None:
            try:
                await self._webhook_site.stop()
            except Exception:  # noqa: BLE001
                pass
            self._webhook_site = None
        if self._webhook_runner is not None:
            try:
                await self._webhook_runner.cleanup()
            except Exception:  # noqa: BLE001
                pass
            self._webhook_runner = None

        if self._api is not None:
            await self._api.close()
            self._api = None

        self._started = False

    # ------------------------------------------------------------------ #
    # 回调服务
    # ------------------------------------------------------------------ #

    async def _start_webhook(self, cfg: Mapping[str, Any]) -> None:
        import aiohttp.web as web

        bind = str(cfg.get("webhook_bind", "0.0.0.0") or "0.0.0.0")
        port = int(cfg.get("webhook_port", 8894) or 8894)
        path = str(cfg.get("webhook_path", "/dingtalk/callback") or "/dingtalk/callback")

        app = web.Application()
        app.router.add_post(path, self._handle_callback)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, bind, port)
        await site.start()

        self._webhook_runner = runner
        self._webhook_site = site
        self._webhook_port = port
        self.ctx.logger.info("钉钉回调监听 %s:%d%s", bind, port, path)

    async def _handle_callback(self, request: Any) -> Any:
        """处理一次回调。**先验签/解密，再 ACK，最后异步处理**。"""
        import aiohttp.web as web

        try:
            raw = await request.read()
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return web.Response(status=400, text="bad json")

        if not isinstance(body, Mapping):
            return web.Response(status=400, text="bad payload")

        # --- 加密通道 ---
        encrypt = body.get("encrypt")
        if isinstance(encrypt, str) and encrypt:
            if self._crypto is None:
                # 收到加密报文却没配密钥：配置错了，明确说清楚
                self.ctx.logger.error(
                    "收到加密回调但未配置 aes_key —— 请在配置里补上"
                )
                return web.Response(status=500, text="aes_key not configured")

            signature = str(body.get("signature") or request.query.get("signature") or "")
            timestamp = str(body.get("timestamp") or request.query.get("timestamp") or "")
            nonce = str(body.get("nonce") or request.query.get("nonce") or "")

            try:
                self._crypto.verify_signature(signature, timestamp, nonce, encrypt)
                plain = self._crypto.decrypt(encrypt)
                payload = json.loads(plain)
            except CryptoError as exc:
                # 验签失败/解密失败都是 401：让钉钉后台显示「校验失败」，
                # 比笼统的 500 更容易定位。
                self.ctx.logger.warning("钉钉回调校验失败: %s", exc)
                return web.Response(status=401, text="invalid signature")

            if not isinstance(payload, Mapping):
                return web.Response(status=400, text="bad payload")
        else:
            # --- 明文通道 ---
            timestamp = request.headers.get("timestamp", "")
            sign = request.headers.get("sign", "")
            if self._token:
                app_secret = str(self.ctx.config.get("app_secret", "") or "")
                try:
                    verify_header_sign(app_secret, timestamp, sign)
                except Exception as exc:  # noqa: BLE001
                    self.ctx.logger.warning("钉钉明文签名校验失败: %s", exc)
                    return web.Response(status=401, text="invalid sign")
            payload = body

        # ACK 立刻返回，处理放后台
        self._spawn(self._dispatch_payload(payload))
        return web.json_response({"errcode": 0, "errmsg": "ok"})

    def _spawn(self, coro: Any) -> None:
        """起一个后台任务并登记，便于 stop() 统一取消。"""
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------------ #
    # 分发
    # ------------------------------------------------------------------ #

    async def _dispatch_payload(self, payload: Mapping[str, Any]) -> None:
        key = cv.dedupe_key(payload)
        if key and self._is_duplicate(key):
            self.ctx.logger.debug("重复回调，已跳过 key=%s", key)
            return

        prefix = str(self.ctx.config.get("command_prefix", "/") or "/")
        msg = cv.event_to_message(
            payload, command_prefix=prefix, direct_only=self._direct_only
        )
        if msg is None:
            return

        try:
            await self.emit(msg)
        except Exception as exc:  # noqa: BLE001
            self.ctx.logger.error("消息交给框架失败: %s", exc)

    def _is_duplicate(self, key: str) -> bool:
        now = time.monotonic()
        if len(self._seen) > 1024:
            cutoff = now - self._dedupe_window
            self._seen = {k: v for k, v in self._seen.items() if v >= cutoff}

        first = self._seen.get(key)
        if first is not None and now - first <= self._dedupe_window:
            return True
        self._seen[key] = now
        return False

    # ------------------------------------------------------------------ #
    # 发消息
    # ------------------------------------------------------------------ #

    async def send(self, msg: OutgoingMessage) -> None:
        if self._api is None:
            raise AdapterError("钉钉适配器尚未启动，无法发送")

        text = msg.text or ""
        if not text.strip():
            self.ctx.logger.debug("空回复，跳过发送 channel=%s", msg.channel_id)
            return

        try:
            if msg.is_group:
                await self._api.send_group_message(
                    robot_code=self._robot_code,
                    open_conversation_id=msg.channel_id,
                    text=text,
                )
            else:
                await self._api.send_robot_message(
                    robot_code=self._robot_code,
                    user_ids=[msg.channel_id],
                    text=text,
                )
        except DingTalkAPIError as exc:
            raise AdapterError(f"钉钉发送失败: {exc}") from exc
