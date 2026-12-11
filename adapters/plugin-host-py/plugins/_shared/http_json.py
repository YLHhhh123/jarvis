"""极薄的 JSON-over-HTTP 传输层。零第三方依赖，只用 ``urllib.request``。

# 为什么不直接用 urllib

``urllib.error.HTTPError`` **是响应对象**：不 ``read()`` 不 ``close()`` 会漏 socket。
而且非 2xx 的 body 形状各家不同 —— 调用方真正需要的是
``(status, payload)`` 与一条「带 status/code/message 的异常」，不是 URLError 的嵌套。

所以这里只做三件事：

1. 发请求（JSON 进、JSON 出）；
2. 把非 2xx 收敛成一个 ``HttpStatusError``（带 ``status`` / ``code`` / ``message``，
   后两者从 ``{"error": ..., "code": ...}`` 里取 —— Jarvis 全站都是这个形状）；
3. 把网络层异常收敛成 ``HttpTransportError``（``status is None``）。

**语义判断留给上层**：503 + ``kb_disabled`` 是不是「能力没开」、401 是不是鉴权问题，
只有具体客户端知道。这里不分。
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from typing import Any, Mapping


class HttpTransportError(RuntimeError):
    """没拿到 HTTP 响应（连不上、超时、DNS 失败）。``status`` 恒为 None。"""


class HttpStatusError(RuntimeError):
    """拿到了非 2xx 响应。``code`` / ``message`` 取自服务端的 ``{"error","code"}``。"""

    def __init__(self, status: int, message: str, *, code: str = "", raw: bytes = b"") -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.raw = raw


def request_json(
    base_url: str,
    method: str,
    path: str,
    *,
    body: Mapping[str, Any] | None = None,
    api_key: str = "",
    timeout: float = 15.0,
    headers: Mapping[str, str] | None = None,
) -> tuple[int, Any]:
    """发一个 JSON 请求，返回 ``(status, decoded)``；非 2xx 抛 ``HttpStatusError``。

    空响应体返回 ``{"status": status}`` —— 有些端点（比如 204）本来就没有 body，
    让调用方去 ``None`` 判空比自己脑补更糟。
    """
    url = f"{(base_url or '').rstrip('/')}{path}"
    data: bytes | None = None
    outgoing: dict[str, str] = {"Accept": "application/json"}
    if headers:
        outgoing.update({str(k): str(v) for k, v in headers.items()})
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        outgoing["Content-Type"] = "application/json"
    if api_key:
        outgoing["Authorization"] = f"Bearer {api_key}"

    request = urllib.request.Request(url, data=data, headers=outgoing, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", None)
            if status is None:  # pragma: no cover - 极老实现没有 .status
                status = response.getcode()
            raw = response.read()
    except urllib.error.HTTPError as exc:
        status = int(getattr(exc, "code", 0) or 0)
        raw = b""
        try:
            raw = exc.read()
        except Exception:  # noqa: BLE001 - 读不到 body 不该盖住 status
            raw = b""
        finally:
            try:
                exc.close()
            except Exception:  # noqa: BLE001
                pass
        code, message = _parse_error_body(raw)
        raise HttpStatusError(
            status,
            message or f"HTTP {status}",
            code=code,
            raw=raw,
        ) from None
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
        raise HttpTransportError(f"连不上 {url}：{exc}") from None

    if not raw:
        return int(status or 0), {"status": int(status or 0)}
    try:
        return int(status or 0), json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise HttpStatusError(
            int(status or 0),
            f"{method} {path} 返回的不是 JSON：{exc}",
            raw=raw,
        ) from None


def _parse_error_body(raw: bytes) -> tuple[str, str]:
    """从错误体里抠 ``(code, message)``。形状不对就返回空串。"""
    if not raw:
        return "", ""
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return "", raw[:300].decode("utf-8", "replace").strip()
    if not isinstance(payload, dict):
        return "", ""
    code = str(payload.get("code") or "")
    # Jarvis 统一的错误形状是 {"error": "...", "code": "..."}。
    message = str(payload.get("error") or payload.get("message") or "")
    return code, message


def quote_path(value: str) -> str:
    """路径段转义：id 是 UUID/短串，但要防调用方塞进 ``/`` 或空格。"""
    from urllib.parse import quote

    return quote(str(value), safe="")
