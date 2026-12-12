"""多数据源灾害预警（由 `astrbot_plugin_disaster_warning` v4.x 移植）。

# 原插件解决什么问题

订阅 18 条数据通道（中国地震台网/预警网、台湾气象署、日本气象厅、USGS、
Global Quake、中国气象局、海啸预警中心），把地震/海啸/气象预警按统一格式
推到 QQ 群。五件事：

1. **接** —— 3 个 WebSocket 提供方家族（`fan_studio` / `p2p` / `wolfx`）+
   `global_quake` 的 protobuf 流；
2. **解** —— 15 个解析器把各家载荷转成统一领域事件；
3. **去重** —— 指纹 + 报次 + 时间窗口，避免一条地震推 4 遍（4 个源都在报）；
4. **融合** —— 同一地震的多源合并（主源优先，次源补空）；
5. **格式化 + 推送** —— 6 个展示器按 `text_presenter_key` 分派。

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
| --- | --- |
| 插件是 `Star` 子类，有 `initialize()` 可以起后台任务 | 6 个模块的 WebSocket 长连接管理（重连、pong 超时、多路复用路由） |
| `AstrBotConfig` 有 32KB 的 `_conf_schema.json` | 19 个源的开关 + 各源自己的配置，嵌套五层 |
| `event.call_action` 直接发群 | 推送层（`push_execution_service` 19KB）直接调平台 |
| 有 `WebUI` | `admin/` 目录 100KB+ 的配置面板 |
| 有 `plugin_logger` 与事件关联日志 | 日志里到处 `is_event_linked=True` |
| 依赖 protobuf / browser | `websocket_message_pb2`、`browser_manager`（33KB，为地图渲染） |

# Jarvis 里换成什么

| 原实现 | 这里 | 说明 |
| --- | --- | --- |
| WebSocket 长连接（6 模块） | **HTTP 轮询** `dw_polling.Poller` | 8/18 源有公开 HTTP 端点 |
| `SourceEntry` 40 字段 | `dw_sources.SourceEntry`（只留解析用字段） | WS 路由字段整块删掉 |
| `BaseParser` + 15 个子类 | `dw_parsers.py` 15 个**纯函数** | 无 `self`，可离线测 |
| `EventEnvelope` + `EventIdentity` | `dw_events.AlarmEvent` 一个类 | 三种灾种共用，用 `event_type` 分支 |
| `EventDeduplicationService` | `dw_events.Deduplicator` | **判定链逐条对齐**（含 USGS 状态升级） |
| `cenc_fusion_service`（11KB） | `dw_events.merge_same_quake` | 简化版：主源优先、次源补空 |
| 6 个展示器 | `dw_format.py` 一个分支函数 | 三块常量（烈度 emoji/深度/坐标）逐条照抄 |
| 后台定时推送 | `poll_once()` + `@tool` | 需内核 cron 定期调用 |

# 状态

**complete**（解析 15 个 / 去重 / 融合 / 格式化 / 轮询 8 个 HTTP 源）
**partial**（10 个 WS-only 源取不到数、图片/地图渲染、WebUI —— 见 README 三层表）

`poll_once()` 对 WS-only 源**如实列进 `ws_only`**，不静默跳过：
「这次为什么没收到日本 EEW」要能一眼答出来。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

import plugin_api  # noqa: E402
import platform_api  # noqa: E402
from plugin_api import plugin, tool  # noqa: E402

import dw_events as ev  # noqa: E402
import dw_format  # noqa: E402
import dw_parsers  # noqa: E402
import dw_polling  # noqa: E402
import dw_sources as src  # noqa: E402

PLUGIN_ID = "disaster_warning"
VERSION = "4.0.0"
PLUGIN_DIR = _PLUGIN_DIR

#: 这个插件要用的平台动作
REQUIRED_ACTIONS: tuple[str, ...] = ("message.send_text",)
#: 明确缺的动作（**不在** ``platform_api.CATALOG`` 里）。
#:
#: 现在为空：``message.send_image`` 与 ``message.send_file`` 都已由宿主补上。
#: 但本插件**不产图也不产文件**（渲染器在第三层放弃），所以它们不在
#: ``REQUIRED_ACTIONS`` 里 —— 只有真用到才该声明。
MISSING_ACTIONS: tuple[str, ...] = ()

#: 配置缺省值
DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "timeout": 15.0,
    "max_attempts": 2,
    # 去重
    "dedup_window_minutes": 1.0,
    "location_tolerance_km": 20.0,
    "magnitude_tolerance": 0.5,
    # 融合
    "enable_fusion": True,
    # 每次 poll 最多返回几条（防一次拉回 50 条历史刷屏）
    "max_events": 20,
    # 心跳过滤（原 `_is_heartbeat_message` 的节流窗口）
    "heartbeat_throttle_seconds": 30.0,
    # 订阅的源 id，逗号分隔。空 = 全部
    "sources": "",
    # 推送目标（给了 chat_id 时 poll 后自动发）
    "push_chat_id": "",
    "push_enabled": False,
    # 原插件「只推预警不推测定」的开关（default 推全部）
    "warning_only": False,
}


def _coerce(template: Any, raw: Any) -> Any:
    if isinstance(template, bool):
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)):
            return bool(raw)
        if isinstance(raw, str):
            return raw.strip().lower() in {"1", "true", "yes", "on"}
        return template
    if isinstance(template, int) and not isinstance(template, bool):
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            return template
    if isinstance(template, float):
        try:
            return float(str(raw).strip())
        except (TypeError, ValueError):
            return template
    if isinstance(template, str):
        return "" if raw is None else str(raw)
    return raw if raw is not None else template


def load_config(table: Mapping[str, Any] | None) -> dict[str, Any]:
    source = dict(table or {})
    config: dict[str, Any] = {}
    for key, template in DEFAULTS.items():
        config[key] = _coerce(template, source.get(key, template))
    # 源开关：`source_<id> = false` 单独关掉某个源
    for key, value in source.items():
        if isinstance(key, str) and key.startswith("source_"):
            config[key] = _coerce(True, value)
    return config


def parse_source_list(raw: str) -> list[str] | None:
    """``"cea_wolfx, jma_p2p"`` → ``["cea_wolfx", "jma_p2p"]``；空串 → ``None``（全开）。"""
    text = (raw or "").strip()
    if not text:
        return None
    return [part.strip() for part in text.split(",") if part.strip()]


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="多数据源灾害预警：地震/海啸/气象（中国地震台网·气象局·台湾气象署·日本气象厅·USGS·Global Quake）",
    capabilities=("tools",),
)
class DisasterWarningPlugin:
    """灾害预警插件。

    **没有钩子**：原插件是后台定时推送（`initialize()` 里起 WS + 定时任务），
    不是「每轮对话跑一次」。Jarvis 侧用 `poll_once()` 暴露给外部调度。
    """

    def __init__(
        self,
        config: Mapping[str, Any] | None = None,
        *,
        poller: dw_polling.Poller | None = None,
        clock: Any = None,
    ) -> None:
        self.config = load_config(config)
        enabled = parse_source_list(self.config["sources"]) if self.config["sources"] else None
        # 单源开关：`source_<id> = false`
        disabled = {
            key[len("source_") :]
            for key in self.config
            if key.startswith("source_") and not self.config[key]
        }
        if enabled is not None:
            enabled = [item for item in enabled if item not in disabled]
        elif disabled:
            enabled = [
                entry.source_id
                for entry in src.SOURCE_CATALOG.values()
                if entry.source_id not in disabled
            ]
        self.poller = poller or dw_polling.Poller(
            timeout=self.config["timeout"],
            max_attempts=self.config["max_attempts"],
        )
        # 源的启用范围**始终**按配置覆盖（包括外部注入了 poller 的情况）——
        # 否则「配置里只开了 1 个源」在测试/生产两条路径上行为不同，那不是配置。
        if enabled is not None:
            self.poller.enabled = set(enabled)

        self.dedup = ev.Deduplicator(
            ev.DedupConfig(
                time_window_minutes=self.config["dedup_window_minutes"],
                location_tolerance_km=self.config["location_tolerance_km"],
                magnitude_tolerance=self.config["magnitude_tolerance"],
            )
        )
        self.heartbeat = dw_parsers.HeartbeatFilter(self.config["heartbeat_throttle_seconds"])
        #: 上次 poll 的时间（诊断）
        self.last_poll_at: str = ""
        #: 最近一次 poll 的结果摘要
        self.last_result: dict[str, Any] = {}

    # -- 核心 ------------------------------------------------------------

    def _parse(self, source_id: str, payload: Any) -> ev.AlarmEvent | None:
        return dw_parsers.parse_for_source(source_id, payload, heartbeat=self.heartbeat)

    def poll_once(self, *, with_text: bool = True) -> dict[str, Any]:
        """轮询全部启用的 HTTP 源 → 解析 → 去重 → 融合 → 格式化。

        这是**给外部调度用的同步入口**。返回值里的 `text` 可以直接发。
        """
        if not self.config["enabled"]:
            return {"ok": False, "error_kind": "plugin_disabled", "message": "插件总开关关着"}

        results = self.poller.poll_all(self._parse)
        raw_events: list[ev.AlarmEvent] = []
        for result in results:
            raw_events.extend(result.events)

        # 只推预警
        if self.config["warning_only"]:
            kept = [event for event in raw_events if event.event_type == ev.TYPE_EARTHQUAKE_WARNING]
            dropped = len(raw_events) - len(kept)
            raw_events = kept
        else:
            dropped = 0

        # 去重（判定链在 Deduplicator 里）
        passed: list[ev.AlarmEvent] = []
        reasons: list[dict[str, str]] = []
        for event in raw_events:
            allow, reason = self.dedup.should_push(event)
            reasons.append({"source_id": event.source_id, "event_id": event.event_id, "reason": reason})
            if allow:
                passed.append(event)

        # 融合
        if self.config["enable_fusion"]:
            merged = ev.merge_same_quake(passed)
        else:
            merged = passed

        # 上限
        limit = int(self.config["max_events"])
        truncated = 0
        if limit > 0 and len(merged) > limit:
            truncated = len(merged) - limit
            merged = merged[:limit]

        ws_only = [entry.source_id for entry in self.poller.skipped_ws_only()]
        failed = [result.to_dict() for result in results if not result.ok]

        from datetime import datetime, timezone

        self.last_poll_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        payload: dict[str, Any] = {
            "ok": True,
            "polled_at": self.last_poll_at,
            "sources_polled": len(results),
            "sources_failed": len(failed),
            "raw_events": len(raw_events) + dropped,
            "after_dedup": len(passed),
            "after_fusion": len(merged),
            "truncated": truncated,
            "events": [event.to_dict() for event in merged],
            "failures": failed,
            "ws_only": ws_only,
            "dedup": self.dedup.stats(),
        }
        if self.config["warning_only"]:
            payload["dropped_non_warning"] = dropped
        if with_text:
            header = f"📡 灾害预警轮询（{self.last_poll_at}）" if merged else ""
            payload["text"] = dw_format.format_batch(merged, header=header)
        self.last_result = {
            key: payload[key]
            for key in ("polled_at", "sources_polled", "sources_failed", "after_fusion")
        }
        return payload

    # -- 工具：核心 ------------------------------------------------------

    @tool(
        "disaster_poll",
        "轮询全部灾害数据源（地震/海啸/气象），返回去重融合后的新预警。"
        "需要外部调度（内核 cron）定期调用；手动触发也用它。",
        {
            "type": "object",
            "properties": {
                "with_text": {"type": "boolean", "description": "是否生成可直接发送的文本，默认 true"},
                "push": {
                    "type": "boolean",
                    "description": "是否尝试推送到配置的 push_chat_id（需要 message.send_text）",
                },
            },
        },
    )
    async def disaster_poll(self, args: Mapping[str, Any]) -> dict[str, Any]:
        payload = self.poll_once(with_text=bool(args.get("with_text", True)))
        if args.get("push"):
            payload["push"] = await self._push(payload.get("text") or "")
        return payload

    @tool(
        "disaster_sources",
        "列出全部数据源：类型、优先级、是否可 HTTP 轮询、是否启用。"
        "想知道「这台机器能收到哪些源」时用它。",
        {"type": "object", "properties": {}},
    )
    async def disaster_sources(self, args: Mapping[str, Any]) -> dict[str, Any]:
        rows = self.sources_table()
        return {
            "ok": True,
            "count": len(rows),
            "http_backed": sum(1 for row in rows if row["http_backed"]),
            "ws_only": sum(1 for row in rows if not row["http_backed"]),
            "sources": rows,
            "text": dw_format.format_source_list(rows),
        }

    @tool(
        "disaster_parse",
        "把一段**原始载荷**按指定源解析成结构化预警（不联网）。"
        "调试数据源、验证报文格式时用它。",
        {
            "type": "object",
            "properties": {
                "source_id": {"type": "string", "description": "数据源 id，如 cenc_wolfx"},
                "payload": {"description": "原始载荷（JSON 对象/数组/字符串）"},
            },
            "required": ["source_id"],
        },
    )
    async def disaster_parse(self, args: Mapping[str, Any]) -> dict[str, Any]:
        source_id = str(args.get("source_id") or "").strip()
        if not source_id:
            return {"ok": False, "error_kind": "bad_args", "message": "source_id 不能为空"}
        entry = src.get_source_entry(source_id)
        if entry is None:
            return {
                "ok": False,
                "error_kind": "unknown_source",
                "message": f"没登记过 {source_id!r}",
                "known": sorted(src.SOURCE_CATALOG),
            }
        payload = args.get("payload")
        if isinstance(payload, str):
            import json

            try:
                payload = json.loads(payload)
            except ValueError as exc:
                return {"ok": False, "error_kind": "bad_args", "message": f"payload 不是 JSON：{exc}"}
        try:
            event = self._parse(source_id, payload)
        except KeyError as exc:
            return {"ok": False, "error_kind": "parser_missing", "message": str(exc)}
        if event is None:
            return {
                "ok": False,
                "error_kind": "not_matched",
                "message": f"{source_id} 的解析器认为这条载荷不是该类数据（或缺少判定字段）",
                "source_id": source_id,
            }
        return {
            "ok": True,
            "event": event.to_dict(),
            "text": dw_format.format_event(event),
        }

    @tool(
        "disaster_format",
        "把一个已解析的事件结构重新格式化成文本（调试展示器用，不联网）。",
        {
            "type": "object",
            "properties": {"event": {"description": "AlarmEvent.to_dict() 的结果"}},
            "required": ["event"],
        },
    )
    async def disaster_format(self, args: Mapping[str, Any]) -> dict[str, Any]:
        raw = args.get("event")
        if not isinstance(raw, Mapping):
            return {"ok": False, "error_kind": "bad_args", "message": "event 必须是对象"}
        event = _event_from_dict(raw)
        if event is None:
            return {"ok": False, "error_kind": "bad_args", "message": "event 缺少 source_id 或 event_type"}
        return {"ok": True, "text": dw_format.format_event(event), "event": event.to_dict()}

    @tool(
        "disaster_dedup_reset",
        "清空去重状态（调试用）。清掉之后同一事件会被当成新事件再推一次。",
        {"type": "object", "properties": {}},
    )
    async def disaster_dedup_reset(self, args: Mapping[str, Any]) -> dict[str, Any]:
        before = self.dedup.stats()
        self.dedup.reset()
        self.heartbeat.reset()
        return {"ok": True, "before": before, "after": self.dedup.stats()}

    # -- 工具：数据源清单 ------------------------------------------------

    @tool(
        "disaster_stats",
        "运行状态：轮询次数/失败数、各源上次结果、去重统计、融合分组、缺哪些动作。",
        {"type": "object", "properties": {}},
    )
    async def disaster_stats(self, args: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "version": VERSION,
            "poll": self.poller.stats(),
            "dedup": self.dedup.stats(),
            "last_poll_at": self.last_poll_at,
            "last_result": dict(self.last_result),
            "fusions": {
                group: [entry.source_id for entry in members]
                for group, members in src.fusion_groups().items()
            },
            "actions": {
                "available": [a for a in REQUIRED_ACTIONS if platform_api.supports(a)],
                "missing": platform_api.missing_actions(REQUIRED_ACTIONS),
                "not_in_catalog": list(MISSING_ACTIONS),
            },
            "config": {
                "dedup_window_minutes": self.config["dedup_window_minutes"],
                "enable_fusion": self.config["enable_fusion"],
                "warning_only": self.config["warning_only"],
                "max_events": self.config["max_events"],
                "push_enabled": self.config["push_enabled"],
            },
        }

    # -- 内部 ------------------------------------------------------------

    def sources_table(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for entry in src.SOURCE_CATALOG.values():
            rows.append(
                {
                    "source_id": entry.source_id,
                    "display_name": entry.display_name,
                    "source_type": entry.source_type.value,
                    "provider_family": entry.provider_family.value,
                    "priority": entry.priority,
                    "http_backed": entry.http_backed,
                    "poll_url": entry.poll_url,
                    "enabled": self.poller.is_enabled(entry.source_id),
                    "intensity_mode": entry.intensity_mode,
                    "fusion_group": entry.fusion_group,
                }
            )
        return rows

    async def _push(self, text: str) -> dict[str, Any]:
        """把文本推出去。缺 `message.send_text` 时如实报缺口。"""
        chat_id = str(self.config["push_chat_id"] or "")
        if not chat_id:
            return {
                "ok": False,
                "error_kind": "no_push_target",
                "message": "配置里 push_chat_id 为空",
            }
        if not text.strip():
            return {"ok": False, "error_kind": "nothing_to_push", "message": "没有新预警"}
        if not platform_api.supports("message.send_text"):
            exc = platform_api.PlatformCapabilityMissing(
                "message.send_text",
                params=platform_api.spec("message.send_text").params,
                plugin_id=PLUGIN_ID,
            )
            return {"ok": False, **exc.to_dict()}
        await platform_api.call(
            "message.send_text", plugin_id=PLUGIN_ID, chat_id=chat_id, text=text
        )
        return {"ok": True, "chat_id": chat_id, "chars": len(text)}


def _event_from_dict(raw: Mapping[str, Any]) -> ev.AlarmEvent | None:
    """把 `to_dict()` 的结果读回 `AlarmEvent`（`disaster_format` 用）。

    只回填**格式化真需要**的字段 —— 时间、地点、震级、强度、报次、备注。
    不还原 `raw`（原始载荷对格式化没意义）。
    """
    source_id = str(raw.get("source_id") or "")
    event_type = str(raw.get("event_type") or "")
    if not source_id or not event_type:
        return None
    occurred = ev.parse_time(raw.get("occurred_at"))
    published = ev.parse_time(raw.get("published_at"))
    if occurred is not None and occurred.tzinfo is None:
        occurred = occurred.replace(tzinfo=ev.timezone_of("UTC"))
    return ev.AlarmEvent(
        source_id=source_id,
        event_type=event_type,
        event_id=str(raw.get("event_id") or ""),
        occurred_at=occurred,
        published_at=published,
        report_num=ev.safe_int(raw.get("report_num")),
        is_final=bool(raw.get("is_final")),
        is_cancelled=bool(raw.get("is_cancelled")),
        title=str(raw.get("title") or ""),
        place_name=str(raw.get("place_name") or ""),
        headline=str(raw.get("headline") or ""),
        province=str(raw.get("province") or ""),
        latitude=ev.safe_float(raw.get("latitude")),
        longitude=ev.safe_float(raw.get("longitude")),
        magnitude=ev.safe_float(raw.get("magnitude")),
        depth=ev.safe_float(raw.get("depth")),
        intensity=ev.safe_float(raw.get("intensity")),
        scale=ev.safe_float(raw.get("scale")),
        level=str(raw.get("level") or ""),
        info_type=str(raw.get("info_type") or ""),
        notes=[str(note) for note in (raw.get("notes") or ())],
    )


__all__ = [
    "DEFAULTS",
    "DisasterWarningPlugin",
    "MISSING_ACTIONS",
    "PLUGIN_ID",
    "REQUIRED_ACTIONS",
    "VERSION",
    "load_config",
    "parse_source_list",
]
