"""测试用的假知识库：按 ``crates/jarvis/src/kb_api.rs`` 的契约实现七个端点。

# 为什么起真 HTTP 服务而不是 mock.urlopen

``kb_client`` 的坑几乎全在**协议细节**上：

- 503 的 body 是 ``{"error": ..., "code": "kb_disabled"}``，靠 ``code`` 分支
- 上传判重按内容 sha256，命中时回 **HTTP 200 + deduped=true**
- 删除幂等，重复删回 ``deleted=false`` 而不是 404
- 列表响应包在 ``{"documents": [...], "count": N}`` 里，不是裸数组

mock ``urlopen`` 只能断言"我发了什么"，断言不了"收到这种响应该怎么处理"。
真起一个 127.0.0.1 的 ``http.server``（标准库，零依赖）能把两侧都验到。

# 为什么不连 192.0.2.10

那是生产服务器。测试永远只连自己起的回环端口。

# 语义对齐清单（与 Rust 侧一致）

| 行为 | Rust | 这里 |
| --- | --- | --- |
| 未启用 | 503 ``code=kb_disabled``，文案含 ``[knowledge]`` | 同 |
| 新建 | 201；判重命中 200 | 同 |
| 判重键 | 内容 sha256（**不看 title**） | 同 |
| 列表 | ``{documents, count}``，无正文 | 同 |
| 详情 | 404 ``code=not_found``；带 ``chunks_preview`` | 同 |
| 删除 | 200 ``{deleted, id}``，幂等 | 同 |
| 检索 | 空 query / 无嵌入 → 400；命中包 ``{query,hits,count}`` | 同（无嵌入可配） |
| 统计 | ``all_embedded = chunks == 0 or embedded == chunks`` | 同 |
| 补嵌 | 无嵌入 → 400 ``code=no_embedder`` | 同 |

刻意**不实现**的：multipart 上传、base64 路径、真实分块与向量。
插件只用 JSON + ``content``，分几块不影响它关心的字段。
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping
from urllib.parse import unquote


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class FakeGameApi:
    """B站游戏侧接口（碧蓝航线）的假实现。

    只实现插件用到的两个端点：

    - ``GET /x/api/azurlane/get/user_detail``
    - ``GET /x/api/azurlane/get/build_record``（分页）

    响应用接口的真实外包形状 ``{"code": 0, "data": {...}}`` —— 插件按 ``code``
    判业务错误，这个外壳不对就测不出那条分支。
    """

    def __init__(self) -> None:
        self.users: dict[tuple[str, str], dict[str, Any]] = {}
        self.builds: dict[tuple[str, str], dict[str, Any]] = {}
        self.calls: list[dict[str, Any]] = []
        #: 非 None 时所有请求都回这个错误码
        self.error_code: int | None = None
        self.error_message = ""

    def seed_user(self, role_id: str, server_id: str, data: dict[str, Any]) -> None:
        self.users[(str(role_id), str(server_id))] = data

    def seed_builds(
        self,
        role_id: str,
        server_id: str,
        records: list[dict[str, Any]],
        *,
        nickname: str = "指挥官",
        uid: str = "",
        server: str = "官网20服-秋季旅行",
    ) -> None:
        self.builds[(str(role_id), str(server_id))] = {
            "records": list(records),
            "nickname": nickname,
            "uid": uid or str(role_id),
            "server": server,
        }

    def user_detail(self, params: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
        if self.error_code is not None:
            return 200, {"code": self.error_code, "message": self.error_message}
        key = (str(params.get("role_id") or ""), str(params.get("server_id") or ""))
        data = self.users.get(key)
        if data is None:
            return 200, {"code": 1001, "message": "未找到该角色"}
        return 200, {"code": 0, "data": data}

    def build_record(self, params: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
        if self.error_code is not None:
            return 200, {"code": self.error_code, "message": self.error_message}
        key = (str(params.get("role_id") or ""), str(params.get("server_id") or ""))
        block = self.builds.get(key)
        if block is None:
            return 200, {"code": 1001, "message": "未找到该角色"}
        page = int(params.get("page_num") or 1)
        size = int(params.get("page_size") or 50)
        start = (page - 1) * size
        window = block["records"][start : start + size]
        return 200, {
            "code": 0,
            "data": {
                "nickname": block["nickname"],
                "uid": block["uid"],
                "serverName": block["server"],
                "buildRecords": {
                    "total_count": len(block["records"]),
                    "data": window,
                },
            },
        }


class FakeQzoneClient:
    """qzone 客户端的假实现（``GET /detail``）。

    真实客户端由外部提供（原实现是 ``astrbot_plugin_qzone_ultra`` 的 daemon）。
    这里只对齐插件用到的形状 ``{"entry": {summary, nickname, hostuin, raw}}``。
    """

    def __init__(self) -> None:
        self.feeds: dict[tuple[str, str], dict[str, Any]] = {}
        self.calls: list[dict[str, Any]] = []

    def seed(
        self,
        uin: str,
        cellid: str,
        *,
        summary: str = "",
        nickname: str = "",
        hostuin: str = "",
        raw: dict[str, Any] | None = None,
    ) -> None:
        self.feeds[(str(uin), str(cellid))] = {
            "summary": summary,
            "nickname": nickname,
            "hostuin": hostuin or str(uin),
            "raw": raw or {},
        }

    def detail(self, params: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
        key = (str(params.get("uin") or ""), str(params.get("cellid") or ""))
        entry = self.feeds.get(key)
        if entry is None:
            return 404, {"error": f"动态 {key} 不存在"}
        return 200, {"entry": entry}


class FakeKb:
    """内存知识库。字段名与 ``DocSummary`` 对齐。"""

    def __init__(self, *, enabled: bool = True, embedder: bool = True) -> None:
        self.enabled = enabled
        self.embedder = embedder
        self.documents: dict[str, dict[str, Any]] = {}
        self.requests: list[dict[str, Any]] = []
        self.fail_next: list[tuple[int, str, str]] = []
        #: 会话历史：``{session_id: {"turns": [...], "summary": {...}|None, "last_active_ms": N}}``
        #: 形状对齐 ``server_mode::SessionInfoResponse``。
        self.sessions: dict[str, dict[str, Any]] = {}
        #: learn-workflow 服务：``None`` 表示这个 FakeKbServer 不提供 /jobs。
        self.workflow: "FakeWorkflow | None" = None
        #: B站游戏接口：``None`` 表示不提供 /x/api/azurlane/*。
        self.game: "FakeGameApi | None" = None
        #: qzone 客户端：``None`` 表示不提供 /detail。
        self.qzone: "FakeQzoneClient | None" = None

    # -- 内部 ------------------------------------------------------------

    def seed(self, title: str, content: str, *, doc_id: str | None = None) -> str:
        """直接塞一份文档（造既有状态用，不计入请求日志）。"""
        did = doc_id or uuid.uuid4().hex
        chunks = max(1, len(content) // 600 + 1)
        self.documents[did] = {
            "id": did,
            "title": title,
            "format": "md",
            "sha256": _sha256(content),
            "created_at_ms": 1700000000000,
            "chunk_count": chunks,
            "bytes": len(content.encode("utf-8")),
            "_content": content,
            "_embedded": chunks if self.embedder else 0,
        }
        return did

    def find_by_sha(self, sha: str) -> dict[str, Any] | None:
        for doc in self.documents.values():
            if doc["sha256"] == sha:
                return doc
        return None

    def summary(self, doc: Mapping[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in doc.items() if not k.startswith("_")}

    def stats(self) -> dict[str, Any]:
        chunks = sum(int(d["chunk_count"]) for d in self.documents.values())
        embedded = sum(int(d["_embedded"]) for d in self.documents.values())
        return {
            "documents": len(self.documents),
            "chunks": chunks,
            "embedded_chunks": embedded,
            "bytes": sum(int(d["bytes"]) for d in self.documents.values()),
            "search_available": bool(self.embedder),
            "all_embedded": chunks == 0 or embedded == chunks,
        }

    # -- 端点 ------------------------------------------------------------

    def upload(self, body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        title = str(body.get("title") or "")
        content = body.get("content")
        if content is None and body.get("content_base64"):
            content = base64.b64decode(str(body["content_base64"])).decode("utf-8", "replace")
        if content is None:
            return 400, {"code": "bad_request", "error": "必须提供 content 或 content_base64 之一"}
        text = str(content)
        sha = _sha256(text)
        existing = self.find_by_sha(sha)
        if existing is not None:
            # 判重命中：200 + 已有文档。**没有新建，也没有更新 title**。
            return 200, {
                "document": self.summary(existing),
                "deduped": True,
                "embedded_chunks": 0,
                "chunk_count": existing["chunk_count"],
                "source": "json",
            }
        doc_id = self.seed(title, text)
        doc = self.documents[doc_id]
        payload: dict[str, Any] = {
            "document": self.summary(doc),
            "deduped": False,
            "embedded_chunks": doc["_embedded"],
            "chunk_count": doc["chunk_count"],
            "source": "json",
        }
        if not self.embedder:
            payload["embed_error"] = "未配置嵌入服务"
            payload["warning"] = "文档已入库，但向量没生成，语义检索命中不到"
        payload["stats"] = {
            "documents": len(self.documents),
            "chunks": self.stats()["chunks"],
            "embedded_chunks": self.stats()["embedded_chunks"],
        }
        return 201, payload

    def listing(self) -> tuple[int, dict[str, Any]]:
        items = [self.summary(d) for d in self.documents.values()]
        return 200, {"documents": items, "count": len(items)}

    def detail(self, doc_id: str) -> tuple[int, dict[str, Any]]:
        doc = self.documents.get(doc_id)
        if doc is None:
            return 404, {"code": "not_found", "error": f"文档 {doc_id} 不存在"}
        return 200, {
            "document": self.summary(doc),
            "chunks_preview": [
                {"ordinal": 0, "preview": doc["_content"][:240], "chars": len(doc["_content"]), "embedded": bool(doc["_embedded"])}
            ],
            "chunks_total": doc["chunk_count"],
            "chunks_embedded": doc["_embedded"],
            "preview_truncated": doc["chunk_count"] > 1,
        }

    def delete(self, doc_id: str) -> tuple[int, dict[str, Any]]:
        existed = self.documents.pop(doc_id, None) is not None
        return 200, {"deleted": existed, "id": doc_id}

    def search(self, body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        query = str(body.get("query") or "")
        if not query.strip():
            return 400, {"code": "search_failed", "error": "检索语句为空"}
        if not self.embedder:
            return 400, {"code": "search_failed", "error": "未配置嵌入服务，无法检索"}
        top_k = int(body.get("top_k") or 5)
        doc_filter = body.get("doc_id")
        hits = []
        for doc in self.documents.values():
            if doc_filter and doc["id"] != doc_filter:
                continue
            if query in doc["_content"]:
                hits.append(
                    {
                        "doc_id": doc["id"],
                        "doc_title": doc["title"],
                        "chunk_ordinal": 1,
                        "text": doc["_content"][:200],
                        "score": 0.87,
                    }
                )
        return 200, {"query": query, "hits": hits[:top_k], "count": len(hits[:top_k])}

    def reembed(self, doc_id: str) -> tuple[int, dict[str, Any]]:
        if not self.embedder:
            return 400, {"code": "no_embedder", "error": "未配置嵌入服务，无法生成向量"}
        doc = self.documents.get(doc_id)
        if doc is None:
            return 400, {"code": "reembed_failed", "error": f"文档 {doc_id} 不存在"}
        doc["_embedded"] = doc["chunk_count"]
        return 200, {"id": doc_id, "embedded_chunks": doc["chunk_count"]}

    # -- 会话 ------------------------------------------------------------

    def seed_session(
        self,
        session_id: str,
        turns: list[dict[str, Any]],
        *,
        summary: dict[str, Any] | None = None,
        last_active_ms: int = 1700000000000,
    ) -> None:
        """塞一份会话历史。``turns`` 每项 ``{user, assistant, at_ms, executed}``。"""
        self.sessions[session_id] = {
            "turns": list(turns),
            "summary": summary,
            "last_active_ms": last_active_ms,
        }

    def session_info(self, session_id: str) -> tuple[int, dict[str, Any]]:
        """``GET /v1/session/{id}``。

        **不存在回 200 + ``exists=false``**，不是 404 —— 与
        ``handle_session_info`` 的幂等口径一致。
        """
        record = self.sessions.get(session_id)
        if record is None:
            return 200, {
                "ok": True,
                "session_id": session_id,
                "exists": False,
                "turn_count": 0,
                "turns": [],
                "last_active_ms": 0,
            }
        turns = record["turns"]
        payload: dict[str, Any] = {
            "ok": True,
            "session_id": session_id,
            "exists": True,
            "turn_count": len(turns),
            "turns": turns,
            "last_active_ms": record["last_active_ms"],
        }
        if record["summary"]:
            payload["summary"] = record["summary"]
        return 200, payload


class FakeWorkflow:
    """learn-workflow 服务的假实现。

    只实现插件用到的那五个端点。``/jobs/{id}/doc`` 返回**裸 markdown**
    （不是 JSON）—— 这一点和真实服务一致，也是 `WorkflowClient.fetch_doc`
    必须绕开 JSON 解析的原因。
    """

    def __init__(self) -> None:
        self.jobs: dict[str, dict[str, Any]] = {}
        self.docs: dict[str, str] = {}
        self.submits: list[dict[str, Any]] = []
        self.health_payload: dict[str, Any] = {
            "version": "1.2.3",
            "queued": 0,
            "processing": 1,
        }
        self.config_payload: dict[str, Any] = {
            "llm_model": "glm-5.3-flashx",
            "llm_configured": True,
            "bili_cookies": True,
            "linuxdo_cookies": False,
            "dashscope_configured": False,
        }
        self.reject_with: str = ""

    def seed(
        self,
        job_id: str,
        *,
        state: str = "done",
        kind: str = "bilibili",
        url: str = "https://www.bilibili.com/video/BV1xx411c7mD",
        doc_name: str = "",
        session: str = "",
        note: str = "",
        error: str = "",
        children: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        job = {
            "job_id": job_id,
            "kind": kind,
            "url": url,
            "state": state,
            "doc_name": doc_name or f"{job_id}.md",
            "session": session,
            "note": note,
            "error": error,
        }
        if children is not None:
            job["children"] = children
        self.jobs[job_id] = job
        return job

    def submit(self, body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        self.submits.append(dict(body))
        if self.reject_with:
            return 200, {"error": self.reject_with}
        job_id = f"job{len(self.jobs) + 1}"
        job = self.seed(
            job_id,
            state="queued",
            kind=str(body.get("kind") or "web"),
            url=str(body.get("url") or ""),
            session=str(body.get("session") or ""),
        )
        return 200, {"job": job, "dedup": False}

    def listing(self) -> tuple[int, dict[str, Any]]:
        return 200, {"jobs": list(self.jobs.values())}

    def get(self, job_id: str) -> tuple[int, dict[str, Any]]:
        job = self.jobs.get(job_id)
        if job is None:
            return 404, {"error": f"任务 {job_id} 不存在"}
        return 200, {"job": job}


class _Handler(BaseHTTPRequestHandler):
    server_version = "FakeJarvisKB/1"

    @property
    def kb(self) -> FakeKb:
        return self.server.kb  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003 - 静音
        return

    # -- 工具 ------------------------------------------------------------

    def _send(self, status: int, payload: Mapping[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_raw(status, raw, "application/json")

    def _send_raw(self, status: int, raw: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            return {}

    def _auth_failed(self) -> bool:
        expected = getattr(self.server, "api_key", "")  # type: ignore[attr-defined]
        if not expected:
            return False
        got = self.headers.get("Authorization") or ""
        return got.strip() != f"Bearer {expected}"

    def _guarded(self) -> bool:
        """鉴权 + 未启用 + 注入失败。返回 True 表示已经回过响应了。"""
        self.kb.requests.append(
            {"method": self.command, "path": self.path, "body": None}
        )
        if self._auth_failed():
            self._send(401, {"code": "unauthorized", "error": "Invalid API key"})
            return True
        if self.kb.fail_next:
            status, code, message = self.kb.fail_next.pop(0)
            self._send(status, {"code": code, "error": message})
            return True
        if not self.kb.enabled:
            self._send(
                503,
                {
                    "code": "kb_disabled",
                    "error": "知识库未启用：请在配置里加 [knowledge] enabled = true 并重启",
                },
            )
            return True
        return False

    # -- 路由 ------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
        path = self.path.split("?", 1)[0]
        # --- qzone 客户端（外部服务）---
        qzone = self.kb.qzone
        if qzone is not None and path == "/detail":
            query = dict(
                pair.split("=", 1)
                for pair in (self.path.split("?", 1)[1].split("&") if "?" in self.path else [])
                if "=" in pair
            )
            query = {k: unquote(v) for k, v in query.items()}
            qzone.calls.append({"path": path, "params": query})
            status, payload = qzone.detail(query)
            self._send(status, payload)
            return

        # --- B站游戏接口（外部服务）---
        game = self.kb.game
        if game is not None and path.startswith("/x/api/azurlane/"):
            query = dict(
                pair.split("=", 1)
                for pair in (self.path.split("?", 1)[1].split("&") if "?" in self.path else [])
                if "=" in pair
            )
            query = {k: unquote(v) for k, v in query.items()}
            game.calls.append({"path": path, "params": query})
            # 端点名里带斜杠（get/user_detail），所以按后缀判而不是取最后一段。
            if path.endswith("get/user_detail"):
                status, payload = game.user_detail(query)
            elif path.endswith("get/build_record"):
                status, payload = game.build_record(query)
            else:
                status, payload = 404, {"code": 404, "message": f"没有这个端点 {path}"}
            self._send(status, payload)
            return

        # --- learn-workflow 服务（外部服务，不受知识库开关影响）---
        workflow = self.kb.workflow
        if workflow is not None and (
            path == "/health" or path == "/config" or path.startswith("/jobs")
        ):
            self.kb.requests.append({"method": "GET", "path": self.path, "body": None})
            if path == "/health":
                self._send(200, workflow.health_payload)
                return
            if path == "/config":
                self._send(200, workflow.config_payload)
                return
            if path == "/jobs":
                status, payload = workflow.listing()
                self._send(status, payload)
                return
            # /jobs/{id}/doc → 裸 markdown；/jobs/{id} → JSON
            parts = path.strip("/").split("/")
            if len(parts) == 3 and parts[2] == "doc":
                job_id = unquote(parts[1])
                body = workflow.docs.get(job_id)
                if body is None:
                    self._send(404, {"error": f"任务 {job_id} 没有产出文档"})
                    return
                self._send_raw(200, body.encode("utf-8"), "text/markdown; charset=utf-8")
                return
            if len(parts) == 2:
                status, payload = workflow.get(unquote(parts[1]))
                self._send(status, payload)
                return
            self._send(404, {"code": "not_found", "error": f"没有这个端点 {path}"})
            return

        # 会话端点不受「知识库未启用」影响：它是另一块能力，共用同一台服务。
        if path.startswith("/v1/session/"):
            self.kb.requests.append({"method": self.command, "path": self.path, "body": None})
            if self._auth_failed():
                self._send(401, {"code": "unauthorized", "error": "Invalid API key"})
                return
            # 客户端会把 session_id 做百分号转义（``qq:1`` → ``qq%3A1``），
            # 这里得解开 —— 不解的话假服务器永远查不到真会话。
            raw_id = path.split("/v1/session/", 1)[-1]
            status, payload = self.kb.session_info(unquote(raw_id))
            self._send(status, payload)
            return
        if self._guarded():
            return
        if path == "/v1/kb/documents":
            status, payload = self.kb.listing()
        elif path == "/v1/kb/stats":
            status, payload = 200, self.kb.stats()
        elif path.startswith("/v1/kb/documents/"):
            status, payload = self.kb.detail(unquote(path.rsplit("/", 1)[-1]))
        else:
            status, payload = 404, {"code": "not_found", "error": f"没有这个端点 {path}"}
        self._send(status, payload)

    def do_POST(self) -> None:  # noqa: N802
        body = self._body()
        path = self.path.split("?", 1)[0]
        # learn-workflow 的提交端点
        workflow = self.kb.workflow
        if workflow is not None and path == "/jobs":
            self.kb.requests.append({"method": "POST", "path": self.path, "body": body})
            status, payload = workflow.submit(body)
            self._send(status, payload)
            return
        if self._guarded():
            return
        if self.kb.requests:
            self.kb.requests[-1]["body"] = body
        if path == "/v1/kb/documents":
            status, payload = self.kb.upload(body)
        elif path == "/v1/kb/search":
            status, payload = self.kb.search(body)
        elif path.endswith("/reembed") and path.startswith("/v1/kb/documents/"):
            doc_id = unquote(path.split("/")[4])
            status, payload = self.kb.reembed(doc_id)
        else:
            status, payload = 404, {"code": "not_found", "error": f"没有这个端点 {path}"}
        self._send(status, payload)

    def do_DELETE(self) -> None:  # noqa: N802
        if self._guarded():
            return
        path = self.path.split("?", 1)[0]
        if path.startswith("/v1/kb/documents/"):
            status, payload = self.kb.delete(unquote(path.rsplit("/", 1)[-1]))
        else:
            status, payload = 404, {"code": "not_found", "error": f"没有这个端点 {path}"}
        self._send(status, payload)


class FakeKbServer:
    """``with FakeKbServer() as srv:`` —— 起在回环随机端口，退出时关掉。

    ``with_workflow=True`` 时同一个端口还提供 learn-workflow 的五个端点
    （``/health`` / ``/config`` / ``/jobs`` / ``/jobs/{id}`` / ``/jobs/{id}/doc``）。
    一个进程两个角色是为了让测试只起一个 server —— 端口越少越不容易互相干扰。
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        embedder: bool = True,
        api_key: str = "",
        with_workflow: bool = False,
        with_game: bool = False,
        with_qzone: bool = False,
    ) -> None:
        self.kb = FakeKb(enabled=enabled, embedder=embedder)
        if with_workflow:
            self.kb.workflow = FakeWorkflow()
        if with_game:
            self.kb.game = FakeGameApi()
        if with_qzone:
            self.kb.qzone = FakeQzoneClient()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.kb = self.kb  # type: ignore[attr-defined]
        self._server.api_key = api_key  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        host, port = self._server.server_address[:2]
        self.base_url = f"http://{host}:{port}"

    @property
    def workflow(self) -> FakeWorkflow:
        assert self.kb.workflow is not None, "起服务时没开 with_workflow=True"
        return self.kb.workflow

    @property
    def game(self) -> FakeGameApi:
        assert self.kb.game is not None, "起服务时没开 with_game=True"
        return self.kb.game

    @property
    def qzone(self) -> FakeQzoneClient:
        assert self.kb.qzone is not None, "起服务时没开 with_qzone=True"
        return self.kb.qzone

    def __enter__(self) -> "FakeKbServer":
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)

    # -- 断言助手 --------------------------------------------------------

    def titles(self) -> list[str]:
        return sorted(str(d["title"]) for d in self.kb.documents.values())

    def content_of(self, title: str) -> str:
        for doc in self.kb.documents.values():
            if doc["title"] == title:
                return str(doc["_content"])
        raise AssertionError(f"知识库里没有标题 {title!r}，现有：{self.titles()}")

    def count_of(self, title: str) -> int:
        return sum(1 for d in self.kb.documents.values() if d["title"] == title)

    def calls(self, method: str, path_prefix: str = "") -> list[dict[str, Any]]:
        return [
            r
            for r in self.kb.requests
            if r["method"] == method and str(r["path"]).startswith(path_prefix)
        ]
