"""管线运行时：请求视图、环境对象、按阶段表执行。

# 三件事

1. ``PipelineRequest`` —— 把 ``HookCall.payload`` 包成一个「阶段看得懂的东西」：
   ``messages``（可就地改）、``stage``、``ident``、``scope``（分桶键）、
   ``user_text``（**在阶段改动之前**抓好的用户原话）。
2. ``PipelineEnv`` —— 阶段之间共享的服务：配置、历史、世界书、会话缓存、
   通配符、时钟、随机源。**显式传进去**而不是让阶段自己去读全局：测试能造隔离
   现场，也就不用为了测一个阶段去 stub 环境变量。
3. ``execute`` —— 按 ``STAGE_SPECS`` 的 order 依次跑，**每个阶段独立 try/except**。

# 失败隔离是两层，不是一层

第一层（照抄原插件）：一个阶段抛异常 → 记 ``error`` → ``continue``，后面的阶段照跑。

第二层（这里多加的）：抛异常的那个阶段**已经改到一半的 messages 会被回滚**。

为什么第二层是必要的：阶段是「往 system 里追加一块」这种多步操作（先拼块、
再追加、再记水位线）。如果拼接成功、追加时炸了，或者追加成功、记水位线时炸了，
不回滚就会留下**半块注入** —— 比如一个只有 ``--- BEGIN GROUP CONTEXT ---``
没有 ``--- END GROUP CONTEXT ---`` 的残缺块。对模型来说这是坏格式，
对 ``prompt_compress`` 来说这是「找不到结束标记 → 整个压缩阶段静默失效」，
而日志上只看到「group_context 出错了」。回滚把这类连锁故障堵在源头。

回滚是**浅拷贝 messages 列表 + 逐条 dict 拷贝**：消息的 value 全是 str，
不需要深拷贝，而深拷贝在大 history 上会被每阶段一次的开销拖慢。

# 顺序从哪里来

``StageSpec.order`` 是唯一定义。原插件里这个顺序是「隐式且脆弱」的 priority 表
（``prompt_compress`` 是 -1000、``group_context`` 是 -200…），新增插件一旦忘了看
priority 表就会插错位置。这里 ``order`` 越大越靠后，压缩固定在 900，是结构约束。
"""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, MutableMapping, Sequence

from history import HistoryStore
from stages import (
    STAGE_BY_KEY,
    STAGE_SPECS,
    StageRegistry,
    StageResult,
    StageSpec,
    StageState,
    Scope,
    normalize_messages,
    resolve_scope,
    resolve_stage_overrides,
    user_text_of,
)


def snapshot(messages: Sequence[Any]) -> list[Any]:
    """可回滚的快照。dict 逐条拷，其它原样（不做深拷贝，见模块 docstring）。"""
    out: list[Any] = []
    for message in messages:
        out.append(dict(message) if isinstance(message, dict) else message)
    return out


def same_messages(left: Sequence[Any], right: Sequence[Any]) -> bool:
    if len(left) != len(right):
        return False
    for a, b in zip(left, right):
        if a is b:
            continue
        if not isinstance(a, dict) or not isinstance(b, dict):
            if a != b:
                return False
            continue
        if set(a.keys()) != set(b.keys()):
            return False
        for key in a:
            if a[key] != b[key]:
                return False
    return True


@dataclass
class PipelineRequest:
    """一个 LLM 请求的视图。阶段就地改 ``messages``。"""

    messages: list[Any]
    stage: str
    ident: dict[str, Any]
    scope: Scope
    user_text: str
    #: 阶段之间传递的旁路信息（不进行为）。目前只有 ``sender_name`` 之类。
    scratch: dict[str, Any] = field(default_factory=dict)
    now: float = 0.0

    # -- 身份便捷读法（缺就是空字符串，不编）-----------------------------
    @property
    def sender_id(self) -> str:
        return self.scope.sender_id

    @property
    def group_id(self) -> str:
        return self.scope.group_id

    @property
    def session_id(self) -> str:
        return self.scope.session_id

    @property
    def platform(self) -> str:
        return self.scope.platform

    def flag(self, name: str, default: bool = False) -> bool:
        value = self.scratch.get(name)
        return default if value is None else bool(value)


@dataclass
class PipelineEnv:
    """阶段共享的服务与配置。

    ``config`` 是**合成后**的扁平 dict（缺省值 ← ``plugin.toml`` ← 环境变量），
    由 ``plugin_config.load_config`` 产出。阶段只读它，不自己去碰文件。
    """

    config: dict[str, Any] = field(default_factory=dict)
    history: HistoryStore | None = None
    #: 世界书 / 会话缓存由 ``main.py`` 装配好塞进来；没装就是 None（世界书阶段会跳过）。
    lorebook: Any = None
    sessions: Any = None
    wildcards: Any = None
    clock: Callable[[], float] = time.time
    rng: Callable[[], float] = lambda: 0.5  # noqa: E731 - 确定性缺省，测试友好
    log: Callable[[str], None] = lambda _m: None

    def get(self, key: str, default: Any = None) -> Any:
        return self.config.get(key, default)

    def as_bool(self, key: str, default: bool = False) -> bool:
        value = self.config.get(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "on", "yes", "是", "开")
        if isinstance(value, (int, float)):
            return bool(value)
        return default

    def as_int(self, key: str, default: int = 0) -> int:
        value = self.config.get(key, default)
        if isinstance(value, bool):
            return default
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def as_str(self, key: str, default: str = "") -> str:
        value = self.config.get(key, default)
        return default if value is None else str(value)


@dataclass
class PipelineOutcome:
    """一次 ``execute`` 的结果。"""

    messages: list[Any]
    changed: bool
    states: list[StageState]
    scope: Scope
    stage: str

    def skipped(self) -> dict[str, str]:
        return {s.key: s.skipped for s in self.states if s.skipped}

    def errors(self) -> dict[str, str]:
        return {s.key: s.error for s in self.states if s.error}

    def ran_keys(self) -> list[str]:
        return [s.key for s in self.states if s.ran]

    def as_payload(self) -> dict[str, Any]:
        return {"messages": self.messages}


def _stage_can_run(spec: StageSpec, stage: str) -> str:
    """返回空字符串表示能跑，否则返回跳过原因。"""
    if spec.placeholder:
        return "本批不实现（占位阶段）"
    if not spec.accepts(stage):
        accepted = ", ".join(spec.stages) or "（无）"
        return f"本阶段只在这些请求阶段跑：{accepted}"
    return ""


def execute(
    env: PipelineEnv,
    registry: StageRegistry,
    payload: Mapping[str, Any] | None,
    *,
    overrides: Mapping[str, bool] | None = None,
) -> PipelineOutcome:
    """按阶段表跑一遍。返回结论 + 每阶段状态。

    ``payload`` 是 ``on_llm_request`` 的原始 payload；``messages`` 缺失或空数组时
    直接原样返回（协议的两条防御性规则：没有 messages = 没改；空数组 = 忽略这次改写）。
    """
    body: Mapping[str, Any] = payload if isinstance(payload, Mapping) else {}
    stage_name = str(body.get("stage") or "").strip().lower()
    messages = normalize_messages(body.get("messages"))
    ident_raw = body.get("ident")
    ident: dict[str, Any] = dict(ident_raw) if isinstance(ident_raw, Mapping) else {}
    scope = resolve_scope(ident)

    request = PipelineRequest(
        messages=messages,
        stage=stage_name,
        ident=ident,
        scope=scope,
        user_text=user_text_of(messages),
        now=float(env.clock()),
    )

    enabled_map = dict(overrides) if overrides is not None else resolve_stage_overrides(env.config)
    states: list[StageState] = []

    if not messages:
        for spec in sorted(STAGE_SPECS, key=lambda s: s.order):
            states.append(StageState(key=spec.key, skipped="payload 里没有 messages 或为空"))
        return PipelineOutcome(
            messages=messages, changed=False, states=states, scope=scope, stage=stage_name
        )

    before = snapshot(messages)

    for spec in sorted(STAGE_SPECS, key=lambda s: s.order):
        state = StageState(key=spec.key)

        if not enabled_map.get(spec.key, spec.enabled_default):
            state.skipped = "阶段开关关闭"
            states.append(state)
            continue

        reason = _stage_can_run(spec, stage_name)
        if reason:
            state.skipped = reason
            states.append(state)
            continue

        impl = registry.get(spec.key)
        if impl is None:
            state.skipped = "阶段实现未注册"
            states.append(state)
            continue

        missing = ""
        try:
            missing = str(impl.missing() or "")
        except Exception as exc:  # noqa: BLE001 - missing() 自己坏了也算不可用
            missing = f"可用性检查失败: {type(exc).__name__}: {exc}"
        if missing:
            state.skipped = missing
            states.append(state)
            continue

        rollback = snapshot(messages)
        started = time.perf_counter()
        try:
            result = impl.apply(request, env)
        except Exception as exc:  # noqa: BLE001 - 单阶段失败不拖垮整条管线
            messages[:] = rollback
            state.error = f"{type(exc).__name__}: {exc}"
            state.elapsed_ms = (time.perf_counter() - started) * 1000
            env.log(f"阶段 {spec.key} 执行失败，已回滚该阶段的改动：{state.error}")
            states.append(state)
            continue

        state.elapsed_ms = (time.perf_counter() - started) * 1000
        if not isinstance(result, StageResult):
            # 阶段返回了别的东西：当失败处理并回滚，不要让它污染请求。
            messages[:] = rollback
            state.error = f"阶段返回了 {type(result).__name__}，期望 StageResult"
            states.append(state)
            continue

        if result.skipped:
            messages[:] = rollback
            state.skipped = result.skipped
            state.detail = result.detail
            states.append(state)
            continue

        state.ran = True
        state.detail = result.detail
        state.injected_chars = int(result.injected_chars or 0)
        states.append(state)

    changed = not same_messages(before, messages)
    return PipelineOutcome(
        messages=messages, changed=changed, states=states, scope=scope, stage=stage_name
    )


# ---------------------------------------------------------------------------
# 状态面板（工具用）
# ---------------------------------------------------------------------------


def describe_stages(
    env: PipelineEnv,
    registry: StageRegistry,
    overrides: Mapping[str, bool],
) -> list[dict[str, Any]]:
    """给 ``pipeline_status`` 工具用的阶段表快照。字段名与原插件面板对齐。"""
    rows: list[dict[str, Any]] = []
    for spec in sorted(STAGE_SPECS, key=lambda s: s.order):
        impl = registry.get(spec.key)
        missing = ""
        if impl is not None:
            try:
                missing = str(impl.missing() or "")
            except Exception as exc:  # noqa: BLE001
                missing = f"可用性检查失败: {exc}"
        rows.append(
            {
                "key": spec.key,
                "label": spec.label,
                "order": spec.order,
                "description": spec.description,
                "source_plugin": spec.source_plugin,
                "enabled": bool(overrides.get(spec.key, spec.enabled_default)),
                "placeholder": bool(spec.placeholder),
                "registered": impl is not None,
                "available": bool(impl is not None and not missing),
                "unavailable_reason": missing,
                "stages": list(spec.stages),
            }
        )
    return rows
