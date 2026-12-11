"""功能开关（由 `astrbot_plugin_feature_toggle` v1.0.0 移植，333 行）。

# 原插件解决什么问题

按**插件（或聚合插件的子模块）粒度**启停功能，两个作用域：

- **全局**：所有会话都生效
- **按群**：只影响指定群，覆盖全局

默认全部开启；关闭的写进「禁用列表」。检查链是**群禁用 → 全局禁用**，任一命中
即禁用。管理员用 `/功能开关 全局|群 <功能> <on|off>` 操作，另有 WebUI 面板
（`register_web_api` 注册 GET/POST 两个端点）。

功能名的推导规则（`extract_feature`）：

    data.plugins.<插件>.main              -> <插件>
    data.plugins.<插件>.core.<子模块>[.*] -> <插件>/<子模块>

存储用 AstrBot 的 `sp`（star persistence）全局存储：
`feature_toggle.global.disabled` 与 `feature_toggle.group.<gid>.disabled`。

# AstrBot 的什么缺陷迫使它那样实现

1. **功能清单只能靠扫 handler 注册表。** `collect_features()` 遍历
   `star_handlers_registry`，读每个 handler 的 `orig_module_path`，再用
   `extract_feature` 从**模块路径字符串**里切功能名。插件没法「声明自己有哪些
   功能」—— 粒度是**模块文件**，不是业务概念。所以功能名长成
   `astrbot_plugin_entertainment/pokepro` 这种路径切片。
2. **为了让人认得出来，维护了一张 200 行的中文别名表。** `FEATURE_ALIASES`
   把 `astrbot_plugin_entertainment/pokepro` 映射成「戳一戳」，
   `match_feature` 再反向查表。这张表是纯手工维护的，插件改名就失效。
3. **开关的「生效」不在插件里，在内核。** `metadata.yaml` 明说：「为内核
   WakingCheckStage 的 feature_toggle 检查提供配置入口：被禁用的 handler 会被
   内核在唤醒阶段直接跳过。」插件只写状态，内核读状态。所以本插件必须用
   `sp.global_get/global_put` —— 那个存储是内核与插件之间的唯一通道。
4. **权限靠 `require_tier(2)`。** 装不上 `builtin_commands_extension` 时退化到
   `event.is_admin()`（`_tier_fallback.py` 存在就是为了这个）。
5. **WebUI 面板靠 `context.register_web_api`。** 这是 AstrBot 专有的注册通道。

# 在 Jarvis 里为什么可以换个做法

| | AstrBot | Jarvis |
|---|---|---|
| 功能清单来源 | `star_handlers_registry` 扫模块路径 | 扫 `plugins/` 目录下带清单的子目录 + 配置里的显式清单 |
| 功能粒度 | 模块文件（`<插件>/<子模块>`） | **插件目录**（Jarvis 的每个插件本来就是一个目录） |
| 存储 | `sp` 全局存储 | 插件目录下的 `state.json`（原子写 + 按 mtime 热加载） |
| 生效方式 | 内核 WakingCheckStage 跳过 handler | 钩子里 `Blocked`（只能拦整轮，见下） |
| 权限 | `require_tier(2)` / `is_admin()` | **缺失** —— payload 与工具参数里都没有用户身份 |
| WebUI 面板 | `register_web_api` | **缺失** —— 宿主没有 Web API 注入通道；改用工具 |

`extract_feature` / `match_feature` / `FEATURE_ALIASES` 的**逻辑原样保留**：
它们是纯函数，与 AstrBot 无关，留着的好处是「从 AstrBot 配置迁移过来的键值
不用改写」。

# ⚠️ 缺什么（这是 partial 的三个原因）

## 1. 只能拦整轮，做不到按插件跳过

AstrBot 的内核在**执行每个 handler 之前**检查开关并 `break`，所以能精确跳过
「某一个功能」。Jarvis 的钩子只能影响**这一轮对话**要不要发生：

```rust
// orchestrator.rs：on_turn_begin 的 Blocked 直接返回，不调模型
let user_text_owned = match self.hook_turn_begin(user_text).await {
    Ok(t) => t,
    Err(reason) => { /* 不调 LLM，直接 return */ }
};
```

所以本插件能强制执行的粒度是「**这一轮 AI 要不要跑**」（`gate_feature`，
默认 `llm`），而不是「某一个插件要不要跑」。按插件的粒度改用**协作方式**：
状态文件 + 公开的 `feature_enabled()` 函数，别的插件自己调用（见 README 示例）。
这需要被控插件配合，不是强制拦截 —— 这一点必须说清。

## 2. 宿主不在钩子 payload 里给群号

`on_turn_begin` 的 payload 只有 `{"user_text": ...}`，`on_llm_request` 只有
`{"messages": [...], "stage": ...}`。**没有 `group_id`、没有 `session_id`、
没有发送者身份。** 所以「按群启停」这一半功能：

- 代码完整（`is_feature_enabled` 的两级检查、`set_group`、状态查询都在）
- 只要上层把 `group_id` 放进 payload（`ctx.get("group_id")`），**立刻生效**
- 宿主不给，就退化成纯全局模式 —— 状态里如实报 `group_scoped: false`

这是「宁可如实标 partial，不假装能工作」的具体落点。

## 3. 权限无法校验

原插件每条命令都挂 `require_tier(2)`（管理员）。Jarvis 的工具调用参数里没有
「谁在调」，钩子 payload 里也没有。所以本插件的写操作（`set_global` /
`set_group`）**没有权限门**。部署方必须靠工具可见性（内核侧的工具白名单）
来控制，插件自己做不到。

# 状态

partial —— 状态存储、功能名推导与匹配、中文别名、全局/按群两级检查、
钩子网关、工具全部可用；缺「按插件粒度强制拦截」「群标识」「权限校验」。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

import plugin_api
from plugin_api import Blocked, Continue, hook, plugin, tool

PLUGIN_ID = "feature-toggle"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: 状态文件名。
STATE_FILE = "state.json"

#: 群标识在钩子 payload 里的键名。宿主加上时用它，没有就按纯全局处理。
GROUP_KEYS: tuple[str, ...] = ("group_id", "group", "chat_id", "session_id")

#: 默认的「整轮网关」功能名。它被禁用 = 这一轮 AI 不跑。
DEFAULT_GATE_FEATURE = "llm"

#: 功能名 -> 中文展示名。**原样保留**原插件的表 —— 它是纯字典，与 AstrBot 无关，
#: 留着让从 AstrBot 迁移过来的键值仍然可读。新增功能往这里加即可。
FEATURE_ALIASES: dict[str, str] = {
    # ---- 未拆分聚合插件的子模块 ----
    "astrbot_plugin_entertainment/pokepro": "戳一戳",
    "astrbot_plugin_entertainment/tattle": "告状机",
    "astrbot_plugin_entertainment/wifepicker": "今日老婆",
    "astrbot_plugin_entertainment/zanwo": "QQ点赞",
    "astrbot_plugin_entertainment/promise_keeper": "言而有信",
    "astrbot_plugin_group_admin/broadcast": "广播",
    "astrbot_plugin_group_admin/group_llm_guard": "LLM审查",
    "astrbot_plugin_group_admin/user_terms": "用户条约",
    "astrbot_plugin_group_admin/relationship": "好友关系",
    "astrbot_plugin_group_admin/group_aip_review": "AI审帖",
    "astrbot_plugin_msg_enhance/customized_reply_prompt": "自定义回复",
    "astrbot_plugin_msg_enhance/deepseek_switch": "模型切换",
    "astrbot_plugin_msg_enhance/emoji_like": "贴表情",
    "astrbot_plugin_msg_enhance/llm_perception": "LLM感知",
    "astrbot_plugin_msg_enhance/monitor": "群监控",
    "astrbot_plugin_msg_enhance/msg_search": "消息搜索",
    "astrbot_plugin_msg_enhance/payqr": "收款码",
    "astrbot_plugin_msg_enhance/smart_segmentation": "智能分段",
    "astrbot_plugin_msg_enhance/wbank": "词库回复",
    "astrbot_plugin_search/anysearch": "综合搜索",
    "astrbot_plugin_search/music": "音乐搜索",
    "astrbot_plugin_utils/multimodal_router": "多模态路由",
    "astrbot_plugin_utils/qqprofile": "QQ资料",
    "astrbot_plugin_utils/restart": "重启运维",
    "astrbot_plugin_utils/self_iterative": "自我迭代",
    "astrbot_plugin_game_query/azurlane": "碧蓝航线",
    "astrbot_plugin_game_query/galgame": "旮旯",
    "astrbot_plugin_game_query/sky": "光遇",
    "astrbot_plugin_game_query/touhou_kb": "东方知识库",
    # ---- 已拆出的独立插件 ----
    "astrbot_plugin_wakepro": "唤醒增强",
    "astrbot_plugin_proactive_chat": "主动消息",
    "astrbot_plugin_endfield": "终末地",
    "astrbot_plugin_novel": "群体小说",
    "antipromptinjector": "反提示词注入",
    "astrbot_plugin_qqadmin": "QQ群管",
    "astrbot_plugin_quota_hub": "配额中枢",
    "astrbot_plugin_feature_toggle": "功能开关",
    "astrbot_plugin_cross_group": "跨群管理",
    "astrbot_plugin_parser": "万能解析",
    "meme_manager": "表情包管理",
    "astrbot_plugin_qq_group_daily_analysis": "群分析",
    "astrbot_plugin_portrayal": "人物画像",
    "astrbot_plugin_worldbook": "世界书",
    # ---- 其它独立插件 ----
    "astrbot_plugin_disaster_warning": "灾害预警",
    "astrbot_plugin_qzone_ultra": "QQ空间",
    "astrbot_plugin_self_learning": "自主学习",
    "builtin_commands_extension": "内置指令扩展",
}

#: 中文名 -> 功能名（反向表，供 `match_feature` 用）。
_ALIAS_TO_FEATURE: dict[str, str] = {v: k for k, v in FEATURE_ALIASES.items()}


def _log(message: str, enabled: bool) -> None:
    """日志走 stderr —— stdout 是协议流。"""
    if enabled:
        sys.stderr.write(f"[{PLUGIN_ID}] {message}\n")
        sys.stderr.flush()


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
        if lowered in ("1", "true", "on", "yes", "开", "是"):
            return True
        if lowered in ("0", "false", "off", "no", "关", "否"):
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


# ---------------------------------------------------------------------------
# 功能名推导与匹配（原插件逻辑原样保留）
# ---------------------------------------------------------------------------


def display_name(feature: str) -> str:
    """功能展示名：有中文别名返回中文名，否则原样。"""

    return FEATURE_ALIASES.get(feature, feature)


def extract_feature(module_path: str) -> str | None:
    """从 handler 模块路径解析功能名。

    原插件 `extract_feature` 的**逐字保留**：

        data.plugins.<插件>.main              -> <插件>
        data.plugins.<插件>.core.<子模块>[.*] -> <插件>/<子模块>

    在 Jarvis 里没有 handler 模块路径可喂，但保留这个函数有两个用处：
    从 AstrBot 配置迁移过来的键值是这种形态，需要能双向对照；以及单测能锁住
    语义（迁移工具可以直接复用）。
    """

    if not module_path or not module_path.startswith("data.plugins."):
        return None
    parts = module_path.split(".")
    if len(parts) < 3:
        return None
    plugin_name = parts[2]
    core_marker = ".core."
    if core_marker in module_path:
        index = module_path.index(core_marker)
        rest = module_path[index + len(core_marker):]
        sub = rest.split(".")[0]
        if sub:
            return f"{plugin_name}/{sub}"
    return plugin_name


def match_feature(query: str, features: Iterable[str]) -> str | None:
    """把用户输入匹配到功能名。原插件 `match_feature` 的逐字保留。

    四种匹配，按顺序：完全相等 → 中文别名 → 子模块名（唯一）→ 插件名前缀（唯一）。
    「唯一」是硬要求：有歧义时返回 ``None``，让调用方报「未找到」而不是随便挑一个
    —— 原插件也是这么做的，歧义时宁可让用户补全。
    """

    text = (query or "").strip()
    if not text:
        return None
    pool = list(features)
    if text in pool:
        return text
    if text in _ALIAS_TO_FEATURE and _ALIAS_TO_FEATURE[text] in pool:
        return _ALIAS_TO_FEATURE[text]
    candidates = [item for item in pool if item.endswith("/" + text)]
    if len(candidates) == 1:
        return candidates[0]
    candidates = [item for item in pool if item == text or item.startswith(text + "/")]
    if len(candidates) == 1:
        return candidates[0]
    return None


def collect_features(
    plugins_dir: Path | str | None = None,
    *,
    extra: Iterable[str] = (),
) -> list[str]:
    """收集功能清单。

    原插件遍历 `star_handlers_registry` 从模块路径切功能名。Jarvis 没有 handler
    注册表，所以换成「扫插件目录」—— 每个带清单的子目录是一个功能。这比原插件
    更干净（功能名就是目录名，不存在路径切片），代价是**拿不到插件内部的子模块
    粒度**：一个 Python 文件里的多个业务不构成独立功能。

    `extra` 是配置里显式声明的额外功能名（含 `<插件>/<子模块>` 形态），
    用于保留 AstrBot 时代的粒度声明。
    """

    found: list[str] = []
    seen: set[str] = set()

    def add(name: str) -> None:
        text = str(name or "").strip()
        if text and text not in seen:
            seen.add(text)
            found.append(text)

    root = Path(plugins_dir) if plugins_dir is not None else PLUGIN_DIR.parent
    try:
        children = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        children = []
    for child in children:
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        if not ((child / "plugin.toml").is_file() or (child / "plugin.json").is_file()):
            continue
        add(child.name)

    for name in extra or ():
        add(name)
    return sorted(found)


# ---------------------------------------------------------------------------
# 状态存储
# ---------------------------------------------------------------------------


def normalize_names(raw: Any) -> list[str]:
    """把 list 或「逗号/顿号/分号/换行分隔的文本」统一成去重列表。"""

    import re

    if isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
    else:
        items = re.split(r"[\n,，、;；]+", str(raw or ""))
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = item.strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def parse_group_disabled(raw: Any) -> dict[str, list[str]]:
    """解析按群禁用配置。接受两种形态：

    - dict：`{"123456": ["a", "b"]}`
    - 文本/列表：`"123456:a,b"` 一行一组
    """

    out: dict[str, list[str]] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            group = str(key).strip()
            if group:
                out[group] = normalize_names(value)
        return out
    for line in normalize_names(raw):
        group, _, names = line.partition(":")
        group = group.strip()
        if group:
            out[group] = normalize_names(names)
    return out


class FeatureState:
    """功能开关状态。原子写 + 按 mtime 热加载（照 `ignore_user` 的路子）。

    为什么热加载：状态文件是**唯一的自救通道** —— 把管理员自己锁在门外之后，
    直接改 JSON 就能恢复，不用重启宿主。这也是原插件用 `sp` 存储时做不到的
    （`sp` 是进程内对象，外部改不动）。
    """

    def __init__(
        self,
        path: Path | str,
        *,
        global_disabled: Iterable[str] = (),
        group_disabled: Mapping[str, Iterable[str]] | None = None,
        feature_pool: Iterable[str] = (),
    ) -> None:
        self.path = Path(path)
        self._pool = list(feature_pool)
        self._default_global = normalize_names(list(global_disabled))
        self._default_group = {
            str(k): normalize_names(v) for k, v in (group_disabled or {}).items()
        }
        self.global_disabled: list[str] = list(self._default_global)
        self.group_disabled: dict[str, list[str]] = {
            k: list(v) for k, v in self._default_group.items()
        }
        self._sig: Any = object()  # 哨兵：保证首次 refresh 一定执行
        self.load_error = ""
        self.refresh(force=True)

    # -- 磁盘 -------------------------------------------------------------

    def _signature(self):
        try:
            stat = os.stat(self.path)
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def _defaults(self) -> dict[str, Any]:
        return {
            "global_disabled": list(self._default_global),
            "group_disabled": {k: list(v) for k, v in self._default_group.items()},
        }

    def refresh(self, force: bool = False) -> None:
        """按文件指纹热加载。文件未变时零开销返回。"""

        sig = self._signature()
        if not force and sig == self._sig:
            return
        self._sig = sig

        if sig is None:
            # 文件不存在：用配置里的默认值（首次启动的正常情况）。
            self.global_disabled = list(self._default_global)
            self.group_disabled = {k: list(v) for k, v in self._default_group.items()}
            self.load_error = ""
            return

        try:
            # utf-8-sig：容忍记事本写的 BOM，否则手工改动静默失效。
            data = json.loads(self.path.read_bytes().decode("utf-8-sig"))
        except Exception as exc:  # noqa: BLE001 - 解析失败沿用内存状态
            self.load_error = f"{type(exc).__name__}: {exc}"
            return
        if not isinstance(data, dict):
            self.load_error = "state.json 顶层不是对象，已忽略"
            return

        self.load_error = ""
        self.global_disabled = normalize_names(data.get("global_disabled", []))
        self.group_disabled = parse_group_disabled(data.get("group_disabled", {}))

    def save(self) -> bool:
        """原子写：先写临时文件再 replace，避免半截 JSON。"""

        payload = json.dumps(
            {
                "global_disabled": sorted(set(self.global_disabled)),
                "group_disabled": {
                    k: sorted(set(v)) for k, v in self.group_disabled.items() if v
                },
            },
            ensure_ascii=False,
            indent=2,
        )
        tmp = self.path.with_suffix(".json.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(payload.encode("utf-8"))
            os.replace(tmp, self.path)
            self._sig = self._signature()
            return True
        except OSError as exc:
            self.load_error = f"写入失败: {exc}"
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    # -- 查询 -------------------------------------------------------------

    def is_enabled(self, feature: str, group_id: str | None = None) -> bool:
        """群禁用 → 全局禁用，任一命中即禁用（与原插件检查链一致）。"""

        name = str(feature or "").strip()
        if not name:
            return True
        if group_id:
            group = str(group_id).strip()
            if group and name in set(self.group_disabled.get(group, ())):
                return False
        return name not in set(self.global_disabled)

    def set_global(self, feature: str, enable: bool) -> bool:
        name = str(feature or "").strip()
        if not name:
            return False
        current = set(self.global_disabled)
        if enable:
            current.discard(name)
        else:
            current.add(name)
        self.global_disabled = sorted(current)
        return self.save()

    def set_group(self, group_id: str, feature: str, enable: bool) -> bool:
        group = str(group_id or "").strip()
        name = str(feature or "").strip()
        if not group or not name:
            return False
        current = set(self.group_disabled.get(group, ()))
        if enable:
            current.discard(name)
        else:
            current.add(name)
        if current:
            self.group_disabled[group] = sorted(current)
        else:
            self.group_disabled.pop(group, None)
        return self.save()

    def snapshot(self) -> dict[str, Any]:
        return {
            "global_disabled": sorted(set(self.global_disabled)),
            "group_disabled": {k: sorted(set(v)) for k, v in self.group_disabled.items()},
        }


def pick_group_id(payload: Any) -> str:
    """从钩子 payload 里找群标识。

    宿主当前的 payload **不给**群号，所以这个函数经常返回空串 —— 那时按纯全局
    处理。它存在的意义是「上层一旦加上，立刻生效」，不用改插件。
    """

    if not isinstance(payload, Mapping):
        return ""
    for key in GROUP_KEYS:
        value = payload.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="功能开关：按插件/子模块粒度全局或按群启停（partial：无群标识、无法按插件强制拦截、无权限校验）",
    capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
)
class FeatureTogglePlugin:
    """状态存储 + 整轮网关 + 协作式查询入口。"""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        merged = _load_config()
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.config = merged

        self.enabled = _as_bool(merged.get("enabled"), True)
        self.log_decision = _as_bool(merged.get("log_decision"), False)

        extra = normalize_names(merged.get("features"))
        self.features: list[str] = collect_features(PLUGIN_DIR.parent, extra=extra)
        gate = str(merged.get("gate_hook") or "turn_begin").strip().lower()
        self.gate_hook = gate if gate in ("turn_begin", "llm_request", "off") else "turn_begin"
        self.gate_feature = str(merged.get("gate_feature") or DEFAULT_GATE_FEATURE).strip()
        # 网关功能必须出现在清单里：它是本插件唯一能**强制**生效的开关，
        # 不出现在列表里会让用户以为「关不掉 AI」。
        if self.gate_feature and self.gate_feature not in self.features:
            self.features = sorted(set(self.features) | {self.gate_feature})
        self.gate_reply = str(
            merged.get("gate_reply") or "这个功能当前是关闭的。"
        ).strip()

        state_path = Path(str(merged.get("state_path") or "")).expanduser()
        if not str(state_path) or str(state_path) == ".":
            state_path = PLUGIN_DIR / STATE_FILE
        elif not state_path.is_absolute():
            state_path = PLUGIN_DIR / state_path

        self.state = FeatureState(
            state_path,
            global_disabled=normalize_names(merged.get("global_disabled")),
            group_disabled=parse_group_disabled(merged.get("group_disabled")),
            feature_pool=self.features,
        )

        #: 最近若干次决策 + 计数。
        self._blocks = 0
        self._last: list[dict[str, Any]] = []
        self._group_scope_seen = False

    # -- 内部 -------------------------------------------------------------

    def resolve(self, query: str) -> str | None:
        """把用户输入解析成功能名。先按已有清单匹配，再原样接受未知名字。

        为什么接受未知名字：配置里可能提前写好了还没装的功能，或者上层要开关
        一个本插件看不见的插件。原插件在这里会报「未找到」，那样很安全但也很
        碍事；本插件选择「认识就规范化，不认识就照存」（写进状态表本身没有副作用，
        真正的拦截由被控方决定）。

        为什么别名单独兜一次：Jarvis 的功能清单来自插件目录名（`wbank`、
        `reply-dedup`），而别名表里的键是 AstrBot 的反域名形态
        （`astrbot_plugin_entertainment/pokepro`）。直接要求「别名目标必须在清单里」
        会让所有中文别名失效。所以别名表命中就采信 —— 它本来就是权威映射。
        """

        text = (query or "").strip()
        if not text:
            return None
        matched = match_feature(text, self.features)
        if matched:
            return matched
        if text in _ALIAS_TO_FEATURE:
            return _ALIAS_TO_FEATURE[text]
        return text

    def is_enabled(self, feature: str, group_id: str | None = None) -> bool:
        """公开入口 —— 别的插件可以直接调它做协作式检查。"""

        self.state.refresh()
        return self.state.is_enabled(feature, group_id)

    def _decide(self, payload: Any) -> dict[str, Any]:
        """算出这一轮该不该被网关拦下。"""

        group_id = pick_group_id(payload)
        if group_id:
            self._group_scope_seen = True
        enabled = self.state.is_enabled(self.gate_feature, group_id or None)
        return {
            "feature": self.gate_feature,
            "group_id": group_id,
            "enabled": enabled,
            "blocked": not enabled,
        }

    def _block(self, decision: dict[str, Any], phase: str) -> Blocked:
        self._blocks += 1
        self._last.append(dict(decision, phase=phase))
        del self._last[:-20]
        if self.log_decision:
            _log(
                f"拦下（功能 {decision['feature']} 在 "
                f"{decision['group_id'] or '(全局)'} 被禁用，阶段={phase}）",
                True,
            )
        return Blocked(reason=self.gate_reply)

    # -- 钩子 -------------------------------------------------------------

    @hook("on_turn_begin", priority=20)
    async def gate_turn(self, ctx):
        """整轮网关：`gate_feature` 被禁用就不跑这一轮。

        `priority=20`：要让 `cmd-guard`（5）、`reply-dedup` 的轮次标记（10）先跑
        —— 它们更便宜，且指令判定结果会影响这里的日志措辞。但要比
        `cascade-router`（60）与注入类（100）早，省掉它们的工作。
        """
        if not self.enabled or self.gate_hook != "turn_begin":
            return Continue()
        decision = self._decide(ctx.payload)
        if not decision["blocked"]:
            return Continue()
        return self._block(decision, "turn_begin")

    @hook("on_llm_request", priority=20)
    async def gate_request(self, ctx):
        """兜底位置：`gate_hook=llm_request` 时由它拦，否则只做统计不做主拦截。"""
        if not self.enabled or self.gate_hook != "llm_request":
            return Continue()
        decision = self._decide(ctx.payload)
        if not decision["blocked"]:
            return Continue()
        return self._block(decision, "llm_request")

    # -- 工具 -------------------------------------------------------------

    @tool(
        "feature_toggle_list",
        "列出全部可开关功能及各自状态（全局是否启用、可选指定群）。用户问「有哪些功能 / 哪些被关了」时用它。",
        {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "可选，查看某群的生效状态"},
            },
            "required": [],
        },
    )
    async def list_features(self, args):
        group_id = str(args.get("group_id") or "").strip()
        self.state.refresh()
        items = []
        for feature in self.features:
            items.append(
                {
                    "feature": feature,
                    "display_name": display_name(feature),
                    "global_enabled": self.state.is_enabled(feature),
                    "effective_enabled": self.state.is_enabled(feature, group_id or None),
                }
            )
        return {
            "ok": True,
            "count": len(items),
            "group_id": group_id,
            "features": items,
        }

    @tool(
        "feature_toggle_set",
        "启用或禁用一个功能。scope=global 影响所有会话；scope=group 只影响指定群。"
        "用户说「把某功能关掉 / 打开」时用它。",
        {
            "type": "object",
            "properties": {
                "feature": {
                    "type": "string",
                    "description": "功能名、中文别名或插件目录名，例如 llm、wbank、戳一戳",
                },
                "enable": {"type": "boolean", "description": "true 启用，false 禁用"},
                "scope": {
                    "type": "string",
                    "description": "global（默认）或 group",
                },
                "group_id": {"type": "string", "description": "scope=group 时的群号"},
            },
            "required": ["feature", "enable"],
        },
    )
    async def set_feature(self, args):
        raw_feature = str(args.get("feature") or "").strip()
        if not raw_feature:
            return {"ok": False, "error": "feature 不能为空"}
        enable = args.get("enable")
        if not isinstance(enable, bool):
            return {"ok": False, "error": "enable 必须是 true 或 false"}
        scope = str(args.get("scope") or "global").strip().lower()
        if scope not in ("global", "group"):
            return {"ok": False, "error": "scope 只能是 global 或 group"}

        feature = self.resolve(raw_feature)
        if feature is None:
            return {"ok": False, "error": f"未找到功能：{raw_feature}"}

        if scope == "group":
            group_id = str(args.get("group_id") or "").strip()
            if not group_id:
                return {"ok": False, "error": "scope=group 时必须给 group_id"}
            saved = self.state.set_group(group_id, feature, enable)
        else:
            saved = self.state.set_global(feature, enable)

        if not saved:
            return {"ok": False, "error": self.state.load_error or "写入状态失败"}
        return {
            "ok": True,
            "feature": feature,
            "display_name": display_name(feature),
            "enable": enable,
            "scope": scope,
            "group_id": str(args.get("group_id") or "").strip(),
            "state": self.state.snapshot(),
        }

    @tool(
        "feature_toggle_status",
        "查看功能开关插件自身状态：功能清单来源、网关配置、群维度是否可用、累计拦截次数、缺什么能力。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def status(self, args):
        self.state.refresh()
        return {
            "ok": True,
            "enabled": self.enabled,
            "feature_count": len(self.features),
            "features": self.features,
            "gate_hook": self.gate_hook,
            "gate_feature": self.gate_feature,
            "group_scoped": self._group_scope_seen,
            "blocks": self._blocks,
            "last": self._last[-5:],
            "state_path": str(self.state.path),
            "state": self.state.snapshot(),
            "load_error": self.state.load_error,
            "missing": [
                "钩子 payload 不带 group_id/session_id，按群启停只有在宿主补上群标识后才生效",
                "钩子只能拦「整轮 AI」，无法像内核那样按插件跳过个别 handler；"
                "按插件粒度需被控插件调用 feature_enabled() 协作实现",
                "无用户身份，工具写操作没有权限校验（原插件是 require_tier(2)）",
                "无 Web API 注入通道，原插件的 WebUI 面板改为工具",
            ],
        }
