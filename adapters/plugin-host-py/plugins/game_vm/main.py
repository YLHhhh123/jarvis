"""AI 陪玩（虚拟机）（由 `astrbot_plugin_game_vm` v1.0.0 移植）。

# 原插件解决什么问题

让 AI 跟人一起玩游戏。游戏跑在**虚拟机**里，AI 通过宿主侧的控制桥观测与操作：

    观测（可叠加）
      · 截图 → 视觉模型转成文字战况
      · 截图 → 直接发到会话（多模态主模型自己看）
      · 数据流 → adb logcat / guest 文件 / 命令输出 / 宿主文件

    操作
      · ADB 通道：tap / swipe / keyevent / text（Android guest）
      · VNC 通道：PointerEvent / KeyEvent（任意 guest）

**全程不占用宿主机屏幕与键鼠** —— 截图来自 guest 内部或虚拟化层，输入注入 guest。

开关是双重的（默认禁止）：配置文件 `enabled=false` 兜底 + 管理员
`/陪玩 开关 on [分钟]` 临时开启；用户还要 `/陪玩 开局 <游戏>` 才能在自己会话里
让 AI 操作。

# AstrBot 的什么机制迫使它那样实现

1. **控制桥是一个独立 HTTP 服务（`tools/vm_bridge`）。** `_call()` POST 到
   `<bridge_url><path>`，带 `X-Bridge-Token`，`verify=False`（自签证书），
   URL 列表逐个试、全失败才报错。AstrBot 插件不能 fork 一个 VM，
   只能连一个已经存在的桥。
2. **视觉模型由用户自带。** 插件不内置、不代付、不默认任何模型；
   `/陪玩 模型 设置` 由用户填 API 地址与 Key，存进 `user_models.json`。
   这条设计是刻意的 —— 截图转文字的模型成本算在用户头上。
3. **`asyncio.Lock` + 内存字典保存会话与用户模型。** 又一次「没有持久对象
   存储」的补丁：`_sessions` 与 `_user_models` 在内存，重启即丢。
4. **`FunctionTool` 子类化（6 个类）。** `GameSceneTool` / `GameObserveTool` /
   `GameActTool` / `GameVmTool` / `GameSessionTool` / `GameSwitchTool` ——
   AstrBot 的工具是**类**，每个都要自己写 `call()` 与 schema。
5. **`nudge_game_tools` 是 `on_llm_request` 钩子。** 它往提示词里塞
   「现在有陪玩会话，你可以用这些工具」—— 因为 AstrBot 的工具全局可见，
   得靠提示词限定什么时候该用。

# Jarvis 里换成什么

**几乎全靠平台/VM 能力**，所以这里的做法是「**抽象层 + 明确缺口**」：

- **控制桥做成可注入的协议**（`BridgeClient`，一个 `post(path, payload)`）。
  生产用 `HttpBridgeClient`（`urllib`，零第三方依赖），测试用 `FakeBridge`。
  原实现的五条错误分支（URL 轮询 / 401 / 403 / 超时 / 非 JSON）全部保留。
- **业务逻辑做成纯逻辑且可测**：
  - 总开关时限模型（`SwitchState`：配置常开 / 临时开启到期 / 关闭）
  - 会话生命周期（开局、计数、操作台环形缓冲、空闲裁剪）
  - 权限判定与统一闸门（`is_user_allowed` / `gate`）
  - 观测模式解析（`resolve_observe_mode`）
  - 动作规范化（13 种 kind，各自的必填参数与报错）
  - 键名规范化（`ENTER` → `KEYCODE_ENTER`）与组合键解析（`CTRL+S` → meta）
  - 游戏注册表与「简单游戏」预设
- **VM/ADB/VNC 动作走 `platform_api`**：这些动作**一个都不在 `CATALOG` 里**，
  所以调用时抛 `PlatformCapabilityMissing` 并写清缺哪个动作。
- **视觉模型调用保留**：`play_vision` 真的用 `urllib` 打 OpenAI 兼容的
  `/chat/completions`（用户自带的地址与 Key），测试用本地 `http.server` 假服务。

# 状态

partial —— 状态机、会话、权限、模式/动作解析、游戏注册表、键名规范化全部完整；
**所有 VM/ADB/VNC 观测与输入注入动作都是缺口**，README 逐条列出动作名与语义。
"""

from __future__ import annotations

import json
import os
import re
import time as _time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

import platform_api
import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "game_vm"
VERSION = "0.2.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: 观测模式（原实现 OBSERVE_MODES）
OBSERVE_MODES: tuple[str, ...] = ("auto", "screenshot", "ui", "proc", "datastream", "hybrid")

#: 动作种类（原实现 ACT_KINDS，十三种）
ACT_KINDS: tuple[str, ...] = (
    "key",
    "keyevent",
    "combo",
    "text",
    "tap",
    "click",
    "tap_text",
    "longpress",
    "swipe",
    "mouse",
    "start",
    "launch",
    "exec",
)

#: 需要 guest 内输入注入的动作
INPUT_ACTIONS: frozenset[str] = frozenset(
    {"key", "keyevent", "combo", "text", "tap", "click", "tap_text", "longpress", "swipe", "mouse"}
)

#: 需要在 guest 里执行命令的动作
COMMAND_ACTIONS: frozenset[str] = frozenset({"start", "launch", "exec"})

#: 动作 → 需要的平台动作名
ACTION_ACTIONS: dict[str, str] = {
    "key": "vm.adb_keyevent",
    "keyevent": "vm.adb_keyevent",
    "combo": "vm.adb_key_combo",
    "text": "vm.adb_text",
    "tap": "vm.adb_tap",
    "click": "vm.adb_tap",
    "tap_text": "vm.ui_tap_text",
    "longpress": "vm.adb_longpress",
    "swipe": "vm.adb_swipe",
    "mouse": "vm.vnc_pointer",
    "start": "vm.adb_start_app",
    "launch": "vm.guest_exec",
    "exec": "vm.guest_exec",
}

#: 观测行为 → 需要的平台动作名
OBSERVE_ACTIONS: dict[str, str] = {
    "screenshot": "vm.screenshot",
    "ui": "vm.ui_dump",
    "proc": "vm.proc_list",
    "datastream": "vm.datastream",
    "vision": "vision.chat_completions",
}

#: 本插件声称需要的全部平台动作。**全都不在 CATALOG 里** —— 那是缺口本身。
MISSING_ACTIONS: tuple[str, ...] = tuple(
    dict.fromkeys(list(ACTION_ACTIONS.values()) + list(OBSERVE_ACTIONS.values()))
)

#: 内置「简单游戏」预设（原实现 SIMPLE_GAME_PRESETS）。
#: 这些是**玩法数据**（包名 + 上手提示），不是环境数据，原样搬过来。
SIMPLE_GAME_PRESETS: dict[str, dict[str, Any]] = {
    "2048": {
        "display": "2048（四向滑动合并）",
        "package": "org.secuso.privacyfriendly2048",
        "activity": "org.secuso.privacyfriendly2048/.activities.SplashActivity",
        "observe": "hybrid",
        "howto": (
            "先点 START NEW GAME（可 kind=tap_text text=\"START NEW GAME\"）。"
            "之后用 kind=swipe 在棋盘区域滑动：左 (750,400)→(300,400)、"
            "右 (300,400)→(750,400)、下 (512,250)→(512,620)、上 (512,620)→(512,250)。"
            "把相同数字合并到 2048。"
        ),
    },
    "扫雷": {
        "display": "扫雷（Privacy Friendly）",
        "package": "org.secuso.privacyfriendlyminesweeper",
        "activity": "org.secuso.privacyfriendlyminesweeper/.activities.SplashActivity",
        "observe": "hybrid",
        "howto": (
            "点 NEW GAME 后选难度（Easy/Medium/Hard），再点格子翻格；"
            "对确定有雷的格子用 kind=longpress 插旗。格子上的数字表示周围雷数。"
        ),
    },
    "数独": {
        "display": "数独（Privacy Friendly）",
        "package": "org.secuso.privacyfriendlysudoku",
        "activity": "org.secuso.privacyfriendlysudoku/.ui.SplashActivity",
        "observe": "hybrid",
        "howto": "先选题型与难度进入牌面，再点空格子，然后在下方数字键盘点数字填入。",
    },
    "安提矿": {
        "display": "Antimine（扫雷变体）",
        "package": "dev.lucanlm.antimine",
        "activity": "dev.lucanlm.antimine/dev.lucasnlm.antimine.main.MainActivity",
        "observe": "hybrid",
        "howto": "开局先选题图与难度；点格子翻开，长按标记雷。",
    },
    "40合1逻辑谜题": {
        "display": "Simon Tatham's Puzzles（40 款小游戏）",
        "package": "name.boyle.chris.sgtpuzzles",
        "activity": "name.boyle.chris.sgtpuzzles/.SGTPuzzles",
        "observe": "hybrid",
        "howto": (
            "在列表里选一款（如 Solo/Unequal/Tents/Light Up），选难度后开始。"
            "全部是点格子的静态逻辑游戏，适合控件树驱动。"
        ),
    },
}

#: 键名 → Android keycode
NAMED_KEYS: dict[str, str] = {
    "ENTER": "KEYCODE_ENTER",
    "BACK": "KEYCODE_BACK",
    "HOME": "KEYCODE_HOME",
    "MENU": "KEYCODE_MENU",
    "ESCAPE": "KEYCODE_ESCAPE",
    "ESC": "KEYCODE_ESCAPE",
    "TAB": "KEYCODE_TAB",
    "SPACE": "KEYCODE_SPACE",
    "DEL": "KEYCODE_DEL",
    "DELETE": "KEYCODE_DEL",
    "BACKSPACE": "KEYCODE_DEL",
    "UP": "KEYCODE_DPAD_UP",
    "DOWN": "KEYCODE_DPAD_DOWN",
    "LEFT": "KEYCODE_DPAD_LEFT",
    "RIGHT": "KEYCODE_DPAD_RIGHT",
    "DPAD_UP": "KEYCODE_DPAD_UP",
    "DPAD_DOWN": "KEYCODE_DPAD_DOWN",
    "DPAD_LEFT": "KEYCODE_DPAD_LEFT",
    "DPAD_RIGHT": "KEYCODE_DPAD_RIGHT",
    "CENTER": "KEYCODE_DPAD_CENTER",
    "POWER": "KEYCODE_POWER",
    "VOLUME_UP": "KEYCODE_VOLUME_UP",
    "VOLUME_DOWN": "KEYCODE_VOLUME_DOWN",
}

#: 修饰键 → Android meta 位（combo 用）
MODIFIER_META: dict[str, int] = {
    "SHIFT": 0x40,
    "CTRL": 0x1000,
    "CONTROL": 0x1000,
    "ALT": 0x02,
    "META": 0x10000,
    "WIN": 0x10000,
    "FN": 0x08,
}

DEFAULTS: dict[str, Any] = {
    # 总开关兜底（原插件默认 false：默认禁止）
    "enabled": False,
    # 临时开启的默认分钟数
    "default_enable_minutes": 20,
    # 用户会话必填（原插件 require_user_session）
    "require_user_session": True,
    # 会话空闲多久算过期（分钟）
    "session_idle_minutes": 10,
    # 操作台日志保留多少行
    "console_lines": 80,
    # 允许使用陪玩的用户（空 = 所有人）
    "allowed_users": [],
    # 默认虚拟机名
    "default_vm": "",
    # 控制桥
    "bridge_url": "",
    "bridge_token": "",
    "bridge_timeout": 30.0,
    # 视觉模型
    "vision_enabled": True,
    "vision_system_prompt": (
        "你是游戏画面解析助手。只输出客观可见的信息：界面上的按钮文字、"
        "数字、棋盘状态、当前提示。不要编造看不清的内容。"
    ),
    "vision_max_tokens": 512,
    "vision_timeout": 60.0,
    # 数据目录
    "data_dir": "",
}

#: 视觉模型说明（原实现 `_model_hint`）
MODEL_HINT = (
    "你还没登记视觉模型。截图转文字需要你自己的 OpenAI 兼容视觉模型：\n"
    "用 play_model 工具设置 base / key / model 三项。\n"
    "（若你的主对话模型本身支持视觉，也可以不做文字解析，"
    "直接让宿主把截图发到会话里。）"
)


def _load_config() -> dict[str, Any]:
    """读 `[config]` 段。`[config.vision]` 子表会被摊平成 `vision_*` 键。

    为什么摊平：`game_vm` 的配置是一张平的缺省表（`DEFAULTS`），
    而 `plugin.toml` 为了可读性把视觉那几项收进子表。摊平后两边对得上，
    代码里不用到处 `.get("vision", {}).get(...)`。
    """
    try:
        raw = (PLUGIN_DIR / "plugin.toml").read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001 - 清单坏了由 loader 报
        return {}
    section = data.get("config")
    if not isinstance(section, dict):
        return {}
    flat: dict[str, Any] = {}
    for key, value in section.items():
        if key == "vision" and isinstance(value, Mapping):
            for name, inner in value.items():
                flat[f"vision_{name}"] = inner
            continue
        if isinstance(value, Mapping):
            continue
        flat[key] = value
    return flat


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "y")
    return default


def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def data_dir(config: Mapping[str, Any] | None = None) -> Path:
    configured = str((config or {}).get("data_dir") or "").strip()
    if configured:
        candidate = Path(configured)
        return candidate if candidate.is_absolute() else PLUGIN_DIR / candidate
    root = os.environ.get("JARVIS_DATA_DIR")
    if root:
        return Path(root) / PLUGIN_ID
    return PLUGIN_DIR / "data"


# ---------------------------------------------------------------------------
# 纯逻辑：总开关
# ---------------------------------------------------------------------------


@dataclass
class SwitchState:
    """陪玩总开关。

    原实现是两个来源：配置文件 `enabled`（常开）与 `state.json` 里的
    `enabled_until`（管理员临时开启，到点自动关）。**任一为真即开启**。
    """

    always_on: bool = False
    until: float = 0.0
    enabled_by: str = ""
    enabled_at: str = ""

    def is_on(self, now: float) -> bool:
        if self.always_on:
            return True
        return float(now) < float(self.until)

    def remaining(self, now: float) -> int:
        return max(0, int(float(self.until) - float(now)))

    def describe(self, now: float) -> str:
        if self.always_on:
            return "开启（配置文件常开）"
        left = self.remaining(now)
        if left > 0:
            who = self.enabled_by or "?"
            when = self.enabled_at or "?"
            return f"开启（管理员 {who} 于 {when} 开启，剩余 {left // 60} 分 {left % 60} 秒）"
        return "关闭（默认）"

    def turn_on(self, minutes: int, by: str, at: str, *, now: float) -> None:
        """开启。`minutes <= 0` 视为「不开」——把 until 归零而不是设成现在。"""
        count = max(0, int(minutes))
        self.until = float(now) + count * 60.0 if count > 0 else 0.0
        self.enabled_by = str(by or "")
        self.enabled_at = str(at or "")

    def turn_off(self) -> None:
        self.until = 0.0
        self.enabled_by = ""
        self.enabled_at = ""


# ---------------------------------------------------------------------------
# 纯逻辑：权限与闸门
# ---------------------------------------------------------------------------


def is_user_allowed(
    uid: str,
    *,
    is_admin: bool,
    allowed_users: Sequence[str],
    umo: str = "",
) -> bool:
    """用户能不能用陪玩（原实现 `_user_allowed`）。

    管理员无条件放行；`allowed_users` 为空表示所有人；否则按
    「裸 id」「完整 umo」「`平台:id` 的后半段」三种形态匹配。
    """
    if is_admin:
        return True
    allow = [str(item).strip() for item in allowed_users if str(item).strip()]
    if not allow:
        return True
    uid = str(uid or "")
    umo = str(umo or "")
    for item in allow:
        if item == uid or (umo and item == umo):
            return True
        if ":" in item and item.split(":", 1)[1] == uid:
            return True
    return False


@dataclass
class GateResult:
    """闸门判定结果。"""

    allowed: bool
    reason: str = ""
    need_session: bool = False


def gate(
    *,
    switch_on: bool,
    user_allowed: bool,
    bridge_ready: bool,
    has_session: bool,
    require_session: bool,
    game_names: Sequence[str] = (),
) -> GateResult:
    """统一可用性闸门（原实现 `_gate`）。

    判定顺序固定：总开关 → 用户白名单 → 控制桥配置 → 会话。
    顺序有意义 —— 「功能没开」应该先说，别让用户以为自己没权限。
    """
    if not switch_on:
        return GateResult(
            allowed=False,
            reason=(
                "🎮 陪玩功能当前处于**关闭**状态（默认禁止启动）。\n"
                "需要管理员发送：/陪玩 开关 on [分钟]"
            ),
        )
    if not user_allowed:
        return GateResult(
            allowed=False,
            reason="你没有使用陪玩的权限（allowed_users 未包含你），请联系管理员。",
        )
    if not bridge_ready:
        return GateResult(
            allowed=False,
            reason="陪玩控制桥未配置（bridge_url / bridge_token），请联系管理员。",
        )
    if require_session and not has_session:
        names = "、".join(game_names) or "（暂无注册游戏）"
        return GateResult(
            allowed=False,
            reason=f"你还没有开局。先发送：/陪玩 开局 <游戏名>\n可用游戏：{names}",
            need_session=True,
        )
    return GateResult(allowed=True)


# ---------------------------------------------------------------------------
# 纯逻辑：会话
# ---------------------------------------------------------------------------


def session_key(*, platform: str = "", uid: str = "", umo: str = "") -> str:
    """会话键 = `平台:用户`（原实现 `_session_key`）。

    原注释解释了为什么不按 umo：部分平台的 umo 带会话级随机段（WebChat 的
    `webchat:FriendMessage:webchat!user!<uuid>` 每条新会话都不同），按 umo
    存会话会导致下一句就查不到。而且「一局游戏属于一个人」语义上更自然。
    """
    plat = str(platform or "").strip()
    user = str(uid or "").strip()
    if plat and user:
        return f"{plat}:{user}"
    return str(umo or "")


@dataclass
class Session:
    """一局陪玩会话（原实现塞在 `self._sessions[key]` 的字典里）。"""

    key: str
    uid: str = ""
    umo: str = ""
    game: str = ""
    vm: str = ""
    started_at: float = 0.0
    started: str = ""
    last_at: float = 0.0
    actions: int = 0
    observes: int = 0
    console: list[str] = field(default_factory=list)

    def log(self, line: str, *, capacity: int = 80) -> None:
        """往操作台追加一行，超过容量丢最旧的。"""
        self.console.append(str(line))
        if capacity > 0 and len(self.console) > capacity:
            del self.console[: len(self.console) - capacity]

    def bump(self, *, now: float, console_line: str = "", capacity: int = 80) -> None:
        """记一次操作：时间戳 + 计数 + 操作台日志。"""
        self.actions += 1
        self.last_at = float(now)
        if console_line:
            self.log(console_line, capacity=capacity)

    def bump_observe(self, *, now: float) -> None:
        self.observes += 1
        self.last_at = float(now)

    def idle_seconds(self, now: float) -> float:
        return float(now) - float(self.last_at)

    def is_stale(self, now: float, idle_minutes: int) -> bool:
        return self.idle_seconds(now) > max(0, int(idle_minutes)) * 60


def prune_sessions(sessions: dict[str, Session], *, now: float, idle_minutes: int) -> list[str]:
    """裁掉空闲会话，返回被裁掉的键。"""
    gone = [key for key, sess in sessions.items() if sess.is_stale(now, idle_minutes)]
    for key in gone:
        sessions.pop(key, None)
    return gone


# ---------------------------------------------------------------------------
# 纯逻辑：观测模式与动作
# ---------------------------------------------------------------------------


def resolve_observe_mode(game: Mapping[str, Any] | None, requested: str) -> str:
    """决定这次用什么方式观测（原实现 `_resolve_mode`）。

    - 显式给了非 auto 的合法模式 → 用它
    - `auto`（或给了不认识的值）→ 用游戏自己配的 `observe`，没配就 `hybrid`
    """
    wanted = str(requested or "").strip().lower()
    if wanted and wanted != "auto":
        return wanted if wanted in OBSERVE_MODES else "hybrid"
    if isinstance(game, Mapping):
        configured = str(game.get("observe") or "").strip().lower()
        if configured in OBSERVE_MODES and configured != "auto":
            return configured
    return "hybrid"


def normalize_key(name: str) -> str:
    """键名规范化：`enter` → `KEYCODE_ENTER`；数值或 `KEYCODE_` 原样返回。"""
    raw = str(name or "").strip()
    if not raw:
        return ""
    upper = raw.upper()
    if upper.startswith("KEYCODE_"):
        return upper
    if upper.isdigit():
        return upper
    if upper in NAMED_KEYS:
        return NAMED_KEYS[upper]
    # 单字符（A-Z / 0-9）→ KEYCODE_A / KEYCODE_0
    if len(upper) == 1 and (upper.isalpha() or upper.isdigit()):
        return f"KEYCODE_{upper}"
    return upper


def parse_combo(text: str) -> dict[str, Any]:
    """解析 `CTRL+S` 这类组合键。

    返回 `{"modifiers": [...], "meta": int, "key": str}`。
    修饰键必须在前（`CTRL+S`），否则 `S+CTRL` 里的 `S` 会被当成主键、
    `CTRL` 被忽略 —— 与原实现一致（按顺序解析，第一个非修饰键即主键）。
    """
    raw = str(text or "").strip()
    if not raw:
        return {"modifiers": [], "meta": 0, "key": ""}
    parts = [part.strip() for part in re.split(r"[+\-]", raw) if part.strip()]
    if not parts:
        return {"modifiers": [], "meta": 0, "key": ""}
    modifiers: list[str] = []
    meta = 0
    key = ""
    for part in parts:
        upper = part.upper()
        if upper in MODIFIER_META and not key:
            modifiers.append(upper)
            meta |= MODIFIER_META[upper]
            continue
        key = normalize_key(part)
    return {"modifiers": modifiers, "meta": meta, "key": key}


def parse_coords(*values: Any) -> list[int]:
    """把坐标串解析成整数列表。非数字跳过。"""
    result: list[int] = []
    for value in values:
        if isinstance(value, (list, tuple)):
            result.extend(parse_coords(*value))
            continue
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            result.append(value)
            continue
        if isinstance(value, float):
            result.append(int(value))
            continue
        for token in str(value or "").replace(",", " ").split():
            try:
                result.append(int(token))
            except (TypeError, ValueError):
                continue
    return result


def build_action(kind: str, kw: Mapping[str, Any]) -> dict[str, Any]:
    """把一个动作请求规范化成 `{ok, error, kind, action, params, input, command}`。

    这是「业务逻辑」的核心：它决定了每种 kind 需要哪些参数、缺参数时报什么。
    真正的注入由平台动作完成（`ACTION_ACTIONS[kind]`），此处不假装注入。
    """
    action_kind = str(kind or "").strip().lower()
    if action_kind not in ACT_KINDS:
        return {
            "ok": False,
            "error": f"未知动作 {action_kind!r}；可用：{'/'.join(ACT_KINDS)}",
            "kind": action_kind,
        }
    payload = dict(kw or {})
    target = ACTION_ACTIONS.get(action_kind, "")
    params: dict[str, Any] = {}

    if action_kind in ("key", "keyevent"):
        code = normalize_key(str(payload.get("key") or payload.get("code") or ""))
        if not code:
            return {"ok": False, "error": "key 不能为空", "kind": action_kind}
        params["keycode"] = code

    elif action_kind == "combo":
        combo = parse_combo(str(payload.get("combo") or payload.get("key") or ""))
        if not combo["key"]:
            return {"ok": False, "error": "combo 不能为空（例：CTRL+S）", "kind": action_kind}
        params.update(combo)

    elif action_kind == "text":
        text = str(payload.get("text") or "")
        if not text:
            return {"ok": False, "error": "text 不能为空", "kind": action_kind}
        params["text"] = text

    elif action_kind in ("tap", "click", "longpress", "mouse"):
        coords = parse_coords(payload.get("x"), payload.get("y"))
        if len(coords) < 2:
            coords = parse_coords(payload.get("coords") or payload.get("xy"))
        if len(coords) < 2:
            return {"ok": False, "error": "需要 x 与 y 两个坐标", "kind": action_kind}
        params["x"], params["y"] = coords[0], coords[1]
        if action_kind == "longpress":
            params["duration_ms"] = max(400, _as_int(payload.get("duration"), 1000))
        elif action_kind == "mouse":
            button = str(payload.get("button") or "left").strip().lower()
            if button not in ("left", "right", "middle"):
                return {
                    "ok": False,
                    "error": f"button 必须是 left/right/middle，收到 {button!r}",
                    "kind": action_kind,
                }
            params["button"] = button
        elif payload.get("duration"):
            params["duration_ms"] = max(0, _as_int(payload.get("duration"), 0))

    elif action_kind == "tap_text":
        text = str(payload.get("text") or "")
        if not text:
            return {"ok": False, "error": "text 不能为空（要点击的界面文字）", "kind": action_kind}
        params["text"] = text
        params["exact"] = _as_bool(payload.get("exact"), False)

    elif action_kind == "swipe":
        coords = parse_coords(
            payload.get("x1"), payload.get("y1"), payload.get("x2"), payload.get("y2")
        )
        if len(coords) < 4:
            coords = parse_coords(payload.get("coords") or payload.get("path"))
        if len(coords) < 4:
            return {
                "ok": False,
                "error": "需要 x1 / y1 / x2 / y2 四个坐标",
                "kind": action_kind,
            }
        params["x1"], params["y1"], params["x2"], params["y2"] = coords[:4]
        params["duration_ms"] = max(50, _as_int(payload.get("duration"), 300))

    elif action_kind == "start":
        package = str(payload.get("package") or "").strip()
        if not package:
            return {"ok": False, "error": "start 需要 package", "kind": action_kind}
        params["package"] = package
        activity = str(payload.get("activity") or "").strip()
        if activity:
            params["activity"] = activity

    else:  # launch / exec
        command = str(payload.get("command") or payload.get("cmd") or "").strip()
        if not command:
            return {"ok": False, "error": f"{action_kind} 需要 command", "kind": action_kind}
        params["command"] = command

    return {
        "ok": True,
        "error": "",
        "kind": action_kind,
        "action": target,
        "params": params,
        "input": action_kind in INPUT_ACTIONS,
        "command": action_kind in COMMAND_ACTIONS,
    }


# ---------------------------------------------------------------------------
# 纯逻辑：游戏注册表
# ---------------------------------------------------------------------------


def preset_entry(preset_name: str, vm: str) -> dict[str, Any] | None:
    """把内置预设展开成一条游戏记录（原实现 `_preset_entry`）。"""
    preset = SIMPLE_GAME_PRESETS.get(str(preset_name or "").strip())
    if not preset:
        return None
    return {
        "name": str(preset_name).strip(),
        "display": preset.get("display", ""),
        "vm": str(vm or ""),
        "preset": str(preset_name).strip(),
        "package": preset.get("package", ""),
        "activity": preset.get("activity", ""),
        "observe": preset.get("observe", "hybrid"),
        "howto": preset.get("howto", ""),
        "notes": "",
        "commands": {},
    }


_KV_PATTERN = re.compile(r'(\w+)=("([^"]*)"|\'([^\']*)\'|(\S+))')


def parse_kv_args(text: str) -> dict[str, str]:
    """解析 `key=value` 参数串，支持引号包住含空格的值。

    原实现要求「含空格的值请用引号」，例如 ``launch="am start -n com.x/.Y"``。
    """
    result: dict[str, str] = {}
    for match in _KV_PATTERN.finditer(str(text or "")):
        key = match.group(1)
        double = match.group(3)
        single = match.group(4)
        bare = match.group(5)
        result[key] = double if double is not None else (single if single is not None else (bare or ""))
    return result


def build_game(name: str, kv: Mapping[str, str]) -> dict[str, Any] | None:
    """按 `key=value` 建一条游戏记录（原实现 `/陪玩 游戏 添加`）。"""
    clean = str(name or "").strip()
    if not clean:
        return None
    vm = str(kv.get("vm") or "").strip()
    if not vm:
        return None
    observe = str(kv.get("observe") or "hybrid").strip().lower()
    if observe not in OBSERVE_MODES:
        observe = "hybrid"
    return {
        "name": clean,
        "display": str(kv.get("display") or clean),
        "vm": vm,
        "preset": str(kv.get("preset") or "").strip(),
        "package": str(kv.get("package") or "").strip(),
        "activity": str(kv.get("activity") or "").strip(),
        "observe": observe,
        "howto": str(kv.get("howto") or "").strip(),
        "notes": str(kv.get("notes") or "").strip(),
        "commands": {
            "launch": str(kv.get("launch") or "").strip(),
            "stream": str(kv.get("stream") or "").strip(),
            "path": str(kv.get("path") or "").strip(),
        },
    }


# ---------------------------------------------------------------------------
# 控制桥
# ---------------------------------------------------------------------------


class BridgeError(RuntimeError):
    """控制桥的可预期失败。人话，能直接给模型复述。"""


class BridgeClient(Protocol):
    """控制桥协议（原实现 `tools/vm_bridge` 的 HTTP 接口）。

    实现一个方法即可：`post(path, payload)` 返回解好的 dict，失败抛 `BridgeError`。
    """

    def post(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]: ...


class HttpBridgeClient:
    """真 HTTP 控制桥客户端。零第三方依赖（`urllib`）。

    原实现的五条错误分支全部保留：

    | 状态 | 原文案 |
    | --- | --- |
    | 401 | 「控制桥鉴权失败：请确认 bridge_token 与宿主 config.json 一致」 |
    | 403 | 「被控制桥拒绝：来源 IP 不在其 allow_ips 白名单内」 |
    | 其它非 200 | 记为 `<base> HTTP <code>`，继续试下一个 base |
    | 非 JSON | 记为 `<base> 响应非 JSON`，继续试下一个 base |
    | 全失败 | 「控制桥不可达：」+ 逐条原因用 `；` 连接 |

    原实现用 `verify=False` 跳过自签证书校验。`urllib` 没有单次开关，
    要在 opener 上装一个不校验的 SSL context —— 这里**不做**这件事：
    跳过证书校验是全局性的安全降级，一个业务插件不该自己决定。
    桥用自签证书时，正确做法是在部署侧把 CA 装进系统信任库。
    这条差异写进了 README。
    """

    def __init__(
        self,
        urls: Sequence[str],
        token: str,
        *,
        timeout: float = 30.0,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.urls = [str(url).rstrip("/") for url in urls if str(url).strip()]
        self.token = str(token or "")
        self.timeout = float(timeout or 30.0)
        self._opener = opener

    def post(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if not self.urls:
            raise BridgeError("未配置 bridge_url")
        if not self.token:
            raise BridgeError("未配置 bridge_token")
        data = json.dumps(dict(payload or {}), ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "X-Bridge-Token": self.token,
            "User-Agent": f"jarvis-plugin-game_vm/{VERSION}",
        }
        errors: list[str] = []
        for base in self.urls:
            url = f"{base}{path}"
            request = urllib.request.Request(url, data=data, headers=headers, method="POST")
            try:
                open_func = self._opener or urllib.request.urlopen
                with open_func(request, timeout=self.timeout) as response:
                    status = getattr(response, "status", None) or response.getcode()
                    raw = response.read()
            except urllib.error.HTTPError as exc:
                code = int(getattr(exc, "code", 0) or 0)
                close = getattr(exc, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:  # noqa: BLE001 - 关不掉的连接无所谓
                        pass
                if code == 401:
                    raise BridgeError(
                        "控制桥鉴权失败：请确认 bridge_token 与宿主 config.json 一致"
                    ) from exc
                if code == 403:
                    raise BridgeError(
                        "被控制桥拒绝：来源 IP 不在其 allow_ips 白名单内"
                    ) from exc
                errors.append(f"{base} HTTP {code}")
                continue
            except urllib.error.URLError as exc:
                errors.append(f"{base} 连接失败：{getattr(exc, 'reason', exc)}")
                continue
            except TimeoutError:
                errors.append(f"{base} 超时(>{self.timeout:g}s)")
                continue
            if int(status or 0) != 200:
                errors.append(f"{base} HTTP {status}")
                continue
            try:
                payload_obj = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                errors.append(f"{base} 响应非 JSON")
                continue
            if not isinstance(payload_obj, dict):
                errors.append(f"{base} 响应格式异常")
                continue
            return payload_obj
        raise BridgeError("控制桥不可达：" + "；".join(errors))


class FakeBridge:
    """内存控制桥。测试与「没有真 VM」时用。

    它**不假装成功**：没登记过的路径返回 `{"ok": False, "error": ...}`，
    与真桥的错误形状一致。
    """

    def __init__(self, responses: Mapping[str, Any] | None = None) -> None:
        self.responses: dict[str, Any] = dict(responses or {})
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def post(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        self.calls.append((str(path), dict(payload or {})))
        handler = self.responses.get(str(path))
        if callable(handler):
            return handler(dict(payload or {}))
        if isinstance(handler, Mapping):
            return dict(handler)
        if handler is not None:
            return {"ok": True, "data": handler}
        return {"ok": False, "error": f"控制桥没有 {path} 这个端点"}

    def paths(self) -> list[str]:
        return [path for path, _payload in self.calls]

    def payload_of(self, path: str) -> list[dict[str, Any]]:
        return [payload for name, payload in self.calls if name == path]


# ---------------------------------------------------------------------------
# 视觉模型
# ---------------------------------------------------------------------------


def build_vision_payload(
    *,
    model: str,
    system_prompt: str,
    image_b64: str,
    max_tokens: int = 512,
    user_text: str = "这是虚拟机当前的游戏画面，请按系统提示解析。",
) -> dict[str, Any]:
    """组 OpenAI 兼容的视觉请求体（原实现 `_vision` 的 payload）。"""
    return {
        "model": str(model),
        "messages": [
            {"role": "system", "content": str(system_prompt or "")},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": str(user_text)},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{image_b64}"},
                    },
                ],
            },
        ],
        "max_tokens": max(1, int(max_tokens)),
        "temperature": 0.2,
    }


def parse_vision_response(payload: Any) -> tuple[str | None, str | None]:
    """解视觉模型响应。返回 `(文本, 错误)` —— 两者必有其一。"""
    if not isinstance(payload, Mapping):
        return None, "你的模型返回的空结果"
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return None, "你的模型返回空结果"
    first = choices[0]
    if not isinstance(first, Mapping):
        return None, "你的模型返回的结构不对（choices[0] 不是对象）"
    message = first.get("message")
    if not isinstance(message, Mapping):
        return None, "你的模型返回的结构不对（没有 message）"
    text = str(message.get("content") or "").strip()
    if not text:
        return None, "你的模型返回了空文本"
    return text, None


def describe_vision_error(status: int, body: str = "") -> str:
    """把 HTTP 状态翻成人话（原实现逐条对应）。"""
    code = int(status)
    if code == 401:
        return "你的模型拒绝了鉴权（HTTP 401）：请检查登记的 Key"
    if code == 404:
        return "你的模型地址 404：请确认地址写到 /v1 为止，且模型名在该服务上存在"
    if code == 429:
        return "你的模型限流了（HTTP 429）：稍后再试，或换个 Key"
    if code >= 500:
        return f"你的模型服务端出错（HTTP {code}）：稍后再试"
    snippet = str(body or "")[:160]
    return f"你的模型返回 HTTP {code}" + (f"：{snippet}" if snippet else "")


def call_vision(
    *,
    api_base: str,
    api_key: str,
    model: str,
    image_b64: str,
    system_prompt: str = "",
    max_tokens: int = 512,
    timeout: float = 60.0,
    opener: Callable[..., Any] | None = None,
) -> tuple[str | None, str | None]:
    """调用户自己的 OpenAI 兼容视觉模型。返回 `(文本, 错误)`。

    **不内置模型、不代付、没有兜底** —— 未登记就返回提示（`MODEL_HINT`），
    由调用方决定降级。这是原插件的硬设计，照搬。
    """
    base = str(api_base or "").strip().rstrip("/")
    if not base or not str(api_key or "").strip():
        return None, MODEL_HINT
    url = f"{base}/chat/completions"
    payload = build_vision_payload(
        model=model,
        system_prompt=system_prompt,
        image_b64=image_b64,
        max_tokens=max_tokens,
    )
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": f"jarvis-plugin-game_vm/{VERSION}",
    }
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        open_func = opener or urllib.request.urlopen
        with open_func(request, timeout=timeout) as response:
            status = int(getattr(response, "status", None) or response.getcode() or 0)
            raw = response.read()
    except urllib.error.HTTPError as exc:
        code = int(getattr(exc, "code", 0) or 0)
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - 读不到 body 不该盖住 status
            body = ""
        finally:
            close = getattr(exc, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass
        return None, describe_vision_error(code, body)
    except urllib.error.URLError as exc:
        return None, f"调用你的模型失败：连不上（{getattr(exc, 'reason', exc)}）"
    except TimeoutError:
        return None, f"调用你的模型超时（{timeout:g}s）"

    if status != 200:
        return None, describe_vision_error(status, raw.decode("utf-8", "replace"))
    try:
        payload_obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, "你的模型返回的不是合法 JSON"
    return parse_vision_response(payload_obj)


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------


class Store:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.warnings: list[str] = []

    def load(self, default: Any) -> Any:
        if not self.path.is_file():
            return default
        try:
            raw = self.path.read_bytes()
        except OSError as exc:
            self.warnings.append(f"读取 {self.path.name} 失败：{exc}")
            return default
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self.warnings.append(f"解析 {self.path.name} 失败（已留档 .bad）：{exc}")
            try:
                (self.path.with_suffix(self.path.suffix + ".bad")).write_bytes(raw)
            except OSError:
                pass
            return default

    def save(self, data: Any) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_bytes(json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
            os.replace(tmp, self.path)
            return True
        except (OSError, TypeError, ValueError) as exc:
            self.warnings.append(f"保存 {self.path.name} 失败：{exc}")
            return False


def mask_token(token: str) -> str:
    """Key 打码（原实现 `_mask`）：保留前 4 后 4，中间固定 8 个 `*`。"""
    raw = str(token or "")
    if len(raw) <= 8:
        return "*" * len(raw)
    return f"{raw[:4]}{'*' * 8}{raw[-4:]}"


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="AI 陪玩（虚拟机）：游戏状态机、会话、观测模式与动作解析完整；"
    "截图/ADB/VNC/进程/控件树需要宿主实现 VM 控制桥能力",
    capabilities=[plugin_api.CAP_TOOLS],
)
class GameVmPlugin:
    """陪玩。业务逻辑纯；VM 观测与输入注入全部走平台动作。"""

    def __init__(
        self,
        config: Mapping[str, Any] | None = None,
        *,
        now: Callable[[], float] | None = None,
        bridge: BridgeClient | None = None,
        store_dir: Path | str | None = None,
        vision_opener: Callable[..., Any] | None = None,
    ) -> None:
        merged = dict(DEFAULTS)
        merged.update(_load_config())
        if config:
            merged.update(dict(config))
        self.config = merged

        self.enabled_config = _as_bool(merged.get("enabled"), False)
        self.default_enable_minutes = max(1, _as_int(merged.get("default_enable_minutes"), 20))
        self.require_user_session = _as_bool(merged.get("require_user_session"), True)
        self.session_idle_minutes = max(1, _as_int(merged.get("session_idle_minutes"), 10))
        self.console_lines = max(10, _as_int(merged.get("console_lines"), 80))
        self.allowed_users = _as_str_list(merged.get("allowed_users"))
        self.default_vm = str(merged.get("default_vm") or "").strip()

        self.bridge_urls = _as_str_list(merged.get("bridge_url"))
        self.bridge_token = str(merged.get("bridge_token") or "").strip()
        self.bridge_timeout = _as_float(merged.get("bridge_timeout"), 30.0)

        self.vision_enabled = _as_bool(merged.get("vision_enabled"), True)
        self.vision_system_prompt = str(merged.get("vision_system_prompt") or "")
        self.vision_max_tokens = max(1, _as_int(merged.get("vision_max_tokens"), 512))
        self.vision_timeout = _as_float(merged.get("vision_timeout"), 60.0)

        self._now = now or _time.time
        self._bridge = bridge
        self._vision_opener = vision_opener

        self.dir = Path(store_dir) if store_dir is not None else data_dir(merged)
        self.state_store = Store(self.dir / "state.json")
        self.game_store = Store(self.dir / "games.json")
        self.model_store = Store(self.dir / "user_models.json")

        self.switch = SwitchState(always_on=self.enabled_config)
        #: `{游戏名: 记录}`
        self.games: dict[str, dict[str, Any]] = {}
        #: `{session_key: Session}`
        self.sessions: dict[str, Session] = {}
        #: `{uid: {"base", "key", "model", "note"}}`
        self.user_models: dict[str, dict[str, Any]] = {}

        self.load()

    # -- 时钟 -------------------------------------------------------------

    def now(self) -> float:
        return float(self._now())

    def stamp(self) -> str:
        return _time.strftime("%Y-%m-%d %H:%M:%S", _time.localtime(self.now()))

    # -- 载入 / 落盘 -------------------------------------------------------

    def load(self) -> dict[str, list[str]]:
        warnings: dict[str, list[str]] = {}

        raw_state = self.state_store.load({})
        if isinstance(raw_state, Mapping):
            self.switch = SwitchState(
                always_on=self.enabled_config,
                until=_as_float(raw_state.get("enabled_until"), 0.0),
                enabled_by=str(raw_state.get("enabled_by") or ""),
                enabled_at=str(raw_state.get("enabled_at") or ""),
            )

        raw_games = self.game_store.load({})
        games: dict[str, dict[str, Any]] = {}
        if isinstance(raw_games, Mapping):
            for name, value in (raw_games.get("games") or {}).items():
                if not isinstance(value, Mapping):
                    continue
                clean = str(value.get("name") or name).strip()
                if not clean:
                    continue
                observe = str(value.get("observe") or "hybrid").strip().lower()
                if observe not in OBSERVE_MODES:
                    observe = "hybrid"
                games[clean] = {
                    "name": clean,
                    "display": str(value.get("display") or clean),
                    "vm": str(value.get("vm") or ""),
                    "preset": str(value.get("preset") or ""),
                    "package": str(value.get("package") or ""),
                    "activity": str(value.get("activity") or ""),
                    "observe": observe,
                    "howto": str(value.get("howto") or ""),
                    "notes": str(value.get("notes") or ""),
                    "commands": dict(value.get("commands") or {})
                    if isinstance(value.get("commands"), Mapping)
                    else {},
                }
        self.games = games

        raw_models = self.model_store.load({})
        models: dict[str, dict[str, Any]] = {}
        if isinstance(raw_models, Mapping):
            for uid, value in raw_models.items():
                if not isinstance(value, Mapping):
                    continue
                base = str(value.get("base") or "").strip()
                key = str(value.get("key") or "").strip()
                model = str(value.get("model") or "").strip()
                if not (base and key and model):
                    continue
                models[str(uid)] = {
                    "base": base,
                    "key": key,
                    "model": model,
                    "note": str(value.get("note") or ""),
                }
        self.user_models = models

        for store in (self.state_store, self.game_store, self.model_store):
            if store.warnings:
                warnings[store.path.name] = list(store.warnings)
        return warnings

    def save_state(self) -> bool:
        return self.state_store.save(
            {
                "enabled_until": self.switch.until,
                "enabled_by": self.switch.enabled_by,
                "enabled_at": self.switch.enabled_at,
            }
        )

    def save_games(self) -> bool:
        return self.game_store.save({"games": self.games})

    def save_models(self) -> bool:
        return self.model_store.save(self.user_models)

    # -- 控制桥 -----------------------------------------------------------

    def bridge_ready(self) -> bool:
        return bool(self.bridge_urls) and bool(self.bridge_token)

    def vm_call(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """调控制桥。**不吞异常** —— 失败由调用方翻成人话。"""
        if self._bridge is not None:
            return self._bridge.post(path, payload)
        return HttpBridgeClient(
            self.bridge_urls, self.bridge_token, timeout=self.bridge_timeout
        ).post(path, payload)

    # -- 开关 -------------------------------------------------------------

    def turn_on(self, minutes: int | None = None, by: str = "") -> dict[str, Any]:
        count = self.default_enable_minutes if minutes is None else int(minutes)
        count = max(1, count)
        self.switch.turn_on(count, by, self.stamp(), now=self.now())
        self.save_state()
        return {
            "ok": True,
            "minutes": count,
            "until": self.switch.until,
            "remaining": self.switch.remaining(self.now()),
        }

    def turn_off(self) -> dict[str, Any]:
        self.switch.turn_off()
        self.save_state()
        return {"ok": True, "state": self.switch.describe(self.now())}

    def switch_status(self) -> dict[str, Any]:
        return {
            "ok": True,
            "on": self.switch.is_on(self.now()),
            "always_on": self.switch.always_on,
            "remaining": self.switch.remaining(self.now()),
            "state": self.switch.describe(self.now()),
        }

    # -- 会话 -------------------------------------------------------------

    def key_for(self, *, platform: str = "", uid: str = "", umo: str = "") -> str:
        return session_key(platform=platform, uid=uid, umo=umo)

    def get_session(self, key: str) -> Session | None:
        prune_sessions(self.sessions, now=self.now(), idle_minutes=self.session_idle_minutes)
        session = self.sessions.get(str(key))
        if session is not None:
            session.last_at = self.now()
        return session

    def start_session(
        self, *, key: str, game: str, vm: str = "", uid: str = "", umo: str = ""
    ) -> dict[str, Any]:
        """开局。游戏必须在注册表里（原实现同样要求）。"""
        record = self.games.get(str(game or "").strip())
        if record is None:
            names = "、".join(self.games) or "（暂无注册游戏）"
            return {"ok": False, "error": f"没有注册这个游戏：{game}。可用：{names}"}
        chosen_vm = str(vm or record.get("vm") or self.default_vm).strip()
        if not chosen_vm:
            return {"ok": False, "error": "没有指定虚拟机（游戏记录里也没有 vm）"}
        session = Session(
            key=str(key),
            uid=str(uid or ""),
            umo=str(umo or ""),
            game=str(game).strip(),
            vm=chosen_vm,
            started_at=self.now(),
            started=self.stamp(),
            last_at=self.now(),
        )
        session.log(f"开局：{session.game}（虚拟机 {session.vm}）", capacity=self.console_lines)
        self.sessions[session.key] = session
        return {
            "ok": True,
            "session_key": session.key,
            "game": session.game,
            "display": record.get("display", session.game),
            "vm": session.vm,
            "observe": record.get("observe", "hybrid"),
            "howto": record.get("howto", ""),
            "console": list(session.console),
        }

    def end_session(self, key: str) -> dict[str, Any]:
        session = self.sessions.pop(str(key), None)
        if session is None:
            return {"ok": False, "error": "当前没有进行中的会话"}
        return {
            "ok": True,
            "game": session.game,
            "vm": session.vm,
            "actions": session.actions,
            "observes": session.observes,
            "duration": max(0, int(self.now() - session.started_at)),
        }

    def session_view(self, key: str) -> dict[str, Any]:
        session = self.get_session(key)
        if session is None:
            return {"ok": True, "active": False}
        return {
            "ok": True,
            "active": True,
            "game": session.game,
            "vm": session.vm,
            "actions": session.actions,
            "observes": session.observes,
            "idle_seconds": int(session.idle_seconds(self.now())),
            "duration": max(0, int(self.now() - session.started_at)),
            "console": list(session.console),
        }

    # -- 闸门 -------------------------------------------------------------

    def check(
        self,
        *,
        uid: str = "",
        umo: str = "",
        platform: str = "",
        is_admin: bool = False,
        need_session: bool = True,
    ) -> GateResult:
        """统一闸门。返回 `GateResult`；调用方据此决定拒绝文案。"""
        key = self.key_for(platform=platform, uid=uid, umo=umo)
        session = self.get_session(key) if key else None
        return gate(
            switch_on=self.switch.is_on(self.now()),
            user_allowed=is_user_allowed(
                uid, is_admin=is_admin, allowed_users=self.allowed_users, umo=umo
            ),
            bridge_ready=self.bridge_ready() or self._bridge is not None,
            has_session=session is not None,
            require_session=bool(need_session and self.require_user_session),
            game_names=list(self.games),
        )

    # -- 游戏注册 ---------------------------------------------------------

    def add_game(self, name: str, kv: str) -> dict[str, Any]:
        record = build_game(name, parse_kv_args(kv))
        if record is None:
            return {"ok": False, "error": "需要 name 与 vm=<虚拟机>（含空格的值请用引号）"}
        self.games[record["name"]] = record
        self.save_games()
        return {"ok": True, "game": record, "count": len(self.games)}

    def add_preset(self, preset: str, vm: str = "", alias: str = "") -> dict[str, Any]:
        record = preset_entry(preset, vm or self.default_vm)
        if record is None:
            return {
                "ok": False,
                "error": f"没有这个预设：{preset}；可用：{'、'.join(SIMPLE_GAME_PRESETS)}",
            }
        name = str(alias or preset).strip()
        record["name"] = name
        record["alias"] = str(alias or "")
        self.games[name] = record
        self.save_games()
        return {"ok": True, "game": record, "count": len(self.games)}

    def remove_game(self, name: str) -> dict[str, Any]:
        clean = str(name or "").strip()
        if not clean or clean not in self.games:
            return {"ok": False, "error": f"没有注册这个游戏：{clean}"}
        self.games.pop(clean, None)
        self.save_games()
        return {"ok": True, "game": clean, "count": len(self.games)}

    def list_game_records(self) -> list[dict[str, Any]]:
        return [
            {
                "name": name,
                "display": record.get("display", name),
                "vm": record.get("vm", ""),
                "observe": record.get("observe", "hybrid"),
                "package": record.get("package", ""),
                "howto": record.get("howto", ""),
            }
            for name, record in self.games.items()
        ]

    # -- 用户模型 ---------------------------------------------------------

    def set_model(
        self, uid: str, *, base: str, key: str, model: str, note: str = ""
    ) -> dict[str, Any]:
        target = str(uid or "").strip()
        if not target:
            return {"ok": False, "error": "缺少用户 id"}
        clean_base = str(base or "").strip().rstrip("/")
        clean_key = str(key or "").strip()
        clean_model = str(model or "").strip()
        if not (clean_base and clean_key and clean_model):
            return {"ok": False, "error": "base / key / model 三项都不能为空"}
        self.user_models[target] = {
            "base": clean_base,
            "key": clean_key,
            "model": clean_model,
            "note": str(note or ""),
        }
        self.save_models()
        return {
            "ok": True,
            "base": clean_base,
            "key": mask_token(clean_key),
            "model": clean_model,
        }

    def get_model(self, uid: str) -> dict[str, Any] | None:
        return self.user_models.get(str(uid or ""))

    def delete_model(self, uid: str) -> dict[str, Any]:
        target = str(uid or "").strip()
        if target not in self.user_models:
            return {"ok": False, "error": "你还没有登记模型"}
        self.user_models.pop(target, None)
        self.save_models()
        return {"ok": True, "user_id": target}

    def describe_model(self, uid: str) -> dict[str, Any]:
        entry = self.get_model(uid)
        if entry is None:
            return {"ok": True, "configured": False, "hint": MODEL_HINT}
        return {
            "ok": True,
            "configured": True,
            "base": entry["base"],
            "key": mask_token(entry["key"]),
            "model": entry["model"],
            "note": entry.get("note", ""),
        }

    # -- 观测 / 动作 -------------------------------------------------------

    def observe_plan(self, *, game: str = "", requested: str = "auto") -> dict[str, Any]:
        """给出「这次会怎么观测」—— 不真的观测。

        三种观测各自的平台动作都在 `OBSERVE_ACTIONS` 里；缺哪个在这里就报出来，
        免得调用方以为发得出去。
        """
        record = self.games.get(str(game or "").strip()) if game else None
        mode = resolve_observe_mode(record, requested)
        needed: list[str] = []
        if mode in ("screenshot", "hybrid"):
            needed.append(OBSERVE_ACTIONS["screenshot"])
        if mode in ("ui", "hybrid"):
            needed.append(OBSERVE_ACTIONS["ui"])
        if mode in ("proc",):
            needed.append(OBSERVE_ACTIONS["proc"])
        if mode in ("datastream", "hybrid"):
            needed.append(OBSERVE_ACTIONS["datastream"])
        missing = platform_api.missing_actions(needed)
        return {
            "ok": True,
            "mode": mode,
            "game": str(game or ""),
            "needed_actions": needed,
            "missing_actions": missing,
            "executable": not missing,
            "howto": (record or {}).get("howto", ""),
        }

    def act_plan(self, kind: str, kw: Mapping[str, Any]) -> dict[str, Any]:
        """规范化一个动作请求 —— 不真的注入。"""
        plan = build_action(kind, kw)
        if not plan.get("ok"):
            return plan
        missing = platform_api.missing_actions([plan["action"]])
        plan["missing_actions"] = missing
        plan["executable"] = not missing
        return plan

    def execute_action(self, kind: str, kw: Mapping[str, Any]) -> dict[str, Any]:
        """真正执行一个动作：走平台动作。

        VM 动作全都不在 `CATALOG` 里 → `platform_api.call` 会先抛 `KeyError`
        （未登记动作）。所以这里先自己查目录，把「未登记」与「已登记但客户端
        不支持」两种缺口分开报，错误信息才准确、才指得出该补哪一层。
        """
        plan = build_action(kind, kw)
        if not plan.get("ok"):
            return plan
        action = plan["action"]
        if action not in platform_api.CATALOG:
            raise platform_api.PlatformCapabilityMissing(
                action,
                params=tuple(sorted(plan["params"])),
                plugin_id=PLUGIN_ID,
                detail=(
                    f"动作 {action!r} 没有登记在 platform_api.CATALOG 里；"
                    "宿主的平台动作目录只有会话上下文、消息发送、媒体下载、"
                    "权限查询与 QQ/TG/微信若干动作，没有任何 VM 控制通道"
                    "（截图 / ADB 输入注入 / VNC 指针 / 控件树 / 进程列表 / guest 执行）。"
                ),
                attempted=plan["params"],
            )
        return {"ok": True, "action": action, "params": plan["params"]}

    # -- 工具 -------------------------------------------------------------

    @tool(
        "play_switch",
        "陪玩总开关（管理员）。action=on 临时开启（带 minutes）/ off 立即关闭 / status 查状态。"
        "默认是关闭的，用户要用陪玩必须先开。",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["on", "off", "status"]},
                "minutes": {"type": "integer", "description": "action=on 时开几分钟"},
                "by": {"type": "string", "description": "操作人标识"},
            },
            "required": ["action"],
        },
    )
    async def play_switch(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        action = str(payload.get("action") or "status").strip().lower()
        if action == "on":
            minutes = payload.get("minutes")
            return self.turn_on(
                None if minutes is None else _as_int(minutes, self.default_enable_minutes),
                str(payload.get("by") or ""),
            )
        if action == "off":
            return self.turn_off()
        if action == "status":
            return self.switch_status()
        return {"ok": False, "error": f"未知 action {action!r}（on/off/status）"}

    @tool(
        "play_session",
        "陪玩会话。action=start 开局（带 game，可选 vm）/ end 结束 / status 查状态。"
        "开局后 AI 才能在你的会话里操作虚拟机。",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["start", "end", "status"]},
                "game": {"type": "string", "description": "游戏名（必须在注册表里）"},
                "vm": {"type": "string", "description": "虚拟机名，省略用游戏记录的"},
                "session_key": {"type": "string", "description": "会话键，省略按 platform+user 拼"},
                "user_id": {"type": "string"},
                "platform": {"type": "string"},
                "umo": {"type": "string"},
            },
            "required": ["action"],
        },
    )
    async def play_session(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        action = str(payload.get("action") or "").strip().lower()
        key = str(payload.get("session_key") or "")
        if not key:
            key = self.key_for(
                platform=str(payload.get("platform") or ""),
                uid=str(payload.get("user_id") or ""),
                umo=str(payload.get("umo") or ""),
            )
        if action == "start":
            return self.start_session(
                key=key,
                game=str(payload.get("game") or ""),
                vm=str(payload.get("vm") or ""),
                uid=str(payload.get("user_id") or ""),
                umo=str(payload.get("umo") or ""),
            )
        if action == "end":
            return self.end_session(key)
        if action == "status":
            return self.session_view(key)
        return {"ok": False, "error": f"未知 action {action!r}（start/end/status）"}

    @tool(
        "play_gate",
        "查「我现在能不能用陪玩」：返回是否放行以及具体原因（开关没开 / 没权限 / 桥没配 / 没开局）。"
        "用户问「为什么用不了陪玩」时调用。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string"},
                "umo": {"type": "string"},
                "platform": {"type": "string"},
                "is_admin": {"type": "boolean"},
                "need_session": {"type": "boolean", "description": "是否要求已开局，默认 true"},
            },
            "required": [],
        },
    )
    async def play_gate(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        result = self.check(
            uid=str(payload.get("user_id") or ""),
            umo=str(payload.get("umo") or ""),
            platform=str(payload.get("platform") or ""),
            is_admin=bool(payload.get("is_admin")),
            need_session=_as_bool(payload.get("need_session"), True),
        )
        return {
            "ok": result.allowed,
            "allowed": result.allowed,
            "reason": result.reason,
            "need_session": result.need_session,
            "switch": self.switch.describe(self.now()),
            "games": list(self.games),
        }

    @tool(
        "play_observe",
        "给出这次会怎么观测虚拟机画面（不真的观测）：mode=auto/screenshot/ui/proc/datastream/hybrid。"
        "返回需要哪些平台动作、缺哪些。用户说「现在画面什么样」时先调它看能不能观测。",
        {
            "type": "object",
            "properties": {
                "game": {"type": "string", "description": "游戏名，决定 auto 落到哪个具体模式"},
                "mode": {"type": "string", "enum": list(OBSERVE_MODES)},
            },
            "required": [],
        },
    )
    async def play_observe(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        return self.observe_plan(
            game=str(payload.get("game") or ""), requested=str(payload.get("mode") or "auto")
        )

    @tool(
        "play_act",
        "对虚拟机做一次操作：kind=key/keyevent/combo/text/tap/click/tap_text/longpress/swipe/"
        'mouse/start/launch/exec。参数放 kw 里（如 {"x":100,"y":200}）。'
        "参数会被规范化校验；真正注入需要宿主的 VM 通道，缺时会明确报缺哪个动作。",
        {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": list(ACT_KINDS)},
                "kw": {"type": "object", "description": "该 kind 的参数"},
            },
            "required": ["kind"],
        },
    )
    async def play_act(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        kind = str(payload.get("kind") or "").strip()
        kw = payload.get("kw")
        if not isinstance(kw, Mapping):
            kw = {k: v for k, v in payload.items() if k not in ("kind", "kw")}
        plan = self.act_plan(kind, kw)
        if not plan.get("ok"):
            return plan
        if not plan["executable"]:
            return {
                "ok": False,
                "error": "platform_capability_missing",
                "kind": plan["kind"],
                "action": plan["action"],
                "params": plan["params"],
                "missing_actions": plan["missing_actions"],
                "message": (
                    f"动作 {plan['kind']!r} 需要平台动作 {plan['action']!r}，"
                    "当前宿主没有 VM 控制通道"
                ),
            }
        try:
            return self.execute_action(kind, kw)
        except platform_api.PlatformCapabilityMissing as exc:
            return exc.to_dict()

    @tool(
        "play_games",
        "游戏注册表。action=list 列出 / presets 看内置预设 / add 手动添加"
        "（kv 形式 `vm=xxx package=... observe=...`）/ preset 一键注册预设 / remove 删除。",
        {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "presets", "add", "preset", "remove"],
                },
                "name": {"type": "string"},
                "kv": {"type": "string", "description": "action=add 时的 key=value 串"},
                "vm": {"type": "string"},
                "alias": {"type": "string"},
            },
            "required": ["action"],
        },
    )
    async def play_games(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        action = str(payload.get("action") or "list").strip().lower()
        if action == "list":
            return {"ok": True, "count": len(self.games), "games": self.list_game_records()}
        if action == "presets":
            return {
                "ok": True,
                "presets": [
                    {
                        "name": name,
                        "display": preset.get("display", name),
                        "package": preset.get("package", ""),
                        "observe": preset.get("observe", "hybrid"),
                        "howto": preset.get("howto", ""),
                    }
                    for name, preset in SIMPLE_GAME_PRESETS.items()
                ],
            }
        if action == "add":
            return self.add_game(str(payload.get("name") or ""), str(payload.get("kv") or ""))
        if action == "preset":
            return self.add_preset(
                str(payload.get("name") or ""),
                str(payload.get("vm") or ""),
                str(payload.get("alias") or ""),
            )
        if action == "remove":
            return self.remove_game(str(payload.get("name") or ""))
        return {
            "ok": False,
            "error": f"未知 action {action!r}（list/presets/add/preset/remove）",
        }

    @tool(
        "play_model",
        "登记你自己的视觉模型（OpenAI 兼容）。action=get/set/delete/list。"
        "set 需要 base（到 /v1 为止）/ key / model。Key 显示时会打码。",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["get", "set", "delete", "list"]},
                "user_id": {"type": "string"},
                "base": {"type": "string"},
                "key": {"type": "string"},
                "model": {"type": "string"},
                "note": {"type": "string"},
            },
            "required": ["action"],
        },
    )
    async def play_model(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        action = str(payload.get("action") or "get").strip().lower()
        uid = str(payload.get("user_id") or "")
        if action == "get":
            return self.describe_model(uid)
        if action == "set":
            return self.set_model(
                uid,
                base=str(payload.get("base") or ""),
                key=str(payload.get("key") or ""),
                model=str(payload.get("model") or ""),
                note=str(payload.get("note") or ""),
            )
        if action == "delete":
            return self.delete_model(uid)
        if action == "list":
            return {
                "ok": True,
                "count": len(self.user_models),
                "users": [
                    {"user_id": key, "base": value["base"], "model": value["model"]}
                    for key, value in self.user_models.items()
                ],
            }
        return {"ok": False, "error": f"未知 action {action!r}（get/set/delete/list）"}

    @tool(
        "play_vision",
        "用登记的视觉模型把一张截图转成文字（image_base64 是要解析的 PNG base64）。"
        "没登记模型时会返回登记提示，不代付、不兜底。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string"},
                "image_base64": {"type": "string"},
            },
            "required": ["user_id", "image_base64"],
        },
    )
    async def play_vision(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        uid = str(payload.get("user_id") or "").strip()
        image = str(payload.get("image_base64") or "").strip()
        if not image:
            return {"ok": False, "error": "image_base64 不能为空"}
        if not self.vision_enabled:
            return {
                "ok": True,
                "text": None,
                "skipped": True,
                "reason": "vision_enabled=false",
            }
        entry = self.get_model(uid)
        if entry is None:
            return {"ok": False, "error": MODEL_HINT, "no_model": True}
        text, error = call_vision(
            api_base=entry["base"],
            api_key=entry["key"],
            model=entry["model"],
            image_b64=image,
            system_prompt=self.vision_system_prompt,
            max_tokens=self.vision_max_tokens,
            timeout=self.vision_timeout,
            opener=self._vision_opener,
        )
        if error:
            return {"ok": False, "error": error}
        return {"ok": True, "text": text, "model": entry["model"]}

    @tool(
        "play_vm_call",
        "直接调一次 VM 控制桥（高级用法）：path 形如 /vm/info，payload 是 JSON 对象。"
        "控制桥没配置时会明确报「未配置 bridge_url」。",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "桥的路径，如 /vm/info"},
                "payload": {"type": "object", "description": "请求体"},
            },
            "required": ["path"],
        },
    )
    async def play_vm_call(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        path = str(payload.get("path") or "").strip()
        if not path:
            return {"ok": False, "error": "path 不能为空"}
        body = payload.get("payload")
        if not isinstance(body, Mapping):
            body = {}
        try:
            result = self.vm_call(path, body)
        except BridgeError as exc:
            return {"ok": False, "error": str(exc), "path": path}
        return {"ok": bool(result.get("ok")), "path": path, "result": result}

    @tool(
        "play_capabilities",
        "查陪玩功能的完整度：哪些状态机/解析逻辑完整、哪些 VM 观测与输入动作缺平台能力。"
        "用户问「陪玩能干什么」时用它。",
        {"type": "object", "properties": {}},
    )
    async def play_capabilities(self, args: Mapping[str, Any] | None = None):
        missing = platform_api.missing_actions(MISSING_ACTIONS)
        return {
            "plugin": PLUGIN_ID,
            "status": "partial",
            "complete_parts": [
                "总开关时限模型（配置常开 / 临时开启到期 / 关闭）",
                "会话生命周期（开局 / 结束 / 计数 / 操作台环形缓冲 / 空闲裁剪）",
                "权限判定（管理员 / allowed_users 白名单 / 会话必需）",
                "统一闸门（开关 → 白名单 → 控制桥 → 会话，顺序固定）",
                "观测模式解析（auto / screenshot / ui / proc / datastream / hybrid）",
                "动作规范化（13 种 kind，各自必填参数与报错）",
                "键名规范化（ENTER → KEYCODE_ENTER）与组合键解析（CTRL+S → meta）",
                "游戏注册表（手动添加 / 内置 5 个预设 / 删除）",
                "用户模型登记（Key 打码显示）",
                "控制桥 HTTP 客户端（URL 轮询 / 401 / 403 / 超时 / 非 JSON 五条分支）",
                "视觉模型调用（OpenAI 兼容 /chat/completions）",
            ],
            "missing_parts": [
                {
                    "what": "虚拟机截图",
                    "action": OBSERVE_ACTIONS["screenshot"],
                    "reason": "宿主没有 VM 控制通道；截图来自 guest 内部或虚拟化层",
                },
                {
                    "what": "控件树（uiautomator dump）",
                    "action": OBSERVE_ACTIONS["ui"],
                    "reason": "同上；按文字点击（tap_text）依赖它",
                },
                {
                    "what": "进程列表",
                    "action": OBSERVE_ACTIONS["proc"],
                    "reason": "同上",
                },
                {
                    "what": "数据流（adb logcat / guest 文件 / 命令输出）",
                    "action": OBSERVE_ACTIONS["datastream"],
                    "reason": "同上",
                },
                {
                    "what": "ADB 输入注入（tap / swipe / keyevent / text / longpress）",
                    "action": ACTION_ACTIONS["tap"],
                    "reason": "同上；参数规范化已实现，注入端缺失",
                },
                {
                    "what": "VNC 指针 / 键盘事件",
                    "action": ACTION_ACTIONS["mouse"],
                    "reason": "同上",
                },
                {
                    "what": "guest 内执行命令（start / launch / exec）",
                    "action": ACTION_ACTIONS["exec"],
                    "reason": "同上",
                },
            ],
            "required_actions": list(MISSING_ACTIONS),
            "missing_actions": missing,
            "observe_modes": list(OBSERVE_MODES),
            "act_kinds": list(ACT_KINDS),
            "bridge_ready": self.bridge_ready(),
            "vision_enabled": self.vision_enabled,
        }
