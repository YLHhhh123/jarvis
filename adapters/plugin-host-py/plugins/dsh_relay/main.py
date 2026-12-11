"""DSH 中转服务（由 `astrbot_plugin_dsh_relay` v1.0.0 移植）。

# 原插件解决什么问题

在 AstrBot 那台机器上托管一个公网可达的 HTTP 中转端点，让手机 / DSH 桌面端 /
任意 curl 脚本通过它交换「命令」与「状态」—— 双方都不用暴露入站端口。

通道模型：一个 `channel` 就是一个隔离的消息域（名字兼密钥）。端点：

    GET  /api/health     健康检查
    GET  /api/info       通道统计
    GET  /api/state      读状态快照 + 一次性取走结果
    POST /api/state      写状态快照
    GET|POST /api/command  命令入队
    GET  /api/poll       拉取并消费待执行命令
    POST /api/result     回报命令结果
    GET  /api/result?id=  按 id 非消耗式读单个结果（同步等待用）
    GET  /               手机端控制面板（relay.html）

# AstrBot 的什么机制迫使它那样实现

1. **服务本体是 Node。** `relay-server.js` 是插件目录里自带的 289 行文件，
   AstrBot 只负责 `asyncio.create_subprocess_exec` 把它拉起来、写
   `relay-config.json`、`SIGTERM` 停掉。所以插件的
   `_ensure_started()` / `_stop()` 全是进程管理。
2. **HTTP 调用绕了个 curl。** `_http()` 组装 `curl -s -m N -X GET <url>
   -H "x-api-key: ..."`，`--data-binary @-` 从 stdin 喂 body。
   为什么不用 aiohttp？因为它只想要「发个请求拿 JSON」，
   而 curl 不用处理会话生命周期 —— 代价是多一次进程创建。
3. **AstrBot 的插件有 `initialize` / `terminate` 生命周期钩子。**
   所以 `initialize()` 里拉起子进程、`terminate()` 里 `SIGTERM`。
   这是它敢「插件即服务」的前提。
4. **配置靠写 JSON 文件传给子进程。** `RELAY_CONFIG` 环境变量指过去。

# Jarvis 里换成什么

- **服务本体用标准库重写。** `http.server.ThreadingHTTPServer` +
  `threading`，零依赖。端点语义逐条对齐（见上面那张表），
  包括「poll 一次性消费」「result 按 id 非消耗读」这两个容易搞错的语义。
- **不再起子进程，也没有 curl。** 服务在插件进程内跑一个线程；
  自检直接调 `RelayServer.handle_api()` 的纯函数版本，不发 HTTP。
  `relay_command` / `relay_health` 也走本地函数 —— 少了 curl 那层，
  错误信息也从「curl 返回空」变成具体异常。
- **生命周期靠 `start()` / `stop()` + `atexit`。** 宿主 `loader` 只做
  `record.cls()` 无参实例化，没有 AstrBot 的 `initialize` 钩子，
  所以服务用**懒启动**：第一次用到（工具调用）时起线程，
  并注册 `atexit` 保证进程退出时 `shutdown()`。
  `threading.Thread(daemon=True)` 保证不阻塞退出。
- **端口占用要能干净报错。** `bind` 失败（端口被占）不能抛到模块导入期，
  否则整个插件被 loader 判为加载失败 —— 改成 `start()` 返回错误字符串。
- **`relay.html` 控制面板不搬。** 那是一个 13000 字节的前端页面，
  靠浏览器的交互式 JS 工作；本移植只做 API。
  `GET /` 返回一句说明，指向 API 端点列表。

# 状态

complete —— 8 个 API 端点、通道隔离、API Key 认证、命令队列、
一次性消费 / 非消耗读两种取结果语义、健康统计、优雅关闭全部实现。
唯一没搬的是控制面板前端（`relay.html`），它是可选 UI，不影响中转能力。
"""

from __future__ import annotations

import atexit
import json
import os
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "dsh_relay"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: 原插件的默认端口与默认密钥（`_build_config` 里写死的）。
DEFAULT_PORT = 8787
DEFAULT_API_KEY = "pHJ0qdiWrFsVascdXlDZLp7qO7d87EAcXt48"
DEFAULT_CHANNEL = "dsh-mobile"

#: 请求体上限。原 Node 版是 2 MiB。
MAX_BODY_BYTES = 2 * 1024 * 1024

#: 通道名长度上限（Node 版 `getChannel` 里判的 128）。
MAX_CHANNEL_LEN = 128

#: `cmd` 字段长度上限（Node 版 `slice(0, 64)`）。
MAX_CMD_LEN = 64

#: 一次 `stop()` 等多少秒让在跑的请求收尾。
SHUTDOWN_GRACE = 3.0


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


class RelayError(RuntimeError):
    """中转服务相关的可预期失败。人话。"""


# ---------------------------------------------------------------------------
# 通道与状态（纯内存，与 Node 版的结构一一对应）
# ---------------------------------------------------------------------------


@dataclass
class Channel:
    """一个通道。对应 Node 版 `channels` Map 里的 value。"""

    queue: list[dict] = field(default_factory=list)
    results: dict[str, Any] = field(default_factory=dict)
    state: Any = None
    seen_at: float = field(default_factory=time.time)
    commands: int = 0
    has_state: bool = False

    def touch(self) -> None:
        self.seen_at = time.time()


class RelayStore:
    """通道表 + 命令 id 分配 + 启动时间。**纯内存，线程安全。**

    Node 版是单线程事件循环，所以没有锁。这里 `ThreadingHTTPServer`
    每个请求一个线程，必须加锁 —— 否则 poll 与 command 并发会丢命令。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._channels: dict[str, Channel] = {}
        self._next_cmd_id = 1
        self.started_at = time.time()

    # -- 通道 -------------------------------------------------------------

    def get_channel(self, name: str) -> Channel | None:
        """取（或建）通道。名字非法返回 None —— 对应 Node 版返回 undefined。"""
        if not name or not isinstance(name, str) or len(name) > MAX_CHANNEL_LEN:
            return None
        with self._lock:
            channel = self._channels.get(name)
            if channel is None:
                channel = Channel()
                self._channels[name] = channel
            channel.touch()
            return channel

    def channel_count(self) -> int:
        with self._lock:
            return len(self._channels)

    def channel_infos(self) -> list[dict]:
        """`/api/info` 的通道列表，按最后活跃时间倒序（Node 版同序）。"""
        with self._lock:
            items = [
                {
                    "channel": name,
                    "queueDepth": len(channel.queue),
                    "pendingResults": len(channel.results),
                    "commands": channel.commands,
                    "lastSeenAt": channel.seen_at,
                    "hasState": channel.has_state,
                }
                for name, channel in self._channels.items()
            ]
        items.sort(key=lambda item: item["lastSeenAt"], reverse=True)
        return items

    # -- 命令 -------------------------------------------------------------

    def enqueue(self, channel: Channel, cmd: str, args: Any) -> dict:
        """命令入队，返回 `{id, queued, cmd}`。"""
        with self._lock:
            cmd_id = f"cmd-{self._next_cmd_id}"
            self._next_cmd_id += 1
            channel.queue.append({"id": cmd_id, "cmd": cmd, "args": args, "at": time.time()})
            channel.commands += 1
            channel.touch()
            return {"id": cmd_id, "queued": True, "cmd": cmd}

    def poll(self, channel: Channel) -> list[dict]:
        """拉取并**清空**队列（一次性消费）。"""
        with self._lock:
            drained = list(channel.queue)
            channel.queue = []
            channel.touch()
            return drained

    def put_result(self, channel: Channel, cmd_id: str, result: Any) -> None:
        with self._lock:
            channel.results[cmd_id] = result
            channel.touch()

    def get_result(self, channel: Channel, cmd_id: str) -> dict:
        """按 id 读结果，**不消耗**（Node 版 `/api/result` 的语义）。"""
        with self._lock:
            if cmd_id in channel.results:
                return {"found": True, "id": cmd_id, "result": channel.results[cmd_id]}
            return {"found": False, "id": cmd_id}

    def take_results(self, channel: Channel) -> list[dict]:
        """取走全部结果并清空（Node 版 `/api/state` 里的 results）。"""
        with self._lock:
            drained = [{"id": key, "result": value} for key, value in channel.results.items()]
            channel.results.clear()
            channel.touch()
            return drained

    def set_state(self, channel: Channel, state: Any) -> None:
        with self._lock:
            channel.state = state
            channel.has_state = True
            channel.touch()

    def get_state(self, channel: Channel) -> Any:
        with self._lock:
            return channel.state

    # -- 统计 -------------------------------------------------------------

    def health(self, *, api_key_enabled: bool) -> dict:
        return {
            "ok": True,
            "service": "dsh-relay",
            "uptimeSec": int(time.time() - self.started_at),
            "channels": self.channel_count(),
            "apiKeyEnabled": api_key_enabled,
            "time": _now_iso(),
        }

    def info(self, *, api_key_enabled: bool) -> dict:
        return {
            "service": "dsh-relay",
            "version": 2,
            "apiKeyEnabled": api_key_enabled,
            "uptimeSec": int(time.time() - self.started_at),
            "channels": self.channel_infos(),
            "time": _now_iso(),
        }


def _now_iso() -> str:
    """ISO8601（UTC，带 Z）。Node 版 `new Date().toISOString()` 的形状。"""
    import datetime

    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


# ---------------------------------------------------------------------------
# 纯逻辑路由：不碰 socket，测试直接调它
# ---------------------------------------------------------------------------


@dataclass
class RelayRequest:
    """一个已解析的请求。由 HTTP handler 或本地调用方填。"""

    method: str
    path: str
    query: dict[str, str] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    body: str = ""


@dataclass
class RelayResponse:
    status: int
    payload: Any = None
    text: str = ""
    content_type: str = "application/json; charset=utf-8"

    def as_json(self) -> dict:
        return {"status": self.status, "payload": self.payload, "text": self.text}


def _lower_headers(headers: dict[str, str]) -> dict[str, str]:
    return {str(k).lower(): str(v) for k, v in (headers or {}).items()}


class RelayApi:
    """把请求映射成响应的纯函数集合。**没有 socket，没有线程。**

    与 Node 版 `handleApi()` 逐条对齐，包括 401 的 `hint`、
    `missing or invalid channel` 的 400、405 的方法检查顺序。
    """

    def __init__(self, store: RelayStore, *, api_key: str = "") -> None:
        self.store = store
        self.api_key = api_key or ""

    # -- 认证 -------------------------------------------------------------

    def authorized(self, request: RelayRequest) -> bool:
        """没配 API Key 就全放行；配了则查头或 `?api_key=`。"""
        if not self.api_key:
            return True
        headers = _lower_headers(request.headers)
        got = headers.get("x-api-key") or request.query.get("api_key") or ""
        return got == self.api_key

    # -- 分发 -------------------------------------------------------------

    def handle(self, request: RelayRequest) -> RelayResponse:
        """一个 `/api/*` 请求的完整处理。返回 `RelayResponse`。"""
        if not self.authorized(request):
            return RelayResponse(
                401, {"error": "unauthorized", "hint": "missing or wrong x-api-key"}
            )

        headers = _lower_headers(request.headers)
        channel_name = headers.get("x-channel") or request.query.get("channel") or ""
        path = request.path
        method = request.method.upper()

        # -- 健康检查 / 服务器信息：不需要通道 --
        if method == "GET" and path == "/api/health":
            return RelayResponse(200, self.store.health(api_key_enabled=bool(self.api_key)))
        if method == "GET" and path == "/api/info":
            return RelayResponse(200, self.store.info(api_key_enabled=bool(self.api_key)))

        channel = self.store.get_channel(channel_name)
        if channel is None:
            return RelayResponse(400, {"error": "missing or invalid channel"})

        # -- 状态读：快照 + 一次性取走结果 --
        if method == "GET" and path == "/api/state":
            return RelayResponse(
                200, {"state": self.store.get_state(channel), "results": self.store.take_results(channel)}
            )

        # -- 状态写 --
        if method == "POST" and path == "/api/state":
            body = _parse_json(request.body)
            if body is None:
                return RelayResponse(400, {"error": "invalid json body"})
            self.store.set_state(channel, body.get("state") if isinstance(body, dict) else None)
            return RelayResponse(200, {"ok": True})

        # -- 命令入队（GET 与 POST 都支持） --
        if path == "/api/command":
            return self._command(request, channel, method)

        # -- 命令拉取：一次性消费 --
        if method == "GET" and path == "/api/poll":
            return RelayResponse(200, {"commands": self.store.poll(channel)})

        # -- 结果回报 --
        if method == "POST" and path == "/api/result":
            body = _parse_json(request.body)
            if body is None:
                return RelayResponse(400, {"error": "invalid json body"})
            cmd_id = body.get("id") if isinstance(body, dict) else ""
            if not isinstance(cmd_id, str) or not cmd_id:
                return RelayResponse(400, {"error": "id required"})
            self.store.put_result(channel, cmd_id, body.get("result"))
            return RelayResponse(200, {"ok": True})

        # -- 按 id 精确读（非消耗式，供同步等待） --
        if method == "GET" and path == "/api/result":
            cmd_id = request.query.get("id") or ""
            if not cmd_id:
                return RelayResponse(400, {"error": "id required"})
            return RelayResponse(200, self.store.get_result(channel, cmd_id))

        return RelayResponse(404, {"error": "not found"})

    def _command(self, request: RelayRequest, channel: Channel, method: str) -> RelayResponse:
        cmd = ""
        args: Any = None
        if method == "POST":
            body = _parse_json(request.body)
            if body is None:
                return RelayResponse(400, {"error": "invalid json body"})
            raw_cmd = body.get("cmd") if isinstance(body, dict) else ""
            cmd = raw_cmd[:MAX_CMD_LEN] if isinstance(raw_cmd, str) else ""
            args = body.get("args") if isinstance(body, dict) else None
        elif method == "GET":
            cmd = (request.query.get("cmd") or "")[:MAX_CMD_LEN]
            raw_args = request.query.get("args")
            if raw_args:
                parsed = _parse_json(raw_args)
                if parsed is None:
                    return RelayResponse(400, {"error": "args must be a JSON string"})
                args = parsed
        else:
            return RelayResponse(405, {"error": "method not allowed"})

        if not cmd:
            return RelayResponse(400, {"error": "cmd required"})
        return RelayResponse(200, self.store.enqueue(channel, cmd, args))


def _parse_json(text: str) -> Any:
    if not text or not text.strip():
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------


class RelayHTTPServer(ThreadingHTTPServer):
    """专用 server 类。

    `allow_reuse_address = False` 是刻意的：`HTTPServer` 默认继承
    `socketserver.TCPServer.allow_reuse_address = 1`，在 Windows 上
    `SO_REUSEADDR` 允许**两个进程绑同一个端口**（后来的那个直接劫持），
    于是「端口被占」不会报错，而是请求随机落到其中一个实例上。
    中转服务只该有一个，所以显式关掉，让第二次 bind 拿到明确错误。
    """

    allow_reuse_address = False
    daemon_threads = True


def make_handler(api: RelayApi):
    """造一个 `BaseHTTPRequestHandler` 子类，绑到 `api` 上。"""

    class Handler(BaseHTTPRequestHandler):
        server_version = "dsh-relay/0.1.0"

        def do_OPTIONS(self):  # noqa: N802
            # CORS 预检。Node 版返回 204 + 三个 allow 头。
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, x-channel, x-api-key")
            self.end_headers()

        def do_GET(self):  # noqa: N802
            self._handle("GET")

        def do_POST(self):  # noqa: N802
            self._handle("POST")

        def _handle(self, method: str) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            pathname = parsed.path
            query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
            headers = {k: v for k, v in self.headers.items()}

            if not pathname.startswith("/api/"):
                self._send_root(pathname, method)
                return

            body = ""
            if method == "POST":
                length = _as_int(headers.get("Content-Length"), 0)
                if length > MAX_BODY_BYTES:
                    self._send_json(413, {"error": "body too large"})
                    return
                raw = self.rfile.read(length) if length > 0 else b""
                body = raw.decode("utf-8", errors="replace")

            response = api.handle(
                RelayRequest(method=method, path=pathname, query=query, headers=headers, body=body)
            )
            if response.payload is None and response.text:
                self._send_text(response.status, response.text, response.content_type)
            else:
                self._send_json(response.status, response.payload)

        def _send_root(self, pathname: str, method: str) -> None:
            """`GET /` 不再返回控制面板（那是一个前端页面），改返回 API 说明。"""
            if method == "GET" and pathname in ("/", "/index.html"):
                self._send_text(
                    200,
                    "dsh-relay（jarvis 移植版）\n"
                    "控制面板（原 relay.html）未移植。API 端点：\n"
                    "  GET  /api/health\n  GET  /api/info\n"
                    "  GET  /api/state        POST /api/state\n"
                    "  GET|POST /api/command\n  GET  /api/poll\n"
                    "  POST /api/result       GET  /api/result?id=\n"
                    "所有 /api/* 需要 x-channel 头（或 ?channel=），"
                    "配置了 api_key 时还需要 x-api-key 头。\n",
                )
                return
            self._send_json(404, {"error": "not found"})

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_text(self, status: int, text: str, ctype: str = "text/plain; charset=utf-8") -> None:
            body = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:
            # 走 stderr —— 宿主的 stdout 是协议流，混一行日志就是坏帧。
            import sys

            sys.stderr.write("[dsh-relay] " + (fmt % args) + "\n")
            sys.stderr.flush()

    return Handler


class RelayServer:
    """把 `RelayApi` + `ThreadingHTTPServer` 装进一个后台线程。

    生命周期：`start()` 起线程 → `stop()` 停。两者都可重复调用（幂等），
    因为宿主没有 AstrBot 那样的 `initialize` / `terminate` 钩子，
    懒启动 + `atexit` 是这里的替代品。
    """

    def __init__(
        self,
        *,
        port: int = DEFAULT_PORT,
        api_key: str = "",
        host: str = "0.0.0.0",
        store: RelayStore | None = None,
    ) -> None:
        self.port = port
        self.host = host
        self.api_key = api_key or ""
        self.store = store if store is not None else RelayStore()
        self.api = RelayApi(self.store, api_key=self.api_key)
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    # -- 生命周期 ---------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._httpd is not None

    @property
    def bound_port(self) -> int:
        """实际监听端口（`port=0` 时由内核分配，测试要用）。"""
        if self._httpd is None:
            return 0
        return self._httpd.server_address[1]

    def start(self) -> str | None:
        """起服务。成功返回 None，失败返回人话错误（**不抛异常**）。

        为什么吞异常：这个函数会在模块加载后第一次工具调用时跑，
        抛出去会让宿主把整条工具调用记成 `panic`，而「端口被占」
        是最常见的、用户自己能修的失败。
        """
        with self._lock:
            if self._httpd is not None:
                return None
            try:
                httpd = RelayHTTPServer((self.host, self.port), make_handler(self.api))
            except OSError as exc:
                return f"端口 {self.port} 起不来（{exc}）。换个端口或先停掉占用的进程。"
            self._httpd = httpd
            self._thread = threading.Thread(
                target=httpd.serve_forever, name="dsh-relay", daemon=True
            )
            self._thread.start()
            return None

    def stop(self, *, grace: float = SHUTDOWN_GRACE) -> None:
        """停服务。幂等 —— 没起过就什么都不做。"""
        with self._lock:
            httpd = self._httpd
            thread = self._thread
            self._httpd = None
            self._thread = None
        if httpd is None:
            return
        try:
            httpd.shutdown()
        except Exception:  # pragma: no cover - 已经停了
            pass
        try:
            httpd.server_close()
        except Exception:  # pragma: no cover
            pass
        if thread is not None:
            thread.join(timeout=grace)

    def restart(self) -> str | None:
        self.stop()
        return self.start()

    def base_url(self) -> str:
        """人看的地址。监听 0.0.0.0 时给 `<本机>` 而不是 0.0.0.0。"""
        port = self.bound_port or self.port
        host = "<本机>" if self.host in ("0.0.0.0", "", "::") else self.host
        return f"http://{host}:{port}"

    # -- 本地直调（不起 HTTP，也不走 curl） -------------------------------

    def call(
        self,
        method: str,
        path: str,
        *,
        channel: str = "",
        query: dict[str, str] | None = None,
        body: Any = None,
    ) -> dict:
        """在进程内直接调 `RelayApi`。返回 `{"status":..., "payload":...}`。

        这是原插件 `_http()` 的替代品：它 spawn 一个 curl 去打
        `127.0.0.1:port`，这里直接调函数。省掉进程创建，
        也让错误从「curl 返回空」变成具体异常。
        """
        q = dict(query or {})
        payload_text = json.dumps(body, ensure_ascii=False) if body is not None else ""
        request = RelayRequest(
            method=method.upper(),
            path=path,
            query=q,
            headers={"x-channel": channel, "x-api-key": self.api_key},
            body=payload_text,
        )
        response = self.api.handle(request)
        return response.as_json()


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


class DshRelayPlugin:
    """中转服务插件。服务是懒启动的。"""

    def __init__(self, config: dict | None = None, *, server: RelayServer | None = None) -> None:
        merged = _load_config()
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.config = merged

        self.port = _as_int(merged.get("port"), DEFAULT_PORT)
        if self.port <= 0 or self.port > 65535:
            self.port = DEFAULT_PORT
        self.api_key = str(merged.get("api_key") or "")
        self.host = str(merged.get("host") or "0.0.0.0")
        self.default_channel = str(merged.get("default_channel") or DEFAULT_CHANNEL)

        self.server = server or RelayServer(port=self.port, api_key=self.api_key, host=self.host)
        self._start_error: str | None = None
        self._atexit_registered = False

    # -- 生命周期 ---------------------------------------------------------

    def ensure_started(self) -> str | None:
        """确保服务在跑。注册 `atexit` 保证进程退出时收摊。"""
        if self.server.running:
            return None
        error = self.server.start()
        self._start_error = error
        if error is None and not self._atexit_registered:
            # 宿主没有 terminate 钩子：进程退出时停服务靠这个。
            atexit.register(self._safe_stop)
            self._atexit_registered = True
        return error

    def _safe_stop(self) -> None:
        try:
            self.server.stop()
        except Exception:  # pragma: no cover - 退出路径不该再抛
            pass

    def stop(self) -> None:
        self.server.stop()

    # -- 工具 -------------------------------------------------------------

    @tool(
        "relay_health",
        "查询 DSH 中转服务的健康状态：是否在线、监听端口、运行时长、通道数、API 认证是否开启。"
        "用户问「中转通不通 / 服务还活着吗」时调用。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def relay_health(self, args):
        error = self.ensure_started()
        if error:
            return {"ok": False, "error": error}
        health = self.server.call("GET", "/api/health")
        info = self.server.call("GET", "/api/info")
        channels = [c["channel"] for c in (info.get("payload") or {}).get("channels", [])]
        return {
            "ok": True,
            "listening": self.server.base_url(),
            "bound_port": self.server.bound_port,
            "health": health.get("payload") or {},
            "channels": channels,
        }

    @tool(
        "relay_status",
        "中转服务的详细状态：监听地址、通道明细（队列深度/待取结果/命令数/最后活跃）。"
        "想看每个通道在干什么时调用。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def relay_status(self, args):
        error = self.ensure_started()
        if error:
            return {"ok": False, "error": error}
        info = self.server.call("GET", "/api/info")
        return {
            "ok": True,
            "listening": self.server.base_url(),
            "default_channel": self.default_channel,
            "payload": info.get("payload") or {},
        }

    @tool(
        "relay_command",
        "向中转服务的一个通道下发命令（入队）。命令由对端下一次 /api/poll 取走执行。"
        "cmd 例：overview / sessions / prompt；args 是参数对象，可省略。",
        {
            "type": "object",
            "properties": {
                "cmd": {"type": "string", "description": "命令名"},
                "args": {"type": "object", "description": "命令参数对象，可省略"},
                "channel": {"type": "string", "description": "通道名，可省略（用默认通道）"},
            },
            "required": ["cmd"],
        },
    )
    async def relay_command(self, args):
        error = self.ensure_started()
        if error:
            return {"ok": False, "error": error}
        cmd = str(args.get("cmd") or "").strip()
        if not cmd:
            return {"ok": False, "error": "cmd 不能为空"}
        channel = str(args.get("channel") or "").strip() or self.default_channel
        cmd_args = args.get("args")
        if cmd_args is not None and not isinstance(cmd_args, dict):
            return {"ok": False, "error": "args 必须是对象（JSON object）"}

        body: dict = {"cmd": cmd}
        if cmd_args is not None:
            body["args"] = cmd_args
        result = self.server.call("POST", "/api/command", channel=channel, body=body)
        payload = result.get("payload") or {}
        if result.get("status") != 200:
            return {
                "ok": False,
                "error": payload.get("error") or f"HTTP {result.get('status')}",
                "channel": channel,
            }
        return {"ok": True, "channel": channel, **payload}

    @tool(
        "relay_poll",
        "从某个通道拉取并**消费**待执行命令（对端执行者用）。取完队列就空了。"
        "这是给「对端」用的，一般不要在同一侧调 —— 会把要执行的命令取走。",
        {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "description": "通道名，可省略"},
            },
            "required": [],
        },
    )
    async def relay_poll(self, args):
        error = self.ensure_started()
        if error:
            return {"ok": False, "error": error}
        channel = str(args.get("channel") or "").strip() or self.default_channel
        result = self.server.call("GET", "/api/poll", channel=channel)
        return {
            "ok": result.get("status") == 200,
            "channel": channel,
            "commands": (result.get("payload") or {}).get("commands", []),
        }

    @tool(
        "relay_push_result",
        "把一条命令的执行结果写进通道，供发起方用 relay_result 或 /api/state 取。",
        {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "命令 id（形如 cmd-1）"},
                "result": {"description": "结果，任意 JSON 值"},
                "channel": {"type": "string", "description": "通道名，可省略"},
            },
            "required": ["id"],
        },
    )
    async def relay_push_result(self, args):
        error = self.ensure_started()
        if error:
            return {"ok": False, "error": error}
        cmd_id = str(args.get("id") or "").strip()
        if not cmd_id:
            return {"ok": False, "error": "id 不能为空"}
        channel = str(args.get("channel") or "").strip() or self.default_channel
        result = self.server.call(
            "POST",
            "/api/result",
            channel=channel,
            body={"id": cmd_id, "result": args.get("result")},
        )
        return {"ok": result.get("status") == 200, "channel": channel, "id": cmd_id}

    @tool(
        "relay_result",
        "按 id 读一条命令的结果。**不消耗**（与 relay_state 的一次性取走不同），"
        "所以可以反复轮询等待。",
        {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "命令 id"},
                "channel": {"type": "string", "description": "通道名，可省略"},
            },
            "required": ["id"],
        },
    )
    async def relay_result(self, args):
        error = self.ensure_started()
        if error:
            return {"ok": False, "error": error}
        cmd_id = str(args.get("id") or "").strip()
        if not cmd_id:
            return {"ok": False, "error": "id 不能为空"}
        channel = str(args.get("channel") or "").strip() or self.default_channel
        result = self.server.call(
            "GET", "/api/result", channel=channel, query={"id": cmd_id}
        )
        payload = result.get("payload") or {}
        return {
            "ok": True,
            "channel": channel,
            "found": bool(payload.get("found")),
            "id": cmd_id,
            "result": payload.get("result"),
        }

    @tool(
        "relay_state",
        "读通道的状态快照，并**一次性取走全部未读命令结果**。"
        "对端写进 /api/state 的内容在这里读到。",
        {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "description": "通道名，可省略"},
            },
            "required": [],
        },
    )
    async def relay_state(self, args):
        error = self.ensure_started()
        if error:
            return {"ok": False, "error": error}
        channel = str(args.get("channel") or "").strip() or self.default_channel
        result = self.server.call("GET", "/api/state", channel=channel)
        payload = result.get("payload") or {}
        return {
            "ok": True,
            "channel": channel,
            "state": payload.get("state"),
            "results": payload.get("results", []),
        }

    @tool(
        "relay_restart",
        "重启中转服务（停掉再起）。改了端口/密钥之后需要它。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def relay_restart(self, args):
        error = self.server.restart()
        self._start_error = error
        if error:
            return {"ok": False, "error": error}
        return {"ok": True, "listening": self.server.base_url(), "bound_port": self.server.bound_port}

    @tool(
        "relay_help",
        "返回中转服务的端点清单与认证方式。用户问「怎么连 / 有哪些接口」时调用。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def relay_help(self, args):
        error = self.ensure_started()
        payload = {
            "ok": True,
            "listening": self.server.base_url() if self.server.running else f"http://<本机>:{self.port}",
            "auth": "x-api-key 头（或 ?api_key=）" if self.api_key else "未启用（通道名即凭据）",
            "channel_header": "x-channel（或 ?channel=）",
            "endpoints": [
                "GET /api/health",
                "GET /api/info",
                "GET /api/state        POST /api/state",
                "GET|POST /api/command",
                "GET /api/poll",
                "POST /api/result      GET /api/result?id=",
            ],
            "control_panel": "未移植（原 relay.html 是前端页面）",
        }
        if error:
            payload["ok"] = False
            payload["error"] = error
        return payload


DshRelayPlugin = plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="托管一个 HTTP 中转 API 服务：通道隔离下的命令/状态交换（标准库实现）",
    capabilities=[plugin_api.CAP_TOOLS],
)(DshRelayPlugin)
