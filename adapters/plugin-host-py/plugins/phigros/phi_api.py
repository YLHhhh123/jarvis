"""Phigros Query 开放平台的 HTTP 客户端。

# 原实现依赖什么

`core/api_client.py`（566 行）：aiohttp 连接池 + 令牌桶限流 + `@retry` 装饰器
（指数退避 + 抖动）+ `HybridCache`（LRU + 磁盘两级）+ `@monitor_api_call`
（统计到 `api_monitor`）+ `Encryptor`（token 落盘前 base64 混淆）。

# 这里怎么做

| 原实现 | 这里 | 理由 |
| --- | --- | --- |
| aiohttp + TCPConnector | `urllib.request` | 零依赖 |
| 令牌桶 `RateLimiter`（`datetime.now()` + 滑动窗口） | `RateLimiter`（单调时钟 + 滑动窗口） | 原实现用 `datetime.now()`，系统时间跳变会误判；这里用 `time.monotonic()` |
| `@retry` 装饰器（3 次、指数退避、抖动） | `_request_with_retry()` | 逻辑一样，但**只有幂等的 GET 与明确的 429/5xx 才重试** |
| `HybridCache`（LRU 1000 + 磁盘 3600s） | `TTLCache`（内存）+ 可选的磁盘 JSON | 跨进程调用不需要磁盘级缓存 |
| `Encryptor`（base64 混淆 token） | **不做混淆** | base64 不是加密，给人安全错觉；README 写清「token 明文存内存」 |
| `@monitor_api_call` | `stats` 字典（调用数/失败数/耗时） | 原实现那套是给 WebUI 的图表用的 |

# 为什么「只有幂等请求重试」

存档查询是 POST，但它**不改服务端状态**（纯读）。真正的判断标准是「重试会不会
产生副作用」——`/rks/history`、`/songs/search`、`/leaderboard/*` 都是只读，可以重试；
将来若加写接口，`retry=False` 就行。

# 端点（与原 `api_client.py` + `query_commands.py` 逐个对上）

| 方法 | 端点 | 原实现位置 |
| --- | --- | --- |
| `get_save` | `POST /save` | `api_client.py:386` |
| `get_rks_history` | `POST /rks/history` | `query_commands.py:455` |
| `get_bestn_image` | `POST /image/bn`（`format=svg/png`） | `query_commands.py:528` |
| `get_song_image` | `POST /image/song` | `query_commands.py:434` |
| `search_songs` | `GET /songs/search` | `query_commands.py:350` |
| `get_leaderboard` | `GET /leaderboard/rks/top` | `query_commands.py:283` |
| `get_by_rank` | `GET /leaderboard/rks/by-rank` | `query_commands.py:317` |
| `song_updates` | `GET /song-updates` | `query_commands.py:521` |
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

#: 默认基址。原插件 `config.yaml` 里写死的那个。
DEFAULT_BASE_URL = "https://r0semi.xtower.site/api/v1/open"
#: 原插件的 UA
USER_AGENT = "PhigrosQueryBot/2.0.0"
#: 可重试的状态码（429 限流 + 5xx 服务端）
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
#: 最多重试几次（原实现 `max_attempts=3`）
MAX_ATTEMPTS = 3
#: 初始退避秒数（原实现 `delay=1.0`）
BASE_DELAY = 1.0
#: 指数退避因子（原实现 `backoff_factor=2.0`）
BACKOFF = 2.0
#: 抖动比例（原实现 `jitter=0.1`）
JITTER = 0.1


class PhigrosApiError(RuntimeError):
    """API 层错误的基类。``status`` 为 None 表示没拿到 HTTP 响应。"""

    def __init__(self, message: str, *, status: int | None = None, endpoint: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.endpoint = endpoint


class NetworkError(PhigrosApiError):
    """连不上 / 超时 / DNS 失败。"""


class ApiStatusError(PhigrosApiError):
    """拿到了非 2xx（且不该重试，或重试耗尽）。"""


class RateLimitError(PhigrosApiError):
    """429。带 ``retry_after`` 秒数。"""

    def __init__(self, message: str, *, retry_after: float = 10.0, endpoint: str = "") -> None:
        super().__init__(message, status=429, endpoint=endpoint)
        self.retry_after = float(retry_after)


class ValidationError(PhigrosApiError):
    """参数不合法。**在发请求之前**就抛，不打网络。"""

    def __init__(self, message: str, field_name: str = "", value: Any = None) -> None:
        super().__init__(f"{message}（字段 {field_name!r}，值 {value!r}）" if field_name else message)
        self.field_name = field_name
        self.value = value


class DecodeError(PhigrosApiError):
    """响应体不是合法 JSON。"""


@dataclass(slots=True)
class RateLimiter:
    """滑动窗口限流。原实现 `RateLimiter` 的同语义，但用单调时钟。

    原实现用 `datetime.now()` 记时间戳 —— 系统时间往回跳时窗口里的记录会全部
    「变新」，限流形同失效。这里用 `time.monotonic()`：不受系统时间影响。
    """

    max_requests: int = 60
    window_seconds: float = 60.0
    clock: Callable[[], float] = time.monotonic
    _stamps: list[float] = field(default_factory=list)

    def try_acquire(self) -> bool:
        """拿一个许可。拿不到返回 ``False``（不阻塞）。"""
        if self.max_requests <= 0:
            return True
        now = self.clock()
        cutoff = now - self.window_seconds
        self._stamps = [stamp for stamp in self._stamps if stamp > cutoff]
        if len(self._stamps) >= self.max_requests:
            return False
        self._stamps.append(now)
        return True

    @property
    def used(self) -> int:
        now = self.clock()
        cutoff = now - self.window_seconds
        self._stamps = [stamp for stamp in self._stamps if stamp > cutoff]
        return len(self._stamps)

    def remaining(self) -> int:
        return max(0, self.max_requests - self.used)

    def reset(self) -> None:
        self._stamps.clear()


@dataclass(slots=True)
class ApiStats:
    """调用统计（替代原实现的 `api_monitor` + `@monitor_api_call`）。"""

    calls: int = 0
    failures: int = 0
    retries: int = 0
    total_ms: float = 0.0
    by_endpoint: dict[str, int] = field(default_factory=dict)

    def record(self, endpoint: str, elapsed_ms: float, *, ok: bool, retried: int = 0) -> None:
        self.calls += 1
        self.total_ms += elapsed_ms
        self.retries += retried
        self.by_endpoint[endpoint] = self.by_endpoint.get(endpoint, 0) + 1
        if not ok:
            self.failures += 1

    def as_dict(self) -> dict[str, Any]:
        average = self.total_ms / self.calls if self.calls else 0.0
        return {
            "calls": self.calls,
            "failures": self.failures,
            "retries": self.retries,
            "avg_ms": round(average, 2),
            "by_endpoint": dict(sorted(self.by_endpoint.items())),
        }


class PhigrosClient:
    """Phigros Query 开放平台的客户端。

    用法::

        client = PhigrosClient(api_token="...")
        save = client.get_save("session-token")
    """

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_BASE_URL,
        api_token: str = "",
        timeout: float = 30.0,
        max_requests: int = 60,
        window_seconds: float = 60.0,
        user_agent: str = USER_AGENT,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.api_token = api_token or ""
        self.timeout = float(timeout)
        self.user_agent = user_agent
        self.stats = ApiStats()
        self.limiter = RateLimiter(
            max_requests=max_requests,
            window_seconds=window_seconds,
            clock=clock or time.monotonic,
        )
        self._sleep = sleep or time.sleep
        # 测试可以换掉 opener 来拦截请求
        self._opener = opener or urllib.request.urlopen

    # -- 请求 ------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": self.user_agent,
        }
        if self.api_token:
            headers["X-OpenApi-Token"] = self.api_token
        return headers

    def _url(self, endpoint: str, params: Mapping[str, Any] | None = None) -> str:
        url = f"{self.base_url}{endpoint}"
        if params:
            query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
            if query:
                url = f"{url}?{query}"
        return url

    def _raw_request(
        self,
        method: str,
        endpoint: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Any = None,
        raw_response: bool = False,
    ) -> Any:
        """发一次请求。不做重试、不做限流 —— 那些在 `_request` 里。"""
        url = self._url(endpoint, params)
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            url, data=data, headers=self._headers(), method=method.upper()
        )
        try:
            with self._opener(request, timeout=self.timeout) as response:
                payload = response.read()
                status = int(getattr(response, "status", 200) or 200)
        except urllib.error.HTTPError as exc:
            payload = b""
            try:
                payload = exc.read()
            except OSError:
                pass
            status = int(exc.code)
            if status == 429:
                retry_after = 10.0
                headers = getattr(exc, "headers", None)
                if headers is not None:
                    try:
                        retry_after = float(headers.get("Retry-After") or 10.0)
                    except (TypeError, ValueError):
                        retry_after = 10.0
                raise RateLimitError(
                    "触发限流（429）", retry_after=retry_after, endpoint=endpoint
                ) from exc
            message = _error_message(payload, status)
            raise ApiStatusError(message, status=status, endpoint=endpoint) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise NetworkError(f"网络请求失败：{exc}", endpoint=endpoint) from exc

        if status >= 400:
            if status == 429:
                raise RateLimitError("触发限流（429）", endpoint=endpoint)
            raise ApiStatusError(_error_message(payload, status), status=status, endpoint=endpoint)

        if raw_response:
            return payload.decode("utf-8", errors="replace")
        if not payload:
            return {}
        try:
            return json.loads(payload.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise DecodeError(f"响应不是 JSON：{exc}", status=status, endpoint=endpoint) from exc

    def _request(
        self,
        method: str,
        endpoint: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Any = None,
        raw_response: bool = False,
        retry: bool = True,
        max_attempts: int = MAX_ATTEMPTS,
    ) -> Any:
        """带限流与重试的请求。

        重试规则（比原实现窄一档）：

        - ``RateLimitError`` → 按 ``retry_after`` 等，**不受抖动影响**（原实现同）
        - ``ApiStatusError`` 且状态码在 ``RETRY_STATUSES`` → 退避 + 抖动
        - ``NetworkError`` → 退避 + 抖动
        - 其余（4xx、DecodeError、ValidationError）→ **不重试**，直接抛

        原实现对「所有非 200」都重试，包括 401/404 —— 那只会把一次明确失败放大成
        三次网络等待，还把真正的错误信息埋掉。
        """
        attempt = 0
        started = time.perf_counter()
        last_error: Exception | None = None
        while attempt < max_attempts:
            attempt += 1
            if not self.limiter.try_acquire():
                raise RateLimitError(
                    f"本地限流：{self.limiter.window_seconds:.0f} 秒内已用尽 "
                    f"{self.limiter.max_requests} 次配额",
                    retry_after=self.limiter.window_seconds,
                    endpoint=endpoint,
                )
            try:
                result = self._raw_request(
                    method, endpoint, params=params, body=body, raw_response=raw_response
                )
            except RateLimitError as exc:
                last_error = exc
                if not retry or attempt >= max_attempts:
                    self.stats.record(
                        endpoint, (time.perf_counter() - started) * 1000, ok=False, retried=attempt - 1
                    )
                    raise
                self._sleep(max(0.0, exc.retry_after))
                continue
            except ApiStatusError as exc:
                last_error = exc
                if not retry or attempt >= max_attempts or (exc.status or 0) not in RETRY_STATUSES:
                    self.stats.record(
                        endpoint, (time.perf_counter() - started) * 1000, ok=False, retried=attempt - 1
                    )
                    raise
                self._sleep(_backoff(attempt))
                continue
            except NetworkError as exc:
                last_error = exc
                if not retry or attempt >= max_attempts:
                    self.stats.record(
                        endpoint, (time.perf_counter() - started) * 1000, ok=False, retried=attempt - 1
                    )
                    raise
                self._sleep(_backoff(attempt))
                continue
            else:
                self.stats.record(
                    endpoint, (time.perf_counter() - started) * 1000, ok=True, retried=attempt - 1
                )
                return result
        # 理论到不了这里（循环里每条异常分支都 return/raise），留一条兜底
        self.stats.record(endpoint, (time.perf_counter() - started) * 1000, ok=False)
        raise last_error or PhigrosApiError("请求失败且没有异常信息", endpoint=endpoint)

    # -- 端点 ------------------------------------------------------------

    def get_save(
        self,
        session_token: str,
        *,
        taptap_version: str = "cn",
        calculate_rks: bool = True,
        retry: bool = True,
    ) -> dict[str, Any]:
        """玩家存档（含 RKS 与 b30 谱面）。原 ``api_client.py:get_save``。"""
        token = _require_token(session_token)
        version = _require_version(taptap_version)
        payload = self._request(
            "POST",
            "/save",
            params={"calculate_rks": "true" if calculate_rks else "false"},
            body={"sessionToken": token, "taptapVersion": version},
            retry=retry,
        )
        if not isinstance(payload, dict):
            raise DecodeError(f"存档响应不是对象（{type(payload).__name__}）", endpoint="/save")
        return payload

    def get_rks_history(
        self,
        session_token: str,
        *,
        limit: int = 10,
        offset: int = 0,
        retry: bool = True,
    ) -> dict[str, Any]:
        """RKS 历史。原验证：``1 <= limit <= 100``、``offset >= 0``。"""
        token = _require_token(session_token)
        if not 1 <= int(limit) <= 100:
            raise ValidationError("limit 范围应为 1-100", "limit", limit)
        if int(offset) < 0:
            raise ValidationError("offset 不能为负数", "offset", offset)
        payload = self._request(
            "POST",
            "/rks/history",
            body={"auth": {"sessionToken": token}, "limit": int(limit), "offset": int(offset)},
            retry=retry,
        )
        if not isinstance(payload, dict):
            raise DecodeError("RKS 历史响应不是对象", endpoint="/rks/history")
        return payload

    def get_bestn_image(
        self,
        session_token: str,
        *,
        taptap_version: str = "cn",
        n: int = 30,
        theme: str = "black",
        image_format: str = "svg",
        retry: bool = True,
    ) -> str:
        """BestN 成绩图（服务端渲染的原始文本）。原 ``get_bestn_image``。

        原验证：``1 <= n <= 50``、``theme in {black, white}``。
        """
        token = _require_token(session_token)
        version = _require_version(taptap_version)
        if not 1 <= int(n) <= 50:
            raise ValidationError("n 范围应为 1-50", "n", n)
        if theme not in {"black", "white"}:
            raise ValidationError("theme 必须是 black 或 white", "theme", theme)
        if image_format not in {"svg", "png"}:
            raise ValidationError("format 必须是 svg 或 png", "format", image_format)
        result = self._request(
            "POST",
            "/image/bn",
            params={"format": image_format},
            body={
                "sessionToken": token,
                "taptapVersion": version,
                "n": int(n),
                "theme": theme,
            },
            raw_response=True,
            retry=retry,
        )
        if not isinstance(result, str) or not result.strip():
            raise DecodeError("BestN 图片响应为空", endpoint="/image/bn")
        return result

    def get_song_image(
        self,
        session_token: str,
        song: str,
        *,
        taptap_version: str = "cn",
        image_format: str = "svg",
        retry: bool = True,
    ) -> str:
        """单曲成绩图。原 ``query_commands.py:get_song_image``。

        响应可能**不是图**：曲名有歧义时服务端返回
        ``{"candidates": [{id, name}, ...]}``。这里原样返回文本，由上层
        `parse_song_image_response` 判断 —— 不在客户端吞掉这个区别。
        """
        token = _require_token(session_token)
        version = _require_version(taptap_version)
        name = (song or "").strip()
        if not name:
            raise ValidationError("song 不能为空", "song", song)
        result = self._request(
            "POST",
            "/image/song",
            params={"format": image_format},
            body={"sessionToken": token, "taptapVersion": version, "song": name},
            raw_response=True,
            retry=retry,
        )
        if not isinstance(result, str) or not result.strip():
            raise DecodeError("单曲图片响应为空", endpoint="/image/song")
        return result

    def search_songs(self, keyword: str, *, limit: int = 5, retry: bool = True) -> dict[str, Any]:
        """搜歌。原 ``/songs/search?q=&limit=``。"""
        query = (keyword or "").strip()
        if not query:
            raise ValidationError("搜索关键词不能为空", "q", keyword)
        if not 1 <= int(limit) <= 50:
            raise ValidationError("limit 范围应为 1-50", "limit", limit)
        payload = self._request(
            "GET", "/songs/search", params={"q": query, "limit": int(limit)}, retry=retry
        )
        if not isinstance(payload, dict):
            raise DecodeError("搜歌响应不是对象", endpoint="/songs/search")
        return payload

    def get_leaderboard(self, *, retry: bool = True) -> dict[str, Any]:
        """RKS 排行榜 Top。原 ``/leaderboard/rks/top``。"""
        payload = self._request("GET", "/leaderboard/rks/top", retry=retry)
        if not isinstance(payload, dict):
            raise DecodeError("排行榜响应不是对象", endpoint="/leaderboard/rks/top")
        return payload

    def get_by_rank(
        self,
        *,
        start: int = 1,
        end: int | None = None,
        count: int | None = None,
        retry: bool = True,
    ) -> dict[str, Any]:
        """按名次区间查。原 ``/leaderboard/rks/by-rank?start=&end=|count=``。

        原实现的参数选择：给了 ``end`` 就传 ``end``，否则传 ``count``（默认 10）。
        """
        if int(start) < 1:
            raise ValidationError("start 必须 >= 1", "start", start)
        params: dict[str, Any] = {"start": int(start)}
        if end is not None:
            if int(end) < int(start):
                raise ValidationError("end 不能小于 start", "end", end)
            params["end"] = int(end)
        else:
            params["count"] = int(count or 10)
        payload = self._request("GET", "/leaderboard/rks/by-rank", params=params, retry=retry)
        if not isinstance(payload, dict):
            raise DecodeError("排名响应不是对象", endpoint="/leaderboard/rks/by-rank")
        return payload

    def song_updates(self, *, retry: bool = True) -> list[Any]:
        """新曲速递。原 ``/song-updates``，响应是**数组**。"""
        payload = self._request("GET", "/song-updates", retry=retry)
        if not isinstance(payload, list):
            raise DecodeError(
                f"新曲速递响应应为数组，实际 {type(payload).__name__}", endpoint="/song-updates"
            )
        return payload


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def _backoff(attempt: int) -> float:
    """第 ``attempt`` 次重试前等多久。原实现：``delay * factor**(attempt-1)`` 加抖动。"""
    import random

    base = BASE_DELAY * (BACKOFF ** (attempt - 1))
    return max(0.0, base * (1 + JITTER * (2 * random.random() - 1)))


def _error_message(payload: bytes, status: int) -> str:
    """从错误响应里挖 ``detail`` / ``message`` / ``error``，挖不到就用状态码。"""
    text = ""
    try:
        text = payload.decode("utf-8", errors="replace").strip()
    except Exception:  # noqa: BLE001
        text = ""
    if text:
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            for key in ("detail", "message", "error", "msg"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    return f"{value.strip()}（HTTP {status}）"
        if len(text) <= 200:
            return f"HTTP {status}：{text}"
    return f"请求失败，HTTP {status}"


def _require_token(token: str) -> str:
    value = (token or "").strip()
    if not value:
        raise ValidationError("sessionToken 不能为空", "sessionToken", token)
    return value


def _require_version(version: str) -> str:
    value = (version or "cn").strip().lower()
    if value not in {"cn", "global"}:
        raise ValidationError("taptapVersion 必须是 cn 或 global", "taptapVersion", version)
    return value


def parse_song_image_response(raw: str) -> dict[str, Any]:
    """判断 ``/image/song`` 的响应是「图」还是「候选列表」。

    原实现：`json.loads` 成功且含 ``candidates`` → 候选列表；否则当 SVG 文本。
    这里保持同一判据，但返回**结构化结论**而不是让调用方自己 try/except。
    """
    text = (raw or "").strip()
    if not text:
        return {"kind": "empty", "candidates": []}
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict) and "candidates" in data:
            candidates = data.get("candidates") or []
            return {
                "kind": "candidates",
                "candidates": [
                    {"id": str(item.get("id") or ""), "name": str(item.get("name") or "")}
                    for item in candidates
                    if isinstance(item, dict)
                ],
            }
    kind = "svg" if text.lstrip().startswith("<svg") or "<svg" in text[:200] else "text"
    return {"kind": kind, "content": text, "size": len(text)}


__all__ = [
    "API_PATHS",
    "BASE_DELAY",
    "BACKOFF",
    "DEFAULT_BASE_URL",
    "JITTER",
    "MAX_ATTEMPTS",
    "RETRY_STATUSES",
    "ApiStats",
    "ApiStatusError",
    "DecodeError",
    "NetworkError",
    "PhigrosApiError",
    "PhigrosClient",
    "RateLimitError",
    "RateLimiter",
    "ValidationError",
    "parse_song_image_response",
]

#: 端点清单（README 与 `phi_metrics` 共用）
API_PATHS: dict[str, str] = {
    "save": "POST /save",
    "rks_history": "POST /rks/history",
    "bestn_image": "POST /image/bn",
    "song_image": "POST /image/song",
    "search": "GET /songs/search",
    "leaderboard": "GET /leaderboard/rks/top",
    "by_rank": "GET /leaderboard/rks/by-rank",
    "updates": "GET /song-updates",
}
