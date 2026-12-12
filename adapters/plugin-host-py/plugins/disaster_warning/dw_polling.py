"""HTTP 轮询取数。

# 原实现怎么取数

`core/network/websocket/` 下 6 个模块（`websocket_manager` 15KB、
`websocket_reconnect_service` 13KB、`source_message_router` 21KB、
`browser_manager` 33KB…）全部围绕 **WebSocket 长连接**：

- `fan_studio` 与 `global_quake` 要连 WS；
- `p2p` / `wolfx` 也是 WS（`wss://api.p2pquake.net/v2/ws`、
  `wss://ws-api.wolfx.jp/all_eew`）；
- 断线重连、pong 超时、多路复用消息路由（一条流里判别 19 种消息）。

Jarvis 没有 WS 客户端，也没有「插件长连接」这回事（插件是工具调用，不能常驻）。

# 这里的做法：**HTTP 轮询**

18 个源里 **8 个有公开的 HTTP 端点**：

| 源 | 端点 |
| --- | --- |
| `cea_wolfx` | `https://ws-api.wolfx.jp/cenc_eew.json` |
| `cwa_wolfx` | `https://ws-api.wolfx.jp/cwa_eew.json` |
| `jma_wolfx` | `https://ws-api.wolfx.jp/jma_eew.json` |
| `cenc_wolfx` | `https://ws-api.wolfx.jp/cenc_eqlist.json` |
| `jma_wolfx_info` | `https://ws-api.wolfx.jp/jma_eqlist.json` |
| `jma_p2p` | `https://api.p2pquake.net/v2/history?codes=556&limit=5` |
| `jma_p2p_info` | `https://api.p2pquake.net/v2/history?codes=551&limit=5` |
| `jma_tsunami_p2p` | `https://api.p2pquake.net/v2/history?codes=552&limit=5` |

剩下 **10 个是 WS-only**（`fan_studio` 家族 8 个 + `global_quake` 2 个…），
`poll_once` 会为它们**如实报缺口**（`ws_only` 列表），不静默跳过。

# 调度的实现

`poll_once()` 是**同步纯函数**（注入 `http` 与时钟），外部调度（内核 `cron.rs`
或人工）调它即可。README 写清「需要内核 cron 定期调用 `disaster_poll`」。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

from dw_sources import SourceEntry, get_source_entry, http_backed_sources, ws_only_sources

#: 默认请求超时（秒）
DEFAULT_TIMEOUT = 15.0
#: 默认 UA。多数公共 API 不校验，但要有个像样的值。
USER_AGENT = "Jarvis-DisasterWarning/1.0 (+https://github.com/jarvis)"
#: 可重试的状态码
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


class PollError(RuntimeError):
    """取数失败的基类。"""

    def __init__(self, message: str, *, status: int | None = None, source_id: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.source_id = source_id


class TransportError(PollError):
    """连不上 / 超时 / DNS。"""


class StatusError(PollError):
    """非 2xx。"""


class DecodeError(PollError):
    """响应不是合法 JSON。"""


@dataclass(slots=True)
class PollResult:
    """一个源的取数结果。"""

    source_id: str
    ok: bool
    #: 解析出的事件列表（可能为空 —— 端点通了但没有新消息）
    events: list[Any] = field(default_factory=list)
    #: 失败原因
    error: str = ""
    error_kind: str = ""
    #: 耗时毫秒
    elapsed_ms: float = 0.0
    #: 原始载荷条数（诊断：`{"No1": ..}` 是 1 条 list，p2p history 是 5 条）
    raw_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "source_id": self.source_id,
            "ok": self.ok,
            "events": len(self.events),
            "raw_count": self.raw_count,
            "elapsed_ms": round(self.elapsed_ms, 1),
        }
        if self.error:
            payload["error"] = self.error
            payload["error_kind"] = self.error_kind
        return payload


#: 缺省 HTTP 客户端签名：``(url, timeout) -> (status, headers, body_bytes)``
HttpCallable = Callable[[str, float], tuple[int, Mapping[str, str], bytes]]


def urllib_call(url: str, timeout: float) -> tuple[int, Mapping[str, str], bytes]:
    """默认 HTTP 客户端（标准库）。返回 ``(status, headers, body)``。

    **不抛非 2xx**：把状态码交给上层判断，这样 429 与 404 的区别不会被
    `HTTPError` 的统一异常埋掉。
    """
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            body = response.read()
            status = int(getattr(response, "status", 200) or 200)
            headers = {k.lower(): v for k, v in getattr(response, "headers", {}).items()}
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read()
        except OSError:
            pass
        return int(exc.code), {k.lower(): v for k, v in (exc.headers or {}).items()}, body
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TransportError(f"请求失败 {url}: {exc}") from exc
    return status, headers, body


class Poller:
    """HTTP 轮询器。

    ``http`` 可注入（测试用假客户端）；``sleep`` 可注入（退避不真等）。
    """

    def __init__(
        self,
        *,
        http: HttpCallable | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_attempts: int = 2,
        sleep: Callable[[float], None] | None = None,
        enabled: Iterable[str] | None = None,
    ) -> None:
        self.http = http or urllib_call
        self.timeout = float(timeout)
        self.max_attempts = max(1, int(max_attempts))
        self._sleep = sleep or time.sleep
        #: 启用的源 id 集合。``None`` = 全开。
        self.enabled: set[str] | None = set(enabled) if enabled is not None else None
        #: 每个源上次的结果（`disaster_stats` 用）
        self.last_results: dict[str, PollResult] = {}
        #: 累计统计
        self.total_polls = 0
        self.total_failures = 0

    # -- 开关 ------------------------------------------------------------

    def is_enabled(self, source_id: str) -> bool:
        if self.enabled is None:
            return True
        return source_id in self.enabled

    def enabled_sources(self) -> list[SourceEntry]:
        return [entry for entry in http_backed_sources() if self.is_enabled(entry.source_id)]

    def skipped_ws_only(self) -> list[SourceEntry]:
        """WS-only 的源。`poll_once` 会把它们列进 `ws_only`。"""
        return [entry for entry in ws_only_sources() if self.is_enabled(entry.source_id)]

    # -- 取数 ------------------------------------------------------------

    def _fetch_json(self, entry: SourceEntry) -> tuple[Any, int]:
        """取一个源的 JSON。返回 ``(payload, 条数)``。"""
        url = entry.poll_url
        if not url:
            raise PollError(f"{entry.source_id} 没有轮询地址", source_id=entry.source_id)
        last: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                status, _headers, body = self.http(url, self.timeout)
            except PollError as exc:
                last = exc
                if attempt >= self.max_attempts:
                    raise
                self._sleep(min(2.0, 0.5 * attempt))
                continue
            except Exception as exc:  # noqa: BLE001 - 注入的客户端可能抛任何东西
                last = TransportError(str(exc), source_id=entry.source_id)
                if attempt >= self.max_attempts:
                    raise last
                self._sleep(min(2.0, 0.5 * attempt))
                continue

            if status in RETRY_STATUSES and attempt < self.max_attempts:
                last = StatusError(f"HTTP {status}", status=status, source_id=entry.source_id)
                self._sleep(min(2.0, 0.5 * attempt))
                continue
            if status >= 400:
                raise StatusError(f"HTTP {status}", status=status, source_id=entry.source_id)
            if not body:
                return None, 0
            try:
                payload = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise DecodeError(f"响应不是 JSON：{exc}", source_id=entry.source_id) from exc
            return payload, _count(payload)
        raise last or PollError("取数失败", source_id=entry.source_id)

    def poll_source(self, entry: SourceEntry, parse: Callable[[str, Any], Any]) -> PollResult:
        """轮询一个源。

        ``parse`` 是 ``(source_id, payload) -> AlarmEvent | None``。**一个端点可能
        带多条**（p2p 的 history 是数组），所以这里会按形状展开后逐条解析。
        """
        started = time.monotonic()
        result = PollResult(source_id=entry.source_id, ok=False)
        try:
            payload, count = self._fetch_json(entry)
        except PollError as exc:
            result.error = str(exc)
            result.error_kind = type(exc).__name__
            result.elapsed_ms = (time.monotonic() - started) * 1000
            self.total_polls += 1
            self.total_failures += 1
            self.last_results[entry.source_id] = result
            return result
        except Exception as exc:  # noqa: BLE001
            result.error = f"{type(exc).__name__}: {exc}"
            result.error_kind = "unexpected"
            result.elapsed_ms = (time.monotonic() - started) * 1000
            self.total_polls += 1
            self.total_failures += 1
            self.last_results[entry.source_id] = result
            return result

        events: list[Any] = []
        for item in _iter_payload_items(payload):
            try:
                parsed = parse(entry.source_id, item)
            except Exception as exc:  # noqa: BLE001 - 单条解析失败不该拖垮整个源
                result.error = f"{type(exc).__name__}: {exc}"
                result.error_kind = "parse_error"
                continue
            if parsed is not None:
                events.append(parsed)

        result.ok = True
        result.events = events
        result.raw_count = count or len(events)
        result.elapsed_ms = (time.monotonic() - started) * 1000
        self.total_polls += 1
        self.last_results[entry.source_id] = result
        return result

    def poll_all(self, parse: Callable[[str, Any], Any]) -> list[PollResult]:
        """轮询全部启用的 HTTP 源。返回每个源的结果（含失败的）。"""
        return [self.poll_source(entry, parse) for entry in self.enabled_sources()]

    def stats(self) -> dict[str, Any]:
        return {
            "total_polls": self.total_polls,
            "total_failures": self.total_failures,
            "enabled": len(self.enabled_sources()) if self.enabled is not None else len(http_backed_sources()),
            "ws_only": len(self.skipped_ws_only()),
            "last": {
                source_id: item.to_dict()
                for source_id, item in sorted(self.last_results.items())
            },
        }


def _count(payload: Any) -> int:
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, Mapping):
        # Wolfx 的列表形状是 {"No1": {...}, "No2": {...}}
        keys = [key for key in payload if isinstance(key, str) and key.startswith("No")]
        return len(keys) or 1
    return 1


def _iter_payload_items(payload: Any) -> Iterable[Any]:
    """把一个响应展开成「一条一条」。

    三种形状：

    1. ``None`` → 空
    2. 数组 → 逐项（p2p history 是 5 条）
    3. 对象 → 整体一条（Wolfx 的 ``{"No1": ...}`` 由解析器内部展开）
    """
    if payload is None:
        return []
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, (dict, bytes, bytearray))]
    if isinstance(payload, Mapping):
        return [payload]
    return []


__all__ = [
    "DEFAULT_TIMEOUT",
    "RETRY_STATUSES",
    "USER_AGENT",
    "DecodeError",
    "HttpCallable",
    "PollError",
    "PollResult",
    "Poller",
    "StatusError",
    "TransportError",
    "urllib_call",
]
