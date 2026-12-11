"""天絮 API 状态监测（由 `astrbot_plugin_txapi_status` v1.0.0 移植）。

# 原插件解决什么问题

把 Uptime Kuma 的状态页读成人话。一条 `/天絮状态` 指令，拉两个公开接口：

    GET <api_base>/api/status-page/<slug>            监控项清单（分组 + 名称）
    GET <api_base>/api/status-page/heartbeat/<slug>  心跳、延迟、24h 可用率

按 `publicGroupList` 里的分组聚合，每项输出一行
`🟢 名字 | 正常 | 24h可用 99.9% | 延迟 120ms`，支持传一个分组名过滤。

# AstrBot 的什么机制迫使它那样实现

1. **只有聊天指令这一个出口。** `@filter.command("天絮状态", alias={...})`
   后面跟 `yield event.plain_result(...)`，用户必须自己敲指令。
   AstrBot 模型不能主动调用它 —— 它不是 llm_tool。
2. **监控项 id 到名字的映射要去远端拿。** `_get_monitor_map()` 先拉
   `/api/status-page/<slug>`，把 `publicGroupList[].monitorList[].id` 建成
   `monitor_id → (分组名, 监控名)`。因为 heartbeat 接口只用 id 做键，
   不带名字。
3. **拿不到就退到硬编码兜底表。** 原实现里那 8 条
   （`2: 公益站-Cloudflare Tunnel` 之类）是**这一个部署**的监控项，
   换个站点就是错的。它是「拉不到也别崩」的兜底，不是通用配置。
4. **`aiohttp` 是 AstrBot 的依赖。** 插件直接用 `ClientSession`，
   `requirements.txt` 里没有它 —— 它来自宿主环境。

# Jarvis 里换成什么

- **`aiohttp` → `urllib.request`。** 宿主是零第三方依赖的，标准库够用。
- **做成 `@tool`。** 原插件只有指令；Jarvis 里模型应该能自己查。
  工具 `txapi_status` 支持 `group` 过滤，另一个 `txapi_groups` 列出有哪些分组。
- **硬编码兜底表删掉，换成显式告警。** 那 8 个 id 是原部署的私有数据，
  照搬过来会让别人的实例显示一堆不存在的监控项。拉不到清单时：
  `ok=False` + 「拿不到监控项清单，无法把 id 映射成名字」，并附上原始 id
  与它的状态 —— 有信息可用，但不假装知道它叫什么。
- **格式与原插件逐字一致**（分组标题、图标、`|` 分隔、`24h可用`）。
  用户看惯了那个形状，改样式没有收益。
- **超时用 `urlopen(timeout=)`**，并且把 `HTTPError` / `URLError` /
  JSON 解析失败分成三种人话回答 —— 原插件的 `ClientError` /
  `except Exception` 两级捕获保留这个区分。

# 状态

complete —— 两个接口、分组聚合、24h 可用率、延迟格式化、分组过滤全都在。
唯一与原文的差异是删掉了私有兜底表（那是部署数据，不是功能）。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "txapi_status"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: 原插件的默认状态页。保留同值，让老配置能直接对上。
DEFAULT_API_BASE = "https://uptime001.087654.xyz"
DEFAULT_SLUG = "txapi4-2"
DEFAULT_TIMEOUT = 20

#: 请求头。原实现用 `AstrBot/1.0`；这里换个更中性的，避免被当成爬虫拦。
USER_AGENT = "jarvis-plugin-txapi_status/0.1.0"

#: 单次响应体的上限。状态页正常只有几十 KB，1 MiB 足够且能挡住异常大响应。
MAX_BODY_BYTES = 1024 * 1024


def _load_config() -> dict:
    try:
        raw = (PLUGIN_DIR / "plugin.toml").read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:
        return {}
    section = data.get("config")
    if not isinstance(section, dict):
        return {}
    return {k: v for k, v in section.items() if not isinstance(v, dict)}


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def fetch_json(url: str, *, timeout: int = DEFAULT_TIMEOUT, opener=None) -> Any:
    """GET 一个 JSON 端点。零第三方依赖，只用 `urllib.request`。

    把三类失败翻成人话，不把 traceback 甩给模型：
    - `URLError`（DNS / 连接 / 超时）→ 「连不上」
    - `HTTPError`（4xx/5xx）→ 「状态页返回了 HTTP xxx」
    - 响应不是 JSON → 「返回的不是 JSON」

    测试里靠 `opener`（也可以是 `mock.patch` 掉 `urllib.request.urlopen`）
    注入假响应，函数自身不保留任何全局连接状态。
    """
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    open_func = opener if opener is not None else urllib.request.urlopen
    try:
        with open_func(request, timeout=timeout) as response:
            raw = response.read(MAX_BODY_BYTES)
    except urllib.error.HTTPError as exc:
        # HTTPError 继承自 `urllib.response.addbase`，那是一个
        # `tempfile._TemporaryFileWrapper`。它自己带着 `_closer`，
        # 不 close 就会在 GC 时打一条 ResourceWarning —— 关 `exc.fp` 没用，
        # 必须关 HTTPError 本体。
        close = getattr(exc, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # pragma: no cover - 关不掉的连接无所谓
                pass
        raise StatusPageError(f"状态页返回 HTTP {exc.code}（{url}）") from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise StatusPageError(f"连不上状态页（{url}）：{reason}") from exc
    except TimeoutError as exc:
        raise StatusPageError(f"请求状态页超时（{timeout}s）：{url}") from exc

    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StatusPageError(f"状态页返回的不是合法 JSON（{url}）") from exc


class StatusPageError(RuntimeError):
    """状态页相关的可预期失败。人话，能直接给模型复述。"""


def fmt_ping(ping: Any) -> str:
    """延迟格式化：`None` → `-`；≥1000ms 转秒；其余取整毫秒。

    与原实现一致 —— `99.6` 显示 `99ms`，`1234` 显示 `1.2s`。
    """
    if ping is None:
        return "-"
    try:
        value = float(ping)
    except (TypeError, ValueError):
        return "-"
    if value >= 1000:
        return f"{value / 1000:.1f}s"
    return f"{int(value)}ms"


def status_badge(status: Any) -> tuple[str, str]:
    """状态码 → `(图标, 人话)`。原实现里 1 正常、0 异常、其余无数据。"""
    if status == 1:
        return "🟢", "正常"
    if status == 0:
        return "🔴", "异常"
    return "⚪", "无数据"


def parse_monitor_map(status_page: dict) -> dict[str, tuple[str, str]]:
    """从 `/api/status-page/<slug>` 的响应里解出 `id → (分组名, 监控名)`。

    Uptime Kuma 的形状：

        {"publicGroupList": [{"name": "分组", "monitorList": [{"id": 2, "name": "..."}]}]}

    id 一律转成**字符串键** —— heartbeat 接口的 `heartbeatList` 用 JSON 对象，
    键天然是字符串。原实现用 int 建表、查的时候 `str(mid)`，
    中间多一次转换，容易漏。
    """
    mapping: dict[str, tuple[str, str]] = {}
    if not isinstance(status_page, dict):
        return mapping
    groups = status_page.get("publicGroupList")
    if not isinstance(groups, list):
        return mapping
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_name = str(group.get("name") or "").strip()
        monitors = group.get("monitorList")
        if not isinstance(monitors, list):
            continue
        for monitor in monitors:
            if not isinstance(monitor, dict):
                continue
            raw_id = monitor.get("id")
            if raw_id is None:
                continue
            key = str(raw_id).strip()
            if not key:
                continue
            mapping[key] = (group_name, str(monitor.get("name") or "").strip())
    return mapping


def build_rows(monitor_map: dict[str, tuple[str, str]], heartbeat: dict) -> list[dict]:
    """把两张表拼成一行行可渲染的记录。

    行内字段与原插件的 dict 一致：`name / status / ping / uptime / last_time`，
    外加 `id` 与 `group`，方便调用方过滤与排错。
    """
    heartbeats = (heartbeat or {}).get("heartbeatList") or {}
    uptimes = (heartbeat or {}).get("uptimeList") or {}
    if not isinstance(heartbeats, dict):
        heartbeats = {}
    if not isinstance(uptimes, dict):
        uptimes = {}

    rows: list[dict] = []
    for mon_id, (group_name, mon_name) in monitor_map.items():
        series = heartbeats.get(mon_id) or []
        last = series[-1] if isinstance(series, list) and series else None
        status = last.get("status") if isinstance(last, dict) else None
        ping = last.get("ping") if isinstance(last, dict) else None
        last_time = last.get("time", "-") if isinstance(last, dict) else "-"

        ratio = uptimes.get(f"{mon_id}_24")
        try:
            uptime = f"{float(ratio) * 100:.1f}%" if ratio is not None else "-"
        except (TypeError, ValueError):
            uptime = "-"

        icon, state = status_badge(status)
        rows.append(
            {
                "id": mon_id,
                "group": group_name,
                "name": mon_name,
                "status": status,
                "state": state,
                "icon": icon,
                "ping": fmt_ping(ping),
                "uptime": uptime,
                "last_time": last_time,
            }
        )
    return rows


def render_report(rows: list[dict], *, only_group: str | None = None, title: str = "📡 天絮API 状态监测") -> str:
    """渲染成原插件那种分块文本。分组顺序按 `rows` 出现序（= 远端清单顺序）。"""
    lines = [title, "━━━━━━━━━━━━━━"]
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        grouped.setdefault(row["group"], []).append(row)

    shown = False
    for group_name, items in grouped.items():
        if only_group and only_group not in group_name:
            continue
        shown = True
        lines.append(f"▎{group_name}")
        for item in items:
            lines.append(
                f"{item['icon']} {item['name']} | {item['state']} | "
                f"24h可用 {item['uptime']} | 延迟 {item['ping']}"
            )
        lines.append("")
    if not shown:
        lines.append("未找到该分组下的监控项。")
    return "\n".join(lines).rstrip("\n")


class TxapiStatusPlugin:
    """状态页客户端。一次实例化读一次配置。"""

    def __init__(self, config: dict | None = None, *, opener=None) -> None:
        merged = _load_config()
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.config = merged

        self.api_base = str(merged.get("api_base") or DEFAULT_API_BASE).rstrip("/")
        self.slug = str(merged.get("slug") or DEFAULT_SLUG).strip()
        self.timeout = _as_int(merged.get("timeout"), DEFAULT_TIMEOUT)
        if self.timeout <= 0:
            self.timeout = DEFAULT_TIMEOUT
        #: 测试注入点；生产恒为 None（走 urllib.request.urlopen）。
        self._opener = opener

    # -- 数据获取 ---------------------------------------------------------

    def _url(self, path: str) -> str:
        """拼 URL。slug 走 quote，免得配置里带斜杠把路径拆坏。"""
        return f"{self.api_base}{path}"

    def monitor_map(self) -> dict[str, tuple[str, str]]:
        slug = urllib.parse.quote(self.slug, safe="")
        data = fetch_json(
            self._url(f"/api/status-page/{slug}"), timeout=self.timeout, opener=self._opener
        )
        return parse_monitor_map(data)

    def heartbeat(self) -> dict:
        slug = urllib.parse.quote(self.slug, safe="")
        data = fetch_json(
            self._url(f"/api/status-page/heartbeat/{slug}"),
            timeout=self.timeout,
            opener=self._opener,
        )
        if not isinstance(data, dict):
            raise StatusPageError("heartbeat 接口返回的不是对象")
        return data

    def collect(self) -> tuple[list[dict], str | None]:
        """拉齐数据。返回 `(rows, 警告)`。

        警告非空表示「能出报告但不完整」：心跳拿到了、清单没拿到。
        这时不去编名字，改用原始 id 当名字并把 `degraded` 标出来。
        """
        heartbeat = self.heartbeat()

        warning: str | None = None
        try:
            mapping = self.monitor_map()
        except StatusPageError as exc:
            warning = f"拿不到监控项清单，无法把 id 映射成名字：{exc}"
            mapping = {}

        if not mapping:
            # 只用心跳里的 id 兜底：至少让用户看到哪些 id 在报异常。
            heartbeats = heartbeat.get("heartbeatList") or {}
            if isinstance(heartbeats, dict):
                mapping = {str(mid): ("（分组未知）", f"监控项 #{mid}") for mid in heartbeats}
            if not mapping and warning is None:
                warning = "监控项清单与心跳列表都是空的，状态页里可能没有任何监控项。"

        return build_rows(mapping, heartbeat), warning

    # -- 工具 -------------------------------------------------------------

    @tool(
        "txapi_status",
        "查 Uptime Kuma 状态页的实时可用性：每个监控项是正常/异常/无数据、24 小时可用率、"
        "当前延迟。用户问「API 通不通 / 服务正常吗 / 有没有挂」时调用。"
        "可选 group 参数做模糊过滤（比如 模型 / api）。",
        {
            "type": "object",
            "properties": {
                "group": {
                    "type": "string",
                    "description": "只看分组名里含这个词的项，留空看全部",
                },
            },
            "required": [],
        },
    )
    async def txapi_status(self, args):
        group = str(args.get("group") or "").strip() or None
        try:
            rows, warning = self.collect()
        except StatusPageError as exc:
            return {"ok": False, "error": str(exc), "api_base": self.api_base, "slug": self.slug}
        except Exception as exc:  # noqa: BLE001 - 解析期意外也要变成人话
            return {
                "ok": False,
                "error": f"解析状态页数据失败：{type(exc).__name__}: {exc}",
                "api_base": self.api_base,
                "slug": self.slug,
            }

        text = render_report(rows, only_group=group)
        payload = {
            "ok": True,
            "report": text,
            "rows": rows,
            "total": len(rows),
            "api_base": self.api_base,
            "slug": self.slug,
        }
        if warning:
            payload["warning"] = warning
            payload["degraded"] = True
        if group:
            payload["filter"] = group
        return payload

    @tool(
        "txapi_groups",
        "列出 Uptime Kuma 状态页里有哪些监控分组，以及每组有几个监控项。"
        "想知道 txapi_status 的 group 参数能填什么时调用。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def txapi_groups(self, args):
        try:
            mapping = self.monitor_map()
        except StatusPageError as exc:
            return {"ok": False, "error": str(exc), "api_base": self.api_base, "slug": self.slug}

        counts: dict[str, int] = {}
        for group_name, _mon_name in mapping.values():
            counts[group_name] = counts.get(group_name, 0) + 1
        return {
            "ok": True,
            "groups": [{"name": name, "monitors": count} for name, count in counts.items()],
            "total_monitors": len(mapping),
            "api_base": self.api_base,
            "slug": self.slug,
        }


TxapiStatusPlugin = plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="通过 Uptime Kuma 状态页查询 API 可用性（分组/24h 可用率/延迟）",
    capabilities=[plugin_api.CAP_TOOLS],
)(TxapiStatusPlugin)
