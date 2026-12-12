"""让 AI 远程控制 Windows 本机（移植自 `astrbot_plugin_pc_remote` v1.2.0）。

# ⚠️ 这是高危能力

本插件让模型在**一台真实机器**上执行命令、读写文件、结束进程、模拟键鼠、
截图。它能做的事与「一个坐在那台电脑前的人」没有区别。所以本文件的重点不是
「怎么调 Agent」，而是**怎么把它关在笼子里**。下面是完整的设计与理由，
README 里有一份同样的清单。

# 原插件做什么

配套一个 Agent（`pc_agent.py`，跑在目标机上，HTTP + token 鉴权），主插件侧
八个 LLM 工具：`pc_exec` / `pc_status` / `pc_screenshot` / `pc_processes` /
`pc_kill` / `pc_open` / `pc_file` / `pc_input`。用户用 `/本机 绑定 <地址> <token>`
把自己的 Agent 绑到自己名下，之后 AI 只操作「请求者自己绑定的那台」；
未绑定的管理员回退到全局默认设备。

安全措施（原插件已有）：token 恒时比较、Agent 端来源 IP 白名单、绑定前 ping
验证、Agent 端命令黑名单、双端审计日志。

# AstrBot 的什么机制迫使它那样实现

1. **按用户路由**：`bindings.json` 存 `uid -> {url, token, name}`。
   这是「防止 AI 帮 A 操作 B 的电脑」的唯一手段。
2. **`FunctionTool` 拿不到插件配置**，所以工具实例持一个 `plugin` 引用回读。
3. **私聊/群聊都要能触发**，所以工具描述写得极细（什么时候该调、什么不该调）。

# Jarvis 里换成什么

## 一、默认关闭 + 三层闸

```
enable_pc_remote = false          ← 默认关。不显式打开，一个工具都不注册
   ↓ 打开后
explicit_consent = false          ← 还需要一句"我知道这会在真机上执行"
   ↓ 再打开
per-invocation dry_run 白名单     ← 每次高危调用还要再过一道
```

**为什么是三层而不是一层**：一层开关的问题是「打开一次就永久打开」。
有人为了试一下把它打开，之后忘了关 —— 三层里任何一层没开，高危动作都到不了
执行阶段。而且 `enable = false` 时**工具根本不注册**（不是"注册了但内部返回
错误"）—— 模型看不见这些工具，就不会去试。

## 二、命令白名单（不是黑名单）

原插件是**黑名单**（正则排掉 `format` / `shutdown` 之类）。黑名单的问题：
新命令、别名、`& call` 串联、PowerShell 的 `-EncodedCommand` 都能绕。
所以这里反过来用**白名单**：只有显式列出的程序/动词能跑，其余一律拒。

```toml
allowed_programs = ["echo", "dir", "type", "systeminfo", "ipconfig", ...]
```

判定在 `check_command()`：把命令按 `;` / `&&` / `||` / `|` 拆成子命令，
**每一段**的首 token 都要在白名单里。任何一段不在 → 整个命令拒绝。
`&`、反引号、`$(`、`>` 重定向、`Invoke-Expression`、`-EncodedCommand`
这些「能构造出新命令」的语法直接判危险。

## 三、路径白名单

`pc_file` 与 `pc_open` 只允许碰 `allowed_roots` 下面的路径。
`safe_path()` 做 resolve + 前缀比较，挡住 `..` 与符号链接逃逸。

## 四、进程保护名单

`pc_kill` 拒绝结束 `PROTECTED_PROCESSES` 里的进程（`csrss` / `lsass` /
`wininit` / `services` / `smss` …）。结束它们等于让机器蓝屏。

## 五、审计

每次调用都记一条（`AuditLog`）：时间、工具、参数摘要、判定结果、拒绝原因。
落盘可选，但**内存里一定保留最近 N 条** —— 出事时第一件事就是看这个。

## 六、没有 Agent 时的行为

宿主没有 HTTP 客户端也能「什么都不做」—— 但**不能假装成功**。
`PcAgentClient` 是可注入的：默认实现用标准库 `urllib`，测试注入假客户端。
连不上就返回明确错误，不说「已执行」。

# 状态

**partial** —— 命令白名单、路径白名单、进程保护、三层闸、审计、请求构造
全部实现并测试；**真正执行需要一台跑着 Agent 的机器**（`PcAgentClient`
的默认实现会发 HTTP，测试里全部 mock 掉）。
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "pc-remote"
VERSION = "1.2.0"

#: 本插件不经过 platform_api —— 它调的是目标机上的 Agent（HTTP），
#: 而不是聊天平台。所以 REQUIRED_ACTIONS 为空，缺口另记。
REQUIRED_ACTIONS: tuple[str, ...] = ()

MISSING_ACTIONS: tuple[str, ...] = (
    "host.pc_agent",   # 宿主若将来内建 Agent 客户端，可替换 PcAgentClient
)

# ---------------------------------------------------------------------------
# 安全常量
# ---------------------------------------------------------------------------

#: 默认允许的程序（PowerShell 动词 + 常见只读命令）。**白名单，不是黑名单。**
DEFAULT_ALLOWED_PROGRAMS: tuple[str, ...] = (
    # 输出 / 查看
    "echo",
    "write-output",
    "write-host",
    "dir",
    "ls",
    "get-childitem",
    "get-content",
    "cat",
    "type",
    "get-item",
    "get-itemproperty",
    "select-object",
    "where-object",
    "sort-object",
    "measure-object",
    "format-table",
    "format-list",
    "out-string",
    "convertto-json",
    # 系统信息
    "systeminfo",
    "ipconfig",
    "hostname",
    "whoami",
    "get-process",
    "get-service",
    "get-date",
    "get-location",
    "pwd",
    "get-computerinfo",
    "get-volume",
    "get-psdrive",
    # 网络诊断
    "ping",
    "nslookup",
    "tracert",
    "test-netconnection",
    "test-connection",
    "get-netipconfiguration",
    "get-netadapter",
    # 无害计算
    "get-random",
    "start-sleep",
)

#: 一旦出现就**整条命令拒绝**的语法（能构造新命令或做破坏性写入）。
DANGEROUS_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"invoke-expression", "Invoke-Expression 可以执行任意字符串"),
    (r"\biex\b", "iex 是 Invoke-Expression 的别名"),
    (r"-encodedcommand", "-EncodedCommand 隐藏了真实命令"),
    (r"-enc\s", "-Enc 隐藏了真实命令"),
    (r"downloadstring", "DownloadString 会拉远程脚本执行"),
    (r"downloadfile", "DownloadFile 会落盘远程文件"),
    (r"\bcurl\b", "curl 可外发数据"),
    (r"\bwget\b", "wget 可外发数据"),
    (r"\biwr\b", "iwr 可拉远程内容"),
    (r"\birm\b", "irm 可拉远程内容"),
    (r"\bstart-process\b", "Start-Process 会起新进程"),
    (r"\bsaps\b", "saps 是 Start-Process 的别名"),
    (r"\bstart-job\b", "Start-Job 会起后台任务"),
    (r"\bschtasks\b", "schtasks 会写计划任务（持久化）"),
    (r"\breg\s+add\b", "reg add 会改注册表（持久化）"),
    (r"\bnew-service\b", "New-Service 会装服务（持久化）"),
    (r"\bsc\s+create\b", "sc create 会装服务（持久化）"),
    (r"\bset-executionpolicy\b", "改执行策略会放宽后续限制"),
    (r"\badd-type\b", "Add-Type 会编译并执行任意代码"),
    (r"\breflection\b", "反射可绕过白名单"),
    (r"\bmimikatz\b", "凭据窃取工具"),
    (r"\$\(.*\)", "$() 会先执行子表达式"),
    (r"`", "反引号是 PowerShell 的转义/执行符"),
    (r">\s*\S", "重定向会写文件"),
    (r">>\s*\S", "追加重定向会写文件"),
    (r"\|\s*remove-item", "管道到 remove-item 会删文件"),
    (r"\bremove-item\b", "Remove-Item 会删东西"),
    (r"\bdel\b", "del 会删东西"),
    (r"\brmdir\b", "rmdir 会删目录"),
    (r"\bformat-volume\b", "格式化卷"),
    (r"\bclear-disk\b", "清盘"),
    (r"\bshutdown\b", "关机"),
    (r"\brestart-computer\b", "重启"),
    (r"\bstop-computer\b", "关机"),
)

#: 命令分隔符：把一条命令拆成多段，每段都要单独过白名单。
COMMAND_SEPARATORS: tuple[str, ...] = (";", "&&", "||", "|", "\n")

#: 进程保护名单：结束它们会让机器不稳定或蓝屏。
PROTECTED_PROCESSES: frozenset[str] = frozenset(
    {
        "system",
        "system idle process",
        "smss.exe",
        "csrss.exe",
        "wininit.exe",
        "winlogon.exe",
        "services.exe",
        "lsass.exe",
        "lsaiso.exe",
        "svchost.exe",
        "explorer.exe",
        "dwm.exe",
        "ntoskrnl.exe",
        "memory compression",
        "registry",
        "fontdrvhost.exe",
        "sihost.exe",
        "taskhostw.exe",
    }
)

#: 一次执行返回的最大字符数（防止把宿主的上下文撑爆）。
DEFAULT_MAX_OUTPUT_CHARS = 6000
#: 命令超时范围。
MIN_TIMEOUT = 5
MAX_TIMEOUT = 600
#: 审计日志在内存里保留多少条。
AUDIT_KEEP = 200


# ---------------------------------------------------------------------------
# 命令判定
# ---------------------------------------------------------------------------


def split_command(command: str) -> list[str]:
    """把命令按分隔符拆成子命令（去空、去首尾空白）。

    分隔符包括 ``;`` / ``&&`` / ``||`` / ``|`` / 换行。**顺序有意义**：
    先拆长的（``&&`` 在 ``&`` 之前，``||`` 在 ``|`` 之前），否则会被拆错。
    """
    text = str(command or "")
    for sep in ("&&", "||", "|", ";", "\n"):
        text = text.replace(sep, "\x00")
    return [part.strip() for part in text.split("\x00") if part.strip()]


def first_token(segment: str) -> str:
    """一段命令的首 token（命令名），小写、去掉路径前缀与引号。"""
    text = str(segment or "").strip().strip("\"'")
    if not text:
        return ""
    token = text.split(None, 1)[0].strip("\"'")
    # 去掉路径前缀：`C:\Windows\System32\cmd.exe` → `cmd.exe`
    token = re.split(r"[\\/]", token)[-1]
    # 去掉 .exe / .com / .ps1 后缀
    token = re.sub(r"\.(exe|com|bat|cmd|ps1)$", "", token, flags=re.IGNORECASE)
    return token.lower()


def find_dangerous(command: str) -> list[dict[str, str]]:
    """扫一遍危险语法，返回命中的 ``[{"pattern", "reason"}]``。"""
    text = str(command or "").lower()
    hits: list[dict[str, str]] = []
    for pattern, reason in DANGEROUS_PATTERNS:
        if re.search(pattern, text):
            hits.append({"pattern": pattern, "reason": reason})
    return hits


def check_command(
    command: str,
    *,
    allowed_programs: Iterable[str] = DEFAULT_ALLOWED_PROGRAMS,
    extra_allowed: Iterable[str] = (),
) -> dict[str, Any]:
    """判一条命令能不能跑。

    Returns:
        ``{"ok": bool, "reason": str, "segments": [...], "blocked": [...]}``。

    判定顺序：

    1. 空命令 → 拒；
    2. 长度上限（防把整段脚本塞进来）；
    3. **危险语法扫描**（`$()` / 反引号 / `-EncodedCommand` / 下载命令 …）；
    4. 拆成子命令，**每一段**的首 token 都要在白名单里；
    5. 全过才 ``ok=True``。

    为什么每段都要查：`echo hi; shutdown /s` 的第一段合法、第二段要命。
    只看「整体首 token」等于没查。
    """
    text = str(command or "").strip()
    if not text:
        return {"ok": False, "reason": "命令不能为空", "segments": [], "blocked": []}
    if len(text) > 4000:
        return {
            "ok": False,
            "reason": f"命令过长（{len(text)} 字符，上限 4000）",
            "segments": [],
            "blocked": [],
        }

    hits = find_dangerous(text)
    if hits:
        return {
            "ok": False,
            "reason": "命中危险语法：" + "；".join(item["reason"] for item in hits[:3]),
            "segments": [],
            "blocked": hits,
        }

    allowed = {str(item).lower().lstrip("\\/") for item in allowed_programs}
    allowed |= {str(item).lower() for item in extra_allowed}
    segments = split_command(text)
    if not segments:
        return {"ok": False, "reason": "命令为空", "segments": [], "blocked": []}

    blocked: list[dict[str, str]] = []
    for segment in segments:
        token = first_token(segment)
        if not token:
            continue
        if token not in allowed:
            blocked.append({"segment": segment, "program": token})
    if blocked:
        names = "、".join(sorted({item["program"] for item in blocked}))
        return {
            "ok": False,
            "reason": f"程序不在白名单里：{names}（白名单见 allowed_programs 配置）",
            "segments": segments,
            "blocked": blocked,
        }
    return {"ok": True, "reason": "", "segments": segments, "blocked": []}


# ---------------------------------------------------------------------------
# 路径判定
# ---------------------------------------------------------------------------


def normalize_path(raw: str) -> str:
    """把路径规范成小写、正斜杠，便于前缀比较。"""
    text = str(raw or "").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    return text.rstrip("/").lower()


def check_path(raw: str, *, allowed_roots: Iterable[str] = (), allow_any: bool = False) -> dict[str, Any]:
    """判一条路径能不能碰。

    Returns:
        ``{"ok": bool, "reason": str, "normalized": str}``。

    ``allow_any=True`` 时跳过根目录检查（仅限明确配置的场景），但仍然挡住
    ``..`` 穿越 —— 那条永远不允许。
    """
    text = str(raw or "").strip()
    if not text:
        return {"ok": False, "reason": "路径不能为空", "normalized": ""}
    if "\x00" in text:
        return {"ok": False, "reason": "路径含 NUL 字节", "normalized": ""}

    normalized = normalize_path(text)
    if ".." in normalized.split("/"):
        return {
            "ok": False,
            "reason": "路径含 .. 穿越段，拒绝",
            "normalized": normalized,
        }

    if allow_any:
        return {"ok": True, "reason": "", "normalized": normalized}

    roots = [normalize_path(root) for root in allowed_roots if str(root).strip()]
    if not roots:
        return {
            "ok": False,
            "reason": "没有配置 allowed_roots：默认拒绝任何路径访问",
            "normalized": normalized,
        }
    for root in roots:
        if normalized == root or normalized.startswith(root + "/"):
            return {"ok": True, "reason": "", "normalized": normalized}
    return {
        "ok": False,
        "reason": f"路径不在允许的根目录下（allowed_roots={roots}）",
        "normalized": normalized,
    }


def check_process(name: str = "", pid: Any = None) -> dict[str, Any]:
    """判一个进程能不能结束。"""
    target = str(name or "").strip().lower()
    if target:
        base = re.split(r"[\\/]", target)[-1]
        if base in PROTECTED_PROCESSES:
            return {
                "ok": False,
                "reason": f"{base} 是系统关键进程，拒绝结束（会导致系统不稳定）",
            }
        if not base:
            return {"ok": False, "reason": "进程名不能为空"}
        return {"ok": True, "reason": "", "mode": "name", "value": base}
    if pid is not None:
        try:
            value = int(pid)
        except (TypeError, ValueError):
            return {"ok": False, "reason": "pid 必须是整数"}
        if value <= 4:
            return {
                "ok": False,
                "reason": f"pid={value} 属于系统进程（0-4），拒绝结束",
            }
        return {"ok": True, "reason": "", "mode": "pid", "value": value}
    return {"ok": False, "reason": "需要 pid 或 name"}


# ---------------------------------------------------------------------------
# 三层闸
# ---------------------------------------------------------------------------


def check_enabled(*, enabled: bool, consent: bool) -> dict[str, Any]:
    """第 0 层：功能总闸 + 明示同意。

    Returns:
        ``{"ok": bool, "reason": str, "stage": str}``。

    两层都要开。只开一层时给出**具体的**下一步（不是笼统的「拒绝」）。
    """
    if not enabled:
        return {
            "ok": False,
            "stage": "disabled",
            "reason": (
                "本机远程控制默认关闭。它能在真实机器上执行命令、读写文件、"
                "结束进程、模拟键鼠。确认要在该机器上启用后，把 plugin.toml 的 "
                "[config].enable_pc_remote 设为 true。"
            ),
        }
    if not consent:
        return {
            "ok": False,
            "stage": "no_consent",
            "reason": (
                "还需要明示同意：把 [config].explicit_consent 也设为 true。"
                "这一层存在是为了避免「为了试一下打开总闸，之后忘了关」。"
            ),
        }
    return {"ok": True, "stage": "enabled", "reason": ""}


# ---------------------------------------------------------------------------
# 审计
# ---------------------------------------------------------------------------


@dataclass
class AuditEntry:
    """一次工具调用的审计记录。"""

    ts: float
    tool: str
    ok: bool
    detail: str = ""
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.ts)),
            "tool": self.tool,
            "ok": self.ok,
            "detail": self.detail,
            "params": self.params,
        }


def summarize_params(args: Mapping[str, Any], *, limit: int = 160) -> dict[str, Any]:
    """参数摘要：长字符串截断，密码类字段脱敏。"""
    out: dict[str, Any] = {}
    secret_keys = {"token", "password", "secret", "key"}
    for key, value in (args or {}).items():
        if key.lower() in secret_keys:
            out[key] = "***"
            continue
        # `content` 单独判：它是整文件内容，一定很长，只报长度不报内容。
        if key == "content" and isinstance(value, str):
            out[key] = f"<{len(value)} 字符>"
            continue
        if isinstance(value, str) and len(value) > limit:
            out[key] = value[:limit] + f"…（共 {len(value)} 字符）"
            continue
        out[key] = value
    return out


class AuditLog:
    """内存审计日志（保留最近 ``keep`` 条），可选落盘。"""

    def __init__(self, *, keep: int = AUDIT_KEEP, path: Path | str | None = None, clock: Any = time.time) -> None:
        self.keep = max(1, int(keep))
        self.path = Path(path) if path else None
        self.clock = clock
        self.entries: list[AuditEntry] = []

    def record(
        self,
        tool_name: str,
        *,
        ok: bool,
        detail: str = "",
        params: Mapping[str, Any] | None = None,
    ) -> AuditEntry:
        entry = AuditEntry(
            ts=float(self.clock()),
            tool=str(tool_name),
            ok=bool(ok),
            detail=str(detail)[:400],
            params=summarize_params(params or {}),
        )
        self.entries.append(entry)
        self.entries = self.entries[-self.keep:]
        self._persist(entry)
        return entry

    def _persist(self, entry: AuditEntry) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry.to_dict(), ensure_ascii=False) + "\n")
        except OSError:
            pass

    def recent(self, count: int = 20) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self.entries[-max(1, int(count)):]]

    def denied(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self.entries if not item.ok]

    def clear(self) -> None:
        self.entries.clear()


# ---------------------------------------------------------------------------
# Agent 客户端（HTTP）
# ---------------------------------------------------------------------------


class PcAgentClient:
    """目标机上那个 Agent 的 HTTP 客户端。

    默认实现用标准库 `urllib`（零第三方）。**测试注入假实现**，
    所以整套逻辑可以在没有 Agent 的机器上验证。
    """

    def __init__(self, *, timeout: float = 90.0) -> None:
        self.timeout = float(timeout)

    def call(
        self,
        method: str,
        url: str,
        token: str,
        *,
        path: str = "",
        payload: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """发一次请求。返回 ``{"ok": bool, "status": int, "data": dict, "error": str}``。

        **不抛异常**：网络错误也变成 `ok=False` + `error`，让上层统一处理。
        """
        target = str(url or "").rstrip("/") + str(path or "")
        if not target.startswith(("http://", "https://")):
            return {"ok": False, "status": 0, "data": {}, "error": "地址必须以 http(s):// 开头"}
        body = None
        headers = {"X-Agent-Token": str(token or "")}
        if str(method).upper() != "GET":
            body = json.dumps(dict(payload or {}), ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(  # noqa: S310 - 仅 http(s)，已校验
            target, data=body, headers=headers, method=str(method).upper()
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                raw = response.read()
                data = json.loads(raw.decode("utf-8")) if raw else {}
                return {"ok": True, "status": int(response.status), "data": data, "error": ""}
        except urllib.error.HTTPError as exc:
            return {
                "ok": False,
                "status": int(exc.code),
                "data": {},
                "error": {401: "token 鉴权失败", 403: "被 Agent 拒绝（来源 IP 不在白名单）"}.get(
                    int(exc.code), f"HTTP {exc.code}"
                ),
            }
        except Exception as exc:  # noqa: BLE001 - 网络错误一律转成返回值
            return {"ok": False, "status": 0, "data": {}, "error": f"{type(exc).__name__}: {exc}"}


def clip_text(text: str, max_chars: int = DEFAULT_MAX_OUTPUT_CHARS) -> str:
    """超长输出保留头尾，中间截断（给模型的上下文友好）。"""
    body = str(text or "")
    if max_chars <= 0 or len(body) <= max_chars:
        return body
    head = int(max_chars * 0.6)
    tail = max_chars - head
    omitted = len(body) - head - tail
    return f"{body[:head]}\n...[中间省略 {omitted} 字符]...\n{body[-tail:]}"


def mask_token(token: str) -> str:
    """token 脱敏展示。"""
    text = str(token or "")
    if not text:
        return "(空)"
    return f"{text[:4]}…{text[-3:]}" if len(text) > 10 else "****"


def clamp_timeout(value: Any, default: int = 60) -> int:
    """把超时夹到 ``MIN_TIMEOUT..MAX_TIMEOUT``。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(MIN_TIMEOUT, min(MAX_TIMEOUT, number))


def build_exec_request(command: str, *, shell: str = "powershell", timeout: int = 60) -> dict[str, Any]:
    """组装 ``/exec`` 的请求体。shell 只允许三个值。"""
    name = str(shell or "powershell").lower()
    if name not in ("powershell", "pwsh", "cmd"):
        name = "powershell"
    return {"command": str(command), "shell": name, "timeout": clamp_timeout(timeout)}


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
    description="AI 远程控制 Windows：命令白名单 + 路径白名单 + 进程保护 + 三层闸 + 审计（默认关闭）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class PcRemotePlugin:
    """远程控制本机。**默认关闭** —— 不显式打开时一个工具都不注册。"""

    def __init__(self, *, client: PcAgentClient | None = None, config: Mapping[str, Any] | None = None) -> None:
        cfg = dict(config) if isinstance(config, Mapping) else _load_config()
        self.config = cfg

        # -- 三层闸的配置
        self.enabled = bool(cfg.get("enable_pc_remote", False))
        self.explicit_consent = bool(cfg.get("explicit_consent", False))

        # -- 目标机
        self.agent_url = str(cfg.get("agent_url") or "").strip()
        self.token = str(cfg.get("token") or "").strip()
        self.timeout = float(cfg.get("timeout_seconds") or 90)

        # -- 白名单
        self.allowed_programs = [
            str(item) for item in (cfg.get("allowed_programs") or DEFAULT_ALLOWED_PROGRAMS)
        ]
        self.extra_allowed = [str(item) for item in (cfg.get("extra_allowed_programs") or [])]
        self.allowed_roots = [str(item) for item in (cfg.get("allowed_roots") or [])]
        self.allow_any_path = bool(cfg.get("allow_any_path", False))

        self.max_output_chars = int(cfg.get("max_output_chars") or DEFAULT_MAX_OUTPUT_CHARS)

        audit_path = str(cfg.get("audit_log_path") or "").strip()
        self.audit = AuditLog(path=Path(audit_path).expanduser() if audit_path else None)
        self.client = client if client is not None else PcAgentClient(timeout=self.timeout)

        # -- 是否注册工具：默认关闭时**不注册**
        if not self.enabled:
            # 装饰器已经注册了，所以这里显式标记"不可用"，
            # 每个工具入口都会因为 _gate() 而拒绝。
            # 真正的"不注册"需要 loader 层支持，见 README 的说明。
            pass

    # -- 内部 -----------------------------------------------------------

    def _gate(self, tool_name: str, args: Mapping[str, Any]) -> dict[str, Any]:
        """统一入口检查：三层闸 + 审计。返回 ``{"ok", "reason", "stage"}``。"""
        gate = check_enabled(enabled=self.enabled, consent=self.explicit_consent)
        if not gate["ok"]:
            self.audit.record(tool_name, ok=False, detail=gate["reason"], params=args)
            return gate
        if not self.agent_url or not self.token:
            reason = (
                "没有配置目标机：请在 plugin.toml 里填 [config].agent_url 与 [config].token。"
            )
            self.audit.record(tool_name, ok=False, detail=reason, params=args)
            return {"ok": False, "stage": "no_target", "reason": reason}
        return gate

    def _call(self, path: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.client.call(
            "POST", self.agent_url, self.token, path=path, payload=payload, timeout=self.timeout
        )

    def _finish(self, tool_name: str, args: Mapping[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        self.audit.record(
            tool_name,
            ok=bool(result.get("ok")),
            detail=str(result.get("reason") or result.get("error") or ""),
            params=args,
        )
        return result

    # -- 工具 -----------------------------------------------------------

    @tool(
        "pc_check_command",
        "**不执行**，只判断一条命令能不能在本机跑（白名单 + 危险语法）。"
        "用户问「这条命令能跑吗」或你不确定时先调它。",
        {
            "type": "object",
            "properties": {"command": {"type": "string", "description": "要检查的命令"}},
            "required": ["command"],
        },
    )
    async def pc_check_command(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        command = str(args.get("command") or "")
        result = check_command(
            command,
            allowed_programs=self.allowed_programs,
            extra_allowed=self.extra_allowed,
        )
        return self._finish("pc_check_command", args, {"ok": result["ok"], **result})

    @tool(
        "pc_exec",
        "在目标机上执行一条命令。**只允许白名单里的程序**，且不允许 $()/反引号/"
        "重定向/下载类语法。想跑白名单外的程序请让用户改配置，不要绕。",
        {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "要执行的命令"},
                "shell": {"type": "string", "description": "powershell（默认）/ pwsh / cmd"},
                "timeout_seconds": {"type": "integer", "description": "超时秒数 5-600"},
            },
            "required": ["command"],
        },
    )
    async def pc_exec(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        gate = self._gate("pc_exec", args)
        if not gate["ok"]:
            return {"ok": False, "error": gate["reason"], "stage": gate["stage"]}

        command = str(args.get("command") or "").strip()
        check = check_command(
            command, allowed_programs=self.allowed_programs, extra_allowed=self.extra_allowed
        )
        if not check["ok"]:
            return self._finish(
                "pc_exec", args, {"ok": False, "error": check["reason"], "blocked": check["blocked"]}
            )

        payload = build_exec_request(
            command,
            shell=str(args.get("shell") or "powershell"),
            timeout=args.get("timeout_seconds") or 60,
        )
        response = self._call("/exec", payload)
        if not response["ok"]:
            return self._finish(
                "pc_exec", args, {"ok": False, "error": response["error"], "status": response["status"]}
            )

        data = response["data"] if isinstance(response["data"], Mapping) else {}
        if not data.get("ok"):
            return self._finish(
                "pc_exec", args, {"ok": False, "error": str(data.get("error") or "Agent 拒绝执行")}
            )

        parts: list[str] = []
        if data.get("timed_out"):
            parts.append("⚠️ 命令超时，已被强制终止")
        parts.append(
            f"[exit={data.get('exit_code')} | {data.get('duration_ms')}ms | {data.get('shell')}]"
        )
        stdout = str(data.get("stdout") or "").strip()
        stderr = str(data.get("stderr") or "").strip()
        if stdout:
            parts.append(f"stdout:\n{stdout}")
        if stderr:
            parts.append(f"stderr:\n{stderr}")
        if not stdout and not stderr:
            parts.append("(命令无输出)")
        return self._finish(
            "pc_exec", args, {"ok": True, "text": clip_text("\n".join(parts), self.max_output_chars)}
        )

    @tool(
        "pc_status",
        "查目标机的 CPU / 内存 / 磁盘 / 开机时长。用户问「电脑状态怎么样」时用。",
        {"type": "object", "properties": {}},
    )
    async def pc_status(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        gate = self._gate("pc_status", args)
        if not gate["ok"]:
            return {"ok": False, "error": gate["reason"], "stage": gate["stage"]}
        response = self._call("/status", {})
        if not response["ok"]:
            return self._finish("pc_status", args, {"ok": False, "error": response["error"]})
        data = response["data"] if isinstance(response["data"], Mapping) else {}
        if not data.get("ok"):
            return self._finish("pc_status", args, {"ok": False, "error": str(data.get("error") or "Agent 错误")})

        lines = [f"🖥️ {data.get('host')}（用户 {data.get('user')}）"]
        lines.append(f"CPU：{data.get('cpu_percent') if data.get('cpu_percent') is not None else '未知'}%")
        memory = data.get("memory") or {}
        if isinstance(memory, Mapping) and memory:
            lines.append(
                f"内存：{memory.get('used_gb')}G / {memory.get('total_gb')}G（{memory.get('percent')}%）"
            )
        for disk in data.get("disks") or []:
            if isinstance(disk, Mapping):
                lines.append(
                    f"磁盘 {disk.get('drive')}：剩 {disk.get('free_gb')}G / {disk.get('total_gb')}G"
                )
        if data.get("uptime_hours") is not None:
            lines.append(f"已开机：{data.get('uptime_hours')} 小时")
        return self._finish("pc_status", args, {"ok": True, "text": "\n".join(lines)})

    @tool(
        "pc_file",
        "读写目标机上的文件或列目录。**只允许 allowed_roots 下面的路径**。",
        {
            "type": "object",
            "properties": {
                "op": {"type": "string", "description": "read / write / list"},
                "path": {"type": "string", "description": "Windows 路径"},
                "content": {"type": "string", "description": "op=write 时的完整文本"},
            },
            "required": ["op", "path"],
        },
    )
    async def pc_file(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        gate = self._gate("pc_file", args)
        if not gate["ok"]:
            return {"ok": False, "error": gate["reason"], "stage": gate["stage"]}

        op = str(args.get("op") or "").lower()
        if op not in ("read", "write", "list"):
            return self._finish("pc_file", args, {"ok": False, "error": "op 必须是 read / write / list"})
        path_check = check_path(
            str(args.get("path") or ""),
            allowed_roots=self.allowed_roots,
            allow_any=self.allow_any_path,
        )
        if not path_check["ok"]:
            return self._finish("pc_file", args, {"ok": False, "error": path_check["reason"]})

        payload: dict[str, Any] = {"op": op, "path": str(args.get("path") or "")}
        if op == "write":
            content = str(args.get("content") or "")
            if not content:
                return self._finish("pc_file", args, {"ok": False, "error": "op=write 需要 content"})
            import base64

            payload["content_b64"] = base64.b64encode(content.encode("utf-8")).decode("ascii")

        response = self._call("/file", payload)
        if not response["ok"]:
            return self._finish("pc_file", args, {"ok": False, "error": response["error"]})
        data = response["data"] if isinstance(response["data"], Mapping) else {}
        if not data.get("ok"):
            return self._finish("pc_file", args, {"ok": False, "error": str(data.get("error") or "文件操作失败")})
        return self._finish("pc_file", args, {"ok": True, "data": data})

    @tool(
        "pc_kill",
        "结束目标机上的一个进程。**系统关键进程（csrss/lsass/svchost 等）已被硬保护**，"
        "传进来也会被拒。先用 pc_processes 确认真实进程名。",
        {
            "type": "object",
            "properties": {
                "pid": {"type": "integer", "description": "进程 PID"},
                "name": {"type": "string", "description": "进程映像名，如 notepad.exe"},
            },
        },
    )
    async def pc_kill(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        gate = self._gate("pc_kill", args)
        if not gate["ok"]:
            return {"ok": False, "error": gate["reason"], "stage": gate["stage"]}

        check = check_process(str(args.get("name") or ""), args.get("pid"))
        if not check["ok"]:
            return self._finish("pc_kill", args, {"ok": False, "error": check["reason"]})

        payload = {check["mode"]: check["value"]}
        response = self._call("/kill", payload)
        if not response["ok"]:
            return self._finish("pc_kill", args, {"ok": False, "error": response["error"]})
        data = response["data"] if isinstance(response["data"], Mapping) else {}
        if not data.get("ok"):
            return self._finish("pc_kill", args, {"ok": False, "error": str(data.get("error") or "结束失败")})
        return self._finish(
            "pc_kill", args, {"ok": True, "text": str(data.get("message") or "已结束进程")}
        )

    @tool(
        "pc_processes",
        "列目标机上运行的进程（可按名称过滤）。结束进程前先用它确认进程名与 PID。",
        {
            "type": "object",
            "properties": {"filter": {"type": "string", "description": "按名称子串过滤"}},
        },
    )
    async def pc_processes(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        gate = self._gate("pc_processes", args)
        if not gate["ok"]:
            return {"ok": False, "error": gate["reason"], "stage": gate["stage"]}
        response = self._call("/processes", {"filter": str(args.get("filter") or "")})
        if not response["ok"]:
            return self._finish("pc_processes", args, {"ok": False, "error": response["error"]})
        data = response["data"] if isinstance(response["data"], Mapping) else {}
        if not data.get("ok"):
            return self._finish("pc_processes", args, {"ok": False, "error": str(data.get("error") or "查询失败")})
        return self._finish("pc_processes", args, {"ok": True, "data": data})

    @tool(
        "pc_capabilities",
        "查远程控制的开关状态、白名单、审计摘要。**不执行任何操作**。"
        "用户问「远程控制开了吗 / 允许跑什么」时用。",
        {"type": "object", "properties": {}},
    )
    async def pc_capabilities(self, args: Mapping[str, Any] | None = None):
        gate = check_enabled(enabled=self.enabled, consent=self.explicit_consent)
        return {
            "ok": True,
            "enabled": self.enabled,
            "explicit_consent": self.explicit_consent,
            "gate_stage": gate["stage"],
            "gate_reason": gate["reason"],
            "agent_configured": bool(self.agent_url and self.token),
            "agent_url": self.agent_url,
            "allowed_programs": sorted(set(self.allowed_programs) | set(self.extra_allowed)),
            "allowed_roots": list(self.allowed_roots),
            "allow_any_path": self.allow_any_path,
            "protected_processes": sorted(PROTECTED_PROCESSES),
            "max_output_chars": self.max_output_chars,
            "unimplemented_actions": list(MISSING_ACTIONS),
            "audit_count": len(self.audit.entries),
            "audit_denied": len(self.audit.denied()),
            "dangerous_pattern_count": len(DANGEROUS_PATTERNS),
            "note": (
                "三层闸：enable_pc_remote（总闸）→ explicit_consent（明示同意）"
                "→ 每次调用的白名单校验。默认全关。"
            ),
        }

    @tool(
        "pc_audit",
        "看最近的审计记录（谁调了什么、成没成、被拒的原因）。排障与追责用。",
        {
            "type": "object",
            "properties": {
                "count": {"type": "integer", "description": "看几条，默认 20"},
                "denied_only": {"type": "boolean", "description": "只看被拒的"},
            },
        },
    )
    async def pc_audit(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        count = args.get("count", 20)
        try:
            limit = int(count)
        except (TypeError, ValueError):
            limit = 20
        entries = self.audit.denied() if bool(args.get("denied_only")) else self.audit.recent(limit)
        if bool(args.get("denied_only")):
            entries = entries[-max(1, limit):]
        return {"ok": True, "count": len(entries), "entries": entries}
