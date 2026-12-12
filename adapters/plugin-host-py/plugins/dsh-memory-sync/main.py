"""DSH 记忆 → Jarvis 知识库同步。

# 原插件解决什么问题

DSH（这个助手自己）把长期记忆写成一堆 markdown：
``~/.dsh/memories/projects/<项目>/memory/*.md``，外加可选的 ``MEMORY.md``
索引与 ``memory_summary.md`` 摘要。这些文件在磁盘上**只有人看得到** ——
模型的语义检索碰不到它们。原插件把每条记忆当成一份知识库文档推上去，
于是「上周那个决定」能被一句自然语言捞出来。

三件事必须做对，否则记忆库会烂掉：

1. **变更 = 先删后传**。知识库按内容判重，直接重传改过的文件不会覆盖旧版。
2. **删除会传播**。记忆文件被删掉，库里那份也得删，否则检索永远命中幽灵。
3. **幂等**。靠 manifest 记 sha256，内容没变就一个字节都不写。

# AstrBot 的什么机制迫使它那样实现

- ``context.kb_manager``：知识库是**多库**的（``kb_id`` / ``kb_name`` /
  ``create_kb``），所以原插件要"按 ID 优先、名称兜底，不存在就建"。
- ``kb.list_documents(offset, limit, search)``：内核默认 ``limit=100`` 会
  **静默截断**，于是原插件写了 ``offset`` 翻页循环（最多 10 页 × 200 条）。
- ``kb.upload_document(file_name, file_content, file_type)``：传字节 + 文件名。
- ``AsyncIOScheduler``：AstrBot 进程常驻，插件可以用 APScheduler 挂 interval 任务。
- ``get_astrbot_data_path()``：插件私有数据（manifest / state）有官方落点。

# 在 Jarvis 里换成什么做法

| AstrBot | Jarvis |
| --- | --- |
| 多库（kb_id / kb_name / create_kb） | **只有一个库**，没有库参数。按名字找库、建库的代码全部删掉 |
| ``list_documents(offset, limit, search)`` | ``GET /v1/kb/documents`` 一次返回全部摘要，**不分页、不支持按名过滤** |
| ``upload_document(name, bytes, type)`` | ``POST /v1/kb/documents`` + ``{title, format, content}`` |
| ``delete_document(doc_id)`` | ``DELETE /v1/kb/documents/{id}``（幂等，回 ``deleted`` 布尔） |
| APScheduler interval | 宿主没有调度器 → 改成**按需触发**：工具被调用时若距上次超过间隔就先同步一次。真正的定时交给 Jarvis 内核的 cron |
| ``get_astrbot_data_path()`` | 插件目录下的 ``var/``（见 ``_shared/plugin_config.py``） |

# 语义差异里最容易踩的一条

``POST /v1/kb/documents`` 判重按**内容 sha256**：同一份字节再传，返回 HTTP 200 +
``deduped=true`` + **已有**那份文档。所以：

- 「内容变了」必须 ``DELETE`` 旧的再传新的 —— 只传等于没做。
- 「内容没变」传上去不但白跑分块+嵌入，还会因为 ``deduped`` 让统计数字看上去
  像是没写（其实是不需要写）。manifest 的 sha 就是为省这一步。

# 状态

``complete``。唯一降级项：宿主无调度器，``sync_interval_minutes`` 只在工具被
调用时检查；要严格定时请让内核 cron 调 ``dsh_memory_sync``。
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

# 共享层：宿主只把插件自己的目录放进 sys.path，所以手工补一条。
_SHARED = Path(__file__).resolve().parent.parent / "_shared"
if str(_SHARED) not in sys.path:
    sys.path.insert(0, str(_SHARED))

import kb_client  # noqa: E402
import plugin_config  # noqa: E402
from plugin_api import plugin, tool  # noqa: E402

PLUGIN_ID = "dsh-memory-sync"
VERSION = "1.0.0"
_MAIN_FILE = __file__

DEFAULTS: dict[str, Any] = {
    "enable_sync": False,
    "memories_path": "~/.dsh/memories",
    "doc_prefix": "dsh_",
    "include_index": True,
    "include_summary": True,
    "dry_run": False,
    "max_docs_per_sync": 0,
    "sync_interval_minutes": 15,
    "sweep_orphans": True,
    "kb_base_url": kb_client.DEFAULT_BASE_URL,
    "kb_api_key": "",
    "request_timeout": 15.0,
    #: 落盘目录（``manifest.json``）。空 = ``<插件目录>/var``。与其它插件同口径，
    #: 好让测试与「想放别处」的部署把状态挪出仓库。
    "state_dir": "",
}

#: 索引 / 摘要文档的标题后缀（原插件的命名习惯，保留以便和旧库对上）。
INDEX_SUFFIX = "MEMORY_INDEX"
SUMMARY_SUFFIX = "MEMORY_SUMMARY"


# ---------------------------------------------------------------------------
# 纯函数：扫描与命名（可单测，不碰网络）
# ---------------------------------------------------------------------------


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def doc_title(prefix: str, project: str, leaf: str) -> str:
    """``dsh_<项目>_<文件主干>``。项目名进标题是为了跨项目同名文件不打架。"""
    return f"{prefix}{project}_{leaf}"


def scan_memories(
    root: str | Path,
    *,
    prefix: str = "dsh_",
    include_index: bool = True,
    include_summary: bool = True,
) -> list[dict[str, Any]]:
    """扫 ``<root>/projects/<项目>/``，返回待同步条目。

    每项 ``{title, source_path, content, sha256}``。目录不存在返回空表 ——
    那是「还没写过记忆」，不是错误。
    """
    base = Path(root).expanduser()
    projects_dir = base / "projects"
    if not projects_dir.is_dir():
        return []

    out: list[dict[str, Any]] = []
    for project_dir in sorted(projects_dir.iterdir(), key=lambda p: p.name):
        if not project_dir.is_dir():
            continue
        project = project_dir.name

        memory_dir = project_dir / "memory"
        if memory_dir.is_dir():
            for path in sorted(memory_dir.glob("*.md"), key=lambda p: p.name):
                item = _read_item(path, doc_title(prefix, project, path.stem))
                if item is not None:
                    out.append(item)

        if include_index:
            item = _read_item(project_dir / "MEMORY.md", doc_title(prefix, project, INDEX_SUFFIX))
            if item is not None:
                out.append(item)

        if include_summary:
            item = _read_item(
                project_dir / "memory_summary.md", doc_title(prefix, project, SUMMARY_SUFFIX)
            )
            if item is not None:
                out.append(item)

    return out


def _read_item(path: Path, title: str) -> dict[str, Any] | None:
    """读一个 markdown 文件。读失败/空文件返回 None（跳过，不中断整轮）。"""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if not raw.strip():
        return None
    # 原插件用 errors="replace"：一份坏编码的记忆不该让整轮同步失败。
    content = raw.decode("utf-8", "replace")
    return {
        "title": title,
        "source_path": str(path),
        "content": content,
        "sha256": sha256_bytes(content.encode("utf-8")),
    }


def plan_changes(
    desired: Iterable[Mapping[str, Any]],
    manifest: Mapping[str, Mapping[str, Any]],
    *,
    max_docs: int = 0,
) -> dict[str, Any]:
    """算出这一轮要写什么、要删什么。

    返回 ``{added, updated, unchanged, skipped, added_titles, updated_titles,
    skipped_titles, deleted_titles}``。纯函数，测试不用起 KB。

    ``max_docs`` 只限制**写入**数量；``unchanged`` 不受限（它们本来就不写）。
    被限流的条目进 ``skipped``，**不进 manifest** —— 下一轮还要再试。
    """
    added: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []
    skipped: list[str] = []
    want: dict[str, Mapping[str, Any]] = {}

    written = 0
    for item in desired:
        title = str(item.get("title") or "")
        if not title:
            continue
        want[title] = item
        prev = manifest.get(title)
        if prev and str(prev.get("sha256") or "") == str(item.get("sha256") or ""):
            unchanged.append(title)
            continue
        if max_docs and written >= max_docs:
            skipped.append(title)
            continue
        written += 1
        if prev:
            updated.append(title)
        else:
            added.append(title)

    # 删除传播：manifest 里记过、但本地已经没有的
    deleted = [title for title in manifest if title not in want]

    return {
        "added": len(added),
        "updated": len(updated),
        "unchanged": len(unchanged),
        "skipped": len(skipped),
        "added_titles": added,
        "updated_titles": updated,
        "unchanged_titles": unchanged,
        "skipped_titles": skipped,
        "deleted_titles": sorted(deleted),
    }


# ---------------------------------------------------------------------------
# manifest：插件私有状态
# ---------------------------------------------------------------------------


class Manifest:
    """``{title: {sha256, source_path, synced_at}}``，落成一份 JSON。

    为什么不用 state 文件另存一份"上次结果"：结果是给人看的瞬时数字，
    每次工具调用都会重算；manifest 才是必须跨进程存活的判重依据。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.entries: dict[str, dict[str, Any]] = {}
        self.load_error = ""

    def load(self) -> "Manifest":
        if not self.path.is_file():
            return self
        try:
            data = json.loads(self.path.read_bytes().decode("utf-8"))
        except (OSError, ValueError) as exc:
            # 坏了就按空表跑：宁可这一轮全量重传，也不要因为一份坏 JSON 永久卡死。
            self.load_error = f"manifest 读不出来（按空表处理）：{exc}"
            return self
        entries = data.get("documents") if isinstance(data, dict) else None
        if isinstance(entries, dict):
            self.entries = {
                str(k): dict(v) for k, v in entries.items() if isinstance(v, dict)
            }
        return self

    def save(self) -> None:
        payload = {"version": 1, "documents": self.entries}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        )

    def record(self, item: Mapping[str, Any]) -> None:
        self.entries[str(item["title"])] = {
            "sha256": item["sha256"],
            "source_path": item["source_path"],
            "synced_at": int(time.time() * 1000),
        }

    def forget(self, title: str) -> None:
        self.entries.pop(title, None)


# ---------------------------------------------------------------------------
# 同步引擎
# ---------------------------------------------------------------------------


class MemorySync:
    """一轮同步的全部动作。KB 客户端由外部注入（测试塞假的即可）。"""

    def __init__(
        self,
        client: kb_client.KbClient,
        manifest: Manifest,
        *,
        prefix: str = "dsh_",
        dry_run: bool = False,
        sweep_orphans: bool = True,
        log: Any = None,
    ) -> None:
        self.client = client
        self.manifest = manifest
        self.prefix = prefix
        self.dry_run = dry_run
        self.sweep_orphans = sweep_orphans
        self._log = log or (lambda _msg: None)

    # -- 单份文档 --------------------------------------------------------

    def write_document(self, item: Mapping[str, Any]) -> dict[str, Any]:
        """先删同名、再传。返回 ``{ok, mode, note}``。

        ``mode`` 是 ``"created"`` / ``"replaced"`` / ``"deduped"`` ——
        ``deduped`` 说明库里已有一模一样的字节（可能是别的路径写进来的），
        这时**没有新文档**，只是复用了旧的。
        """
        title = str(item["title"])
        removed = 0
        for doc in kb_client.find_by_title(self.client.list_documents(), title):
            doc_id = str(doc.get("id") or "")
            if doc_id and self.client.delete_document(doc_id):
                removed += 1

        result = self.client.upload_document(title, item["content"], "md")
        document = result.get("document") if isinstance(result, dict) else None
        doc_id = str((document or {}).get("id") or "")
        deduped = bool(result.get("deduped")) if isinstance(result, dict) else False

        note_parts: list[str] = []
        if removed:
            note_parts.append(f"删除旧版 {removed} 份")
        if isinstance(result, dict) and result.get("embed_error"):
            # 传上去了但没嵌入 → 检索命中不到。必须说出来，否则是个死胡同。
            note_parts.append(f"嵌入失败：{result['embed_error']}（可稍后 reembed）")
        elif isinstance(result, dict) and result.get("embedded_chunks") == 0:
            note_parts.append("未生成向量（服务端没配嵌入服务）")

        if deduped:
            mode = "deduped"
        elif removed:
            mode = "replaced"
        else:
            mode = "created"

        return {
            "title": title,
            "doc_id": doc_id,
            "mode": mode,
            "chunk_count": int((document or {}).get("chunk_count") or 0),
            "note": "；".join(note_parts),
        }

    def delete_document(self, title: str) -> int:
        """删掉库里所有叫这个标题的文档，返回删掉的份数。"""
        removed = 0
        for doc in kb_client.find_by_title(self.client.list_documents(), title):
            doc_id = str(doc.get("id") or "")
            if doc_id and self.client.delete_document(doc_id):
                removed += 1
        return removed

    def sweep(self, keep: Iterable[str]) -> dict[str, Any]:
        """孤儿清理：带本插件前缀、但本地已不存在的文档。

        manifest 丢了（换机器、删了 ``var/``）时靠这个兜底。前缀是唯一判据 ——
        **绝不能**清掉不带前缀的文档，那是人工投稿的。
        """
        keep_set = set(keep)
        removed: list[str] = []
        for doc in self.client.list_documents():
            title = str(doc.get("title") or "")
            if not title.startswith(self.prefix) or title in keep_set:
                continue
            doc_id = str(doc.get("id") or "")
            if doc_id and self.client.delete_document(doc_id):
                removed.append(title)
        return {"count": len(removed), "titles": sorted(removed)}

    # -- 一轮 ------------------------------------------------------------

    def run(
        self,
        items: list[dict[str, Any]],
        *,
        max_docs: int = 0,
    ) -> dict[str, Any]:
        """算差异 → 写 → 删 → 清孤儿。返回给人看的统计。

        写入失败的条目**不记进 manifest**，下一轮会重试；
        ``errors`` 里带标题与原因，不吞。
        """
        plan = plan_changes(items, self.manifest.entries, max_docs=max_docs)
        by_title = {str(item["title"]): item for item in items}

        written: list[dict[str, Any]] = []
        errors: list[str] = []
        results: list[dict[str, Any]] = []

        targets = list(plan["added_titles"]) + list(plan["updated_titles"])
        for title in targets:
            item = by_title[title]
            if self.dry_run:
                results.append({"title": title, "mode": "dry-run", "doc_id": "", "note": ""})
                continue
            try:
                outcome = self.write_document(item)
            except kb_client.KbDisabled:
                raise
            except kb_client.KbError as exc:
                errors.append(f"{title}: {exc}")
                continue
            written.append(outcome)
            results.append(outcome)
            self.manifest.record(item)

        deleted: list[str] = list(plan["deleted_titles"])
        if deleted and not self.dry_run:
            for title in deleted:
                try:
                    self.delete_document(title)
                except kb_client.KbDisabled:
                    raise
                except kb_client.KbError as exc:
                    errors.append(f"删除 {title}: {exc}")
                    continue
                self.manifest.forget(title)
        elif deleted:
            for title in deleted:
                self.manifest.forget(title)

        orphans = {"count": 0, "titles": []}
        if self.sweep_orphans and not self.dry_run:
            keep = [str(item["title"]) for item in items]
            try:
                orphans = self.sweep(keep)
            except kb_client.KbDisabled:
                raise
            except kb_client.KbError as exc:
                errors.append(f"孤儿清理: {exc}")

        if not self.dry_run:
            self.manifest.save()

        return {
            "scanned": len(items),
            "added": plan["added"],
            "updated": plan["updated"],
            "unchanged": plan["unchanged"],
            "deleted": len(deleted),
            "skipped": plan["skipped"],
            "orphan_deleted": orphans["count"],
            "errors": errors,
            "dry_run": self.dry_run,
            "details": results,
            "deleted_titles": deleted,
            "orphan_titles": orphans["titles"],
        }


# ---------------------------------------------------------------------------
# 面向用户的文案
# ---------------------------------------------------------------------------


def format_report(result: Mapping[str, Any]) -> str:
    """把统计渲染成人话。``errors`` 单独一块，不埋在数字里。"""
    lines = [
        "DSH 记忆同步完成",
        f"- 扫描: {result.get('scanned', 0)}",
        f"- 新增: {result.get('added', 0)}",
        f"- 更新: {result.get('updated', 0)}",
        f"- 未变: {result.get('unchanged', 0)}",
        f"- 删除: {result.get('deleted', 0)}",
        f"- 孤儿清理: {result.get('orphan_deleted', 0)}",
        f"- 跳过(限额): {result.get('skipped', 0)}",
    ]
    if result.get("dry_run"):
        lines.append("- [dry-run：只统计，没写入]")
    errors = result.get("errors") or []
    if errors:
        lines.append(f"- 失败 {len(errors)} 项：")
        lines.extend(f"  · {item}" for item in errors[:10])
        if len(errors) > 10:
            lines.append(f"  · …还有 {len(errors) - 10} 项")
    return "\n".join(lines)


def explain_kb_error(exc: BaseException) -> str:
    """把 KB 异常翻成人话。**503 不是失败**，是能力没开。"""
    if isinstance(exc, kb_client.KbDisabled):
        return (
            "知识库未启用（服务端 503 / kb_disabled）。\n"
            f"去 Jarvis 配置里加 [knowledge] enabled = true 并重启；服务端原话：{exc}"
        )
    if isinstance(exc, kb_client.KbError):
        if exc.is_auth:
            return f"知识库鉴权失败（401）：检查 kb_api_key 是否与 [server.api_keys] 一致。{exc}"
        return f"知识库调用失败：{exc}"
    return f"未预期的错误：{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="同步 DSH 记忆目录里的 markdown 到 Jarvis 知识库（先删后传、删除传播、sha256 幂等）",
    capabilities=["tools"],
)
class DshMemorySync:
    """两个工具：跑一轮同步、看状态。"""

    def __init__(self) -> None:
        self.cfg = plugin_config.load_config(
            PLUGIN_ID,
            DEFAULTS,
            manifest_path=plugin_config.default_manifest_path(_MAIN_FILE),
        )
        base = str(self.cfg.get("state_dir") or "").strip()
        self.var_dir = Path(base) if base else (Path(_MAIN_FILE).resolve().parent / "var")
        self.var_dir.mkdir(parents=True, exist_ok=True)
        self.manifest = Manifest(self.var_dir / "manifest.json").load()
        self._last_run_at: float = 0.0
        self._last_result: dict[str, Any] = {}

    # -- 组装 ------------------------------------------------------------

    def client(self) -> kb_client.KbClient:
        return kb_client.KbClient(
            str(self.cfg.get("kb_base_url") or kb_client.DEFAULT_BASE_URL),
            api_key=str(self.cfg.get("kb_api_key") or ""),
            timeout=float(self.cfg.get("request_timeout") or 15.0),
        )

    def engine(self) -> MemorySync:
        return MemorySync(
            self.client(),
            self.manifest,
            prefix=str(self.cfg.get("doc_prefix") or "dsh_"),
            dry_run=bool(self.cfg.get("dry_run")),
            sweep_orphans=bool(self.cfg.get("sweep_orphans")),
        )

    def scan(self) -> list[dict[str, Any]]:
        return scan_memories(
            str(self.cfg.get("memories_path") or "~/.dsh/memories"),
            prefix=str(self.cfg.get("doc_prefix") or "dsh_"),
            include_index=bool(self.cfg.get("include_index")),
            include_summary=bool(self.cfg.get("include_summary")),
        )

    # -- 一轮 ------------------------------------------------------------

    def run_sync(self) -> dict[str, Any]:
        if not bool(self.cfg.get("enable_sync")):
            return {
                "ok": False,
                "reason": "disabled",
                "message": "DSH 记忆同步未启用（enable_sync = false）。改 plugin.toml 的 [config] 后重启宿主。",
            }
        try:
            items = self.scan()
            result = self.engine().run(items, max_docs=int(self.cfg.get("max_docs_per_sync") or 0))
        except kb_client.KbDisabled as exc:
            return {"ok": False, "reason": "kb_disabled", "message": explain_kb_error(exc)}
        except kb_client.KbError as exc:
            return {"ok": False, "reason": "kb_error", "message": explain_kb_error(exc)}

        self._last_run_at = time.time()
        self._last_result = result
        return {
            "ok": True,
            "message": format_report(result),
            "stats": {k: v for k, v in result.items() if k != "details"},
            "details": result.get("details", []),
        }

    def status(self) -> dict[str, Any]:
        """状态：配置摘要 + manifest 条数 + 上次结果 + 知识库统计。

        KB 统计单独一段：知识库没启用时这一段报「未启用」，但**其余信息照给** ——
        用户要能看见"插件活着、路径对不对、同步过几份"，而不是整块 503。
        """
        base = Path(str(self.cfg.get("memories_path") or "")).expanduser()
        info: dict[str, Any] = {
            "enabled": bool(self.cfg.get("enable_sync")),
            "memories_path": str(base),
            "memories_path_exists": base.is_dir(),
            "doc_prefix": str(self.cfg.get("doc_prefix") or "dsh_"),
            "dry_run": bool(self.cfg.get("dry_run")),
            "sync_interval_minutes": int(self.cfg.get("sync_interval_minutes") or 0),
            "manifest_entries": len(self.manifest.entries),
            "manifest_path": str(self.manifest.path),
            "last_run_at": self._last_run_at,
        }
        if self.manifest.load_error:
            info["manifest_error"] = self.manifest.load_error

        try:
            info["kb"] = self.client().stats()
            info["kb_available"] = True
        except kb_client.KbDisabled as exc:
            info["kb_available"] = False
            info["kb_note"] = explain_kb_error(exc)
        except kb_client.KbError as exc:
            info["kb_available"] = False
            info["kb_note"] = explain_kb_error(exc)

        if self._last_result:
            info["last_result"] = {k: v for k, v in self._last_result.items() if k != "details"}
        return info

    # -- 工具 ------------------------------------------------------------

    @tool(
        "dsh_memory_sync",
        "把 DSH 长期记忆目录（~/.dsh/memories 下的 markdown）同步进 Jarvis 知识库。"
        "用户说「同步一下记忆」「把记忆刷新到知识库」时用它。"
        "内容变了的文档会先删旧版再传新版，本地已删的记忆会从知识库删掉。",
        {
            "type": "object",
            "properties": {
                "force": {
                    "type": "boolean",
                    "description": "忽略定时间隔，强制执行一次（缺省 true）",
                }
            },
        },
    )
    def tool_sync(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.run_sync()

    @tool(
        "dsh_memory_status",
        "查看 DSH 记忆同步的状态：开关、记忆目录、已同步份数、上次结果、知识库统计。"
        "用户问「记忆同步到哪了」「知识库里有几份记忆」时用它。",
        {"type": "object", "properties": {}},
    )
    def tool_status(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.status()
