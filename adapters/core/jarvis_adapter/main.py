"""CLI 入口。

用法::

    python -m jarvis_adapter.main --config config.toml    # 正常启动
    python -m jarvis_adapter.main --list-plugins          # 只列插件，不启动
    python -m jarvis_adapter.main --check-config          # 校验配置后退出

启动流程（设计文档第六节）::

    读配置 → 发现插件 → 打印清单 → 校验每个 enabled 插件 → 逐个 start()
    → 等 SIGTERM/SIGINT → stop_all()

为什么用 ``signal.add_signal_handler`` 而不是 ``KeyboardInterrupt``
------------------------------------------------------------------
``KeyboardInterrupt`` 只会落在主线程的 ``await`` 上；如果主线程阻塞在
``Event.wait()`` 里，Ctrl+C 能起来但不一定会走到 ``finally`` 的收尾。
显式装 SIGINT/SIGTERM handler 把「收到信号」变成「设置事件」，收尾路径
就只有一条，可测、可预测。

Windows 上 ``add_signal_handler`` 不支持（``NotImplementedError``），
所以留了一条 ``KeyboardInterrupt`` 兜底——WSL/Linux 是主战场，
但开发机上也得能 Ctrl+C。

日志
----
同时输出 stdout 与文件。格式带**插件名**：``2026-12-05 10:00:00 [INFO] [qq] 消息``。
插件名靠 ``PrefixedLogger`` 把 ``[name]`` 拼进消息前缀实现，格式串保持通用。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
from pathlib import Path
from typing import Any, Sequence

from .brain import BrainClient, client_from_connection
from .config import AppConfig, load_config, resolve_plugin_dirs
from .errors import AdapterError, BrainError, ConfigError
from .manager import PluginInfo, PluginManager
from .media import MediaProcessor
from .message import IncomingMessage
from .pipeline import PipelineBinder
from .plugin import AdapterPlugin
from .registrar import AdapterRegistrar
from .action_server import ActionServer
from .actions import PlatformActionHandler

logger = logging.getLogger("jarvis_adapter")

#: 日志格式。``[INFO]`` 与 ``[插件名]`` 分两个方括号，grep 时好切。
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"


# --------------------------------------------------------------------------- #
# 日志
# --------------------------------------------------------------------------- #


def setup_logging(level: str = "INFO", file: str = "") -> None:
    """配置根 logger：stdout + 可选文件。

    重复调用是安全的（先清 handler）：这样测试里反复 setup 不会叠加输出，
    ``--check-config`` 也能独立跑。
    """
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    for handler in list(root.handlers):
        root.removeHandler(handler)
        # 已关闭的 handler 再 close 会抛，且这里没有可补救的动作——
        # 用 suppress 把意图写清楚（不是「忘了处理」）。
        with contextlib.suppress(Exception):
            handler.close()

    formatter = logging.Formatter(LOG_FORMAT, datefmt=LOG_DATEFMT)

    stream = logging.StreamHandler(stream=sys.stdout)
    stream.setFormatter(formatter)
    root.addHandler(stream)

    if file:
        path = Path(file)
        if path.parent and not path.parent.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(path, encoding="utf-8")
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)


# --------------------------------------------------------------------------- #
# 插件筛选
# --------------------------------------------------------------------------- #


def select_enabled(
    cfg: AppConfig, infos: Sequence[PluginInfo]
) -> list[tuple[PluginInfo, dict[str, Any]]]:
    """挑出「配了且 enabled = true」的插件。

    为什么「没配 = 不启用」：装了一堆插件包但只想跑其中一个时，不该要求
    用户给每个不用的插件写 ``enabled = false``。启用要显式。

    配置了但没装的插件单独告警（见 :func:`report_orphan_configs`）：
    那通常是拼错了名字，静默忽略会让人以为插件在工作。
    """
    chosen: list[tuple[PluginInfo, dict[str, Any]]] = []
    for info in infos:
        section = cfg.adapter_config(info.name)
        if section is None:
            continue
        if not cfg.is_enabled(info.name):
            logger.info("插件 %s 已发现但未启用（enabled=false 或未配）", info.name)
            continue
        chosen.append((info, section))
    return chosen


def report_orphan_configs(cfg: AppConfig, infos: Sequence[PluginInfo]) -> None:
    """配置里有 ``[adapters.X]`` 但 X 没被发现 → 告警。

    这条日志很值钱：``[adapters.telegrm]`` 这种拼写错误的现象是
    「插件明明装了却一句话都没接」，没这条日志要查很久。
    """
    known = {i.name for i in infos}
    for name in sorted(cfg.adapters):
        if name not in known:
            logger.warning(
                "配置里有 [adapters.%s] 但没有发现同名插件（拼写错误？已发现: %s）",
                name,
                sorted(known) or "无",
            )


# --------------------------------------------------------------------------- #
# 打印
# --------------------------------------------------------------------------- #


def print_plugin_table(infos: Sequence[PluginInfo], cfg: AppConfig | None = None) -> None:
    """把发现的插件打成一张对齐的表。"""
    if not infos:
        print("（没有发现任何插件）")
        return

    name_w = max(len(i.name) for i in infos)
    ver_w = max(len(i.version) for i in infos)
    src_w = max(len(i.source) for i in infos)
    header = f"{'插件':<{name_w}}  {'版本':<{ver_w}}  {'来源':<{src_w}}  说明"
    print(header)
    print("-" * len(header))
    for info in infos:
        enabled = ""
        if cfg is not None:
            enabled = " [已启用]" if cfg.is_enabled(info.name) else " [未启用]"
        print(
            f"{info.name:<{name_w}}  {info.version:<{ver_w}}  "
            f"{info.source:<{src_w}}  {info.description or '-'}{enabled}"
        )


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #


async def _run(
    cfg: AppConfig,
    manager: PluginManager,
    enabled: Sequence[tuple[PluginInfo, dict[str, Any]]],
    brain: BrainClient,
    stop_event: asyncio.Event,
) -> None:
    """装配插件 + 管线，启动，然后等信号。"""
    # 媒体加工器是**全局一份**：转写配置（语言、超时、大小上限）属于框架，
    # 不属于某个插件。所有插件共用它，MediaStats 才是「整个进程的语音量」。
    media = MediaProcessor(
        brain,
        enabled=cfg.core.audio.stt_enabled,
        max_audio_bytes=cfg.core.audio.max_audio_bytes,
        timeout_seconds=cfg.core.audio.stt_timeout_seconds,
        language=cfg.core.audio.stt_language or None,
    )
    binder = PipelineBinder(
        brain,
        cfg.core.behavior,
        media_processor=media,
        tts_voice=cfg.core.audio.tts_voice,
        tts_timeout_seconds=cfg.core.audio.tts_timeout_seconds,
    )
    logger.info(
        "语音能力: voice_reply=%s %s",
        cfg.core.behavior.voice_reply,
        cfg.core.audio.describe(),
    )

    # 先把「发现 → 配置校验 → 实例化」全跑完再统一 start()。
    # 好处：配置写错时一个插件都没起来，不会出现「一半在跑一半在报错」。
    loaded: list[tuple[PluginInfo, AdapterPlugin]] = []
    for info, section in enabled:
        plugin_config = {k: v for k, v in section.items() if k != "enabled"}
        try:
            plugin = manager.load(info.name, plugin_config)
        except ConfigError as exc:
            logger.error("插件 %s 配置校验失败，跳过: %s", info.name, exc)
            continue
        except Exception as exc:
            logger.exception("插件 %s 实例化失败，跳过: %s", info.name, exc)
            continue

        # 绑定管线：插件的 emit 最终会调到这里。
        pipeline = binder.for_plugin(plugin, plugin_config)
        _rebind_emit(plugin, manager, pipeline)
        loaded.append((info, plugin))

    if not loaded:
        logger.error("没有可启动的插件，退出")
        return

    logger.info("准备启动 %d 个插件: %s", len(loaded), [i.name for i, _ in loaded])
    await manager.start_all()

    if not manager.started_names:
        logger.error("所有插件都启动失败，退出")
        return

    # ---- 平台动作端点：插件能不能「真的发消息」全看这一步 ----
    #
    # 顺序在这里是语义：动作端点必须在 registrar.start() **之前**起来。
    # 注册请求里带着「本适配器支持哪些动作」，而那份清单来自 handler ——
    # 端点没起就没有 handler，注册就会报空数组，执行部于是永不选中本进程。
    #
    # 反过来的症状是本项目里最贵的一个坑：注册显示在线、心跳健康、插件调用
    # `message.send_text` 一直等到 30 秒超时，报「没有在线适配器支持该动作」。
    actions_cfg = cfg.core.actions
    action_registry = ActionRegistry(port=actions_cfg.port, host=actions_cfg.host)
    started = [p for name, p in manager.loaded().items() if name in manager.started_names]
    for plugin in started:
        action_registry.register(plugin)
    await action_registry.start()
    logger.info("平台动作: %s", action_registry.describe())

    # 向 Nexus 报到 + 维持心跳。**放在 start_all 之后**：
    #
    # 1. 只有真的起来了的插件才该报「在线」—— 早于 start_all 注册，
    #    会把「配置写错、起不来」的插件也报上去，界面上就是假的绿灯。
    # 2. 注册失败不能让适配器起不来（模块头那条硬约束）：这里只 await
    #    一次 `start()`，它内部把一切异常都收成了 warn。
    #
    # 用 `manager.loaded()` 的实例而不是 `loaded` 里的元组：前者只含
    # 真正 start 成功的那些（框架内部按 started 记账）。
    #
    # `actions=` 必须传：执行部按它决定「这个适配器能不能做某个动作」。
    # 不传 = 空数组 = 老适配器语义 = 永不选中。
    registrar = AdapterRegistrar(
        brain,
        active_sessions=_total_active_sessions(binder),
        actions=action_registry.actions_for if action_registry.enabled else None,
    )
    await registrar.start(started)

    logger.info("已就绪，等待 SIGTERM/SIGINT（已启动: %s）", manager.started_names)
    await stop_event.wait()

    logger.info("收到停止信号，开始收尾")
    # 先下线再停插件：反过来的话，插件已经不再处理消息、注册表却还显示
    # 在线一小会儿 —— 那一小会儿正是「发消息没人回」的窗口。
    await registrar.stop()
    await action_registry.stop()
    await manager.stop_all()


def _total_active_sessions(binder: PipelineBinder) -> int:
    """所有插件当前会话数之和。

    # 为什么从 binder 读而不是数消息

    ``Pipeline.active_sessions`` 是「这把锁现在被几个 session 持有」——
    它精确表达了「同时在处理几条对话」，而数消息只能得到「历史来过多少」。
    后者会让界面显示一个只增不减的数字，比不显示更误导。

    # 为什么是求和而不是取最大

    一个适配器进程可能同时挂着 QQ 群和私聊。界面问的是「这个进程现在忙不忙」，
    那应该是总和。取最大会漏掉「两个频道各跑一条」这种真实负载。
    """
    total = 0
    for pipeline in binder.pipelines():
        total += pipeline.active_sessions
    return total


def _rebind_emit(plugin: AdapterPlugin, manager: PluginManager, pipeline: Any) -> None:
    """把插件的 ``ctx.emit`` 从「管理器兜底」换成「真正的管线」。

    为什么要换：``manager.load()`` 时还不知道这个插件该走哪条管线
    （管线要 brain + 插件实例，插件实例刚创建）。这里在两者都就绪后重绑。

    为什么改 ``ctx.emit`` 而不是插件上的方法：``AdapterPlugin.emit`` 是
    ``await self.ctx.emit(msg)``，改上下文就够了，插件代码一行不用动。
    """
    ctx = plugin.ctx

    async def _emit(msg: IncomingMessage) -> None:
        await pipeline.handle(msg)

    _emit.__name__ = f"emit_{plugin.name}_pipeline"
    ctx.emit = _emit


# --------------------------------------------------------------------------- #
# 平台动作端点
# --------------------------------------------------------------------------- #


class ActionRegistry:
    """``插件名 -> PlatformActionHandler``，并负责「本进程对外声称支持哪些动作」。

    # 为什么需要一个注册表而不是「一个 handler 对全部插件」

    ``PlatformActionHandler`` 绑定**一个** ``AdapterPlugin``（它要调该平台的
    ``send``）。一个进程可能同时挂 QQ 与 Telegram，动作必须落到正确的那个。
    ``action_server.ACTION_PATH`` 已经把 ``{adapter_id}`` 放在路径里，所以
    「一个进程一个端口、按路径分发」是天然的形状 —— 本类就是那张表。

    # ``actions`` 回调为什么按插件名查

    ``AdapterRegistrar`` 的 ``actions`` 参数签名是 ``(plugin_name) -> list[str]``。
    它只该拿到「这个插件真的能执行的动作」，不该复制 ``actions.py`` 的推导逻辑
    （哪些是框架派生、哪些是平台额外提供，只有 ``PlatformActionHandler`` 知道）。
    """

    def __init__(self, *, port: int = 0, host: str = "127.0.0.1") -> None:
        self._handlers: dict[str, PlatformActionHandler] = {}
        self._host = host
        self._port = port
        self._server: ActionServer | None = None

    def register(self, plugin: AdapterPlugin) -> PlatformActionHandler:
        """给一个插件建 handler 并记账。重复注册覆盖（热重载）。"""
        handler = PlatformActionHandler(plugin)
        self._handlers[plugin.name] = handler
        return handler

    def actions_for(self, plugin_name: str) -> list[str]:
        """某个插件支持的动作名。没有该插件 = 空（执行部永不选中）。"""
        handler = self._handlers.get(plugin_name)
        return handler.supported_actions() if handler is not None else []

    def handler_for(self, plugin_name: str) -> PlatformActionHandler | None:
        return self._handlers.get(plugin_name)

    @property
    def enabled(self) -> bool:
        return self._port > 0

    async def start(self) -> int:
        """起动作端点。``port=0`` 时什么都不做并返回 0。"""
        if not self.enabled:
            logger.info("动作端点未启用（core.actions.port = 0），插件将无法调用平台动作")
            return 0
        if not self._handlers:
            logger.warning("动作端点已配置但没有任何插件，跳过启动")
            return 0
        self._server = ActionServer(
            self, adapter_id="", host=self._host, port=self._port
        )
        port = await self._server.start()
        if port:
            logger.info(
                "动作端点已启动 %s，%d 个插件可被调用",
                self._server.base_url,
                len(self._handlers),
            )
        return port

    async def stop(self) -> None:
        if self._server is not None:
            server, self._server = self._server, None
            await server.stop()

    @property
    def base_url(self) -> str:
        return self._server.base_url if self._server is not None else ""

    def describe(self) -> str:
        if not self.enabled:
            return "动作端点未启用（core.actions.port = 0）"
        if self._server is None:
            return "动作端点已配置但未启动"
        return (
            f"动作端点 {self._server.base_url}，"
            f"{len(self._handlers)} 个插件 / "
            f"{sum(len(h.supported_actions()) for h in self._handlers.values())} 项动作"
        )


async def async_main(args: argparse.Namespace) -> int:
    """异步主流程。返回值即进程退出码。"""
    try:
        cfg = load_config(args.config)
    except ValueError as exc:
        # 配置写错：这是人手工改的东西，直接告诉他哪错了，不要堆栈。
        print(f"配置错误: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # pragma: no cover - 兜底
        print(f"读配置失败: {exc}", file=sys.stderr)
        return 2

    setup_logging(cfg.core.logging.level, cfg.core.logging.file)
    logger.info("配置已加载: %s", cfg.describe())

    plugin_dirs = resolve_plugin_dirs(cfg)
    manager = PluginManager(plugin_dirs=plugin_dirs)
    infos = manager.discover()

    if args.list_plugins:
        print_plugin_table(infos, cfg)
        return 0

    print_plugin_table(infos, cfg)
    report_orphan_configs(cfg, infos)

    enabled = select_enabled(cfg, infos)

    if args.check_config:
        # 只校验不启动：把每个 enabled 插件的配置都过一遍 schema。
        problems = 0
        for info, section in enabled:
            plugin_config = {k: v for k, v in section.items() if k != "enabled"}
            try:
                manager.load(info.name, plugin_config)
            except ConfigError as exc:
                print(f"[配置错误] {info.name}: {exc}", file=sys.stderr)
                problems += 1
            except Exception as exc:
                print(f"[加载失败] {info.name}: {exc}", file=sys.stderr)
                problems += 1
        if not enabled:
            # 与真实启动路径保持一致：0 个启用 = 这份配置跑不起来，
            # 在 CI 里应该是一条红灯而不是绿灯。
            print(
                "没有启用的插件（检查 [adapters.X] 的 enabled）。"
                "这份配置启动后不会接入任何平台。",
                file=sys.stderr,
            )
            return 2
        if problems:
            print(f"配置校验未通过：{problems} 个插件有问题", file=sys.stderr)
            return 2
        print(f"配置校验通过：{len(enabled)} 个插件已启用")
        return 0

    if not enabled:
        logger.error(
            "没有启用的插件。请在配置里对某个插件写 [adapters.<name>] enabled = true"
        )
        return 2

    brain = client_from_connection(
        cfg.core.jarvis.connection(),
        timeout_seconds=cfg.core.jarvis.timeout_seconds,
        max_retries=cfg.core.jarvis.max_retries,
        connect_timeout_seconds=cfg.core.jarvis.connect_timeout_seconds,
    )
    logger.info("大脑连法: %s", cfg.core.jarvis.describe_connection())
    stop_event = asyncio.Event()
    _install_signal_handlers(stop_event)

    try:
        health = await brain.health()
        logger.info("Jarvis 探活: %s", health.describe())
    except BrainError as exc:
        # 探活失败不阻止启动：Jarvis 可能比适配器晚起来，插件连上之后
        # 第一条消息会自然重试（见 BrainClient 的重试策略）。
        logger.warning("Jarvis 探活失败（继续启动，首条消息会再试）: %s", exc)

    try:
        await _run(cfg, manager, enabled, brain, stop_event)
    except AdapterError as exc:
        logger.error("框架错误: %s", exc)
        return 1
    finally:
        await brain.aclose()
    return 0


def _install_signal_handlers(stop_event: asyncio.Event) -> None:
    """把 SIGINT/SIGTERM 变成 ``stop_event.set()``。"""
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            # Windows / 非主线程：退回默认行为，靠 KeyboardInterrupt 兜底。
            # 这不是「不支持优雅退出」，只是那条路走不到这里。
            logger.debug("无法为 %s 安装信号处理器，依赖 KeyboardInterrupt", sig)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jarvis_adapter",
        description="Jarvis 适配器框架：收消息 → 问 Jarvis → 发回复",
    )
    parser.add_argument(
        "--config",
        type=str,
        default=None,
        help="配置文件路径（TOML）。不传则用默认值 + 环境变量。",
    )
    parser.add_argument(
        "--list-plugins",
        action="store_true",
        help="只列出发现的插件，不启动。",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="校验配置（发现 + schema 校验）后退出。",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """同步入口（供 ``[project.scripts]`` 与控制台使用）。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return asyncio.run(async_main(args))
    except KeyboardInterrupt:
        # 没安装信号处理器时的兜底（Windows）。
        print("", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


__all__ = [
    "LOG_DATEFMT",
    "LOG_FORMAT",
    "async_main",
    "build_parser",
    "main",
    "print_plugin_table",
    "report_orphan_configs",
    "select_enabled",
    "setup_logging",
]
