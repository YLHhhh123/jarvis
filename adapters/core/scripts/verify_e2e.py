"""端到端验证：假 OneBot 客户端 → QQ 内置插件 → 框架管线 → mock Jarvis → 回包。

不进 pytest（要占端口、要真 WS），人工跑一遍贴日志::

    .venv/bin/python scripts/verify_e2e.py

验证的是**跨模块**的语义有没有漏：

1. OneBot 事件能被 QQ 插件解析成 ``IncomingMessage``
2. 群聊不 @ 会被 Router 跳过（一个包都不发给 Jarvis）
3. 群聊 @ 了会走完整链路，session_id 是 ``qq:group:<群号>``，正文带 ``[名字(id)]``
4. 私聊 session_id 是 ``qq:private:<QQ号>``
5. Jarvis 的长回复被框架切成多段，按顺序发回 OneBot
6. 自己发的消息（self_id == user_id）被挡住，不触发 Jarvis
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

from jarvis_adapter.brain import BrainClient  # noqa: E402
from jarvis_adapter.config import BehaviorConfig  # noqa: E402
from jarvis_adapter.manager import PluginManager  # noqa: E402
from jarvis_adapter.pipeline import PipelineBinder  # noqa: E402

WS_PORT = 16231
SELF_ID = 10001
GROUP_ID = 20002
USER_ID = 30003

logging.basicConfig(
    level="INFO",
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)
log = logging.getLogger("e2e")


# --------------------------------------------------------------------------- #
# mock Jarvis
# --------------------------------------------------------------------------- #


class MockJarvis:
    """按脚本回应的 Jarvis 桩，记录每次 /v1/chat 的请求体。"""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []
        self._runner: web.AppRunner | None = None
        self.base_url = ""

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post("/v1/chat", self._chat)
        app.router.add_get("/v1/health", self._health)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    async def _chat(self, request: web.Request) -> web.Response:
        self.calls.append(json.loads(await request.text()))
        return web.json_response({"reply": self.reply, "executed": False, "elapsed_ms": 1})

    async def _health(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {"ok": True, "version": "test", "model": "m", "persona": "p"}
        )


# --------------------------------------------------------------------------- #
# 假 OneBot 客户端
# --------------------------------------------------------------------------- #


class FakeOneBot:
    """连到 QQ 插件的反向 WS，既能发事件也能收回包。

    真 NapCat 会带 ``X-Self-ID`` / ``X-Client-Role: Universal`` 头 ——
    ``aiocqhttp`` 靠它们区分连接身份，不带的话事件进不来。
    """

    def __init__(self, url: str, token: str) -> None:
        self._url = url
        self._token = token
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader: asyncio.Task[None] | None = None
        self.actions: list[dict[str, Any]] = []
        self.received_action: asyncio.Event = asyncio.Event()

    async def connect(self) -> None:
        self._session = aiohttp.ClientSession()
        self._ws = await self._session.ws_connect(
            self._url,
            headers={
                "Authorization": f"Bearer {self._token}",
                "X-Self-ID": str(SELF_ID),
                "X-Client-Role": "Universal",
            },
        )
        self._reader = asyncio.create_task(self._read_loop())
        # 等 aiocqhttp 认下这条连接（它是异步注册 self_id 的）
        await asyncio.sleep(0.4)

    async def _read_loop(self) -> None:
        assert self._ws is not None
        try:
            async for raw in self._ws:
                if raw.type != aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    payload = json.loads(raw.data)
                except ValueError:
                    continue
                # action 请求都带 echo，回一个成功响应让插件别等
                if "action" in payload:
                    self.actions.append(payload)
                    self.received_action.set()
                    if self._ws is not None and not self._ws.closed:
                        await self._ws.send_str(
                            json.dumps(
                                {
                                    "status": "ok",
                                    "retcode": 0,
                                    "data": {"message_id": 9001},
                                    "echo": payload.get("echo"),
                                }
                            )
                        )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover
            log.warning("读循环结束: %s", exc)

    async def send_event(self, event: dict[str, Any]) -> None:
        assert self._ws is not None
        await self._ws.send_str(json.dumps(event))

    async def wait_action(self, timeout: float = 3.0) -> dict[str, Any] | None:
        self.received_action.clear()
        try:
            await asyncio.wait_for(self.received_action.wait(), timeout)
        except asyncio.TimeoutError:
            return None
        return self.actions[-1]

    async def settle(self, idle: float = 0.35, hard_limit: float = 5.0) -> None:
        """等到「不再有新 action 进来」为止。

        分段是一次连发的：``wait_action`` 一返回就断言，只能看到第一段。
        这里用「空闲 ``idle`` 秒」当收敛判据，而不是固定 sleep——固定 sleep
        要么慢，要么在慢机器上漏段。
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + hard_limit
        last_count = len(self.actions)
        last_change = loop.time()
        while loop.time() < deadline:
            await asyncio.sleep(0.05)
            if len(self.actions) != last_count:
                last_count = len(self.actions)
                last_change = loop.time()
            elif loop.time() - last_change >= idle:
                return

    def reset(self) -> None:
        """清空上一场景的回包，避免断言串场。"""
        self.actions.clear()
        self.received_action.clear()

    async def close(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
            try:
                await self._reader
            except (asyncio.CancelledError, Exception):
                pass
        if self._ws is not None:
            await self._ws.close()
        if self._session is not None:
            await self._session.close()


def group_event(text: str, *, at_self: bool = False, user_id: int = USER_ID) -> dict:
    segments: list[dict[str, Any]] = []
    if at_self:
        segments.append({"type": "at", "data": {"qq": str(SELF_ID)}})
        segments.append({"type": "text", "data": {"text": " " + text}})
    else:
        segments.append({"type": "text", "data": {"text": text}})
    return {
        "post_type": "message",
        "message_type": "group",
        "self_id": SELF_ID,
        "group_id": GROUP_ID,
        "user_id": user_id,
        "message_id": 5001,
        "message": segments,
        "sender": {"user_id": user_id, "nickname": "小明", "card": "小明同学"},
    }


def private_event(text: str, user_id: int = USER_ID) -> dict:
    return {
        "post_type": "message",
        "message_type": "private",
        "self_id": SELF_ID,
        "user_id": user_id,
        "message_id": 5002,
        "message": [{"type": "text", "data": {"text": text}}],
        "sender": {"user_id": user_id, "nickname": "小红", "card": ""},
    }


# --------------------------------------------------------------------------- #
# 场景
# --------------------------------------------------------------------------- #


async def main() -> int:
    cases: list[tuple[str, bool]] = []

    Jarvis = MockJarvis(reply="这是第一句。这是第二句。这是第三句。这是第四句。")
    await Jarvis.start()
    log.info("mock Jarvis 在 %s", Jarvis.base_url)

    seen: list[Any] = []

    async def on_message(msg: Any) -> None:
        """框架的 emit 会被管线重绑，这里只是兜底记录。"""
        seen.append(msg)

    mgr = PluginManager(plugin_dirs=[], on_message=on_message)
    mgr.discover()
    plugin = mgr.load(
        "qq",
        {
            "access_token": "e2e-token",
            "port": WS_PORT,
            "bind": "127.0.0.1",
            "path": "/ws",
            "group_prefix": "/",
        },
    )
    await mgr.start_all()
    if not mgr.started_names:
        log.error("QQ 插件启动失败，无法继续")
        return 1

    brain = BrainClient(Jarvis.base_url, max_retries=0, retry_backoff=(0.0,))
    behavior = BehaviorConfig(max_reply_chars=12, max_concurrency=4)
    binder = PipelineBinder(brain, behavior)
    pipeline = binder.for_plugin(plugin, plugin.ctx.config)

    async def emit(msg: Any) -> None:
        await pipeline.handle(msg)

    plugin.ctx.emit = emit  # 与 main.py 的 _rebind_emit 等价

    bot = FakeOneBot(f"http://127.0.0.1:{WS_PORT}/ws", "e2e-token")
    try:
        await bot.connect()
        log.info("假 OneBot 已连上")

        # ---- 场景 1：群聊不 @ → 必须被 Router 挡住 ----
        before = len(Jarvis.calls)
        await bot.send_event(group_event("大家好"))
        await asyncio.sleep(0.6)
        blocked = len(Jarvis.calls) == before and not bot.actions
        log.info("场景1 群聊不@: Jarvis 调用 %d 次（期望 0），回包 %d 个 → %s",
                 len(Jarvis.calls) - before, len(bot.actions), "PASS" if blocked else "FAIL")
        cases.append(("群聊不@被跳过", blocked))

        # ---- 场景 2：群聊 @ → 全链路 ----
        Jarvis.calls.clear()
        bot.reset()
        await bot.send_event(group_event("帮我查一下天气", at_self=True))
        await bot.settle()
        passed = False
        first = bot.actions[0] if bot.actions else None
        if first is not None and Jarvis.calls:
            req = Jarvis.calls[0]
            passed = (
                req["session_id"] == f"qq:group:{GROUP_ID}"
                and req["text"].startswith("[小明同学(")  # 群名片优先
                and "帮我查一下天气" in req["text"]
                and first["action"] == "send_msg"
                and first["params"]["group_id"] == GROUP_ID
            )
            log.info("场景2 群聊@: session=%s text=%r", req["session_id"], req["text"])
            log.info("           回包 action=%s params=%s",
                     first["action"],
                     {k: v for k, v in first["params"].items() if k != "message"})
        log.info("场景2 群聊@: %s", "PASS" if passed else "FAIL")
        cases.append(("群聊@ 走全链路", passed))

        # ---- 场景 3：长回复分段 ----
        segments_sent = len(bot.actions)
        log.info("场景3 分段: 收到 %d 段回包（reply 长 %d，limit=12）",
                 segments_sent, len(Jarvis.reply))
        cases.append(("长回复被分段", segments_sent >= 2))

        # ---- 场景 4：私聊 ----
        Jarvis.calls.clear()
        bot.reset()
        await bot.send_event(private_event("在吗"))
        await bot.settle()
        passed = False
        first = bot.actions[0] if bot.actions else None
        if first is not None and Jarvis.calls:
            req = Jarvis.calls[0]
            passed = (
                req["session_id"] == f"qq:private:{USER_ID}"
                and not req["text"].startswith("[")  # 私聊不加前缀
                and first["params"]["message_type"] == "private"
                and first["params"]["user_id"] == USER_ID
            )
            log.info("场景4 私聊: session=%s text=%r", req["session_id"], req["text"])
        log.info("场景4 私聊: %s", "PASS" if passed else "FAIL")
        cases.append(("私聊走 private session", passed))

        # ---- 场景 5：自己发的消息 ----
        Jarvis.calls.clear()
        bot.reset()
        await bot.send_event(group_event("我自己说的", user_id=SELF_ID))
        await asyncio.sleep(0.6)
        blocked = not Jarvis.calls and not bot.actions
        log.info("场景5 自己发的: Jarvis 调用 %d 次，回包 %d 个 → %s",
                 len(Jarvis.calls), len(bot.actions), "PASS" if blocked else "FAIL")
        cases.append(("自己发的被挡住", blocked))

    finally:
        await bot.close()
        await brain.aclose()
        await mgr.stop_all()
        await Jarvis.stop()

    print()
    print("=" * 60)
    ok = sum(1 for _, p in cases if p)
    for name, passed in cases:
        print(f"  {'PASS' if passed else 'FAIL'}  {name}")
    print(f"  {ok}/{len(cases)} 通过")
    print("=" * 60)
    return 0 if ok == len(cases) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
