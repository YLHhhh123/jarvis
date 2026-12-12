"""上下文注入管线 —— 编排器（移植自 ``astrbot_plugin_context_pipeline``）。

# 原插件解决什么问题

原先有 7 个插件各自注册 ``on_llm_request``，靠 ``priority`` 大小排队：

    prompt_compress                priority=-1000  （必须最后跑，做压缩）
    group_context                  priority=-200
    cross_group_memory             priority=-150
    customized_active_reply_prompt priority=-100
    worldbook                       默认（0）
    LLMPerception                   默认（0）
    self_learning                   默认（0）

这套排序是**隐式且脆弱**的：新增插件一旦忘了看 priority 表就会插错位置，而
「``prompt_compress`` 必须最后跑」这个约束没有任何机制保障 —— 忘了就会拿压缩前的
文本去覆盖压缩后的文本，症状是「压缩插件装了但 token 没降」。

原插件的做法：把这套顺序变成**显式阶段表**，由一个钩子按序驱动。它的 ``stages.py``
里 ``source_plugin=`` 点名了被委托方（``astrbot_plugin_group_context`` 等六个）。

# 这里为什么不再「委托」

原插件用弱引用持有那 6 个插件的实例、逐个调它们的 ``on_llm_request`` —— 因为
AstrBot 里那些插件是独立加载的 star，业务代码留在原处。Jarvis 里没有这个前提：
``DECISIONS.md`` 簇一判的是 **MERGE**，那 6 个插件**不单独注册成插件**，所以
「委托」这个动作没有对象。阶段就是本进程里的类，直接调用。

好处不只是少一层间接：写注入块（``group_context``）与压注入块（``prompt_compress``）
现在用**同一份块标记常量**（``stages.py`` 的 ``GC_START_MARK`` 等）。原插件靠
「与被合并的插件保持完全一致，不要随意改动」这句注释维持这个不变量，改了没有
任何东西会报错 —— 现在它是 import 引用，改一处两边一起变。

# 钩子布局

| 钩子 | priority | 干什么 |
|---|---|---|
| ``on_turn_begin`` | 1 | 记下这轮的用户原话（``on_turn_end`` 的 payload 里没有它） |
| ``on_llm_request`` | 1 | **编排器本体**：按阶段表跑一遍 |
| ``on_turn_end`` | 100 | 把「用户原话 + 最终回复」写进 HistoryStore |

``on_llm_request`` 用 priority=1（现有插件里最小的一档，与 ``ignore-user`` 并列）：
注入必须发生在「读这些注入内容的人」之前。并列时的先后由注册顺序决定，而
``ignore-user`` 命中时是 ``Blocked``（短路，本钩子的改写被丢弃）—— 那种情况下
顺序不影响结果。

# 阶段开关怎么存

``plugin.toml`` 的 ``[config]``，两种写法都认（原插件的两代配置同时在线）::

    [config]
    stage_group_context = true

    [config.stages]
    cross_group_memory = false

平铺优先于嵌套，都没写就用 ``StageSpec.enabled_default``。
宿主不给插件注入配置（``loader`` 用 ``record.cls()`` 无参实例化），所以配置是插件
自己读清单 + 环境变量覆盖，见 ``_shared/plugin_config.py``。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

# ---------------------------------------------------------------------------
# 兄弟模块装配
# ---------------------------------------------------------------------------
#
# 宿主的 loader 只在 import 期间把插件目录加进 sys.path，退出就删。所以兄弟模块
# 必须在**模块级**立刻导入完 —— 钩子被调用时 sys.path 里已经没有这个目录了。
#
# 名字全是通用词（stages / history / compress / runtime / worldbook），而
# `unittest discover -s plugins` 会把全部插件放进同一个进程。所以这里做一次
# **白名单校验**：短名已经在 sys.modules 里、但指向别的文件时，改用唯一模块名加载，
# 不覆盖别人、也不静默用错的那个。

_PLUGIN_DIR = Path(__file__).resolve().parent
_SHARED_DIR = _PLUGIN_DIR.parent / "_shared"

for _path in (str(_PLUGIN_DIR), str(_SHARED_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import importlib.util as _importlib_util  # noqa: E402

_SIBLINGS = ("stages", "history", "worldbook", "compress", "runtime", "stage_impl")

#: 短名被别的文件占用过的记录（正常路径下应为空）。
_SHORT_NAME_CONFLICTS: list[str] = []


def _load_sibling(name: str) -> Any:
    """按文件路径加载同目录兄弟模块。

    正常路径下短名没人占，直接加载到短名下 —— 兄弟模块之间那些
    ``from stages import ...`` 才能像普通包一样解析。

    万一短名已被**别的文件**占了（`unittest discover -s plugins` 把全部插件放进
    同一个 ``sys.modules``，而 ``stages`` / ``history`` / ``compress`` 都是通用词），
    这里做的是：摘掉那个短名 → 加载我们的 → 记一条冲突。**代价要说清**：那个被摘掉
    的模块对象还在内存里、引用它的代码照旧能用，但它之后若再 ``import stages``
    会拿到我们的版本。这是「两个不同插件用同一个模块短名」这件事本身无解的部分；
    记进 ``_SHORT_NAME_CONFLICTS`` 并在 ``pipeline_status`` 里报出来，让冲突可见，
    而不是静默偷换。当前仓库里没有这种冲突（`plugins/` 下只有 ``promise-keeper``
    用了兄弟模块，名字是 ``timeparse``）。
    """
    existing = sys.modules.get(name)
    if existing is not None:
        existing_file = getattr(existing, "__file__", None)
        if existing_file and Path(existing_file).resolve() == (_PLUGIN_DIR / f"{name}.py").resolve():
            return existing
        _SHORT_NAME_CONFLICTS.append(f"{name}（原属 {existing_file}）")
        del sys.modules[name]

    entry = _PLUGIN_DIR / f"{name}.py"
    if not entry.is_file():
        raise ImportError(f"缺少兄弟模块: {entry}")
    spec = _importlib_util.spec_from_file_location(name, entry)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法为 {entry} 建立 import 规格")
    module = _importlib_util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        if existing is not None:
            sys.modules[name] = existing
        raise
    return module


for _name in _SIBLINGS:
    _load_sibling(_name)

#: 兄弟模块句柄。**测试必须用这几个对象**，不要自己 ``import stages``：
#: 再 import 一次会拿到另一个模块对象，``StageResult`` 的类身份就对不上，
#: ``runtime.execute`` 里的 ``isinstance`` 会静默判假。
SIBLING_MODULES: dict[str, Any] = {_n: sys.modules[_n] for _n in _SIBLINGS}
stages_mod = SIBLING_MODULES["stages"]
history_mod = SIBLING_MODULES["history"]
worldbook_mod = SIBLING_MODULES["worldbook"]
compress_mod = SIBLING_MODULES["compress"]
runtime_mod = SIBLING_MODULES["runtime"]
stage_impl_mod = SIBLING_MODULES["stage_impl"]

import plugin_api  # noqa: E402
import plugin_config  # noqa: E402
from plugin_api import Continue, Modified, hook, plugin, tool  # noqa: E402

import compress as plc  # noqa: E402
import stage_impl  # noqa: E402
from history import HistoryStore  # noqa: E402
from runtime import (  # noqa: E402
    PipelineEnv,
    PipelineRequest,
    describe_stages,
    execute,
    snapshot,
)
from stages import (  # noqa: E402
    IMPLEMENTED_KEYS,
    STAGE_BY_KEY,
    STAGE_SPECS,
    StageRegistry,
    resolve_scope,
    resolve_stage_overrides,
    stage_config_key,
    user_text_of,
)
from worldbook import Lorebook, SessionCache, dump_lorebook  # noqa: E402

PLUGIN_ID = "context-pipeline"
VERSION = "1.0.0"

#: 钩子优先级。注入要抢在「读注入内容」的插件之前。
PRIORITY_PIPELINE = 1
PRIORITY_TURN_END = 100

#: 全部可配置项与缺省值。``plugin_config.load_config`` 按这里的类型强转。
DEFAULTS: dict[str, Any] = {
    # -- 总开关 --
    "enabled": True,
    "log_enabled": False,
    # -- 各阶段开关（平铺；也认 [config.stages] 嵌套）--
    "stage_group_context": True,
    "stage_cross_group_memory": True,
    "stage_self_learning": False,
    "stage_worldbook": True,
    "stage_llm_perception": True,
    "stage_active_reply_prompt": True,
    "stage_prompt_compress": True,
    # -- 历史 --
    "history_enabled": True,
    "history_per_key_limit": 300,
    "history_max_keys": 400,
    "history_path": "",  # 空 = <插件目录>/var/history
    # -- group_context --
    "gc_enabled": True,
    "gc_inject_count": 20,
    "gc_include_assistant": False,
    "gc_skip_if_builtin": True,
    "gc_note_degraded": True,
    # -- cross_group_memory --
    "cgm_enabled": True,
    "cgm_user_inject_count": 10,
    "cgm_pair_inject_count": 6,
    "cgm_group_inject_count": 8,
    "cgm_max_total_inject": 30,
    "cgm_pair_window_seconds": 300,
    "cgm_note_degraded": True,
    # -- worldbook --
    "wb_enabled": True,
    "wb_max_inject_count": 5,
    "wb_allow_same_priority": False,
    "wb_path": "",  # 空 = <插件目录>/var/worldbook.json
    # -- llm_perception --
    "perception_enabled": True,
    "perception_holiday": True,
    "perception_festival": True,
    "perception_solar_term": True,
    "perception_platform": True,
    "perception_note_degraded": False,
    # -- active_reply_prompt --
    "ap_enabled": True,
    "active_reply_prompt": "",
    "ap_force": False,
    # -- prompt_compress --
    "compress_enabled": True,
    "compress_gc_max_lines": 10,
    "compress_gc_max_chars": 1500,
    "compress_cgm_max_lines": 8,
    "compress_cgm_max_chars": 1200,
    "compress_sp_max_chars": 8000,
}


def _log(message: str, enabled: bool) -> None:
    """日志走 stderr —— stdout 是协议流。"""
    if enabled:
        sys.stderr.write(f"[{PLUGIN_ID}] {message}\n")
        sys.stderr.flush()


def state_root() -> Path:
    """插件的私有数据目录。"""
    return _PLUGIN_DIR / "var"


def load_settings(overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """合成配置：``DEFAULTS`` ← ``plugin.toml [config]`` ← 环境变量 ← overrides。

    ``[config.stages]`` 嵌套段会被摊平成 ``stage_<key>`` —— 阶段开关只认平铺键，
    摊平这一步必须有，否则嵌套写法会被静默忽略（原插件的两代配置同时在线，
    只认一种等于让老部署的开关全部失灵）。
    """
    settings = plugin_config.load_config(
        PLUGIN_ID,
        DEFAULTS,
        manifest_path=_PLUGIN_DIR / "plugin.toml",
        overrides=overrides,
    )
    nested = plugin_config.read_config_table(_PLUGIN_DIR / "plugin.toml").get("stages")
    if isinstance(nested, Mapping):
        for key, value in nested.items():
            flat = stage_config_key(str(key))
            # 平铺键显式写过就不被嵌套覆盖（平铺优先，与原插件一致）。
            if flat not in settings or settings[flat] == DEFAULTS.get(flat):
                settings[flat] = value
    return settings


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description=(
        "上下文注入管线：按显式阶段表驱动群语境/跨群记忆/世界书/时间感知/主动回复提示词/压缩"
    ),
    capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
)
class ContextPipelinePlugin:
    """编排器。持有阶段表、历史、世界书，三个钩子。"""

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        self.config = load_settings(config)
        self.log_enabled = bool(self.config.get("log_enabled", False))
        self.enabled = bool(self.config.get("enabled", True))

        # -- 历史 --
        history_path = Path(str(self.config.get("history_path") or "").strip() or (state_root() / "history"))
        self.history = HistoryStore(
            history_path,
            per_key_limit=int(self.config.get("history_per_key_limit") or 300),
            max_keys=int(self.config.get("history_max_keys") or 400),
            enabled=bool(self.config.get("history_enabled", True)),
        )
        self.history.load()

        # -- 世界书 --
        self.lorebook = Lorebook()
        wb_path = Path(str(self.config.get("wb_path") or "").strip() or (state_root() / "worldbook.json"))
        self._worldbook_path = wb_path
        self.lorebook.load_file(wb_path) if wb_path.is_file() else None
        self.sessions = SessionCache(
            allow_same_priority=bool(self.config.get("wb_allow_same_priority", False))
        )

        self.env = PipelineEnv(
            config=self.config,
            history=self.history,
            lorebook=self.lorebook,
            sessions=self.sessions,
            log=lambda msg: _log(msg, self.log_enabled),
        )
        self.registry = StageRegistry()
        for key, impl in stage_impl.build_default_stages(self.env).items():
            try:
                self.registry.register(impl)
            except ValueError as exc:  # pragma: no cover - 装配错误
                self.registry.mark_error(key, str(exc))
                _log(f"阶段 {key} 注册失败: {exc}", True)

        # -- 运行期状态 --
        #: 每轮的用户原话，key 是 Scope.key（``on_turn_end`` 的 payload 里没有原话）。
        self._pending_text: dict[str, str] = {}
        #: 最近一次 on_llm_request 的结论，工具与状态面板读它。
        self._last_states: list[dict[str, Any]] = []
        self._last_summary: dict[str, Any] = {}
        self._turns = 0
        self._requests = 0

        _log(
            f"已装配 {len(self.registry.keys())} 个阶段（占位 "
            f"{len(STAGE_SPECS) - len(IMPLEMENTED_KEYS)} 个），"
            f"历史 {history_path}",
            self.log_enabled,
        )

    # ==================================================================
    # 钩子
    # ==================================================================

    @hook("on_turn_begin", priority=PRIORITY_PIPELINE)
    async def remember_turn_text(self, ctx):
        """记下这轮的用户原话。

        ``on_turn_end`` 的 payload 只有 ``reply`` / ``executed`` / ``task_id`` /
        ``spoken`` / ``ident``，**没有**用户原话。所以历史里的 user 侧只能在这里
        或 ``on_llm_request`` 抓 —— 前者拿得更早（拦下的轮次也能拿到）。
        """
        if not self.enabled:
            return Continue()
        payload = ctx.payload if isinstance(ctx.payload, Mapping) else {}
        ident = payload.get("ident")
        scope = resolve_scope(ident if isinstance(ident, Mapping) else None)
        text = payload.get("user_text")
        if scope.usable and isinstance(text, str) and text.strip():
            self._pending_text[scope.key] = text.strip()
        return Continue()

    @hook("on_llm_request", priority=PRIORITY_PIPELINE)
    async def run_pipeline(self, ctx):
        """编排器本体：按阶段表依次跑，返回 ``Modified`` 或 ``Continue``。"""
        if not self.enabled:
            return Continue()
        payload = ctx.payload if isinstance(ctx.payload, Mapping) else {}
        self._requests += 1

        overrides = resolve_stage_overrides(self.config)

        # 顺手记下本轮原话：某些入口可能没走 on_turn_begin（比如已经过一轮的历史回放）。
        messages = payload.get("messages")
        if isinstance(messages, list):
            ident = payload.get("ident")
            scope = resolve_scope(ident if isinstance(ident, Mapping) else None)
            text = user_text_of(messages)
            if scope.usable and text.strip() and scope.key not in self._pending_text:
                self._pending_text[scope.key] = text.strip()

        outcome = execute(self.env, self.registry, payload, overrides=overrides)
        self._last_states = [s.to_dict() for s in outcome.states]
        self._last_summary = {
            "stage": outcome.stage,
            "scope": outcome.scope.as_dict(),
            "changed": outcome.changed,
            "ran": outcome.ran_keys(),
            "skipped": outcome.skipped(),
            "errors": outcome.errors(),
            "stages": [s.to_dict() for s in outcome.states],
        }

        errors = outcome.errors()
        if errors:
            _log(f"阶段出错（已隔离）: {errors}", True)
        _log(
            f"[{outcome.stage or '?'}] {outcome.scope.kind} 桶={outcome.scope.key!r} "
            f"跑={outcome.ran_keys()} 改={outcome.changed}",
            self.log_enabled,
        )

        if not outcome.changed:
            return Continue()
        # 回整个 messages（不是增量 patch）：决策部整份替换。
        return Modified(payload={**dict(payload), "messages": outcome.messages})

    @hook("on_turn_end", priority=PRIORITY_TURN_END)
    async def record_history(self, ctx):
        """写历史。返回值被忽略（这个时机是纯旁路）。"""
        if not self.enabled or not self.config.get("history_enabled", True):
            return Continue()
        payload = ctx.payload if isinstance(ctx.payload, Mapping) else {}
        ident = payload.get("ident")
        scope = resolve_scope(ident if isinstance(ident, Mapping) else None)
        if not scope.usable:
            return Continue()

        self._turns += 1
        reply = payload.get("reply")
        reply_text = reply.strip() if isinstance(reply, str) else ""
        spoken = payload.get("spoken")
        user_text = self._pending_text.pop(scope.key, "")

        if user_text:
            self.history.append(
                key=scope.key,
                role="user",
                text=user_text,
                sender_id=scope.sender_id,
                group_id=scope.group_id,
                session_id=scope.session_id,
            )
        # 只有真说出去的回复才进历史：``spoken=False`` 是被静默的一轮，
        # 记进去会让 group_context 注入一堆「AI 说了话但没人看见」的假上下文。
        if reply_text and spoken is not False:
            self.history.append(
                key=scope.key,
                role="assistant",
                text=reply_text,
                group_id=scope.group_id,
                session_id=scope.session_id,
                nick="assistant",
            )
        return Continue()

    # ==================================================================
    # 工具
    # ==================================================================

    @tool(
        "pipeline_status",
        "查看上下文注入管线的阶段表与最近一次执行结果：每阶段的开关、是否已注册、"
        "上次是跑了/跳过（附原因）/出错。排查「某个注入为什么没生效」时先看这个。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def status(self, args):
        overrides = resolve_stage_overrides(self.config)
        return {
            "ok": True,
            "enabled": self.enabled,
            "version": VERSION,
            "requests": self._requests,
            "turns": self._turns,
            "stages": describe_stages(self.env, self.registry, overrides),
            "last": self._last_summary,
            "history": self.history.stats(),
            "worldbook": {"path": str(self._worldbook_path), "exists": self._worldbook_path.is_file()},
            "registry_errors": self.registry.errors(),
            #: 兄弟模块短名被别的文件占用过时非空。正常部署应为空列表。
            "module_conflicts": list(_SHORT_NAME_CONFLICTS),
        }

    @tool(
        "pipeline_simulate",
        "用一条假 payload 跑一遍管线，返回注入结果。不会真的发请求，用来验证某个阶段"
        "在某段上下文里会注入什么、或验证开关/顺序。messages 传入后不会被外部修改。",
        {
            "type": "object",
            "properties": {
                "messages": {
                    "type": "array",
                    "description": "消息数组，形如 [{role, content}]",
                    "items": {"type": "object"},
                },
                "ident": {
                    "type": "object",
                    "description": "身份对象：sender_id / group_id / session_id / platform（键可缺席）",
                },
                "stage": {
                    "type": "string",
                    "description": "请求阶段：decide / summarize / summarize_internal，默认 decide",
                },
            },
            "required": ["messages"],
        },
    )
    async def simulate(self, args):
        messages = args.get("messages")
        if not isinstance(messages, list) or not messages:
            return {"ok": False, "error": "messages 必须是非空数组"}
        ident = args.get("ident")
        payload = {
            "messages": snapshot(messages),
            "stage": str(args.get("stage") or "decide"),
            "ident": dict(ident) if isinstance(ident, Mapping) else {},
        }
        outcome = execute(self.env, self.registry, payload)
        return {
            "ok": True,
            "changed": outcome.changed,
            "stage": outcome.stage,
            "scope": outcome.scope.as_dict(),
            "ran": outcome.ran_keys(),
            "skipped": outcome.skipped(),
            "errors": outcome.errors(),
            "stages": [s.to_dict() for s in outcome.states],
            "messages": outcome.messages,
        }

    @tool(
        "worldbook_status",
        "查看世界书状态：条目数与名称、生效中的条目、会话挂载数、坏正则、定时条目、加载警告。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def worldbook_status(self, args):
        impl = self.registry.get("worldbook")
        data = impl.status() if impl is not None else {"loaded": False}
        return {"ok": True, "path": str(self._worldbook_path), **data}

    @tool(
        "worldbook_add_entry",
        "新增一条世界书条目并落盘。keywords 是这个条目被触发的正则（逗号或换行分隔），"
        "留空则用条目名当触发词。用于把「常用规则 / 人物设定 / 项目背景」写成可复用的注入。",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "条目名，不超过 10 个字符"},
                "content": {"type": "string", "description": "命中时注入的内容"},
                "keywords": {
                    "type": "string",
                    "description": "触发正则，逗号/空格/换行分隔；留空用条目名",
                },
            },
            "required": ["name", "content"],
        },
    )
    async def worldbook_add(self, args):
        name = str(args.get("name") or "").strip()
        content = str(args.get("content") or "").strip()
        keywords_raw = str(args.get("keywords") or "")
        if not name:
            return {"ok": False, "error": "name 不能为空"}
        if not content:
            return {"ok": False, "error": "content 不能为空"}
        keywords = [
            part.strip()
            for part in keywords_raw.replace("，", ",").replace("\n", ",").replace(" ", ",").split(",")
            if part.strip()
        ]
        impl = self.registry.get("worldbook")
        if impl is None:
            return {"ok": False, "error": "世界书阶段未注册"}
        ok, message = impl.add_entry(name=name, content=content, keywords=keywords or None)
        if not ok:
            return {"ok": False, "error": message}
        try:
            dump_lorebook(self._worldbook_path, self.lorebook.entries)
        except OSError as exc:
            return {"ok": False, "error": f"条目已加入内存，但落盘失败: {exc}"}
        return {"ok": True, "message": message, "path": str(self._worldbook_path)}

    @tool(
        "history_tail",
        "查看自攒历史里某个桶的最近记录。key 形如 group:789 / session:qq:1 / user:42，"
        "留空则列出所有桶。用来确认 on_turn_end 到底记下了什么。",
        {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "桶键；留空列出全部桶名"},
                "limit": {"type": "integer", "description": "最多返回多少条，默认 10"},
            },
            "required": [],
        },
    )
    async def history_tail(self, args):
        key = str(args.get("key") or "").strip()
        limit = int(args.get("limit") or 10)
        if not key:
            return {"ok": True, "keys": self.history.keys(), "stats": self.history.stats()}
        records = self.history.recent(key, limit=limit)
        return {
            "ok": True,
            "key": key,
            "count": len(records),
            "records": [r.to_json() for r in records],
        }

    @tool(
        "compress_preview",
        "把一段 system 文本按当前压缩配置试跑一遍，返回压缩后文本与省下的字符/token 估数。"
        "不会改任何请求。用来确认 token 真的降了、以及幂等（连跑两次结果相同）。",
        {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "要试跑的文本"}},
            "required": ["text"],
        },
    )
    async def compress_preview(self, args):
        text = str(args.get("text") or "")
        if not text.strip():
            return {"ok": False, "error": "text 不能为空"}
        compressed, stats = plc.compress_text(
            text,
            gc_max_lines=int(self.config.get("compress_gc_max_lines") or 0),
            gc_max_chars=int(self.config.get("compress_gc_max_chars") or 0),
            cgm_max_lines=int(self.config.get("compress_cgm_max_lines") or 0),
            cgm_max_chars=int(self.config.get("compress_cgm_max_chars") or 0),
            sp_max_chars=int(self.config.get("compress_sp_max_chars") or 0),
        )
        again, stats2 = plc.compress_text(
            compressed,
            gc_max_lines=int(self.config.get("compress_gc_max_lines") or 0),
            gc_max_chars=int(self.config.get("compress_gc_max_chars") or 0),
            cgm_max_lines=int(self.config.get("compress_cgm_max_lines") or 0),
            cgm_max_chars=int(self.config.get("compress_cgm_max_chars") or 0),
            sp_max_chars=int(self.config.get("compress_sp_max_chars") or 0),
        )
        return {
            "ok": True,
            "result": compressed,
            "stats": stats,
            "saved_chars": stats["chars_before"] - stats["chars_after"],
            "saved_tokens": stats["tokens_before"] - stats["tokens_after"],
            "idempotent": again == compressed,
            "second_pass_chars": stats2["chars_after"],
        }
