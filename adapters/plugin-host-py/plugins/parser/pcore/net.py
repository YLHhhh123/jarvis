"""HTTP 层：``urllib.request`` 的薄封装。

# 为什么不直接用 urllib

``urllib.error.HTTPError`` **本身就是响应对象**（可以 ``.read()``、``.headers``），
不读不关会漏 socket；而 ``urllib`` 默认不跟随重定向、不带超时、POST 表单
要自己 encode。原插件用 ``aiohttp`` 时这些都不用操心，搬到标准库就全暴露了。

这一层只做四件事，语义判断留给上层：

1. ``get`` / ``post`` —— 统一超时、UA、重定向开关；
2. 把网络层异常收敛成 ``TransportError``（``status is None``）；
3. 把非 2xx 收敛成 ``StatusError``（带 ``status`` 与 body 前 200 字）；
4. ``json_of`` —— 从响应体里解 JSON，解不动抛 ``DecodeError``。

# 为什么带 ``FileCookieJar`` 而不是 dict

抖音/B站/小红书都靠 Cookie 走（ttwid、SESSDATA、web_session）。原插件的
``CookieJar`` 是一个 dict + 正则解析 ``Set-Cookie``。这里用 ``http.cookiejar``
的标准实现，落到 ``cookiejar.LWPCookieJar`` 文件里，进程重启不丢。

# 测试怎么打桩

测试**不连外网**：起 ``http.server`` 在 127.0.0.1 上，把 ``base_url`` 指过去。
"""

from __future__ import annotations

import gzip
import io
import json
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass, field
from typing import Any, Mapping

#: 原插件 ``core/constants.py`` 的三套 UA，逐字照抄。
COMMON_HEADER: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; WOW64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/55.0.2883.87 UBrowser/6.2.4098.3 Safari/537.36"
    )
}
IOS_HEADER: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1 Edg/132.0.0.0"
    )
}
ANDROID_HEADER: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 15; SM-G998B) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/132.0.0.0 Mobile Safari/537.36 Edg/132.0.0.0"
    )
}

#: 默认超时（秒）。原插件 ``common_timeout`` 默认 20。
DEFAULT_TIMEOUT = 20.0


class HttpError(RuntimeError):
    """HTTP 层异常的基类。`status` 为 None 表示没拿到响应。"""

    status: int | None = None

    def __init__(self, message: str, *, status: int | None = None, body: bytes = b"") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class TransportError(HttpError):
    """连不上 / 超时 / DNS 失败。``status`` 恒为 None。"""


class StatusError(HttpError):
    """拿到了非 2xx 响应。"""


class DecodeError(HttpError):
    """响应体不是合法 JSON（或不是期望的编码）。"""


@dataclass(slots=True)
class Response:
    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)
    url: str = ""

    @property
    def text(self) -> str:
        """尽量按 UTF-8 解；解不动用 ``latin-1`` 兜（永不抛）。"""
        charset = "utf-8"
        ct = self.headers.get("content-type", "").lower()
        if "charset=" in ct:
            charset = ct.split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
        try:
            return self.body.decode(charset, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        try:
            return json.loads(self.text)
        except (ValueError, UnicodeDecodeError) as exc:
            raise DecodeError(
                f"响应不是 JSON：{exc}",
                status=self.status,
                body=self.body[:200],
            ) from exc

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name.lower(), default)


def _decode_body(raw: bytes, encoding: str) -> bytes:
    """处理 gzip/deflate。urllib 不自动解压，很多站默认 gzip。"""
    enc = (encoding or "").lower().strip()
    if enc == "gzip":
        try:
            return gzip.decompress(raw)
        except OSError:
            return raw
    if enc == "deflate":
        try:
            return zlib.decompress(raw)
        except zlib.error:
            try:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
            except zlib.error:
                return raw
    return raw


class Http:
    """一个可复用的 HTTP 客户端。

    ``opener`` 里挂了 ``CookieProcessor``，所以同一实例的 Cookie 自动累积 ——
    ttwid 那类「先 POST 拿 Cookie 再 GET」的链路不用手工搬。

    传 ``timeout=0`` 会关掉超时（测试里偶尔要这样）。
    """

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        headers: Mapping[str, str] | None = None,
        cookie_path: str = "",
        proxy: str = "",
    ) -> None:
        self.timeout = float(timeout)
        self.headers: dict[str, str] = dict(COMMON_HEADER)
        if headers:
            self.headers.update(headers)
        self.cookie_path = cookie_path
        self.proxy = proxy
        self._cookiejar = self._make_cookiejar(cookie_path)
        self._opener = self._make_opener(self._cookiejar, proxy)

    # -- 构造 ------------------------------------------------------------

    @staticmethod
    def _make_cookiejar(path: str):
        import http.cookiejar as cj

        if not path:
            return cj.CookieJar()
        jar = cj.LWPCookieJar(path)
        if path:
            try:
                jar.load(ignore_discard=True, ignore_expires=True)
            except (OSError, cj.LoadError):
                pass
        return jar

    def _make_opener(self, jar, proxy: str):
        import http.cookiejar as cj

        handlers: list[Any] = [urllib.request.HTTPCookieProcessor(jar)]
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        return urllib.request.build_opener(*handlers)

    def save_cookies(self) -> None:
        """把 Cookie 落盘。没配 ``cookie_path`` 时是空操作。"""
        if not self.cookie_path:
            return
        save = getattr(self._cookiejar, "save", None)
        if callable(save):
            try:
                save(ignore_discard=True, ignore_expires=True)
            except OSError:
                pass

    def cookie_header(self, domain: str = "") -> str:
        """拼一个 ``k=v; k=v`` 的 Cookie 头。``domain`` 非空时只取该域的。"""
        pairs: list[str] = []
        for cookie in self._cookiejar:
            if domain and not cookie.domain.endswith(domain):
                continue
            pairs.append(f"{cookie.name}={cookie.value}")
        return "; ".join(pairs)

    def set_cookie(self, name: str, value: str, domain: str = "") -> None:
        """手工塞一条 Cookie（配置项里的 ``cookies`` 字符串走这里）。"""
        import http.cookiejar as cj

        cookie = cj.Cookie(
            version=0,
            name=name,
            value=value,
            port=None,
            port_specified=False,
            domain=domain,
            domain_specified=bool(domain),
            domain_initial_dot=domain.startswith("."),
            path="/",
            path_specified=True,
            secure=False,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={},
            rfc2109=False,
        )
        self._cookiejar.set_cookie(cookie)

    def load_cookie_string(self, raw: str, domain: str = "") -> int:
        """把 ``a=b; c=d`` 塞进 jar，返回塞进去的条数。空串是 0 条。"""
        count = 0
        for chunk in (raw or "").split(";"):
            chunk = chunk.strip()
            if not chunk or "=" not in chunk:
                continue
            name, _, value = chunk.partition("=")
            name = name.strip()
            if not name:
                continue
            self.set_cookie(name, value.strip(), domain=domain)
            count += 1
        return count

    # -- 请求 ------------------------------------------------------------

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        data: bytes | None = None,
        json_body: Any = None,
        form: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        follow_redirects: bool = True,
        timeout: float | None = None,
    ) -> Response:
        """发一个请求。

        ``follow_redirects=False`` 时 3xx 原样返回（短链解析要用），
        否则交给 urllib 跟。
        """
        if params:
            query = urllib.parse.urlencode(dict(params), doseq=True)
            url = f"{url}{'&' if '?' in url else '?'}{query}"

        body = data
        outgoing: dict[str, str] = dict(self.headers)
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            outgoing["Content-Type"] = "application/json"
        elif form is not None:
            body = urllib.parse.urlencode(dict(form)).encode("utf-8")
            outgoing["Content-Type"] = "application/x-www-form-urlencoded"
        if headers:
            outgoing.update({k: v for k, v in headers.items() if v is not None})
        outgoing.setdefault("Accept-Encoding", "identity")

        req = urllib.request.Request(url, data=body, headers=outgoing, method=method.upper())

        opener = self._opener if follow_redirects else urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._cookiejar),
            _NoRedirect(),
        )

        effective_timeout = self.timeout if timeout is None else float(timeout)
        try:
            with opener.open(req, timeout=effective_timeout or None) as resp:
                raw = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                payload = _decode_body(raw, resp_headers.get("content-encoding", ""))
                return Response(
                    status=int(resp.status),
                    body=payload,
                    headers=resp_headers,
                    url=resp.geturl(),
                )
        except urllib.error.HTTPError as exc:
            raw = b""
            try:
                raw = exc.read()
            except OSError:
                pass
            payload = _decode_body(raw, "")
            return Response(
                status=int(exc.code),
                body=payload,
                headers={k.lower(): v for k, v in (exc.headers or {}).items()},
                url=url,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TransportError(f"请求失败 {url}: {exc}") from exc

    def get(self, url: str, **kwargs: Any) -> Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> Response:
        return self.request("POST", url, **kwargs)

    # -- 带状态检查的便捷入口 --------------------------------------------

    def fetch(
        self,
        url: str,
        *,
        method: str = "GET",
        expect: tuple[int, ...] = (200,),
        **kwargs: Any,
    ) -> Response:
        """发请求并要求状态码在 ``expect`` 里，否则抛 ``StatusError``。"""
        resp = self.request(method, url, **kwargs)
        if resp.status not in expect:
            raise StatusError(
                f"{method} {url} 返回 {resp.status}",
                status=resp.status,
                body=resp.body[:200],
            )
        return resp

    def fetch_json(
        self,
        url: str,
        *,
        method: str = "GET",
        expect: tuple[int, ...] = (200,),
        **kwargs: Any,
    ) -> Any:
        return self.fetch(url, method=method, expect=expect, **kwargs).json()

    def redirect_location(self, url: str, **kwargs: Any) -> str:
        """取单次重定向的 ``Location``。没有 Location 时返回空串。"""
        kwargs.setdefault("follow_redirects", False)
        resp = self.request("GET", url, **kwargs)
        return resp.header("location", "")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁止 urllib 自动跟随重定向。必须在 ``order`` 上压制默认处理器。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def parse_cookie_string(raw: str) -> dict[str, str]:
    """``a=b; c=d`` → ``{"a": "b", "c": "d"}``。原插件 ``CookieJar`` 的同名解析。"""
    out: dict[str, str] = {}
    for chunk in (raw or "").split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        name, _, value = chunk.partition("=")
        name = name.strip()
        if name:
            out[name] = value.strip()
    return out


def decode_text_file(data: bytes) -> tuple[str, str]:
    """把下载来的文件按 UTF-8 → GBK → latin-1 逐级尝试解码。

    原插件解析 HTML 时依赖 ``BeautifulSoup`` 自动嗅探编码；零依赖条件下
    只能靠这段兜底，顺序按国内站点实际情况排的。
    """
    for charset in ("utf-8", "gb18030", "latin-1"):
        try:
            return data.decode(charset), charset
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", errors="replace"), "latin-1"


__all__ = [
    "ANDROID_HEADER",
    "COMMON_HEADER",
    "DEFAULT_TIMEOUT",
    "DecodeError",
    "Http",
    "HttpError",
    "IOS_HEADER",
    "Response",
    "StatusError",
    "TransportError",
    "decode_text_file",
    "parse_cookie_string",
]
