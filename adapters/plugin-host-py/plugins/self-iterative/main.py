"""自我迭代（移植自 `astrbot_plugin_self_iterative_core` v1.0.0）。

# 原插件解决什么问题

让 AI 读自己的插件代码、按用户指令改。七个 LLM 工具：

| 工具 | 作用 |
|---|---|
| `dev_read_file` | 读插件目录里的文件 |
| `dev_write_file` | **整文件覆盖写** |
| `dev_list_files` | 列插件目录 |
| `dev_check_logs` | 读内存里的最近日志 |
| `dev_list_plugins` | 列已加载插件 |
| `dev_load_plugin` | 加载没加载的插件 |
| `dev_uninstall_plugin` | 卸载插件 |

外加 `/自迭代测试` 探活命令，和一层 `whitelist_users` 白名单（全局 `admins_id`
会合并进白名单）。

# AstrBot 的什么机制迫使它那样实现

1. **`dev_write_file` 是整文件覆盖。** 工具描述里写了五条「必须先读再写」
   「必须写完就查日志」的强制流程 —— 因为整文件覆盖意味着模型一旦没读全，
   就会把用户几个月的改动一次抹掉。工具描述里那几百字全是防这个的。
2. **没有事务、没有 diff。** 写完只能靠「日志里有没有 `File changed` +
   `Loading plugin...`」判断是否重载成功。所以工具描述里写了一整套日志解读
   规则（「只出现 File changed 说明插件没装」）。
3. **白名单是硬门槛。** `_check_permission` 在**每个**工具入口第一行；
   `whitelist_users` 为空时一律拒绝（不是一律放行）。

# Jarvis 里换成什么：**生成 diff 供人工审，不自动改**

这是本批任务里唯一被明确要求偏离原实现行为的一处，理由充分：

- 原插件在 AstrBot 里跑，改坏了能重启；Jarvis 的插件进程被内核管着，
  改坏一个文件可能让整个宿主起不来。
- 整文件覆盖 + 无 diff + 无回滚 = 一次手滑丢全部逻辑。
- 「让 AI 直接改自己」在工程上不可审计：改了什么、为什么改、谁批准的，
  三样都没有。

所以本插件**保留意图、改掉落点**：

1. **`iter_read_plugin_file`** —— 读文件（真的读，带行号与大小）。
2. **`iter_list_plugin_files`** —— 列目录（带大小、mtime、是否入口）。
3. **`iter_propose_change`** —— 吃「旧内容 + 新内容」，产出**统一 diff**
   （自实现，零依赖），写进 `pending/` 目录存档，返回 diff 文本。
4. **`iter_apply_change`** —— 只有拿着 `change_id` 才能落盘，且：
   - 落盘前**重新读一次原文件**，与提案时的基线比对，不一致就拒绝
     （防「提案后别人改了文件」）；
   - 落盘前把原文件备份成 `.bak.<时间戳>`；
   - 写入是**原子的**（tmp + replace）。
5. **`iter_list_changes`** / **`iter_discard_change`** —— 审阅与丢弃。
6. **`iter_check_logs`** —— 读日志尾部（可注入路径，不读内存）。
7. **`iter_list_plugins`** —— 列宿主插件目录。

**`iter_apply_change` 的默认值是 `dry_run=True`** —— 必须显式 `dry_run=false`
才写盘。这一条是刻意的：模型最容易做的事就是「顺手调一下 apply」。

# 状态

**partial** —— 读、列、diff、备份、原子写、基线校验、白名单全部实现；
**改文件这件事本身可用**（不是缺口），标 partial 是因为三件平台相关的事没做：

| 原能力 | 现状 |
|---|---|
| `dev_check_logs` 读**内存**日志 | 改成读日志**文件**尾部（宿主不暴露内存日志） |
| `dev_load_plugin` 热加载 | ❌ 宿主没有「动态加载插件」的工具 |
| `dev_uninstall_plugin` 卸载 | ❌ 同上 |

这三件都写进 `MISSING_ACTIONS`。
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "self-iterative"
VERSION = "1.0.0"

#: 宿主没有这三个能力，写进缺口清单。
MISSING_ACTIONS: tuple[str, ...] = (
    "host.reload_plugin",
    "host.uninstall_plugin",
    "host.stream_logs",
)

#: 需要交互的权限名（本插件自己判，不经过 platform_api）。
#: 留空是因为它不调平台动作 —— 权限完全由白名单决定。
REQUIRED_ACTIONS: tuple[str, ...] = ()

#: 单文件读取上限（字节）。超过就拒绝，避免把宿主的上下文塞满。
MAX_READ_BYTES = 512 * 1024
#: 列表最多返回多少项。
MAX_LIST_ITEMS = 500
#: 日志尾部默认读多少行。
DEFAULT_LOG_LINES = 100
#: 日志单次最多读多少行。
MAX_LOG_LINES = 2000
#: 允许读写的扩展名白名单 —— 只让模型碰文本文件，别去动 `.pyc` / 二进制。
TEXT_SUFFIXES: frozenset[str] = frozenset(
    {
        ".py",
        ".toml",
        ".json",
        ".md",
        ".txt",
        ".yaml",
        ".yml",
        ".cfg",
        ".ini",
        ".js",
        ".ts",
        ".css",
        ".html",
        ".xml",
        ".sh",
        ".ps1",
        ".sql",
        ".example",
        ".gitignore",
    }
)
#: 备份后缀模板。
BACKUP_SUFFIX = ".bak.{stamp}"


# ---------------------------------------------------------------------------
# 白名单（原插件 `_check_permission`）
# ---------------------------------------------------------------------------


def merge_whitelist(raw: Any, extra_admins: Iterable[Any] = ()) -> list[str]:
    """合并配置白名单与全局管理员。去重保序。

    原插件在 `init_managers` 里把 `admins_id` 并进 `whitelist_users`，
    这样 `/op` 授权过的全局管理员也能用开发工具。
    """
    out: list[str] = []

    def push(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in out:
            out.append(text)

    if isinstance(raw, (list, tuple, set)):
        for item in raw:
            push(item)
    elif isinstance(raw, str):
        for item in re.split(r"[,，;；\s]+", raw):
            push(item)
    for item in extra_admins:
        push(item)
    return out


def check_permission(
    user_id: Any, *, whitelist: Sequence[str], enabled: bool = True
) -> tuple[bool, str]:
    """开发工具的使用权限。

    Returns:
        ``(是否放行, 拒绝原因)``。

    两条与原实现一致的关键语义：

    1. `enable_whitelist=False` → 全部放行；
    2. 白名单**为空**时拒绝（不是放行）—— 空配置不能等于「谁都能改代码」。
    """
    if not enabled:
        return True, ""
    allowed = [str(item) for item in whitelist if str(item).strip()]
    if not allowed:
        return False, "白名单为空：请先在配置的 whitelist_users 里加入允许使用的账号"
    uid = str(user_id or "").strip()
    if not uid:
        return False, "拿不到发送者 id，无法校验权限"
    if uid in allowed:
        return True, ""
    return False, "此用户没有最高权限无法对系统的核心功能进行修改！"


def is_text_file(path: Path | str) -> bool:
    """扩展名是否在文本白名单里。无扩展名时看文件名（如 ``.gitignore``）。"""
    name = Path(path).name
    suffix = Path(path).suffix.lower()
    if suffix and suffix in TEXT_SUFFIXES:
        return True
    return name.lower() in TEXT_SUFFIXES


def safe_join(root: Path | str, relative: str) -> Path:
    """把相对路径拼到根目录，并拒绝逃逸。

    Raises:
        ValueError: 路径逃出根目录。

    这是本插件的第一道闸：模型给的 `file_path` 是自由的，必须挡住
    ``../../../etc/passwd`` 这种。
    """
    base = Path(root).resolve()
    raw = str(relative or "").strip()
    if not raw:
        raise ValueError("路径不能为空")
    candidate = (base / raw).resolve()
    if candidate != base and base not in candidate.parents:
        raise ValueError(f"路径逃出插件目录：{relative}")
    return candidate


# ---------------------------------------------------------------------------
# diff（零依赖统一 diff）
# ---------------------------------------------------------------------------


def make_diff(old: str, new: str, *, path: str = "", context: int = 3) -> str:
    """生成统一 diff（``--- a/`` / ``+++ b/`` / ``@@``）。

    ``old == new`` 时返回空串（表示没有改动）。
    """
    old_lines = str(old or "").splitlines(keepends=True)
    new_lines = str(new or "").splitlines(keepends=True)
    if old_lines == new_lines:
        return ""
    label = str(path or "file")
    diff = difflib.unified_diff(
        old_lines,
        new_lines,
        fromfile=f"a/{label}",
        tofile=f"b/{label}",
        n=max(0, int(context)),
    )
    return "".join(diff)


def count_diff_lines(diff: str) -> dict[str, int]:
    """统计 diff 里的增删行数。"""
    added = 0
    removed = 0
    for line in str(diff or "").splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return {"added": added, "removed": removed}


def content_hash(text: str) -> str:
    """内容指纹，用于基线校验。"""
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 变更提案（带基线校验与备份的落盘）
# ---------------------------------------------------------------------------


@dataclass
class ChangeProposal:
    """一条待审的改动。

    ``base_hash`` 是提案时原文件的指纹。落盘前要比对 —— 文件在这期间被别人
    改过就拒绝，否则会把别人的改动覆盖掉。
    """

    change_id: str
    plugin_name: str
    file_path: str
    old_content: str
    new_content: str
    base_hash: str
    created_at: float = 0.0
    author: str = ""
    note: str = ""

    @property
    def diff(self) -> str:
        return make_diff(self.old_content, self.new_content, path=f"{self.plugin_name}/{self.file_path}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "change_id": self.change_id,
            "plugin_name": self.plugin_name,
            "file_path": self.file_path,
            "old_content": self.old_content,
            "new_content": self.new_content,
            "base_hash": self.base_hash,
            "created_at": self.created_at,
            "author": self.author,
            "note": self.note,
            "stats": count_diff_lines(self.diff),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "ChangeProposal | None":
        if not isinstance(raw, Mapping):
            return None
        change_id = str(raw.get("change_id") or "").strip()
        plugin_name = str(raw.get("plugin_name") or "").strip()
        file_path = str(raw.get("file_path") or "").strip()
        if not change_id or not plugin_name or not file_path:
            return None
        if not isinstance(raw.get("old_content"), str) or not isinstance(raw.get("new_content"), str):
            return None
        return cls(
            change_id=change_id,
            plugin_name=plugin_name,
            file_path=file_path,
            old_content=str(raw.get("old_content")),
            new_content=str(raw.get("new_content")),
            base_hash=str(raw.get("base_hash") or ""),
            created_at=float(raw.get("created_at") or 0),
            author=str(raw.get("author") or ""),
            note=str(raw.get("note") or ""),
        )


def new_change_id(*, now: float | None = None, salt: str = "") -> str:
    """生成 ``C20260830140000_<短哈希>`` 形状的提案 id。"""
    stamp = time.strftime("%Y%m%d%H%M%S", time.localtime(now if now is not None else time.time()))
    digest = hashlib.sha1(f"{stamp}:{salt}:{time.time_ns()}".encode("utf-8")).hexdigest()[:6]
    return f"C{stamp}_{digest}"


class ChangeStore:
    """提案的存取。可落盘到 ``pending/`` 目录（每条一个 JSON）。"""

    def __init__(
        self,
        pending_dir: Path | str | None = None,
        *,
        clock: Any = time.time,
    ) -> None:
        self.pending_dir = Path(pending_dir) if pending_dir else None
        self.clock = clock
        self.proposals: dict[str, ChangeProposal] = {}
        if self.pending_dir is not None:
            self.load()

    def add(self, proposal: ChangeProposal) -> ChangeProposal:
        if not proposal.created_at:
            proposal.created_at = float(self.clock())
        self.proposals[proposal.change_id] = proposal
        self._save_one(proposal)
        return proposal

    def get(self, change_id: str) -> ChangeProposal | None:
        return self.proposals.get(str(change_id))

    def remove(self, change_id: str) -> bool:
        key = str(change_id)
        removed = self.proposals.pop(key, None)
        if removed is not None and self.pending_dir is not None:
            try:
                (self.pending_dir / f"{key}.json").unlink(missing_ok=True)
            except OSError:
                pass
        return removed is not None

    def listing(self) -> list[dict[str, Any]]:
        items = sorted(self.proposals.values(), key=lambda item: item.created_at)
        return [
            {
                "change_id": item.change_id,
                "plugin_name": item.plugin_name,
                "file_path": item.file_path,
                "created_at": item.created_at,
                "author": item.author,
                "stats": count_diff_lines(item.diff),
            }
            for item in items
        ]

    def _save_one(self, proposal: ChangeProposal) -> None:
        if self.pending_dir is None:
            return
        try:
            self.pending_dir.mkdir(parents=True, exist_ok=True)
            path = self.pending_dir / f"{proposal.change_id}.json"
            path.write_bytes(
                json.dumps(proposal.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")
            )
        except OSError:
            pass

    def load(self) -> int:
        if self.pending_dir is None or not self.pending_dir.is_dir():
            return 0
        loaded = 0
        for path in sorted(self.pending_dir.glob("C*.json")):
            try:
                data = json.loads(path.read_bytes().decode("utf-8"))
            except (OSError, ValueError, UnicodeDecodeError):
                continue
            proposal = ChangeProposal.from_dict(data)
            if proposal is not None:
                self.proposals[proposal.change_id] = proposal
                loaded += 1
        return loaded


# ---------------------------------------------------------------------------
# 应用（带基线校验与备份）
# ---------------------------------------------------------------------------


def apply_proposal(
    proposal: ChangeProposal,
    *,
    plugins_root: Path | str,
    dry_run: bool = True,
    backup: bool = True,
    now: float | None = None,
) -> dict[str, Any]:
    """把提案落到磁盘。

    Args:
        dry_run: **默认 True**。必须显式 ``False`` 才真的写。
        backup: 写之前存一份 ``<file>.bak.<时间戳>``。

    Returns:
        ``{"ok", "applied", "path", "backup_path", "reason"}``。

    校验顺序（任何一条不过都不写）：

    1. 路径在白名单扩展名里、且不逃出插件目录；
    2. 文件存在（新建文件也要走提案，但目标必须已存在 —— 防止模型凭空造文件）；
    3. **当前内容的指纹 == 提案基线指纹**（防覆盖别人的改动）。
    """
    try:
        target = safe_join(Path(plugins_root) / proposal.plugin_name, proposal.file_path)
    except ValueError as exc:
        return {"ok": False, "applied": False, "path": "", "reason": str(exc)}

    if not is_text_file(target):
        return {
            "ok": False,
            "applied": False,
            "path": str(target),
            "reason": f"拒绝写入非文本文件：{target.name}（只允许 {sorted(TEXT_SUFFIXES)}）",
        }
    if not target.is_file():
        return {
            "ok": False,
            "applied": False,
            "path": str(target),
            "reason": f"目标文件不存在：{target}（本插件不凭空创建文件）",
        }

    try:
        current = target.read_bytes()
    except OSError as exc:
        return {"ok": False, "applied": False, "path": str(target), "reason": f"读取失败：{exc}"}
    try:
        current_text = current.decode("utf-8")
    except UnicodeDecodeError:
        return {
            "ok": False,
            "applied": False,
            "path": str(target),
            "reason": "目标文件不是 UTF-8 文本，拒绝改写",
        }

    if proposal.base_hash and content_hash(current_text) != proposal.base_hash:
        return {
            "ok": False,
            "applied": False,
            "path": str(target),
            "reason": (
                "基线不一致：提案之后该文件已被改动（可能是别人改的）。"
                "请重新读取文件、重新生成提案。"
            ),
        }

    if dry_run:
        return {
            "ok": True,
            "applied": False,
            "dry_run": True,
            "path": str(target),
            "reason": "dry_run：校验通过，但没有写盘。确认后传 dry_run=false。",
            "diff": proposal.diff,
        }

    backup_path = ""
    if backup:
        stamp = time.strftime("%Y%m%d%H%M%S", time.localtime(now if now is not None else time.time()))
        candidate = target.with_name(target.name + BACKUP_SUFFIX.format(stamp=stamp))
        try:
            candidate.write_bytes(current)
            backup_path = str(candidate)
        except OSError as exc:
            return {
                "ok": False,
                "applied": False,
                "path": str(target),
                "reason": f"备份失败，已放弃写入：{exc}",
            }

    temporary = target.with_name(target.name + ".tmp")
    try:
        temporary.write_bytes(proposal.new_content.encode("utf-8"))
        os.replace(temporary, target)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        return {
            "ok": False,
            "applied": False,
            "path": str(target),
            "backup_path": backup_path,
            "reason": f"写入失败：{exc}",
        }

    return {
        "ok": True,
        "applied": True,
        "dry_run": False,
        "path": str(target),
        "backup_path": backup_path,
        "bytes": len(proposal.new_content.encode("utf-8")),
        "missing": ["host.reload_plugin"],
        "note": (
            "文件已写入并留有备份。宿主没有热加载工具（host.reload_plugin），"
            "需要外部重启宿主才能生效。"
        ),
    }


# ---------------------------------------------------------------------------
# 文件读取 / 列表 / 日志
# ---------------------------------------------------------------------------


def read_text_file(
    path: Path, *, max_bytes: int = MAX_READ_BYTES, numbering: bool = True
) -> dict[str, Any]:
    """读一个文本文件。

    Returns:
        ``{"ok", "content", "lines", "bytes", "truncated", "path"}``。
        超过 ``max_bytes`` 时**拒绝**（不是截断）—— 截断会让模型以为文件就那么长。
    """
    try:
        size = path.stat().st_size
    except OSError as exc:
        return {"ok": False, "path": str(path), "reason": f"stat 失败：{exc}"}
    if size > max_bytes:
        return {
            "ok": False,
            "path": str(path),
            "bytes": size,
            "reason": f"文件 {size} 字节超过单次读取上限 {max_bytes}",
        }
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return {"ok": False, "path": str(path), "bytes": size, "reason": "不是 UTF-8 文本"}
    except OSError as exc:
        return {"ok": False, "path": str(path), "reason": f"读取失败：{exc}"}

    lines = text.splitlines()
    if numbering:
        body = "\n".join(f"{index:>5}\t{line}" for index, line in enumerate(lines, 1))
    else:
        body = text
    return {
        "ok": True,
        "path": str(path),
        "content": text,
        "display": body,
        "lines": len(lines),
        "bytes": size,
        "truncated": False,
    }


def list_files(root: Path, *, limit: int = MAX_LIST_ITEMS) -> dict[str, Any]:
    """列目录（递归），带大小与 mtime。跳过 ``__pycache__`` 与隐藏目录。"""
    items: list[dict[str, Any]] = []
    truncated = False
    if not root.is_dir():
        return {"ok": False, "path": str(root), "reason": "目录不存在", "items": []}

    for path in sorted(root.rglob("*")):
        parts = path.relative_to(root).parts
        if any(part == "__pycache__" or part.startswith(".") for part in parts[:-1]):
            continue
        if path.is_dir():
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        items.append(
            {
                "path": str(path.relative_to(root)).replace("\\", "/"),
                "bytes": stat.st_size,
                "mtime": int(stat.st_mtime),
                "text": is_text_file(path),
            }
        )
        if len(items) >= limit:
            truncated = True
            break
    return {
        "ok": True,
        "path": str(root),
        "items": items,
        "count": len(items),
        "truncated": truncated,
    }


def tail_lines(path: Path, *, lines: int = DEFAULT_LOG_LINES) -> dict[str, Any]:
    """读文件尾部若干行（日志用）。

    一次性读全文再切尾 —— 日志文件通常不大；真大了这个实现会慢，但不会错。
    要的是「简单且正确」，不是「能读 10GB 日志」。
    """
    count = max(1, min(MAX_LOG_LINES, int(lines)))
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return {"ok": False, "path": str(path), "reason": f"读取失败：{exc}", "text": ""}
    try:
        text = raw.decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - 解码已用 replace，这里兜底
        return {"ok": False, "path": str(path), "reason": "解码失败", "text": ""}
    all_lines = text.splitlines()
    tail = all_lines[-count:]
    return {
        "ok": True,
        "path": str(path),
        "text": "\n".join(tail),
        "total_lines": len(all_lines),
        "returned": len(tail),
    }


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


def _load_config() -> dict[str, Any]:
    import tomllib

    path = Path(__file__).resolve().parent / "plugin.toml"
    try:
        raw = path.read_bytes()
    except OSError:
        return {}
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    table = data.get("config")
    return table if isinstance(table, dict) else {}


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="自我迭代：读插件代码 + 生成 diff 供人工审（不自动改；落盘带备份与基线校验）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class SelfIterativePlugin:
    """自我迭代。"""

    def __init__(self) -> None:
        config = _load_config()
        self.enable_whitelist = bool(config.get("enable_whitelist", True))
        self.whitelist = merge_whitelist(
            config.get("whitelist_users"), config.get("global_admin_ids") or ()
        )
        self.verbose_steps = bool(config.get("verbose_steps", True))

        # 插件根目录：默认是本插件所在目录的上一级（`plugins/`）。
        configured = str(config.get("plugin_base_dir") or "").strip()
        self.plugins_root = (
            Path(configured).expanduser()
            if configured
            else Path(__file__).resolve().parent.parent
        )

        log_path = str(config.get("log_path") or "").strip()
        self.log_path = Path(log_path).expanduser() if log_path else None
        self.log_lines_default = int(config.get("log_lines_default", DEFAULT_LOG_LINES) or 100)

        pending = str(config.get("pending_dir") or "").strip()
        self.store = ChangeStore(Path(pending).expanduser() if pending else None)

        #: 当前请求的调用者（工具签名只有 args，所以从 args 里取；见 `_guard`）。
        self.last_denied: list[dict[str, Any]] = []

    # -- 内部 -----------------------------------------------------------

    def _guard(self, args: Mapping[str, Any]) -> tuple[bool, str]:
        """校验调用者。

        宿主没有「工具调用的身份上下文」，所以约定调用者把 id 放在
        ``args["user_id"]`` 里（由内核注进工具参数，或由上层透传）。
        拿不到用户 id 时**按拒绝处理** —— 这是改代码的工具，不能默认放行。
        """
        ok, reason = check_permission(
            args.get("user_id"),
            whitelist=self.whitelist,
            enabled=self.enable_whitelist,
        )
        if not ok:
            self.last_denied.append(
                {"user_id": str(args.get("user_id") or ""), "reason": reason}
            )
        return ok, reason

    def _plugin_root(self, plugin_name: str) -> Path:
        """某个插件的目录。空名字表示插件根目录本身。"""
        name = str(plugin_name or "").strip()
        if not name:
            return Path(self.plugins_root).resolve()
        try:
            return safe_join(self.plugins_root, name)
        except ValueError:
            return Path(self.plugins_root) / name

    # -- 工具：读 -------------------------------------------------------

    @tool(
        "iter_read_file",
        "读一个插件文件（带行号）。改代码前**必须先读** —— 不看原文就改等于赌运气。"
        "只允许读插件目录里的文本文件。",
        {
            "type": "object",
            "properties": {
                "plugin_name": {"type": "string", "description": "插件目录名，如 quote-timer"},
                "file_path": {"type": "string", "description": "相对路径，如 main.py"},
                "user_id": {"type": "string", "description": "调用者 id（权限校验用）"},
                "numbering": {"type": "boolean", "description": "是否带行号，默认 true"},
            },
            "required": ["plugin_name", "file_path"],
        },
    )
    async def iter_read_file(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        ok, reason = self._guard(args)
        if not ok:
            return {"ok": False, "error": reason, "denied": True}

        root = self._plugin_root(str(args.get("plugin_name") or ""))
        try:
            target = safe_join(root, str(args.get("file_path") or ""))
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        if not target.is_file():
            return {"ok": False, "error": f"文件不存在：{target}"}
        if not is_text_file(target):
            return {"ok": False, "error": f"不是文本文件：{target.name}"}
        result = read_text_file(target, numbering=bool(args.get("numbering", True)))
        if not result["ok"]:
            return {"ok": False, "error": result.get("reason", "读取失败")}
        return result

    @tool(
        "iter_list_files",
        "列一个插件目录里的文件（相对路径 / 大小 / 是否文本）。先看清结构再动手。",
        {
            "type": "object",
            "properties": {
                "plugin_name": {"type": "string", "description": "插件目录名；留空列插件根目录"},
                "user_id": {"type": "string"},
            },
        },
    )
    async def iter_list_files(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        ok, reason = self._guard(args)
        if not ok:
            return {"ok": False, "error": reason, "denied": True}

        name = str(args.get("plugin_name") or "").strip()
        if name:
            try:
                root = safe_join(self.plugins_root, name)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        else:
            root = Path(self.plugins_root).resolve()
        return list_files(root)

    @tool(
        "iter_list_plugins",
        "列宿主插件目录下所有插件（含每个插件的文件数与是否有 main.py）。",
        {
            "type": "object",
            "properties": {"user_id": {"type": "string"}},
        },
    )
    async def iter_list_plugins(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        ok, reason = self._guard(args)
        if not ok:
            return {"ok": False, "error": reason, "denied": True}

        root = Path(self.plugins_root).resolve()
        if not root.is_dir():
            return {"ok": False, "error": f"插件根目录不存在：{root}"}
        plugins: list[dict[str, Any]] = []
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name.startswith((".", "_")):
                continue
            listing = list_files(child)
            plugins.append(
                {
                    "name": child.name,
                    "files": listing["count"],
                    "has_main": (child / "main.py").is_file(),
                }
            )
        return {"ok": True, "root": str(root), "count": len(plugins), "plugins": plugins}

    @tool(
        "iter_check_logs",
        "读宿主日志的尾部若干行。改完代码后用来看有没有报错。"
        "宿主不暴露内存日志，所以读的是日志文件（需在配置里给 log_path）。",
        {
            "type": "object",
            "properties": {
                "lines": {"type": "integer", "description": "读多少行，默认配置值"},
                "user_id": {"type": "string"},
            },
        },
    )
    async def iter_check_logs(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        ok, reason = self._guard(args)
        if not ok:
            return {"ok": False, "error": reason, "denied": True}
        if self.log_path is None:
            return {
                "ok": False,
                "error": "没有配置日志路径（plugin.toml 的 [config].log_path）",
                "missing": ["host.stream_logs"],
            }
        try:
            count = int(args.get("lines") or self.log_lines_default)
        except (TypeError, ValueError):
            count = self.log_lines_default
        result = tail_lines(self.log_path, lines=count)
        if not result["ok"]:
            return {"ok": False, "error": result.get("reason", "读取失败")}
        return {
            "ok": True,
            "path": result["path"],
            "text": result["text"],
            "total_lines": result["total_lines"],
            "returned": result["returned"],
            "missing": ["host.stream_logs"],
        }

    # -- 工具：提案 -----------------------------------------------------

    @tool(
        "iter_propose_change",
        "生成一条改动提案（统一 diff），**不写盘**。"
        "给我旧内容与新内容，或者只给 new_content（我会自己读当前内容当基线）。"
        "产出 change_id 供 iter_apply_change 使用。",
        {
            "type": "object",
            "properties": {
                "plugin_name": {"type": "string", "description": "插件目录名"},
                "file_path": {"type": "string", "description": "相对路径"},
                "new_content": {"type": "string", "description": "改完后的完整文件内容"},
                "user_id": {"type": "string"},
                "note": {"type": "string", "description": "这次改动想解决什么"},
            },
            "required": ["plugin_name", "file_path", "new_content"],
        },
    )
    async def iter_propose_change(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        ok, reason = self._guard(args)
        if not ok:
            return {"ok": False, "error": reason, "denied": True}

        plugin_name = str(args.get("plugin_name") or "").strip()
        file_path = str(args.get("file_path") or "").strip()
        new_content = args.get("new_content")
        if not plugin_name or not file_path:
            return {"ok": False, "error": "plugin_name 与 file_path 都不能为空"}
        if not isinstance(new_content, str):
            return {"ok": False, "error": "new_content 必须是字符串（完整文件内容）"}

        root = self._plugin_root(plugin_name)
        try:
            target = safe_join(root, file_path)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        if not is_text_file(target):
            return {"ok": False, "error": f"拒绝改非文本文件：{target.name}"}
        if not target.is_file():
            return {
                "ok": False,
                "error": f"目标文件不存在：{target}（先 iter_read_file 确认路径）",
            }

        try:
            old_content = target.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return {"ok": False, "error": f"读取原文件失败：{exc}"}

        diff = make_diff(old_content, new_content, path=f"{plugin_name}/{file_path}")
        if not diff:
            return {"ok": False, "error": "没有改动（新旧内容相同）", "diff": ""}

        change_id = new_change_id(salt=f"{plugin_name}/{file_path}")
        proposal = ChangeProposal(
            change_id=change_id,
            plugin_name=plugin_name,
            file_path=file_path,
            old_content=old_content,
            new_content=new_content,
            base_hash=content_hash(old_content),
            created_at=float(time.time()),
            author=str(args.get("user_id") or ""),
            note=str(args.get("note") or ""),
        )
        self.store.add(proposal)
        return {
            "ok": True,
            "change_id": change_id,
            "diff": diff,
            "stats": count_diff_lines(diff),
            "path": str(target),
            "note": (
                "提案已存档（未写盘）。审阅 diff 后调 iter_apply_change；"
                "落盘默认 dry_run，需显式 dry_run=false。"
            ),
        }

    @tool(
        "iter_list_changes",
        "列出所有待审的改动提案（含增删行数）。",
        {"type": "object", "properties": {"user_id": {"type": "string"}}},
    )
    async def iter_list_changes(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        ok, reason = self._guard(args)
        if not ok:
            return {"ok": False, "error": reason, "denied": True}
        items = self.store.listing()
        return {"ok": True, "count": len(items), "changes": items}

    @tool(
        "iter_discard_change",
        "丢弃一条改动提案（不落盘）。",
        {
            "type": "object",
            "properties": {
                "change_id": {"type": "string"},
                "user_id": {"type": "string"},
            },
            "required": ["change_id"],
        },
    )
    async def iter_discard_change(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        ok, reason = self._guard(args)
        if not ok:
            return {"ok": False, "error": reason, "denied": True}
        change_id = str(args.get("change_id") or "").strip()
        if not change_id:
            return {"ok": False, "error": "change_id 不能为空"}
        if not self.store.remove(change_id):
            return {"ok": False, "error": f"没有找到提案 {change_id}"}
        return {"ok": True, "discarded": change_id}

    @tool(
        "iter_apply_change",
        "把一条提案写进文件。**默认 dry_run=true 只校验不写**；"
        "只有用户明确同意后才传 dry_run=false。"
        "写盘前会比对基线指纹（文件被别人改过就拒绝）并留 .bak 备份。",
        {
            "type": "object",
            "properties": {
                "change_id": {"type": "string"},
                "dry_run": {"type": "boolean", "description": "默认 true"},
                "backup": {"type": "boolean", "description": "是否备份，默认 true"},
                "user_id": {"type": "string"},
            },
            "required": ["change_id"],
        },
    )
    async def iter_apply_change(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        ok, reason = self._guard(args)
        if not ok:
            return {"ok": False, "error": reason, "denied": True}
        change_id = str(args.get("change_id") or "").strip()
        if not change_id:
            return {"ok": False, "error": "change_id 不能为空"}
        proposal = self.store.get(change_id)
        if proposal is None:
            return {"ok": False, "error": f"没有找到提案 {change_id}"}
        result = apply_proposal(
            proposal,
            plugins_root=self.plugins_root,
            dry_run=bool(args.get("dry_run", True)),
            backup=bool(args.get("backup", True)),
        )
        if result["ok"] and result.get("applied"):
            self.store.remove(change_id)
        return result

    @tool(
        "iter_capabilities",
        "查自我迭代插件的能力边界：白名单、插件根目录、缺哪些宿主能力。",
        {"type": "object", "properties": {"user_id": {"type": "string"}}},
    )
    async def iter_capabilities(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        return {
            "ok": True,
            "required_actions": list(REQUIRED_ACTIONS),
            "unimplemented_actions": list(MISSING_ACTIONS),
            "whitelist_enabled": self.enable_whitelist,
            "whitelist": list(self.whitelist),
            "plugins_root": str(self.plugins_root),
            "log_path": str(self.log_path) if self.log_path else "",
            "pending_changes": len(self.store.proposals),
            "authorized": check_permission(
                args.get("user_id"),
                whitelist=self.whitelist,
                enabled=self.enable_whitelist,
            )[0],
            "note": (
                "与原插件的区别：不自动改文件。改动一律走「提案 → diff → 人工审 → "
                "显式 dry_run=false 落盘」，落盘带基线校验与 .bak 备份。"
                "宿主没有热加载/卸载工具，改完需外部重启。"
            ),
        }
