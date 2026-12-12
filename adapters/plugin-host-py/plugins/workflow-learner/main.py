"""学习工作流：把链接交给 learn-workflow 服务，产出的知识文档导入 Jarvis 知识库。

# 原插件解决什么问题

「这个 B站视频讲得好，帮我学下来」—— `astrbot_plugin_workflow_learner`
(410 行) 是个**薄客户端**：

1. 把 B站视频 / linux.do 帖子 / 普通网页 / linux.do 板块 提交给服务器上
   独立跑的 learn-workflow 服务（默认 `http://127.0.0.1:8765`）；
2. 后台轮询任务状态；
3. 完成后取回产出的 markdown，上传进知识库；
4. 回群通知。

抓取、字幕/转写/画面分析、LLM 整理**全在工作流服务里**。插件自己一点模型
都不用 —— 这是刻意的：原注释写明「规避『未找到可用的文本模型』问题」。

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| `context.kb_manager`（多库 + 实例缓存） | `_upload_kb()` 要 `get_kb_by_name` → `kb_insts[kb_id]` → 检查 `init_error` → `upload_document`，四步 |
| `asyncio.create_task` 常驻循环 | `_poll_loop()` 每 8 秒轮询一次；`_auto_loop()` 每 N 小时自动提交 |
| `context.send_message(umo, chain)` | 完成后主动回群通知 |
| `event.unified_msg_origin` | 任务里存 `session`，完成时按它回消息 |
| `get_astrbot_plugin_data_path()` | `notified.json` 去重记录 |
| `@filter.llm_tool(name="flow_learn")` | 让对话模型自己提交链接 |

# 在 Jarvis 里换成什么做法

| 原实现 | Jarvis | 差异 |
|---|---|---|
| `kb_manager.get_kb_by_name(kb_name)` + `kb_insts[kb_id]` | **删掉**。`/v1/kb/*` 只有一个库，没有名字也没有实例 | 配置项 `kb_name` → `doc_prefix`（用标题前缀区分来源） |
| `helper.upload_document(name, bytes, "md")` | `POST /v1/kb/documents` + `{title, format:"md", content}` | JSON 进、JSON 出 |
| 每 8 秒 `create_task` 轮询 | **工具式**：`workflow_poll` 由内核 cron 调，一次查一批 | 宿主无常驻调度器 |
| `_auto_loop` 定时提交 | **配置 + 工具**：`workflow_auto_submit` 由 cron 调 | 同上 |
| `context.send_message` 主动通知 | **不发**：`workflow_poll` 把通知内容交出去 | 宿主无主动出站通道 |
| `httpx.AsyncClient` | `urllib.request`（`http_json`） | 零第三方依赖 |
| `/工作流` 斜杠命令族 | 五个工具（提交/状态/历史/重试/自动提交） | 内核 v3 只有 `ToolCall` |

# 工作流服务本身没变

`/jobs`、`/jobs/{id}`、`/jobs/{id}/doc`、`/health`、`/config` 这些端点是
**外部服务**的，不是 Jarvis 的。它们照原样调用 —— 这部分是本插件真正的依赖，
服务不在就一个任务都提不了，会在文案里如实说「连不上工作流服务」。

# 状态

`complete`。功能闭环：提交 → 查询 → 取文档 → 入知识库 → 出通知内容。
降级项只有两条，且都不影响"能不能用"：

1. 轮询与自动学习**靠内核 cron 触发**（宿主没有常驻调度器）
2. 通知**不发**，只把内容交出去（宿主没有主动出站通道）

两条都在 README 的「缺什么」里写清了该由谁补。
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

_PLUGIN_DIR = Path(__file__).resolve().parent
_SHARED = _PLUGIN_DIR.parent / "_shared"
for _p in (str(_PLUGIN_DIR), str(_SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import http_json  # noqa: E402
import kb_client  # noqa: E402
import plugin_config  # noqa: E402
from plugin_api import plugin, tool  # noqa: E402

PLUGIN_ID = "workflow-learner"
VERSION = "1.0.0"
_MAIN_FILE = __file__

DEFAULTS: dict[str, Any] = {
    "workflow_url": "http://127.0.0.1:8765",
    "submit_timeout": 90.0,
    "fetch_timeout": 60.0,
    "doc_prefix": "learn_",
    "poll_limit": 40,
    "notified_keep": 2000,
    #: 落盘目录。空 = ``<插件目录>/var``。与 monitor / promise-keeper 同口径，
    #: 好让测试和「想放别处」的部署都能把状态挪出仓库。
    "state_dir": "",
    "llm_model": "",
    "vision_model": "",
    "llm_base_url": "",
    "llm_api_key": "",
    "kb_base_url": "http://127.0.0.1:8787",
    "kb_api_key": "",
    "request_timeout": 15.0,
}

#: 四类可学的内容。``kind`` 是工作流服务认的取值。
KINDS = ("bilibili", "linuxdo", "web", "board")

#: 模型覆盖项：非空时随任务下发给工作流（按任务覆盖服务默认）。
MODEL_KEYS = ("llm_model", "vision_model", "llm_base_url", "llm_api_key")

_BV = re.compile(r"BV[0-9A-Za-z]{10}")
_BILI_URL = re.compile(r"https?://[^\s，。！？、；\"']*bilibili\.com/video/[^\s，。！？、；\"']*")
_B23 = re.compile(r"https?://b23\.tv/[^\s，。！？、；\"']*")
_TOPIC_ID = re.compile(r"linux\.do/t/(?:topic/)?(?:[^/\s]+/)?(\d{3,})")
_ANY_URL = re.compile(r"https?://[^\s，。！？、；\"']+")

#: 任务状态码（工作流服务侧的取值）。
STATE_MARKS = {"done": "✅", "failed": "❌", "queued": "⏳", "processing": "🔄"}


# ---------------------------------------------------------------------------
# 链接识别（纯函数）
# ---------------------------------------------------------------------------


def classify(text: str) -> dict[str, Any]:
    """识别一段文本指向什么。返回 ``{kind, url, note}``；识别不了抛 ``ValueError``。

    判定顺序：**完整 B站链接 → BV 号 → linux.do 帖子 → linux.do 板块 → 普通 URL**。

    两处顺序都是刻意的：

    - **完整链接在 BV 号之前**。原插件先查 BV，于是
      ``.../video/BV1xx411c7mD?p=2`` 会被改写成不带 ``?p=2`` 的链接 ——
      分P视频就学到别的一集去了。完整链接优先能保住查询串。
    - **linux.do 在 `_ANY_URL` 之前**。反过来的话，linux.do 链接会先被当成
      ``web``，帖子 id 就丢了（原插件顺序正确，这里保持）。
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("输入是空的")

    m = _BILI_URL.search(raw) or _B23.search(raw)
    if m:
        return {"kind": "bilibili", "url": m.group(0), "note": ""}

    m = _BV.search(raw)
    if m:
        return {
            "kind": "bilibili",
            "url": f"https://www.bilibili.com/video/{m.group(0)}",
            "note": f"从 BV 号补全链接：{m.group(0)}",
        }

    if "linux.do" in raw:
        m = _TOPIC_ID.search(raw)
        if m:
            return {
                "kind": "linuxdo",
                "url": f"https://linux.do/t/topic/{m.group(1)}",
                "note": f"抽出帖子 id：{m.group(1)}",
            }
        # 没有数字 id → 当成板块/分类链接
        return {"kind": "board", "url": raw, "note": "没有帖子 id，按板块处理"}

    m = _ANY_URL.search(raw)
    if m:
        return {"kind": "web", "url": m.group(0).rstrip("，。！？、；"), "note": ""}

    raise ValueError("没识别到可学习的链接或 BV 号")


def doc_title_for(job: Mapping[str, Any], prefix: str = "learn_") -> str:
    """知识库文档标题：``<前缀><job_id>.md``。

    前缀有两个作用：区分「学习来的」与人工投稿；让孤儿排查能按前缀找。
    ``job_id`` 进标题保证唯一 —— 同 URL 重学（``force``）会产生新 job，
    覆盖旧文档的前提就是标题不同或先删。
    """
    job_id = str(job.get("job_id") or "unknown")
    return f"{prefix}{job_id}.md"


def summarize_history(jobs: Sequence[Mapping[str, Any]], *, limit: int = 15) -> str:
    """任务历史渲染成人话。状态用符号，详情按状态分支。"""
    if not jobs:
        return "还没有学习记录。"
    lines: list[str] = []
    for job in list(jobs)[: max(1, int(limit))]:
        mark = STATE_MARKS.get(str(job.get("state") or ""), "·")
        head = f"{mark} [{job.get('kind')}] {job.get('job_id')} "
        state = str(job.get("state") or "")
        if state == "done":
            head += f"《{job.get('doc_name') or '?'}》"
        elif state == "failed":
            head += f"{_clip(job.get('title') or job.get('url') or '', 40)}（{_clip(job.get('error') or '', 60)}）"
        else:
            head += _clip(job.get("title") or job.get("url") or "", 50)
        lines.append(head)
    return "最近工作流任务：\n" + "\n".join(lines)


def _clip(value: Any, limit: int) -> str:
    text = str(value or "").replace("\n", " ").strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def build_notifications(
    jobs: Sequence[Mapping[str, Any]],
    notified: set[str],
    *,
    include_failed: bool = True,
) -> list[dict[str, Any]]:
    """从任务列表里挑出「该通知但还没通知过」的。

    **只挑有 session 的**：自动任务（`session == ""`）是运维跑的，
    没有人在等结果，通知无处可发（原插件同样 `continue` 跳过）。

    ``include_failed=False`` 时只挑 ``done``。
    """
    out: list[dict[str, Any]] = []
    for job in jobs:
        job_id = str(job.get("job_id") or "")
        if not job_id or job_id in notified:
            continue
        session = str(job.get("session") or "")
        if not session:
            continue
        state = str(job.get("state") or "")
        if state == "done":
            out.append({"job": dict(job), "session": session, "state": state})
        elif state == "failed" and include_failed:
            out.append({"job": dict(job), "session": session, "state": state})
    return out


# ---------------------------------------------------------------------------
# 工作流服务客户端
# ---------------------------------------------------------------------------


class WorkflowError(RuntimeError):
    """工作流服务调用失败（连不上 / HTTP 错误 / 响应形状不对）。"""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class WorkflowClient:
    """learn-workflow 服务的薄封装。**外部服务**，不是 Jarvis 的一部分。"""

    def __init__(self, base_url: str, *, timeout: float = 30.0) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.timeout = float(timeout) if timeout else 30.0

    def _call(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        raw: bool = False,
    ) -> Any:
        try:
            status, payload = http_json.request_json(
                self.base_url, method, path, body=body, timeout=timeout or self.timeout
            )
        except http_json.HttpTransportError as exc:
            raise WorkflowError(
                f"连不上工作流服务 {self.base_url}：{exc}。"
                "learn-workflow 是独立服务，没起就提不了任务。"
            ) from None
        except http_json.HttpStatusError as exc:
            detail = exc.args[0] if exc.args else f"HTTP {exc.status}"
            raise WorkflowError(
                f"工作流服务返回 HTTP {exc.status}：{detail}", status=exc.status
            ) from None
        if raw:
            return status, payload
        return payload

    def health(self) -> dict[str, Any]:
        data = self._call("GET", "/health", timeout=8.0)
        return dict(data) if isinstance(data, dict) else {}

    def config(self) -> dict[str, Any]:
        data = self._call("GET", "/config", timeout=8.0)
        return dict(data) if isinstance(data, dict) else {}

    def submit(
        self,
        *,
        kind: str,
        url: str,
        force: bool,
        options: Mapping[str, Any],
        session: str = "",
        requested_by: str = "",
    ) -> dict[str, Any]:
        """``POST /jobs``。``session`` / ``requested_by`` 是**顶层**字段（不是 options 里的）。"""
        body = {
            "kind": kind,
            "url": url,
            "force": bool(force),
            "options": {k: v for k, v in dict(options).items()},
            "session": str(session or ""),
            "requested_by": str(requested_by or ""),
        }
        data = self._call("POST", "/jobs", body, timeout=90.0)
        return dict(data) if isinstance(data, dict) else {}

    def list_jobs(self, *, limit: int = 40) -> list[dict[str, Any]]:
        data = self._call("GET", f"/jobs?limit={max(1, int(limit))}", timeout=15.0)
        jobs = data.get("jobs") if isinstance(data, dict) else None
        return [dict(job) for job in jobs] if isinstance(jobs, list) else []

    def get_job(self, job_id: str) -> dict[str, Any]:
        data = self._call("GET", f"/jobs/{http_json.quote_path(job_id)}", timeout=15.0)
        job = data.get("job") if isinstance(data, dict) else None
        return dict(job) if isinstance(job, dict) else {}

    def fetch_doc(self, job_id: str) -> str:
        """取任务产出的 markdown 原文。

        ``/jobs/{id}/doc`` 返回的是**裸 markdown**（不是 JSON），所以这里要
        拿原始正文而不是走 JSON 解析 —— `request_json` 会在解析失败时抛错，
        对纯文本端点得绕开它。
        """
        path = f"/jobs/{http_json.quote_path(job_id)}/doc"
        url = f"{self.base_url}{path}"
        import urllib.error
        import urllib.request

        request = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            status = int(getattr(exc, "code", 0) or 0)
            body = b""
            try:
                body = exc.read()
            except Exception:  # noqa: BLE001
                body = b""
            finally:
                try:
                    exc.close()
                except Exception:  # noqa: BLE001
                    pass
            detail = body[:200].decode("utf-8", "replace").strip() or f"HTTP {status}"
            raise WorkflowError(f"取文档失败（HTTP {status}）：{detail}", status=status) from None
        except Exception as exc:  # noqa: BLE001 - URLError / 超时
            raise WorkflowError(f"取文档失败：{exc}") from None
        return raw.decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# 已通知记录
# ---------------------------------------------------------------------------


class NotifiedStore:
    """``notified.json``：记住哪些 job 已经通知过，防重复刷。

    只留最近 ``keep`` 条：这份记录的用途是"防重复"，不是审计；
    无限增长会让一个 json 变成几 MB 的读写负担（原插件也做了同样的裁剪）。
    """

    def __init__(self, path: Path, *, keep: int = 2000) -> None:
        self.path = path
        self.keep = max(1, int(keep))
        self.ids: set[str] = set()
        self.load_error = ""

    def load(self) -> "NotifiedStore":
        if not self.path.is_file():
            return self
        try:
            data = json.loads(self.path.read_bytes().decode("utf-8"))
        except (OSError, ValueError) as exc:
            self.load_error = f"通知记录读不出来（按空处理）：{exc}"
            return self
        items = data.get("notified") if isinstance(data, dict) else None
        if isinstance(items, list):
            self.ids = {str(x) for x in items if x}
        return self

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        kept = sorted(self.ids)[-self.keep :]
        self.path.write_bytes(
            json.dumps({"notified": kept}, ensure_ascii=False).encode("utf-8")
        )

    def add(self, job_id: str) -> None:
        self.ids.add(str(job_id))

    def __contains__(self, job_id: object) -> bool:
        return str(job_id) in self.ids


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="把 B站视频/linux.do帖子/网页 提交给 learn-workflow 服务，产出文档导入 Jarvis 知识库",
    capabilities=["tools"],
)
class WorkflowLearner:
    """提交 / 查询 / 导入 / 通知内容生成。"""

    def __init__(self) -> None:
        self.cfg = plugin_config.load_config(
            PLUGIN_ID,
            DEFAULTS,
            manifest_path=plugin_config.default_manifest_path(_MAIN_FILE),
        )
        base = str(self.cfg.get("state_dir") or "").strip()
        self.var_dir = Path(base) if base else (_PLUGIN_DIR / "var")
        self.var_dir.mkdir(parents=True, exist_ok=True)
        self.notified = NotifiedStore(
            self.var_dir / "notified.json", keep=int(self.cfg.get("notified_keep") or 2000)
        ).load()

    # -- 客户端 ----------------------------------------------------------

    def workflow(self, *, timeout: float | None = None) -> WorkflowClient:
        return WorkflowClient(
            str(self.cfg.get("workflow_url") or "http://127.0.0.1:8765"),
            timeout=float(timeout or self.cfg.get("request_timeout") or 30.0),
        )

    def kb(self) -> kb_client.KbClient:
        return kb_client.KbClient(
            str(self.cfg.get("kb_base_url") or kb_client.DEFAULT_BASE_URL),
            api_key=str(self.cfg.get("kb_api_key") or ""),
            timeout=float(self.cfg.get("request_timeout") or 15.0),
        )

    def model_options(self) -> dict[str, Any]:
        """非空的模型覆盖项。空值不下发 —— 空串会覆盖服务端默认配置。"""
        out: dict[str, Any] = {}
        for key in MODEL_KEYS:
            value = str(self.cfg.get(key) or "").strip()
            if value:
                out[key] = value
        return out

    # -- 提交 ------------------------------------------------------------

    def submit(
        self,
        kind: str,
        url: str,
        *,
        force: bool = False,
        limit: int | None = None,
        session_id: str = "",
        requested_by: str = "",
    ) -> dict[str, Any]:
        if kind not in KINDS:
            return {"ok": False, "error": f"kind 只能是 {KINDS}，收到 {kind!r}"}
        options: dict[str, Any] = dict(self.model_options())
        if limit is not None:
            options["limit"] = int(limit)

        try:
            data = self.workflow(timeout=float(self.cfg.get("submit_timeout") or 90.0)).submit(
                kind=kind,
                url=url,
                force=force,
                options=options,
                session=session_id,
                requested_by=requested_by,
            )
        except WorkflowError as exc:
            return {"ok": False, "reason": "workflow_down", "error": str(exc)}

        if "error" in data:
            return {"ok": False, "reason": "rejected", "error": f"工作流拒绝任务：{data['error']}"}

        job = data.get("job") or {}
        job_id = str(job.get("job_id") or "")

        if data.get("dedup"):
            state = str(job.get("state") or "")
            if state == "done":
                return {
                    "ok": True,
                    "deduped": True,
                    "state": state,
                    "job_id": job_id,
                    "message": f"该内容已入库《{job.get('doc_name')}》（任务 {job_id}），如需重学请加 force",
                }
            return {
                "ok": True,
                "deduped": True,
                "state": state,
                "job_id": job_id,
                "message": f"该内容正在学习（{state}，任务 {job_id}），完成后会通知",
            }

        if kind == "board":
            children = job.get("children") or []
            extra = "" if children else "（没有取到可学习的帖子）"
            return {
                "ok": True,
                "job_id": job_id,
                "kind": kind,
                "children": len(children),
                "message": (
                    f"板块任务已展开：{job.get('note') or f'{len(children)} 篇'}\n"
                    f"父任务 {job_id}{extra}\n完成后会逐一通知结果"
                ),
            }

        return {
            "ok": True,
            "job_id": job_id,
            "kind": kind,
            "url": url,
            "message": f"已提交工作流（任务 {job_id}）：{kind} {url}",
        }

    # -- 导入知识库 ------------------------------------------------------

    def import_document(self, job_id: str) -> dict[str, Any]:
        """取任务产出的 markdown 并入库。返回 ``{ok, title, doc_id, ...}``。"""
        try:
            job = self.workflow().get_job(job_id)
        except WorkflowError as exc:
            return {"ok": False, "reason": "workflow_down", "error": str(exc)}

        state = str(job.get("state") or "")
        if state != "done":
            return {
                "ok": False,
                "reason": "not_done",
                "error": f"任务 {job_id} 尚未完成（{state}），无法导入",
            }

        try:
            content = self.workflow(
                timeout=float(self.cfg.get("fetch_timeout") or 60.0)
            ).fetch_doc(job_id)
        except WorkflowError as exc:
            return {"ok": False, "reason": "fetch_failed", "error": str(exc)}

        if not content.strip():
            return {"ok": False, "reason": "empty_doc", "error": "工作流产出的文档是空的"}

        title = doc_title_for(job, str(self.cfg.get("doc_prefix") or "learn_"))
        client = self.kb()
        try:
            # 同标题先删：学习结果会随模型/字幕变化，重学时旧版必须清掉，
            # 否则语义检索会同时命中新旧两版。
            removed = kb_client.delete_by_title(client, title)
            result = client.upload_document(title, content, "md")
        except kb_client.KbDisabled as exc:
            return {
                "ok": False,
                "reason": "kb_disabled",
                "error": (
                    "知识库未启用（服务端 503 / kb_disabled）。"
                    f"去 Jarvis 配置里加 [knowledge] enabled = true 并重启。原话：{exc}"
                ),
            }
        except kb_client.KbError as exc:
            return {"ok": False, "reason": "kb_error", "error": f"入库失败：{exc}"}

        document = result.get("document") if isinstance(result, dict) else {}
        payload: dict[str, Any] = {
            "ok": True,
            "title": title,
            "doc_id": str((document or {}).get("id") or ""),
            "chunk_count": int((document or {}).get("chunk_count") or 0),
            "replaced": removed,
            "deduped": bool(result.get("deduped")) if isinstance(result, dict) else False,
            "message": f"已入库《{title}》",
        }
        if isinstance(result, dict) and result.get("embed_error"):
            # 入库成功但没向量 = 语义检索命中不到。必须说出来。
            payload["embed_error"] = result["embed_error"]
            payload["message"] += f"（但嵌入失败：{result['embed_error']}，检索命中不到）"
        return payload

    # -- 查询 ------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        """服务状态 + 知识库统计。服务连不上时**不返回空**，把原因说清。"""
        out: dict[str, Any] = {"ok": True, "workflow_url": self.cfg.get("workflow_url")}
        try:
            health = self.workflow().health()
            out["workflow"] = {
                "reachable": True,
                "version": health.get("version"),
                "queued": health.get("queued"),
                "processing": health.get("processing"),
            }
        except WorkflowError as exc:
            out["ok"] = False
            out["workflow"] = {"reachable": False, "error": str(exc)}
            # 服务连不上就不用继续问它 config 了，但知识库统计仍然可以给；
            # 不过没有服务也就没什么可看，直接返回让用户去查服务。
            return {**out, "message": "工作流服务连不上，先把它起起来。"}

        try:
            cfg = self.workflow().config()
            out["service_config"] = {
                "llm_model": cfg.get("llm_model"),
                "llm_configured": bool(cfg.get("llm_configured")),
                "bili_cookies": bool(cfg.get("bili_cookies")),
                "linuxdo_cookies": bool(cfg.get("linuxdo_cookies")),
                "dashscope_configured": bool(cfg.get("dashscope_configured")),
            }
        except WorkflowError as exc:
            out["service_config"] = {"error": str(exc)}

        out["plugin_overrides"] = self.model_options()

        try:
            stats = self.kb().stats()
            out["kb"] = stats
            out["kb_available"] = True
        except kb_client.KbDisabled as exc:
            out["kb_available"] = False
            out["kb_note"] = f"知识库未启用：{exc}"
        except kb_client.KbError as exc:
            out["kb_available"] = False
            out["kb_note"] = f"知识库调用失败：{exc}"
        out["notified_count"] = len(self.notified.ids)
        return out

    def history(self, *, limit: int = 10) -> dict[str, Any]:
        try:
            jobs = self.workflow().list_jobs(limit=max(1, min(int(limit), 20)))
        except WorkflowError as exc:
            return {"ok": False, "reason": "workflow_down", "error": str(exc)}
        return {"ok": True, "count": len(jobs), "text": summarize_history(jobs), "jobs": jobs}

    # -- 轮询与通知 ------------------------------------------------------

    def poll(self, *, import_done: bool = True, limit: int = 40) -> dict[str, Any]:
        """检查一遍任务状态。**不发通知** —— 把通知内容交出去。

        ``import_done=True`` 时对每个新完成的非板块任务直接入库（这正是
        原插件 `_deliver` 的行为）。入库失败也照样产出一条通知内容
        （原插件同样：失败要让人知道，否则"提交了没下文"）。
        """
        try:
            jobs = self.workflow().list_jobs(limit=int(self.cfg.get("poll_limit") or limit))
        except WorkflowError as exc:
            return {"ok": False, "reason": "workflow_down", "error": str(exc)}

        pending = build_notifications(jobs, self.notified.ids)
        notifications: list[dict[str, Any]] = []
        for item in pending:
            job = item["job"]
            job_id = str(job.get("job_id") or "")
            state = item["state"]

            if state == "done":
                if str(job.get("kind") or "") == "board":
                    text = f"📋 板块任务 {job_id}：{job.get('note') or '已展开子任务'}"
                elif import_done:
                    outcome = self.import_document(job_id)
                    if outcome.get("ok"):
                        text = f"📚 学习完成：{outcome['message']}"
                    else:
                        text = (
                            f"⚠️ 工作流已完成任务 {job_id}"
                            f"（{job.get('doc_name') or ''}），但导入知识库失败："
                            f"{_clip(outcome.get('error'), 200)}"
                        )
                else:
                    text = f"📚 学习完成（任务 {job_id}），文档未导入（import_done=false）"
            else:
                text = (
                    f"❌ 学习失败（{job.get('kind')}）\n"
                    f"来源：{job.get('url')}\n原因：{_clip(job.get('error'), 300)}"
                )

            self.notified.add(job_id)
            notifications.append(
                {
                    "job_id": job_id,
                    "session_id": item["session"],
                    "state": state,
                    "text": text,
                }
            )

        if notifications:
            self.notified.save()

        return {
            "ok": True,
            "checked": len(jobs),
            "notifications": notifications,
            "count": len(notifications),
            "note": (
                "这些通知**还没发**：宿主没有主动出站通道，"
                "请由内核按 session_id 发送。"
            ),
        }

    def auto_submit(self) -> dict[str, Any]:
        """自动学习：把配置里关注的板块提交一批。由 cron 调。"""
        watch = [
            item.strip()
            for item in str(self.cfg.get("auto_watch") or "").replace("，", ",").split(",")
            if item.strip()
        ]
        if not watch:
            return {"ok": True, "submitted": 0, "note": "auto_watch 是空的，没什么可提交"}
        results = []
        for ref in watch:
            outcome = self.submit("board", ref, session_id="", requested_by="auto")
            results.append({"ref": ref, "ok": bool(outcome.get("ok")), "message": outcome.get("message") or outcome.get("error")})
        return {
            "ok": all(r["ok"] for r in results),
            "submitted": sum(1 for r in results if r["ok"]),
            "results": results,
        }

    # -- 工具 ------------------------------------------------------------

    @tool(
        "workflow_learn",
        "把一个链接交给学习工作流：B站视频/BV号、linux.do 帖子/板块、普通网页都行。"
        "工作流会抓取、转写、整理成知识文档，完成后导入知识库。"
        "用户发来链接说「帮我学一下」「收藏这个」时用它。",
        {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "要学的链接或 BV 号"},
                "force": {"type": "boolean", "description": "忽略已学过的去重，强制重跑"},
                "session_id": {"type": "string", "description": "完成后通知回哪个会话"},
                "requested_by": {"type": "string", "description": "发起人 id"},
            },
            "required": ["url"],
        },
    )
    def tool_learn(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        spec = args or {}
        raw = str(spec.get("url") or "").strip()
        if not raw:
            return {"ok": False, "error": "url 不能为空"}
        try:
            target = classify(raw)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        return self.submit(
            str(target["kind"]),
            str(target["url"]),
            force=bool(spec.get("force")),
            session_id=str(spec.get("session_id") or ""),
            requested_by=str(spec.get("requested_by") or ""),
        )

    @tool(
        "workflow_retry_import",
        "把一个已完成的学习任务重新导入知识库（比如上次导入失败、或想覆盖旧版）。",
        {
            "type": "object",
            "properties": {"job_id": {"type": "string", "description": "任务 id"}},
            "required": ["job_id"],
        },
    )
    def tool_retry_import(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        job_id = str((args or {}).get("job_id") or "").strip()
        if not job_id:
            return {"ok": False, "error": "job_id 不能为空"}
        return self.import_document(job_id)

    @tool(
        "workflow_status",
        "学习工作流的状态：服务可达性、整理模型配置、Cookie 状态、知识库统计、"
        "本插件下发了哪些模型覆盖。用户问「工作流在跑吗」时用它。",
        {"type": "object", "properties": {}},
    )
    def tool_status(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.status()

    @tool(
        "workflow_history",
        "最近的学习任务列表（含状态与产出文档名）。",
        {"type": "object", "properties": {"limit": {"type": "integer", "description": "取几条（缺省 10，上限 20）"}}},
    )
    def tool_history(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        try:
            limit = int((args or {}).get("limit") or 10)
        except (TypeError, ValueError):
            limit = 10
        return self.history(limit=limit)

    @tool(
        "workflow_poll",
        "检查一遍学习任务，把新完成的导入知识库，并返回**待发通知清单**"
        "（[{session_id, text}]；它自己不发）。内核 cron 应该周期性调它。",
        {
            "type": "object",
            "properties": {
                "import_done": {
                    "type": "boolean",
                    "description": "完成的任务是否直接入库（缺省 true）",
                }
            },
        },
    )
    def tool_poll(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        spec = args or {}
        import_done = spec.get("import_done")
        return self.poll(import_done=True if import_done is None else bool(import_done))

    @tool(
        "workflow_auto_submit",
        "按配置里关注的分区（auto_watch）自动提交一批板块学习任务。由 cron 调。",
        {"type": "object", "properties": {}},
    )
    def tool_auto_submit(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.auto_submit()
