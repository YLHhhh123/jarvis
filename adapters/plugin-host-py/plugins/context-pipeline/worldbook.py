"""世界书引擎（移植自 ``astrbot_plugin_worldbook`` 的核心四块）。

原插件 1826 行，由 ``entry.py`` / ``lorebook.py`` / ``session.py`` / ``template.py`` /
``wildcard.py`` / ``scheduler.py`` / ``lorefile.py`` / ``editor.py`` / ``share.py`` /
``config.py`` 组成。其中：

| 原模块 | 这里 | 说明 |
|---|---|---|
| ``template.py`` | ``Template`` | 逐字搬，默认值表一模一样 |
| ``entry.py`` | ``LoreEntry`` | 判决逻辑逐条搬（5 道 gate） |
| ``session.py`` | ``SessionCache`` | 挂载/合并/同 priority 覆盖 |
| ``wildcard.py`` | ``WildcardResolver`` | ``{user_id}`` / ``{user_name}`` / ``{user}`` / ``{time}`` |
| ``scheduler.py`` | ``cron_matches`` / ``cron_window_open`` | **换成纯函数**，见下 |
| ``lorefile.py`` | ``load_lorebook`` / ``dump_lorebook`` | YAML 依赖去掉，只吃 JSON |
| ``editor.py`` / ``share.py`` | 工具接口 | 命令 → 工具 |
| ``config.py`` | 不需要 | 配置来自 ``plugin.toml`` 的 ``[config]`` |

# 为什么 cron 换成纯函数

原插件用 ``apscheduler``（第三方）。零依赖要求下不能引。更关键的是：它用
APScheduler 只为了**做一件事** —— 到点把 ``entry._cron_fired_at`` 置成当前时间，
而 ``in_cron_window`` 只是判 ``now <= fired_at + duration``。也就是说：

> 「cron 窗口是否打开」 = 「``now - duration`` 到 ``now`` 这段时间里，cron 表达式
> 有没有命中过某一分钟」。

这在纯函数里可以**直接算出来**，不需要调度器、不需要常驻任务、重启也不丢窗口。
副作用是：原来「必须常驻进程」这个前提没了 —— 这对无状态宿主是纯收益。

# 为什么去掉了 YAML

``lorefile.py`` 用 ``yaml``（第三方）。世界书文件改成 JSON：``load_lorebook`` 认
``.json``，同时兼容「顶层是 list」与「``{"entries": [...]}``」两种形状（原实现
两种都认）。原插件的 ``default_lorebook.yaml`` 有 765 行示例条目 —— 那是**内容**
不是代码，本插件不打包它；README 写明「要示例条目就把原 yaml 转成 JSON 放进来」。
"""

from __future__ import annotations

import copy
import json
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, MutableMapping, Sequence

# ---------------------------------------------------------------------------
# Template（逐字对应原 template.py）
# ---------------------------------------------------------------------------


class Template(str, Enum):
    DEFAULT = "default"
    COMMON = "common"
    RESIDENT = "resident"
    CHANCE = "chance"
    SCHEDULE = "schedule"
    USER = "user"
    GROUP = "group"

    @classmethod
    def values(cls) -> set[str]:
        return {e.value for e in cls}

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> "Template":
        raw = data.get("template") or data.get("__template_key") or cls.DEFAULT.value
        try:
            return cls(str(raw))
        except ValueError as exc:
            raise ValueError(
                f"未知的模板类型 template={raw}，可选值: {', '.join(sorted(cls.values()))}"
            ) from exc

    def defaults(self) -> dict[str, Any]:
        base: dict[str, Any] = {
            "priority": 50,
            "keywords": [],
            "cron": "",
            "duration": 180,
            "times": 5,
            "probability": 1,
        }
        overrides: dict["Template", dict[str, Any]] = {
            Template.DEFAULT: {},
            Template.COMMON: {},
            Template.RESIDENT: {"priority": 10, "keywords": [".*"], "duration": 0, "times": 0},
            Template.CHANCE: {"priority": 30, "keywords": [".*"], "times": 1, "probability": 0.05},
            Template.SCHEDULE: {"priority": 80, "cron": "0 0 * * *", "duration": 86400, "times": 1},
            Template.GROUP: {"priority": 120, "keywords": [".*"], "duration": 0, "times": 0},
            Template.USER: {"priority": 150, "keywords": [".*"], "duration": 0, "times": 0},
        }
        result = dict(base)
        result.update(overrides.get(self, {}))
        return result


# ---------------------------------------------------------------------------
# 5 段 cron（零依赖）
# ---------------------------------------------------------------------------

_CRON_RANGES: tuple[tuple[int, int], ...] = (
    (0, 59),  # minute
    (0, 23),  # hour
    (1, 31),  # day
    (1, 12),  # month
    (0, 7),   # weekday（0 与 7 都是周日，和 crontab 一致）
)

_DOW_NAMES = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}

_FIELD_ALIASES: dict[str, int] = {"*": -1}


class CronError(ValueError):
    """cron 表达式不合法。原插件是打一句 warning 后忽略该条目。"""


def _parse_cron_field(field: str, index: int) -> set[int]:
    """解析一个 cron 字段成允许值集合。

    支持 ``*`` / ``5`` / ``1-5`` / ``*/15`` / ``1-5/2`` / 逗号列表 / 星期名。
    不支持的写法抛 ``CronError`` —— 静默当 ``*`` 会做出「每分钟都触发」的条目，
    那比报错难查得多。
    """
    low, high = _CRON_RANGES[index]
    allowed: set[int] = set()
    for part in str(field).split(","):
        chunk = part.strip()
        if not chunk:
            raise CronError(f"空字段片段: {field!r}")
        base, _, step_text = chunk.partition("/")
        step = 1
        if step_text:
            try:
                step = int(step_text)
            except ValueError as exc:
                raise CronError(f"步长不是整数: {chunk!r}") from exc
            if step <= 0:
                raise CronError(f"步长必须为正: {chunk!r}")
        base = base.strip()
        if base in ("*", "?"):
            start, end = low, high
        elif "-" in base:
            raw_start, raw_end = base.split("-", 1)
            start = _cron_value(raw_start, index)
            end = _cron_value(raw_end, index)
        else:
            start = end = _cron_value(base, index)
        if start > end:
            raise CronError(f"区间起点大于终点: {chunk!r}")
        for value in range(start, end + 1, step):
            allowed.add(_normalize_dow(value, index))
    if not allowed:
        raise CronError(f"字段没有匹配任何值: {field!r}")
    return allowed


def _cron_value(token: str, index: int) -> int:
    text = token.strip().lower()
    if index == 4 and text in _DOW_NAMES:
        return _DOW_NAMES[text]
    try:
        value = int(text)
    except ValueError as exc:
        raise CronError(f"不是数字也不是星期名: {token!r}") from exc
    low, high = _CRON_RANGES[index]
    if not low <= value <= high:
        raise CronError(f"越界: {value} 不在 {low}-{high}")
    return value


def _normalize_dow(value: int, index: int) -> int:
    """crontab 的 7 也是周日。统一成 0。"""
    if index == 4 and value == 7:
        return 0
    return value


def parse_cron(expr: str) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
    """``"0 9 * * 1"`` → 五个允许值集合。非 5 段抛 ``CronError``。

    原插件 ``enabled_cron`` 的判据就是 ``len(cron.split()) == 5``，这里保持一致。
    """
    parts = str(expr or "").split()
    if len(parts) != 5:
        raise CronError(f"cron 必须是 5 段（分 时 日 月 周），收到 {len(parts)} 段: {expr!r}")
    return tuple(_parse_cron_field(part, i) for i, part in enumerate(parts))  # type: ignore[return-value]


def cron_matches(expr: str, moment: datetime) -> bool:
    """这一分钟是否命中 cron。**日/周同时限定时按 crontab 的 OR 语义**。

    标准 crontab：``day`` 与 ``day_of_week`` 都不是 ``*`` 时，命中任一即可。
    原插件把两者都塞给 APScheduler 的 ``CronTrigger``，APScheduler 也是这个语义，
    所以这里照抄，别自作聪明改成 AND。
    """
    minute, hour, day, month, weekday = parse_cron(expr)
    if moment.minute not in minute or moment.hour not in hour or moment.month not in month:
        return False
    dow_ok = ((moment.weekday() + 1) % 7) in weekday  # Python: 周一=0 → crontab: 周日=0
    day_ok = moment.day in day
    day_wild = len(day) == _CRON_RANGES[2][1] - _CRON_RANGES[2][0] + 1
    dow_wild = len(weekday) == 7
    if day_wild and dow_wild:
        return True
    if day_wild:
        return dow_ok
    if dow_wild:
        return day_ok
    return day_ok or dow_ok


def cron_window_open(
    expr: str,
    duration: int,
    now: float,
    *,
    max_lookback_minutes: int = 60 * 24 * 366,
) -> tuple[bool, float]:
    """cron 窗口是否打开，返回 ``(是否打开, 命中时刻)``。

    ``duration <= 0`` 表示**永久窗口**：只要 cron 在「从很久以前到现在」里命中过
    任意一次就算打开。这与原实现一致（``duration <= 0`` 时 ``in_cron_window`` 直接
    返回 True，只要 ``_cron_fired_at`` 非 None）。

    有 duration 时，只在最后 ``duration`` 秒里找 —— 与
    ``now <= fired_at + duration`` 等价。
    """
    if not expr:
        return False, 0.0
    try:
        parse_cron(expr)
    except CronError:
        return False, 0.0

    if duration > 0:
        span_minutes = int(duration // 60) + 1
    else:
        span_minutes = max_lookback_minutes
    span_minutes = max(1, min(span_minutes, max_lookback_minutes))

    # 从最近往过去找，命中即返回（越近越好）。
    for offset in range(span_minutes):
        moment_ts = now - offset * 60
        moment = datetime.fromtimestamp(moment_ts)
        try:
            if cron_matches(expr, moment):
                return True, moment_ts
        except CronError:  # pragma: no cover - 上面已判过
            return False, 0.0
    return False, 0.0


# ---------------------------------------------------------------------------
# LoreEntry（判决逻辑逐条对应原 entry.py）
# ---------------------------------------------------------------------------


@dataclass
class LoreEntry:
    """一个世界书条目。

    字段与 ``LoreEntry.to_dict()`` 对齐；运行期状态（``_activated_at`` /
    ``_inject_count`` / ``_cron_fired_at``）不进 ``to_dict``。
    """

    name: str
    content: str
    enabled: bool = True
    priority: int = 50
    scope: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    probability: float = 1.0
    cron: str = ""
    duration: int = 180
    times: int = 5
    template: str = Template.DEFAULT.value

    # -- 运行期状态（不序列化）--
    _activated_at: float | None = field(default=None, repr=False)
    _inject_count: int = field(default=0, repr=False)
    _cron_fired_at: float | None = field(default=None, repr=False)
    _compiled: list[re.Pattern[str]] = field(default_factory=list, repr=False)
    _bad_patterns: list[str] = field(default_factory=list, repr=False)

    def __post_init__(self) -> None:
        self.scope = [str(s) for s in (self.scope or [])]
        self.keywords = [str(k) for k in (self.keywords or []) if str(k).strip()]
        self._compile_patterns()

    # -- 序列化 ----------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "template": self.template,
            "name": self.name,
            "enabled": self.enabled,
            "priority": self.priority,
            "scope": list(self.scope),
            "keywords": list(self.keywords),
            "probability": self.probability,
            "cron": self.cron,
            "content": self.content,
            "duration": self.duration,
            "times": self.times,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, now: float | None = None) -> "LoreEntry":
        """从配置 dict 造条目。缺的字段用模板默认值补（原 ``_resolve`` 的规则）。"""
        template = Template.from_data(data)
        defaults = template.defaults()

        def pick(key: str, fallback: Any) -> Any:
            if key in data and data[key] is not None:
                return data[key]
            if key in defaults:
                return defaults[key]
            return fallback

        return cls(
            name=str(data.get("name") or "").strip(),
            content=str(data.get("content") or ""),
            enabled=bool(pick("enabled", True)),
            priority=int(pick("priority", 50) or 0),
            scope=[str(s) for s in (pick("scope", []) or [])],
            keywords=[str(k) for k in (pick("keywords", []) or [])],
            probability=float(pick("probability", 1.0)),
            cron=str(pick("cron", "") or ""),
            duration=int(pick("duration", 0) or 0),
            times=int(pick("times", 0) or 0),
            template=template.value,
            _activated_at=(now if data.get("__activated") else None),
        )

    # -- 正则 ------------------------------------------------------------

    def _compile_patterns(self) -> None:
        self._compiled.clear()
        self._bad_patterns.clear()
        for pattern in self.keywords:
            if not str(pattern).strip():
                continue
            try:
                self._compiled.append(re.compile(str(pattern)))
            except re.error:
                # 原实现打 warning 后跳过。这里记下来，让 ``worldbook_status``
                # 工具能报出来 —— 静默丢掉一条坏正则，表现是「这个词怎么不触发」。
                self._bad_patterns.append(str(pattern))

    def match_keywords(self, text: str) -> bool:
        return any(p.search(text) for p in self._compiled)

    # -- 状态 ------------------------------------------------------------

    @property
    def active(self) -> bool:
        if self._activated_at is None:
            return False
        now = time.time()
        if self.duration > 0 and now > self._activated_at + self.duration:
            return False
        if self.times > 0 and self._inject_count >= self.times:
            return False
        return True

    @property
    def remaining_time(self) -> float:
        if self._activated_at is None:
            return 0.0
        if self.duration <= 0:
            return float("inf")
        return max(0.0, self._activated_at + self.duration - time.time())

    @property
    def remaining_times(self) -> float:
        if self._activated_at is None:
            return 0.0
        if self.times <= 0:
            return float("inf")
        return max(0, self.times - self._inject_count)

    @property
    def enabled_keywords(self) -> bool:
        return bool(self._compiled)

    @property
    def enabled_cron(self) -> bool:
        if not self.enabled:
            return False
        return len(str(self.cron).split()) == 5

    def in_cron_window(self, *, now: float | None = None) -> bool:
        """cron 窗口是否打开。

        ``_cron_fired_at`` 由 ``note_cron_window`` 惰性写入（调度器不在时由每次
        请求判定），一旦写入就与原生实现同义。
        """
        if not self.enabled_cron:
            return False
        if self._cron_fired_at is None:
            return False
        if self.duration <= 0:
            return True
        return time.time() <= self._cron_fired_at + self.duration

    def note_cron_window(self, *, now: float | None = None) -> bool:
        """惰性计算并记住 cron 命中时刻。返回窗口是否打开。

        这是替代 ``LoreCronScheduler._on_trigger`` 的那一步：不在后台跑调度器，
        而是在「有人来问」的时候算一次。命中就等价于「调度器刚刚触发过」。
        """
        if not self.enabled_cron:
            return False
        current = float(time.time() if now is None else now)
        if self._cron_fired_at is not None and self.in_cron_window(now=current):
            return True
        hit, moment = cron_window_open(self.cron, self.duration, current)
        if hit:
            self._cron_fired_at = moment
            return True
        return False

    # -- 判决 ------------------------------------------------------------

    def allow_scope(
        self,
        *,
        user_id: str,
        group_id: str,
        session_id: str,
        is_admin: bool,
    ) -> bool:
        if not self.scope:
            return True
        for item in self.scope:
            if item == "admin" and is_admin:
                return True
            if item and item in (user_id, group_id, session_id):
                return True
        return False

    def check_activate(
        self,
        *,
        text: str,
        user_id: str,
        group_id: str,
        session_id: str,
        is_admin: bool,
        now: float | None = None,
        rng: Callable[[], float] = random.random,
    ) -> bool:
        """统一激活判决 —— 五道 gate，与原实现逐条对应。

        1. ``enabled``
        2. ``scope`` 权限门
        3. 激活方式：关键词命中 **或** cron 窗口打开
        4. 概率
        5. cron 资格只消费一次（命中且不是关键词激活时清掉窗口）
        """
        if not self.enabled:
            return False
        if not self.allow_scope(
            user_id=user_id, group_id=group_id, session_id=session_id, is_admin=is_admin
        ):
            return False

        text_hit = bool(text) and self.enabled_keywords and self.match_keywords(text)
        cron_hit = self.note_cron_window(now=now)
        if not text_hit and not cron_hit:
            return False

        probability = self.probability
        if probability < 1.0:
            if probability <= 0.0:
                return False
            if rng() >= probability:
                return False

        if cron_hit and not text_hit:
            self._cron_fired_at = None
        return True

    def allow_consume(
        self,
        *,
        user_id: str,
        group_id: str,
        session_id: str,
        is_admin: bool,
    ) -> bool:
        if not self.enabled:
            return False
        if not self.active:
            return False
        return self.allow_scope(
            user_id=user_id, group_id=group_id, session_id=session_id, is_admin=is_admin
        )

    # -- 生命周期 --------------------------------------------------------

    def enter_session(self, *, now: float | None = None) -> None:
        self._activated_at = float(time.time() if now is None else now)

    def on_consume(self) -> None:
        self._inject_count += 1

    def carry_state_from(self, previous: "LoreEntry") -> None:
        """把会话里同名旧副本的运行期状态接过来。

        # 为什么这里**不**照抄原实现

        原 ``SessionCache.attach`` 每次都 ``copy.deepcopy`` 一份新条目再
        ``enter_session()``：激活时间被重置成「现在」、注入次数被清零。于是
        ``duration`` 永远不到期、``times`` 永远用不完 —— 这两个字段在**连续命中**
        的条目上形同虚设，而它们的本意就是「限时」「限次」。

        改为：同名条目仍在会话里时接续它的激活时间与已注入次数。语义回到配置项的
        字面意思，主流程（不命中不挂载）不变。
        """
        if previous.name != self.name:
            return
        self._activated_at = previous._activated_at
        self._inject_count = previous._inject_count
        self._cron_fired_at = previous._cron_fired_at

    def __deepcopy__(self, memo: dict[int, Any]) -> "LoreEntry":
        clone = LoreEntry(
            name=self.name,
            content=self.content,
            enabled=self.enabled,
            priority=self.priority,
            scope=list(self.scope),
            keywords=list(self.keywords),
            probability=self.probability,
            cron=self.cron,
            duration=self.duration,
            times=self.times,
            template=self.template,
            _activated_at=self._activated_at,
            _inject_count=self._inject_count,
            _cron_fired_at=self._cron_fired_at,
        )
        memo[id(self)] = clone
        return clone


# ---------------------------------------------------------------------------
# SessionCache（逐条对应原 session.py）
# ---------------------------------------------------------------------------


class SessionCache:
    """会话级条目缓存。key 是 ``Scope.key``（群 / 会话 / 用户）。"""

    def __init__(self, *, allow_same_priority: bool = False) -> None:
        self.allow_same_priority = bool(allow_same_priority)
        self._data: dict[str, list[LoreEntry]] = {}

    def get_sorted_active(self, key: str) -> list[LoreEntry]:
        entries = self._data.get(key)
        if not entries:
            return []
        active = [e for e in entries if e.active]
        if not active:
            self._data.pop(key, None)
            return []
        active.sort(key=lambda e: e.priority)
        self._data[key] = active
        return active

    def attach(self, key: str, entries: Sequence[LoreEntry], *, now: float | None = None) -> list[LoreEntry]:
        """挂载条目：同名新覆盖旧；``allow_same_priority=False`` 时同 priority 也覆盖。

        找「上一个副本」时读的是**未过滤的原始列表**，不是
        ``get_sorted_active``：后者会把已经用完 ``times`` 的条目踢掉，而
        「它用完了」这件事恰恰是下一次必须继承的状态。读原始列表才不会让
        ``times`` 变成「每轮重置」。
        """
        raw = list(self._data.get(key) or ())
        previous_by_name = {e.name: e for e in raw}

        new: list[LoreEntry] = []
        for entry in entries:
            clone = copy.deepcopy(entry)
            previous = previous_by_name.get(clone.name)
            if previous is not None:
                clone.carry_state_from(previous)
            else:
                clone.enter_session(now=now)
            new.append(clone)

        merged: dict[str, LoreEntry] = {e.name: e for e in raw}
        merged.update({e.name: e for e in new})

        result = list(merged.values())
        if not self.allow_same_priority:
            by_priority: dict[int, LoreEntry] = {}
            for entry in result:
                by_priority[entry.priority] = entry
            result = list(by_priority.values())

        self._data[key] = result
        return result

    def remove(self, key: str, names: Sequence[str]) -> list[str]:
        entries = self._data.get(key)
        if not entries:
            return []
        wanted = set(names)
        remain = [e for e in entries if e.name not in wanted]
        removed = [e.name for e in entries if e.name in wanted]
        if remain:
            self._data[key] = remain
        else:
            self._data.pop(key, None)
        return removed

    def clear(self, key: str) -> None:
        self._data.pop(key, None)

    def keys(self) -> list[str]:
        return sorted(self._data)


# ---------------------------------------------------------------------------
# 通配符（逐条对应原 wildcard.py）
# ---------------------------------------------------------------------------

_WILDCARD = re.compile(r"\{(\w+)\}")


class WildcardContext:
    """解析时的只读视图。字段名与原 ``ResolveView`` 一致。"""

    __slots__ = ("user_id", "user_name", "entry_name", "now")

    def __init__(
        self,
        *,
        user_id: str = "",
        user_name: str = "",
        entry_name: str = "",
        now: datetime | None = None,
    ) -> None:
        self.user_id = user_id or ""
        self.user_name = user_name or ""
        self.entry_name = entry_name or ""
        self.now = now or datetime.now()

    @property
    def user(self) -> str:
        if self.user_name and self.user_id:
            return f"{self.user_name}({self.user_id})"
        return self.user_name or self.user_id

    @property
    def time(self) -> str:
        return self.now.strftime("%H:%M:%S")


class WildcardResolver:
    """``{user_id}`` / ``{user_name}`` / ``{user}`` / ``{time}``。

    未识别的占位符**原样保留**（``return m.group(0)``）—— 与原实现一致。
    换成空串会让「作者写错了变量名」表现为「内容里莫名少了一块」，很难发现。
    """

    def __init__(self) -> None:
        self._providers: dict[str, Callable[[WildcardContext], Any]] = {
            "user_id": lambda v: v.user_id,
            "user_name": lambda v: v.user_name,
            "user": lambda v: v.user,
            "time": lambda v: v.time,
            "entry_name": lambda v: v.entry_name,
        }

    def render(self, text_value: str, context: WildcardContext) -> str:
        def repl(match: re.Match[str]) -> str:
            key = match.group(1)
            provider = self._providers.get(key)
            if provider is not None:
                try:
                    value = provider(context)
                except Exception:  # noqa: BLE001 - 单个 provider 坏了不该毁掉整段内容
                    return match.group(0)
                return "" if value is None else str(value)
            if hasattr(context, key):
                try:
                    value = getattr(context, key)
                except Exception:  # noqa: BLE001
                    return match.group(0)
                return "" if value is None else str(value)
            return match.group(0)

        return _WILDCARD.sub(repl, str(text_value or ""))


# ---------------------------------------------------------------------------
# Lorebook
# ---------------------------------------------------------------------------


class Lorebook:
    """条目容器。``entry_map`` 按 name 索引，顺序无关（排序在用时做）。"""

    def __init__(self) -> None:
        self.entry_map: dict[str, LoreEntry] = {}
        self.load_warnings: list[str] = []

    # -- 查询 ------------------------------------------------------------

    @property
    def entries(self) -> list[LoreEntry]:
        return list(self.entry_map.values())

    def get_entry(self, name: str) -> LoreEntry | None:
        return self.entry_map.get(str(name))

    def list_enabled_entries(self) -> list[LoreEntry]:
        return [e for e in self.entries if e.enabled]

    def list_sorted(self) -> list[LoreEntry]:
        return sorted(self.entries, key=lambda e: (e.priority, e.name))

    # -- 写入 ------------------------------------------------------------

    def register(self, items: Iterable[Mapping[str, Any]], *, now: float | None = None) -> list[str]:
        """批量注册。缺 name/content 跳过；同名跳过（原 ``skip_same=True``）。"""
        added: list[str] = []
        for item in items:
            if not isinstance(item, Mapping):
                self.load_warnings.append(f"跳过非法条目（不是对象）: {item!r}")
                continue
            name = str(item.get("name") or "").strip()
            content = str(item.get("content") or "")
            if not name or not content:
                if name:
                    self.load_warnings.append(f"条目 {name} 没有 content，已跳过")
                continue
            if name in self.entry_map:
                self.load_warnings.append(f"同名条目已存在，跳过: {name}")
                continue
            try:
                entry = LoreEntry.from_dict(item, now=now)
            except (TypeError, ValueError) as exc:
                self.load_warnings.append(f"条目 {name} 字段不合法，已跳过: {exc}")
                continue
            if not entry.enabled_cron and entry.cron:
                self.load_warnings.append(f"条目 {name} 的 cron 不是 5 段，定时触发不会生效")
            self.entry_map[name] = entry
            added.append(name)
        return added

    def next_priority(self, base: int = 0) -> int:
        used = {e.priority for e in self.entries}
        value = base + 1
        while value in used:
            value += 1
        return value

    def add_entry(
        self,
        *,
        name: str,
        content: str,
        keywords: Sequence[str] | None = None,
        template: str = Template.COMMON.value,
        **extra: Any,
    ) -> tuple[bool, str]:
        """新增一条。返回 ``(是否成功, 说明)``。

        ``priority`` 未显式给出时按「模板 base + 1，撞了就 +1」挑一个 —— 与原
        ``_resolve_priority`` 一致。
        """
        clean_name = str(name or "").strip()
        if not clean_name:
            return False, "name 不能为空"
        if len(clean_name) > 10:
            return False, "name 不超过 10 个字符"
        if not str(content or "").strip():
            return False, "content 不能为空"
        if clean_name in self.entry_map:
            return False, f"条目已存在: {clean_name}"
        data: dict[str, Any] = {
            "template": template,
            "name": clean_name,
            "content": str(content),
        }
        cleaned = []
        for keyword in keywords or []:
            text = str(keyword).strip()
            if text and text not in cleaned:
                cleaned.append(text)
            if len(cleaned) >= 8:
                break
        data["keywords"] = cleaned or [clean_name]
        data.update({k: v for k, v in extra.items() if v is not None})
        try:
            entry = LoreEntry.from_dict(data)
        except (TypeError, ValueError) as exc:
            return False, f"字段不合法: {exc}"
        if "priority" not in extra:
            entry.priority = self.next_priority(Template.from_data(data).defaults().get("priority", 0))
        self.entry_map[clean_name] = entry
        return True, f"已添加条目: {clean_name}（priority={entry.priority}）"

    def remove_entries(self, names: Sequence[str]) -> tuple[list[str], list[str]]:
        ok: list[str] = []
        failed: list[str] = []
        for name in names:
            if self.entry_map.pop(str(name), None) is not None:
                ok.append(str(name))
            else:
                failed.append(str(name))
        return ok, failed

    # -- 文件 ------------------------------------------------------------

    def load_file(self, path: Path | str, *, now: float | None = None) -> list[str]:
        items, warnings = load_lorebook(path)
        self.load_warnings.extend(warnings)
        return self.register(items, now=now)

    def dump(self) -> dict[str, Any]:
        return {"entries": [e.to_dict() for e in self.list_sorted()]}


def load_lorebook(path: Path | str) -> tuple[list[dict[str, Any]], list[str]]:
    """读世界书文件。

    只认 JSON（原实现还认 YAML，那是第三方依赖）。兼容两种顶层形状：
    ``[ {...}, {...} ]`` 与 ``{"entries": [...]}`` —— 原 ``lorefile.py`` 两种都收。

    返回 ``(条目列表, 警告列表)``。**读不出来不抛异常**：世界书是「有就用」的
    附加内容，文件坏了不该让整条管线挂掉（调用方会把警告显示在状态里）。
    """
    target = Path(path)
    warnings: list[str] = []
    if not target.is_file():
        return [], [f"世界书文件不存在: {target}"]
    try:
        raw = target.read_bytes()
    except OSError as exc:
        return [], [f"世界书文件读不出来: {target}: {exc}"]
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return [], [f"世界书文件不是合法 JSON: {target}: {exc}"]
    if isinstance(data, Mapping) and "entries" in data:
        data = data["entries"]
    if not isinstance(data, list):
        return [], [f"世界书文件必须是 list 或 {{\"entries\": [...]}}: {target}"]
    items: list[dict[str, Any]] = []
    for item in data:
        if isinstance(item, Mapping):
            items.append(dict(item))
        else:
            warnings.append(f"跳过非对象条目: {item!r}")
    return items, warnings


def dump_lorebook(path: Path | str, entries: Sequence[LoreEntry]) -> None:
    """写回 JSON。**写上不要吞异常**：调用方是工具，要能看到失败原因。"""
    payload = {"entries": [e.to_dict() for e in entries]}
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode("utf-8"))
