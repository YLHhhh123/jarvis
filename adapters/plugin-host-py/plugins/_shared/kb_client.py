"""Jarvis 知识库（``/v1/kb/*``）的 HTTP 客户端，零第三方依赖。

# 端点形状以谁为准

以 ``crates/jarvis/src/kb_api.rs`` 为准，不猜。七个端点：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | ``/v1/kb/documents`` | 上传（multipart 或 JSON；这里走 JSON + ``content``） |
| GET | ``/v1/kb/documents`` | 列表（一次给全，**无分页、无过滤**） |
| GET | ``/v1/kb/documents/{id}`` | 详情（含前 5 块预览） |
| DELETE | ``/v1/kb/documents/{id}`` | 删除（幂等，重复删回 ``deleted=false``） |
| POST | ``/v1/kb/documents/{id}/reembed`` | 补嵌 |
| POST | ``/v1/kb/search`` | 检索 |
| GET | ``/v1/kb/stats`` | 统计 |

# 与 AstrBot 知识库的三个语义差异（改插件时必须知道）

1. **只有一个库**。AstrBot 的 ``kb_id`` / ``kb_name`` 在这里没有对应参数 ——
   整台机器一个知识库。凡是原插件「按名字找库、找不到就建」的代码，到这里全是死的。
2. **``title`` 不唯一，判重按内容 sha256**。同一份字节再传，返回 HTTP 200 +
   ``deduped=true`` + **已有**文档，既不新建也不更新。所以「改一份已入库的
   文档」必须先 ``DELETE`` 再上传 —— 直接重传等于什么都没做。
3. **列表不分页也不支持按名字过滤**。``list_documents()`` 一次返回全部
   ``DocSummary``（不含正文），按名字找要自己过滤（``find_by_title``）。

# 错误分三类

- ``KbDisabled``：503 + ``code=kb_disabled``。**能力没开**，不是坏了。
  服务端文案里已经带了怎么开（配置里 ``[knowledge] enabled = true`` 并重启）。
- ``KbError``：其它 HTTP 失败（401 鉴权、400 输入、500 存储）与网络失败。
  带 ``status`` / ``code``，调用方按需分支。
- 成功但「查不到」不是错误：``delete_document`` 回 ``False``、``search`` 回空表。

# 传输层在哪

在 ``http_json`` —— 与会话客户端共用一份。这里只做「HTTP 结果 → 知识库语义」
的翻译，不重复实现 urllib 的坑（HTTPError 也是响应对象、不 close 会漏 socket 等）。
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any, Mapping, Sequence
from urllib.parse import quote

import http_json

#: Jarvis 服务缺省监听地址（``crates/jarvis/src/main.rs`` 的 ``--bind`` 默认值）。
DEFAULT_BASE_URL = "http://127.0.0.1:8787"

#: 服务端单次上传上限（``kb_api::MAX_UPLOAD_BYTES``）。
MAX_UPLOAD_BYTES = 20 * 1024 * 1024

#: 知识库未启用时服务端给的错误码。
DISABLED_CODE = "kb_disabled"


# ---------------------------------------------------------------------------
# 错误
# ---------------------------------------------------------------------------


class KbError(RuntimeError):
    """知识库调用失败。``status`` 为 None 表示没拿到 HTTP 响应。"""

    def __init__(self, message: str, *, status: int | None = None, code: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.code = code

    @property
    def is_auth(self) -> bool:
        return self.status == 401


class KbDisabled(KbError):
    """知识库未启用（HTTP 503 + ``code=kb_disabled``）。

    单独一个类型是因为它不是故障：服务活着、路径存在，只是配置里没开。
    调用方要给人看「去开一下」，而不是「加载失败」。
    """


# ---------------------------------------------------------------------------
# 文档摘要
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KbDocument:
    """``DocSummary`` 的只读投影。列表与上传响应里都是这个形状。"""

    id: str
    title: str
    format: str = ""
    sha256: str = ""
    created_at_ms: int = 0
    chunk_count: int = 0
    bytes: int = 0

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> "KbDocument":
        return cls(
            id=str(raw.get("id") or ""),
            title=str(raw.get("title") or ""),
            format=str(raw.get("format") or ""),
            sha256=str(raw.get("sha256") or ""),
            created_at_ms=int(raw.get("created_at_ms") or 0),
            chunk_count=int(raw.get("chunk_count") or 0),
            bytes=int(raw.get("bytes") or 0),
        )


def find_by_title(documents: Sequence[Mapping[str, Any]], title: str) -> list[dict[str, Any]]:
    """按标题精确匹配所有同名文档。

    为什么可能多于一份：``title`` 在服务端**不唯一** —— 判重只看内容 sha256，
    所以同一标题可以有内容不同的两份。更新时得全删，否则旧版会永远留在库里。
    """
    return [dict(doc) for doc in documents if str(doc.get("title") or "") == title]


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------


class KbClient:
    """七个端点的薄封装。所有方法同步阻塞（urllib 本来就没有异步版）。"""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        api_key: str = "",
        timeout: float = 15.0,
    ) -> None:
        base = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
        self.base_url = base or DEFAULT_BASE_URL
        self.api_key = (api_key or "").strip()
        self.timeout = float(timeout) if timeout else 15.0

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"KbClient(base_url={self.base_url!r}, api_key={'***' if self.api_key else ''})"

    # -- 底层：HTTP 结果 → 知识库语义 --------------------------------------

    def _call(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        try:
            _status, payload = http_json.request_json(
                self.base_url,
                method,
                path,
                body=body,
                api_key=self.api_key,
                timeout=timeout or self.timeout,
            )
        except http_json.HttpTransportError as exc:
            raise KbError(str(exc)) from None
        except http_json.HttpStatusError as exc:
            # 503 + kb_disabled 是「能力没开」，不是「调用失败」—— 单独一类。
            if exc.status == 503 and exc.code == DISABLED_CODE:
                raise KbDisabled(
                    exc.args[0] if exc.args else "知识库未启用",
                    status=exc.status,
                    code=exc.code,
                ) from None
            raise KbError(
                f"{method} {path} 失败（HTTP {exc.status}）：{exc.args[0] if exc.args else ''}",
                status=exc.status,
                code=exc.code,
            ) from None
        return payload

    # -- 上传 ------------------------------------------------------------

    def upload_document(
        self,
        title: str,
        content: str | bytes,
        format: str = "",  # noqa: A002 - 与端点字段同名
        *,
        chunk_target: int | None = None,
        chunk_overlap: int | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """``POST /v1/kb/documents``。

        ``format`` 留空时服务端按 ``title`` 的扩展名猜，只认 ``txt`` / ``md`` /
        ``html``（PDF/DOCX 会 400）。``content`` 给 ``str`` 走 ``content`` 字段，
        给 ``bytes`` 走 ``content_base64``（两者二选一）。

        返回**完整响应体**：``document`` / ``deduped`` / ``embedded_chunks``，
        嵌入失败时还有 ``embed_error`` 与 ``warning``。这几项都得让调用方看见 ——
        ``deduped=true`` 表示「这次没写进去」，``embed_error`` 表示「传上去了但查不到」。
        """
        payload: dict[str, Any] = {"title": title, "format": format}
        if isinstance(content, (bytes, bytearray)):
            raw = bytes(content)
            if len(raw) > MAX_UPLOAD_BYTES:
                raise KbError(
                    f"正文 {len(raw)} 字节，超过服务端上限 {MAX_UPLOAD_BYTES} 字节（先转 txt 再传）"
                )
            payload["content_base64"] = base64.b64encode(raw).decode("ascii")
        else:
            text = str(content)
            if len(text.encode("utf-8")) > MAX_UPLOAD_BYTES:
                raise KbError(f"正文超过服务端上限 {MAX_UPLOAD_BYTES} 字节（先转 txt 再传）")
            payload["content"] = text
        if chunk_target is not None and chunk_overlap is not None:
            # 服务端只在两者同时给出时才采纳（见 kb_api::from_json）。
            payload["chunk_target"] = int(chunk_target)
            payload["chunk_overlap"] = int(chunk_overlap)
        return self._call("POST", "/v1/kb/documents", payload, timeout=timeout)

    # -- 列表 / 详情 -----------------------------------------------------

    def list_documents(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        """``GET /v1/kb/documents``。一次给全部摘要，**不含正文**。"""
        payload = self._call("GET", "/v1/kb/documents", timeout=timeout)
        items = payload.get("documents") if isinstance(payload, dict) else None
        return [dict(item) for item in items] if isinstance(items, list) else []

    def get_document(self, doc_id: str, *, timeout: float | None = None) -> dict[str, Any]:
        """``GET /v1/kb/documents/{id}``。带 ``chunks_preview``（最多 5 块）。"""
        return self._call("GET", f"/v1/kb/documents/{quote(str(doc_id), safe='')}", timeout=timeout)

    # -- 删除 / 补嵌 -----------------------------------------------------

    def delete_document(self, doc_id: str, *, timeout: float | None = None) -> bool:
        """``DELETE /v1/kb/documents/{id}``。返回「这次真的删掉了」。

        幂等：不存在的 id 回 200 + ``deleted=false``，所以这里返回 ``False``
        而不是抛错 —— 调用方要能区分「没东西可删」和「删失败了」。
        """
        payload = self._call(
            "DELETE", f"/v1/kb/documents/{quote(str(doc_id), safe='')}", timeout=timeout
        )
        return bool(payload.get("deleted")) if isinstance(payload, dict) else False

    def reembed(self, doc_id: str, *, timeout: float | None = None) -> int:
        """``POST /v1/kb/documents/{id}/reembed``。返回补嵌成功的块数。

        没配嵌入服务时服务端回 400 ``code=no_embedder`` —— 以 ``KbError`` 抛出，
        因为那是「配置缺一块」而不是「知识库没开」。
        """
        payload = self._call(
            "POST",
            f"/v1/kb/documents/{quote(str(doc_id), safe='')}/reembed",
            {},
            timeout=timeout,
        )
        return int(payload.get("embedded_chunks") or 0) if isinstance(payload, dict) else 0

    # -- 检索 / 统计 -----------------------------------------------------

    def search(
        self,
        query: str,
        *,
        top_k: int | None = None,
        doc_id: str | None = None,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        """``POST /v1/kb/search``。返回命中列表（可能为空）。

        空 query 或未配嵌入是 400，会抛 ``KbError`` —— 「库里没这句」和
        「检索用不了」不能混成一个空列表。
        """
        body: dict[str, Any] = {"query": query}
        if top_k is not None:
            body["top_k"] = int(top_k)
        if doc_id:
            body["doc_id"] = doc_id
        payload = self._call("POST", "/v1/kb/search", body, timeout=timeout)
        hits = payload.get("hits") if isinstance(payload, dict) else None
        return [dict(hit) for hit in hits] if isinstance(hits, list) else []

    def stats(self, *, timeout: float | None = None) -> dict[str, Any]:
        """``GET /v1/kb/stats``。``all_embedded=false`` 就是「传上去了但查不到」的信号。"""
        payload = self._call("GET", "/v1/kb/stats", timeout=timeout)
        return dict(payload) if isinstance(payload, dict) else {}


# ---------------------------------------------------------------------------
# 便捷：按标题删
# ---------------------------------------------------------------------------


def delete_by_title(client: KbClient, title: str, *, timeout: float | None = None) -> int:
    """删掉库里所有叫 ``title`` 的文档，返回删掉的份数。

    「先删后传」是更新一份已入库文档的唯一正确做法（服务端按 sha256 判重，
    重传同标题改不了内容）。同名文档全删 —— 留一份旧的会让语义检索同时
    命中新旧两版。
    """
    deleted = 0
    for doc in find_by_title(client.list_documents(timeout=timeout), title):
        doc_id = str(doc.get("id") or "")
        if not doc_id:
            continue
        if client.delete_document(doc_id, timeout=timeout):
            deleted += 1
    return deleted