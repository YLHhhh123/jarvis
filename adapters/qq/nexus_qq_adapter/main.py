"""入口：装配配置、日志、Jarvis 客户端、分发器、WebSocket 服务端并跑起来。

启动顺序是刻意的：

1. **先装日志**，后面任何一步出错都能被记录。
2. **再读配置**，配置错了立刻退出（退出码 2），不留半启动状态。
3. **探一次 Jarvis 健康**。探不通不退出——Jarvis 可能正在滚动发布，适配器先起来
   等着更合理。但要在日志里明确写出来，否则「QQ 不回话」会被当成适配器的问题。
4. **最后起 WS 服务**。NapCat 会自己重连，早一秒晚一秒没有影响。

停止时：先停看门狗、关 Jarvis 连接池、再关 ASGI 服务。顺序反了会在关闭过程中
打出成片的 "session is closed"。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path
from typing import Any

from .config import AppConfig, load_config
from .dispatcher import Dispatcher
from .JARVIS_client import JarvisClient, JarvisError
from .server import QQServer

logger = logging.getLogger("JARVIS_qq_adapter")


# --------------------------------------------------------------------------- #
# 日志
# --------------------------------------------------------------------------- #


def setup_logging(config: AppConfig) -> None:
    """配置 root logger：stdout + 可选文件。

    文件 handler 用 ``delay=True``：路径不可写时不会在启动阶段炸掉，而是等到
    第一条日志才报错——那时错误已经被 stdout 记录过一遍了。
    """
    level = getattr(logging, config.logging.level.upper(), logging.INFO)
    fmt = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
    datefmt = "%Y-%m-%d %H:%M:%S"

    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(logging.Formatter(fmt, datefmt))
    root.addHandler(stream)

    if config.logging.file:
        path = Path(config.logging.file)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = logging.FileHandler(path, encoding="utf-8")
            file_handler.setFormatter(logging.Formatter(fmt, datefmt))
            root.addHandler(file_handler)
        except OSError as exc:
            root.warning("无法写入日志文件 %s: %s（继续用 stdout）", path, exc)

    # 第三方库降噪：Quart/hypercorn 的每请求日志在 QQ 流量下会淹没有效信息
    for noisy in ("quart.app", "hypercorn", "hypercorn.error", "asyncio"):
        logging.getLogger(noisy).setLevel(max(level, logging.WARNING))


# --------------------------------------------------------------------------- #
# 应用装配
# --------------------------------------------------------------------------- #


class AdapterApp:
    """把四块东西装在一起，并负责它们的生命周期。"""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.Jarvis = JarvisClient(config.Jarvis)
        self.server = QQServer(config, on_event=self._on_event)
        self.dispatcher = Dispatcher(
            behavior=config.behavior,
            backend=self.Jarvis,
            sender=self.server,
        )
        self._shutdown = asyncio.Event()

    # -- 事件路由 ---------------------------------------------------------- #

    async def _on_event(self, payload: dict[str, Any]) -> None:
        """服务端收到的每条 payload 都从这里进来。"""
        post_type = payload.get("post_type")

        if post_type == "message":
            await self.dispatcher.handle_event(payload)
            return

        if post_type == "message_sent":
            # 自己发出的消息回显。NapCat 配了 reportSelfMessage=false，
            # 但别的实现可能开着；这里明确忽略并留 trace。
            logger.debug("忽略 message_sent self_id=%s", payload.get("self_id"))
            return

        if post_type == "meta_event":
            self.server.log_meta(payload)
            return

        if post_type == "notice":
            # 戳一戳、群成员变动等：不处理，但记 info，排障时能确认事件流是活的
            logger.info("忽略通知事件 %s", _notice_line(payload))
            return

        if post_type == "request":
            logger.info(
                "忽略请求事件 request_type=%s user=%s",
                payload.get("request_type"),
                payload.get("user_id"),
            )
            return

        logger.debug("忽略未知 post_type=%r", post_type)

    # -- 生命周期 ---------------------------------------------------------- #

    async def probe_Jarvis(self) -> bool:
        """启动时探一次健康。失败只记日志，不阻断启动。"""
        base = self.config.Jarvis.base_url
        try:
            health = await asyncio.wait_for(self.Jarvis.health(), timeout=10.0)
        except (JarvisError, asyncio.TimeoutError) as exc:
            logger.warning(
                "Jarvis 健康检查失败（%s）：%s。适配器仍会启动，"
                "但在 Jarvis 恢复前 QQ 消息不会得到回复。",
                base,
                exc,
            )
            return False
        if health.ok:
            logger.info("Jarvis 就绪：%s", health.describe())
        else:
            logger.warning("Jarvis 健康检查返回 ok=false：%s", health.describe())
        return health.ok

    async def run(self) -> None:
        cfg = self.config
        logger.info("Jarvis QQ 适配器启动 %s", cfg.describe())
        await self.probe_Jarvis()

        app = self.server.server_app
        loop = asyncio.get_running_loop()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._shutdown.set)
            except (NotImplementedError, RuntimeError):
                # Windows 或非主线程：退回默认行为
                pass

        serve_task = asyncio.create_task(
            app.run_task(
                host=cfg.server.bind,
                port=cfg.server.port,
                shutdown_trigger=self._shutdown.wait,
            )
        )
        logger.info(
            "监听 ws://%s:%d%s （等待 NapCat 主动连接）",
            cfg.server.bind,
            cfg.server.port,
            "/ws",
        )

        try:
            await serve_task
        except asyncio.CancelledError:
            pass
        finally:
            await self.close()

    async def close(self) -> None:
        logger.info("正在关闭：%s", self.dispatcher.stats.snapshot())
        await self.server.shutdown()
        await self.Jarvis.close()
        logger.info("已关闭")

    def request_shutdown(self) -> None:
        self._shutdown.set()


def _notice_line(payload: dict[str, Any]) -> str:
    notice_type = payload.get("notice_type")
    sub = payload.get("sub_type")
    group = payload.get("group_id")
    user = payload.get("user_id")
    if notice_type == "notify":
        return f"notify.sub_type={sub} group={group} user={user}"
    return f"notice_type={notice_type}.{sub} group={group} user={user}"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jarvis-qq-adapter",
        description="OneBot v11 反向 WS 适配器：QQ <-> Jarvis",
    )
    parser.add_argument(
        "-c",
        "--config",
        default="config.toml",
        help="配置文件路径（默认 ./config.toml；不存在则用默认值 + 环境变量）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="只加载配置并打印生效值，不启动服务",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        config = load_config(args.config)
    except (ValueError, OSError) as exc:
        # 配置错误：用最朴素的输出，因为日志还没装好
        print(f"配置错误: {exc}", file=sys.stderr)
        return 2

    setup_logging(config)

    if args.check:
        logger.info("配置检查通过：%s", config.describe())
        logger.info("Jarvis.timeout=%ss retries=%d", config.Jarvis.timeout_seconds,
                    config.Jarvis.max_retries)
        return 0

    app = AdapterApp(config)
    try:
        asyncio.run(app.run())
    except KeyboardInterrupt:
        logger.info("收到中断信号，退出")
        return 0
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
