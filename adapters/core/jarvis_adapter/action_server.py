"""动作端点：``POST /v1/adapter/{id}/action``，让执行部真的调进适配器。

# 为什么要一个 HTTP 服务端

执行部（Rust）与适配器是**两个进程**，中间只有 HTTP。执行部手里有
适配器的 ``base_url``（适配器自己在注册时报的，见 ``config.py`` 的
``core.jarvis.base_url`` 与 ``registrar``），动作就发到那个地址上。

# 为什么用 aiohttp 而不是 Quart

QQ 适配器用的是 ``aiocqhttp``（基于 Quart），但那是**平台特有**的形态
（NapCat 反向 WS）。框架层的动作端点不该依赖它：Telegram / Discord /
Slack 的实现没有 Quart。而 ``aiohttp`` 已经是框架的既有依赖
（``transport.HttpTransport`` 在用它），加一个端点不需要新的包。

# 端口从哪来

从配置读 ``[core.actions] port``（默认 0 = 不启用）。**默认不启用**是
刻意的：开一个监听端口是运维决策，不该因为升级框架就悄悄多出一个
对外服务。想用平台动作的人在配置里写一行：

```toml
[core.actions]
port = 8788
```

执行部按 ``base_url`` 拼 URL，所以 ``base_url`` 必须指向**这个端口**。
两者对不上时最典型的现象是「注册显示在线、但动作超时」—— 所以
``describe()`` 会把实际监听地址打出来，日志里一眼能看见。

# 失败形状

- 不认识的动作 → HTTP 200 + ``{"ok": false, "error": "..."}``。
  **不用 4xx**：对执行部来说「这个适配器不支持该动作」是一个**正常回答**
  （它据此报错给插件），而不是「请求格式错了」。用 4xx 会让它在重试
  逻辑里被当成可重试错误。
- 请求体不是 JSON / 缺字段 → HTTP 400。这是调用方的错，重试无用。
- 动作执行抛平台异常 → HTTP 200 + ``{"ok": false, "error": "..."}``。
  同上：平台侧拒绝是业务结果。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Mapping

from aiohttp import web

from .actions import PlatformActionError, PlatformActionHandler, PlatformCapabilityMissing

logger = logging.getLogger(__name__)

__all__ = ["ActionServer", "ACTION_PATH", "make_action_app"]

#: 路径模板。``{adapter_id}`` 只是为了让 URL 自解释 —— 本进程只知道
#: 自己那一个插件，所以路径里的 id 会被**校验**（不匹配就 400），
#: 而不是用来选插件。
ACTION_PATH = "/v1/adapter/{adapter_id}/action"


def make_action_app(handler: PlatformActionHandler, *, adapter_id: str) -> web.Application:
    """造一个只服务 action 端点的 aiohttp 应用。

    单独一个函数（而不是塞进 ``ActionServer``）是为了让测试能直接用
    ``aiohttp.test_utils`` 起它，不必碰端口与生命周期。

    # 多插件进程：``handler`` 可以是「注册表」

    ``adapter_id`` 为空、且 ``handler`` 带 ``handler_for(name)`` 方法时，本函数
    按**路径里的 adapter_id** 选插件。理由：一个适配器进程可能同时挂 QQ 与
    Telegram，它们共用 ``core.jarvis.base_url``（一个端口），只能靠路径区分。
    此时路径 id 是**选路依据**而不是被校验的值。

    单插件模式（``adapter_id`` 非空）保持原语义：路径 id 必须与自身一致，
    不一致就 400 —— 动作只会发给自己的 id，不会跨适配器转发。
    """
    app = web.Application()
    registry = handler if not adapter_id and hasattr(handler, "handler_for") else None

    async def handle_action(request: web.Request) -> web.Response:
        path_id = request.match_info.get("adapter_id", "")

        if registry is not None:
            target = registry.handler_for(path_id)
            if target is None:
                return web.json_response(
                    {
                        "ok": False,
                        "error": (
                            f"没有名为 {path_id!r} 的插件（本进程有: "
                            f"{sorted(registry._handlers)}）"
                            if hasattr(registry, "_handlers")
                            else f"没有名为 {path_id!r} 的插件"
                        ),
                    },
                    status=400,
                )
            return await _dispatch(request, target, path_id)

        if path_id != adapter_id:
            return web.json_response(
                {
                    "ok": False,
                    "error": (
                        f"路径里的适配器 id {path_id!r} 与本进程的 {adapter_id!r} 不一致"
                        f"（动作只会发给自己的 id，不会跨适配器转发）"
                    ),
                },
                status=400,
            )

        return await _dispatch(request, handler, path_id)

    app.router.add_post(ACTION_PATH, handle_action)

    async def handle_health(_request: web.Request) -> web.Response:
        """一个极小的健康检查。执行部用不到它，但运维 curl 一下很有用。"""
        if registry is not None:
            return web.json_response(
                {
                    "ok": True,
                    "multi": True,
                    "plugins": sorted(getattr(registry, "_handlers", {})),
                    "actions": {
                        name: registry.actions_for(name)
                        for name in sorted(getattr(registry, "_handlers", {}))
                    },
                }
            )
        return web.json_response(
            {
                "ok": True,
                "adapter_id": adapter_id,
                "actions": handler.supported_actions(),
            }
        )

    app.router.add_get("/v1/adapter/health", handle_health)
    return app


async def _dispatch(
    request: web.Request, handler: PlatformActionHandler, label: str
) -> web.Response:
    """解析请求体、调 handler、把结果翻译成响应。**所有错误形状都在这里。**"""
    try:
        raw = await request.text()
        payload = json.loads(raw) if raw.strip() else {}
    except (ValueError, TypeError) as exc:
        return web.json_response(
            {"ok": False, "error": f"请求体不是合法 JSON: {exc}"},
            status=400,
        )

    if not isinstance(payload, Mapping):
        return web.json_response(
            {"ok": False, "error": f"请求体必须是 JSON 对象，收到 {type(payload).__name__}"},
            status=400,
        )

    action = payload.get("action")
    if not isinstance(action, str) or not action.strip():
        return web.json_response(
            {"ok": False, "error": "请求体缺少 `action`（必须是非空字符串）"},
            status=400,
        )
    params = payload.get("params") or {}
    if not isinstance(params, Mapping):
        return web.json_response(
            {"ok": False, "error": f"`params` 必须是 JSON 对象，收到 {type(params).__name__}"},
            status=400,
        )

    try:
        result = await handler.call(action.strip(), params)
    except PlatformCapabilityMissing as exc:
        # 200 而不是 4xx：见模块头。
        logger.warning("动作不支持 adapter=%s action=%s: %s", label, action, exc)
        return web.json_response({"ok": False, "error": str(exc)})
    except PlatformActionError as exc:
        logger.warning("动作执行失败 adapter=%s action=%s: %s", label, action, exc)
        return web.json_response({"ok": False, "error": str(exc)})
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 平台实现里的一切异常
        logger.exception("动作执行出现未预期异常 adapter=%s action=%s", label, action)
        return web.json_response(
            {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        )

    logger.info("动作完成 adapter=%s action=%s", label, action)
    return web.json_response({"ok": True, "result": result})


class ActionServer:
    """一个常驻的动作端点。

    # 生命周期

    ``start()`` 起监听，``stop()`` 关。两者都幂等 —— 框架的
    ``stop_all`` 可能因为超时/异常再调一次。

    # 端口 0

    ``port=0`` 表示**不启动**（返回 ``None`` 的地址）。这不是「随机端口」：
    aiohttp 的 0 确实是随机端口，但「随机端口」对执行部毫无用处 —— 它在
    注册时就要报一个确定的 ``base_url``。所以 0 在这里表达「不启用」。
    """

    def __init__(
        self,
        handler: PlatformActionHandler,
        *,
        adapter_id: str,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        self._handler = handler
        self._adapter_id = adapter_id
        self._host = host
        self._port = port
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self.actual_port: int = 0

    @property
    def enabled(self) -> bool:
        return self._port > 0

    async def start(self) -> int:
        """起监听，返回实际端口。``port=0`` 时返回 0 且什么都不做。"""
        if not self.enabled:
            return 0
        if self._runner is not None:
            return self.actual_port

        app = make_action_app(self._handler, adapter_id=self._adapter_id)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self._host, self._port)
        await site.start()
        self._runner = runner
        self._site = site

        # 从 sockets 读实际端口（绑定 0 时由内核分配）。
        sockets = getattr(site._server, "sockets", None) or []  # noqa: SLF001
        self.actual_port = sockets[0].getsockname()[1] if sockets else self._port
        logger.info(
            "动作端点已启动 http://%s:%d%s（adapter_id=%s，动作 %d 个）",
            self._host,
            self.actual_port,
            ACTION_PATH.format(adapter_id=self._adapter_id),
            self._adapter_id,
            len(self._handler.supported_actions()),
        )
        return self.actual_port

    async def stop(self) -> None:
        if self._runner is None:
            return
        runner, self._runner = self._runner, None
        self._site = None
        # `actual_port` 必须清零：留着它会让 `base_url` 在服务已经关掉之后
        # 仍然给出一个可连接地址，而注册器下一次心跳就会把它报上去 ——
        # 症状是「界面显示在线、动作全部连不上」。
        self.actual_port = 0
        try:
            await runner.cleanup()
        except Exception:  # pragma: no cover - 关闭期的噪音
            logger.exception("关闭动作端点时异常（已忽略）")
        logger.info("动作端点已关闭")

    @property
    def base_url(self) -> str:
        """执行部该用的 ``base_url``。未启动时是空串。"""
        if not self.actual_port:
            return ""
        return f"http://{self._host}:{self.actual_port}"

    def describe(self) -> str:
        if not self.enabled:
            return "动作端点未启用（[core.actions] port = 0）"
        if not self.actual_port:
            return "动作端点已配置但未启动"
        return f"动作端点 {self.base_url}，{len(self._handler.supported_actions())} 个动作"

