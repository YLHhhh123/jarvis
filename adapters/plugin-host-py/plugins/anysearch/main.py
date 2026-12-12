"""Anysearch 实时联网搜索（由 `astrbot_plugin_anysearch` v1.0.0 移植）。

# 原插件解决什么问题

给模型装一只「眼睛」：用户问「现在多少钱 / 今天有什么新闻 / 这篇网页讲了啥」时，
模型能自己上网查，而不是拿训练数据编。两条出口：

    /搜索 关键词                       ← 用户敲命令
    /搜索 extract https://...          ← 抓网页正文
    /搜索 batch 关键词1,关键词2         ← 批量并行搜

以及三个 LLM 工具（`anysearch_search` / `anysearch_extract` /
`anysearch_batch_search`），让模型在对话里主动调用。

# 上游协议：JSON-RPC over MCP

`api.anysearch.com/mcp` 是 **MCP 的 HTTP 端点**，不是 REST：

    POST {"jsonrpc":"2.0","id":1,"method":"tools/call",
          "params":{"name":"search","arguments":{"query":"…"}}}

响应里真正的正文在 `result.content[]` 中第一个 `type == "text"` 的 `text` 字段。
所以「搜索」和「抓正文」都是同一个端点、同一个方法，只换 `params.name`。
原插件的 `AnySearchClient` 就是这件事的 90 行封装。

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| `aiohttp` 是宿主依赖 | 插件直接用 `ClientSession`，`requirements.txt` 里只有一行 |
| `@filter.command` + `yield event.plain_result()` | 命令族是**生成器**，一次 yield 一条消息 |
| QQ 官方机器人单轮被动回复上限 5 条 | `_cap_chunks()`：超出的段合并进最后一条，绝不丢内容 |
| `event.get_group_id()` 判私聊/群聊 | 私聊默认分段、群聊默认不分段（避免刷屏） |
| `FunctionTool` 数据类 + `context.add_llm_tools()` | 工具是**实例**，`run(event, ...)` 拿事件 |

# Jarvis 里换成什么

- **`aiohttp` → `urllib.request`。** 宿主零第三方依赖；`urlopen(timeout=)` 够用。
- **三个 LLM 工具原样保留语义**，参数与 schema 照抄（`max_results` 夹紧
  1..100、`freshness` 只认 day/week/month/year、`content_types` 白名单过滤）。
- **`is_safe_http_url` 保留**：extract 的 URL 会交给上游抓取，先把内网/回环
  地址挡在本地，别让 `/搜索 extract http://127.0.0.1:8787/v1/kb/stats` 变成
  一次对外泄露。
- **分条发送降级为「返回分段数据」。** Jarvis 的 `on_llm_response` 只能返回
  一个 `text`，命令族也不存在，所以 `split_plain_text` / `cap_chunks` 作为
  **纯函数**保留（原插件的分段算法一字未改地移植），工具
  `anysearch_split_result` 把结果作为 `chunks` 数组交出去，由适配器决定怎么发。
  这不是「假装切分已生效」—— 切分本身算得对，只是发送权不在插件手里。
- **错误分三种人话**：HTTP 非 2xx / 连不上 / 返回不是 JSON，与原文的
  `AnySearchError` 单类型对齐，但逐条给出可复述的原因。

# 状态

complete —— 搜索、抓正文、批量搜索、URL 安全判定、结果分段全部可用且可测。
唯一与原文的差异是「分条发送」变成「返回分段数据」（见上）。
"""

from __future__ import annotations

import ipaddress
import json
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import urlparse

import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "anysearch"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: 上游 MCP 端点（原插件的 `AnySearchClient.endpoint`）。
DEFAULT_ENDPOINT = "https://api.anysearch.com/mcp"

#: 原 `_conf_schema.json` 的五个键 + 端点。
DEFAULTS: dict[str, Any] = {
    "endpoint": DEFAULT_ENDPOINT,
    "api_key": "",
    "timeout": 30,
    "command_result_chunk_size": 1200,
    "chunk_private_command_results": True,
    "chunk_group_command_results": False,
    "user_agent": f"jarvis-plugin-{PLUGIN_ID}/{VERSION}",
}

#: 上游支持的 nine 种内容类型（`tools.py: CONTENT_TYPES`）。
CONTENT_TYPES = frozenset(
    {"web", "news", "code", "doc", "academic", "data", "image", "video", "audio"}
)

#: `freshness` 的合法值。其它值一律丢弃 —— 上游收到未知枚举会报错。
FRESHNESS_VALUES = frozenset({"day", "week", "month", "year"})

#: 单次响应体上限。搜索结果 JSON 正常几十 KB；2 MiB 足够且能挡住异常大响应。
MAX_BODY_BYTES = 2 * 1024 * 1024

#: QQ 官方机器人单轮被动回复上限（原插件 `OFFICIAL_REPLY_QUOTA`）。
OFFICIAL_REPLY_QUOTA = 5


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


def _load_config() -> dict[str, Any]:
    """读同目录 `plugin.toml` 的 `[config]` 段（宿主不注入配置）。"""
    try:
        raw = (PLUGIN_DIR / "plugin.toml").read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001 - 坏清单不该让插件加载失败
        return {}
    section = data.get("config")
    if not isinstance(section, dict):
        return {}
    return {k: v for k, v in section.items() if not isinstance(v, dict)}


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "on", "yes", "开", "启用"):
            return True
        if lowered in ("0", "false", "off", "no", "关", "禁用"):
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _log(message: str, enabled: bool = False) -> None:
    """日志走 stderr —— stdout 是协议流。"""
    if enabled:
        sys.stderr.write(f"[{PLUGIN_ID}] {message}\n")
        sys.stderr.flush()


# ---------------------------------------------------------------------------
# 参数归一化（逐条对齐 `tools.py`）
# ---------------------------------------------------------------------------


def _split_csv(value: Any) -> list[str]:
    """list / JSON 数组文本 / 逗号分隔文本 → 字符串列表。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
    except json.JSONDecodeError:
        pass
    return [part.strip() for part in text.split(",") if part.strip()]


def clamp_max_results(value: Any, default: int = 5) -> int:
    """把 `max_results` 夹到 1..100。非法值退回 default。"""
    if isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(number, 100))


def normalize_content_types(value: Any) -> list[str]:
    """过滤成上游认识的类型；未知类型静默丢弃（上游会报错）。"""
    return [item for item in _split_csv(value) if item in CONTENT_TYPES]


def normalize_freshness(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in FRESHNESS_VALUES else ""


def is_safe_http_url(url: str) -> bool:
    """只放行公网 http(s) URL。

    原插件的判据原样保留：scheme 白名单 + 拒绝 localhost 与私有/回环/
    链路本地/组播/未指定地址。域名不做 DNS 解析 —— 这里挡的是「用户直接把
    内网地址贴进来」，不是「域名解析到内网」那种需要 egress 控制的场景
    （那要在宿主侧做，插件进程无权做）。
    """
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme not in {"http", "https"}:
        return False
    host = parsed.hostname
    if not host:
        return False
    if host.lower() in {"localhost", "localhost.localdomain"}:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
    )


# ---------------------------------------------------------------------------
# 上游客户端
# ---------------------------------------------------------------------------


class AnySearchError(RuntimeError):
    """AnySearch 调用失败。人话，能直接给模型复述。"""


class AnySearchClient:
    """`tools/call` 的 JSON-RPC 封装。同步阻塞（urllib 本来就没有异步版）。

    ``opener`` 是测试注入点；生产恒为 None（走 `urllib.request.urlopen`）。
    """

    def __init__(
        self,
        endpoint: str = DEFAULT_ENDPOINT,
        *,
        api_key: str = "",
        timeout: int = 30,
        user_agent: str = "",
        opener: Any = None,
    ) -> None:
        self.endpoint = str(endpoint or DEFAULT_ENDPOINT).strip() or DEFAULT_ENDPOINT
        self.api_key = str(api_key or "").strip()
        self.timeout = max(1, _as_int(timeout, 30))
        self.user_agent = user_agent or f"jarvis-plugin-{PLUGIN_ID}/{VERSION}"
        self._opener = opener

    # -- 传输 -------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": self.user_agent,
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _post(self, payload: Mapping[str, Any]) -> str:
        """POST 一个 JSON-RPC 请求，返回响应文本。非 2xx / 连不上 → AnySearchError。"""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.endpoint, data=body, headers=self._headers(), method="POST"
        )
        open_func = self._opener if self._opener is not None else urllib.request.urlopen
        try:
            with open_func(request, timeout=self.timeout) as response:
                raw = response.read(MAX_BODY_BYTES)
        except urllib.error.HTTPError as exc:
            # HTTPError 本身也是响应对象，不 close 会在 GC 时打 ResourceWarning。
            text = ""
            try:
                text = exc.read(MAX_BODY_BYTES).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001 - 读不到 body 不该盖住 status
                text = ""
            finally:
                close = getattr(exc, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:  # pragma: no cover
                        pass
            raise AnySearchError(
                f"AnySearch HTTP {exc.code}: {text[:300].strip() or exc.reason}"
            ) from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise AnySearchError(f"AnySearch 连接失败（{self.endpoint}）：{reason}") from None
        return raw.decode("utf-8", "replace")

    # -- JSON-RPC ---------------------------------------------------------

    def call_tool(self, tool_name: str, arguments: Mapping[str, Any] | None = None) -> str:
        """调一个 MCP 工具，返回它的文本正文。"""
        envelope = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": dict(arguments or {})},
        }
        text = self._post(envelope)
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise AnySearchError(f"AnySearch 返回的不是 JSON：{text[:300].strip()}") from exc
        if not isinstance(data, dict):
            raise AnySearchError(f"AnySearch 返回的结构不对：{text[:200].strip()}")

        error = data.get("error")
        if error is not None:
            if isinstance(error, dict):
                message = error.get("message") or json.dumps(error, ensure_ascii=False)
            else:
                message = str(error)
            raise AnySearchError(f"AnySearch API 错误：{message}")

        result = data.get("result") or {}
        content = result.get("content") if isinstance(result, dict) else None
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    return str(item.get("text", ""))
        return json.dumps(result, ensure_ascii=False, indent=2)

    # -- 业务方法（与原文逐条对齐） ---------------------------------------

    def search(
        self,
        query: str,
        *,
        max_results: int | None = None,
        freshness: str = "",
        content_types: list[str] | None = None,
    ) -> str:
        arguments: dict[str, Any] = {"query": query}
        if max_results is not None:
            arguments["max_results"] = max_results
        if freshness:
            arguments["freshness"] = freshness
        if content_types:
            arguments["content_types"] = content_types
        return self.call_tool("search", arguments)

    def vertical_search(
        self,
        query: str,
        *,
        domain: str,
        sub_domain: str,
        zone: str = "",
        max_results: int | None = None,
        freshness: str = "",
        content_types: list[str] | None = None,
        sub_domain_params: Mapping[str, Any] | None = None,
    ) -> str:
        arguments: dict[str, Any] = {
            "query": query,
            "domain": domain,
            "sub_domain": sub_domain,
        }
        if zone:
            arguments["zone"] = zone
        if max_results is not None:
            arguments["max_results"] = max_results
        if freshness:
            arguments["freshness"] = freshness
        if content_types:
            arguments["content_types"] = content_types
        if sub_domain_params:
            arguments["sub_domain_params"] = dict(sub_domain_params)
        return self.call_tool("search", arguments)

    def list_domains(self, *, domain: str = "", domains: list[str] | None = None) -> str:
        if domains:
            return self.call_tool("list_domains", {"domains": list(domains)})
        return self.call_tool("list_domains", {"domain": domain})

    def batch_search(self, queries: Iterable[Mapping[str, Any]]) -> str:
        return self.call_tool("batch_search", {"queries": [dict(q) for q in queries]})

    def extract(self, url: str) -> str:
        return self.call_tool("extract", {"url": url})


# ---------------------------------------------------------------------------
# 结果分段（原插件的 `_split_plain_text` 一字未改）
# ---------------------------------------------------------------------------


def split_plain_text(text: str, chunk_size: int) -> list[str]:
    """按段落/行/硬切三层降级把长文本切成 `chunk_size` 以内的段。

    分段后给每段加 `[i/n]` 前缀 —— 原插件的做法，用户能看出这是同一条回复的
    第几段。
    """
    if chunk_size <= 0 or len(text) <= chunk_size:
        return [text]
    limit = max(100, chunk_size - 16)
    chunks: list[str] = []
    current = ""

    def flush() -> None:
        nonlocal current
        stripped = current.strip()
        if stripped:
            chunks.append(stripped)
        current = ""

    for paragraph in text.split("\n\n"):
        if not paragraph:
            continue
        if len(paragraph) > limit:
            flush()
            for line in paragraph.splitlines(keepends=True):
                while len(line) > limit:
                    segment = line[:limit].strip()
                    if segment:
                        chunks.append(segment)
                    line = line[limit:]
                if not line.strip():
                    continue
                if len(current) + len(line) > limit:
                    flush()
                current += line
            continue
        separator = "\n\n" if current else ""
        if len(current) + len(separator) + len(paragraph) > limit:
            flush()
        current = f"{current}{separator}{paragraph}" if current else paragraph

    flush()
    if len(chunks) <= 1:
        return chunks or [text]
    total = len(chunks)
    return [f"[{index}/{total}]\n{chunk}" for index, chunk in enumerate(chunks, 1)]


def cap_chunks(chunks: list[str], limit: int) -> list[str]:
    """把段数压到 `limit` 以内：超出部分合并进最后一条，绝不丢内容。"""
    if limit <= 0 or len(chunks) <= limit:
        return list(chunks)
    head = list(chunks[: limit - 1])
    tail = "\n\n".join(chunks[limit - 1 :])
    head.append(f"{tail}\n\n（已达单轮 {limit} 条上限，其余内容合并至此）")
    return head


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="Anysearch 实时联网搜索：搜索 / 抓正文 / 批量搜索（LLM 工具）+ 结果分段",
    capabilities=[plugin_api.CAP_TOOLS],
)
class AnySearchPlugin:
    """上游 MCP 客户端的工具门面。一次实例化读一次配置。"""

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        merged = dict(DEFAULTS)
        merged.update(_load_config())
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.cfg: dict[str, Any] = {}
        #: 测试注入点；生产恒为 None（走 urllib.request.urlopen）。
        self.opener: Any = None
        self.reconfigure(merged)

    def reconfigure(self, config: Mapping[str, Any] | None = None) -> None:
        """合并配置并重算派生字段。

        派生字段（endpoint / timeout / chunk_size …）在构造时算一次，改配置后
        必须走这里才生效 —— 直接写 ``cfg`` 不会改变它们。
        """
        merged = dict(DEFAULTS)
        merged.update(self.cfg)
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.cfg = merged

        self.endpoint = str(merged.get("endpoint") or DEFAULT_ENDPOINT)
        self.timeout = max(1, _as_int(merged.get("timeout"), 30))
        raw_chunk = _as_int(merged.get("command_result_chunk_size"), 1200)
        # 原逻辑：<=0 表示不分段；正数夹到 300..1400。
        self.chunk_size = 0 if raw_chunk <= 0 else max(300, min(raw_chunk, 1400))
        self.chunk_private = _as_bool(merged.get("chunk_private_command_results"), True)
        self.chunk_group = _as_bool(merged.get("chunk_group_command_results"), False)

    # -- 内部 -------------------------------------------------------------

    def _client(self) -> AnySearchClient:
        """按当前 `opener` 造客户端。

        每次现造（urllib 没有连接池，构造成本可忽略）：这样测试把
        ``plugin.opener`` 换成假实现后立刻生效，不必重建插件实例。
        """
        return AnySearchClient(
            self.endpoint,
            api_key=str(self.cfg.get("api_key") or ""),
            timeout=self.timeout,
            user_agent=str(self.cfg.get("user_agent") or ""),
            opener=self.opener,
        )

    def _search_payload(self, query: str, args: Mapping[str, Any]) -> dict[str, Any]:
        """归一化一次搜索的参数（工具与批量共用）。"""
        payload: dict[str, Any] = {
            "query": str(query).strip(),
            "max_results": clamp_max_results(args.get("max_results", 5)),
        }
        freshness = normalize_freshness(args.get("freshness"))
        if freshness:
            payload["freshness"] = freshness
        content_types = normalize_content_types(args.get("content_types"))
        if content_types:
            payload["content_types"] = content_types
        return payload

    # -- 工具 -------------------------------------------------------------

    @tool(
        "anysearch_search",
        "使用 Anysearch 进行实时联网搜索。适合查询最新事实、新闻、文档、资料检索和一般网页信息。"
        "当用户需要当前资料、网页信息、事实核验、产品信息或资料出处时优先调用本工具。",
        {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "必填。搜索关键词或自然语言问题。",
                },
                "max_results": {
                    "type": "integer",
                    "description": "可选。返回结果数量，范围 1-100，默认 5。",
                },
                "freshness": {
                    "type": "string",
                    "description": "可选。时间范围过滤，可填 day、week、month、year。",
                },
                "content_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选。内容类型过滤，可选 web、news、code、doc、academic、"
                    "data、image、video、audio。",
                },
            },
            "required": ["query"],
        },
    )
    async def search(self, args):
        query = str(args.get("query") or "").strip()
        if not query:
            return {"ok": False, "error": "query 不能为空"}
        payload = self._search_payload(query, args)
        try:
            text = self._client().search(
                payload["query"],
                max_results=payload["max_results"],
                freshness=payload.get("freshness", ""),
                content_types=payload.get("content_types"),
            )
        except AnySearchError as exc:
            return {"ok": False, "error": str(exc), "endpoint": self.endpoint}
        return {
            "ok": True,
            "query": payload["query"],
            "result": text,
            "chars": len(text),
            "endpoint": self.endpoint,
        }

    @tool(
        "anysearch_extract",
        "使用 Anysearch 提取公开网页的可读 Markdown 正文。适合在搜索摘要不够时读取网页内容。"
        "不要用于本地地址、内网地址、私有页面或包含敏感信息的 URL。",
        {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "必填。要提取正文的公开 http(s) 网页 URL。",
                }
            },
            "required": ["url"],
        },
    )
    async def extract(self, args):
        url = str(args.get("url") or "").strip()
        if not url:
            return {"ok": False, "error": "url 不能为空"}
        if not is_safe_http_url(url):
            return {
                "ok": False,
                "error": "只允许公开的 http(s) URL（内网 / 回环 / 非 http 地址一律拒绝）",
                "url": url,
            }
        try:
            text = self._client().extract(url)
        except AnySearchError as exc:
            return {"ok": False, "error": str(exc), "url": url}
        return {"ok": True, "url": url, "result": text, "chars": len(text)}

    @tool(
        "anysearch_batch_search",
        "使用 AnySearch 并行执行 1 到 5 个搜索查询。当用户一次想比较多个话题、"
        "或需要对同一主题做多角度检索时调用；单个查询用 anysearch_search 更省额度。",
        {
            "type": "object",
            "properties": {
                "queries": {
                    "type": "string",
                    "description": "必填。JSON 数组或用逗号分隔的多个查询，如 "
                    '["猫粮推荐","狗粮推荐"] 或 猫粮推荐,狗粮推荐',
                },
                "max_results": {
                    "type": "integer",
                    "description": "可选。每个查询返回的结果数，1 到 100，默认 5。",
                },
                "freshness": {
                    "type": "string",
                    "description": "可选。day、week、month、year 之一。",
                },
                "content_types": {
                    "type": "string",
                    "description": "可选。逗号分隔的内容类型，如 web,news,doc。",
                },
            },
            "required": ["queries"],
        },
    )
    async def batch_search(self, args):
        raw = args.get("queries")
        items: list[dict[str, Any]] = []
        if isinstance(raw, (list, tuple)):
            items = [item if isinstance(item, dict) else {"query": str(item)} for item in raw]
        else:
            text = str(raw or "").strip()
            if not text:
                return {"ok": False, "error": "queries 至少需要包含一个查询"}
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, list):
                items = [item if isinstance(item, dict) else {"query": str(item)} for item in parsed]
            else:
                items = [{"query": part} for part in _split_csv(text)]

        normalized: list[dict[str, Any]] = []
        for item in items[:5]:
            payload = self._search_payload(str(item.get("query") or ""), {
                "max_results": item.get("max_results", args.get("max_results", 5)),
                "freshness": item.get("freshness", args.get("freshness")),
                "content_types": item.get("content_types", args.get("content_types")),
            })
            if not payload["query"]:
                continue
            normalized.append(payload)
        if not normalized:
            return {"ok": False, "error": "queries 需要包含非空查询文本"}

        try:
            text = self._client().batch_search(normalized)
        except AnySearchError as exc:
            return {"ok": False, "error": str(exc), "queries": normalized}
        return {
            "ok": True,
            "queries": normalized,
            "count": len(normalized),
            "result": text,
        }

    @tool(
        "anysearch_vertical_search",
        "在 Anysearch 的垂直领域库里检索（domain + sub_domain）。"
        "想知道有哪些垂直库时先调 anysearch_domains。一般网页搜索请用 anysearch_search。",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "必填。查询文本。"},
                "domain": {"type": "string", "description": "必填。垂直领域，如 finance。"},
                "sub_domain": {"type": "string", "description": "必填。子领域，如 stock。"},
                "zone": {"type": "string", "description": "可选。区域过滤。"},
                "max_results": {"type": "integer", "description": "可选。1-100，默认 5。"},
                "freshness": {
                    "type": "string",
                    "description": "可选。day、week、month、year 之一。",
                },
            },
            "required": ["query", "domain", "sub_domain"],
        },
    )
    async def vertical_search(self, args):
        query = str(args.get("query") or "").strip()
        domain = str(args.get("domain") or "").strip()
        sub_domain = str(args.get("sub_domain") or "").strip()
        if not query or not domain or not sub_domain:
            return {"ok": False, "error": "query / domain / sub_domain 都不能为空"}
        try:
            text = self._client().vertical_search(
                query,
                domain=domain,
                sub_domain=sub_domain,
                zone=str(args.get("zone") or "").strip(),
                max_results=clamp_max_results(args.get("max_results", 5)),
                freshness=normalize_freshness(args.get("freshness")),
                content_types=normalize_content_types(args.get("content_types")),
            )
        except AnySearchError as exc:
            return {"ok": False, "error": str(exc)}
        return {
            "ok": True,
            "query": query,
            "domain": domain,
            "sub_domain": sub_domain,
            "result": text,
        }

    @tool(
        "anysearch_domains",
        "列出 Anysearch 支持哪些垂直检索库（domain / sub_domain）。"
        "准备用 anysearch_vertical_search 但不确定领域名时调用。",
        {
            "type": "object",
            "properties": {
                "domain": {"type": "string", "description": "可选。只看某个领域下的子领域。"},
                "domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选。一次查多个领域。",
                },
            },
            "required": [],
        },
    )
    async def domains(self, args):
        domains = _split_csv(args.get("domains"))
        try:
            text = self._client().list_domains(
                domain=str(args.get("domain") or "").strip(), domains=domains or None
            )
        except AnySearchError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "result": text}

    @tool(
        "anysearch_split_result",
        "把一段长搜索结果按当前分段配置切成多条消息的内容（返回 chunks 数组）。"
        "Jarvis 的一条回复只能是一个 text，所以需要分多条发送时，由调用方拿 chunks 逐个发送；"
        "本工具不会自己发消息。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要分段的长文本"},
                "chunk_size": {
                    "type": "integer",
                    "description": "可选。每段字符上限；留空用插件配置（0 表示不分段）",
                },
                "platform_limit": {
                    "type": "integer",
                    "description": "可选。同一轮最多几条（QQ 官方通道是 5），超出合并进最后一条",
                },
            },
            "required": ["text"],
        },
    )
    async def split_result(self, args):
        text = str(args.get("text") or "")
        if not text.strip():
            return {"ok": False, "error": "text 不能为空"}
        size = self.chunk_size
        if args.get("chunk_size") is not None:
            size = max(0, _as_int(args.get("chunk_size"), size))
        chunks = split_plain_text(text, size)
        limit = _as_int(args.get("platform_limit"), 0)
        if limit > 0:
            chunks = cap_chunks(chunks, limit)
        return {
            "ok": True,
            "chunks": chunks,
            "count": len(chunks),
            "chunk_size": size,
            "note": "Jarvis 的 on_llm_response 只能返回一个 text；这些 chunks 需要由适配器逐条发送。",
        }

    @tool(
        "anysearch_status",
        "查看 Anysearch 插件状态：端点、是否配了 API Key、超时、分段配置。"
        "搜索一直失败、怀疑是配置问题（比如没填 Key）时调用。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def status(self, args):
        return {
            "ok": True,
            "plugin_id": PLUGIN_ID,
            "version": VERSION,
            "endpoint": self.endpoint,
            "api_key_configured": bool(str(self.cfg.get("api_key") or "").strip()),
            "timeout_seconds": self.timeout,
            "command_result_chunk_size": self.chunk_size,
            "chunk_private_command_results": self.chunk_private,
            "chunk_group_command_results": self.chunk_group,
            "content_types": sorted(CONTENT_TYPES),
            "freshness_values": sorted(FRESHNESS_VALUES),
            "max_body_bytes": MAX_BODY_BYTES,
            "official_reply_quota": OFFICIAL_REPLY_QUOTA,
            "notes": [
                "搜索/抓正文/批量搜索都是上游 MCP 的 tools/call，同一端点换 params.name",
                "Jarvis 一条回复只能是一个 text；分段结果由 anysearch_split_result 交出，"
                "发送权在适配器",
            ],
        }
