"""六个阶段的实现。

每个阶段都是一个小类：``key`` + ``missing()`` + ``apply()``。调度器只看这三样。

| 阶段 | 原插件里的落点 | 完成度 |
|---|---|---|
| ``group_context`` | ``GroupContextPlugin.on_llm_request`` | complete（群维度降级为会话/用户维度，见 README） |
| ``cross_group_memory`` | ``CrossGroupMemoryPlugin.on_llm_request`` | complete（同上；「互动用户」靠自攒历史算） |
| ``worldbook`` | ``WorldbookPlugin.on_llm_request`` | complete（cron 换成纯函数；YAML 换 JSON；无图片渲染） |
| ``llm_perception`` | ``LlmPerceptionPlugin.my_custom_hook_1`` | partial（农历/法定节假日需要第三方库，降级成公历+节气+时段） |
| ``active_reply_prompt`` | ``CustomizedReplyPromptPlugin.replace_reply_prompt`` | complete（判定依据从 provider 配置换成「请求里有没有 LTM 标记」） |
| ``prompt_compress`` | ``PromptCompressPlugin.compress_llm_request`` | partial（截断完整；LLM 摘要无出站通道） |

# 一条共同的约定

阶段的 ``apply`` **只改 ``request.messages``**，返回 ``StageResult``。不返回值、
不改别的字段、不自己 try/except —— 失败隔离由调度器统一做（含回滚）。
阶段内部能预先判断「这次没东西可注入」时返回 ``StageResult(skipped=...)``，
那与「出错」在状态里是分开的两栏。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping, Sequence

import compress as plc
from history import Record
from stages import (
    CGM_END_MARK,
    CGM_START_MARK,
    GC_FOOTER,
    GC_HEADER,
    BUILTIN_GROUP_MARK,
    StageResult,
    append_system,
    content_of,
    estimate_tokens,
    prepend_user_text,
    replace_tail,
    system_text,
    set_system_text,
    user_text_of,
)
from worldbook import (
    Lorebook,
    SessionCache,
    Template,
    WildcardContext,
    WildcardResolver,
)

_ROLE_USER = "user"


# ---------------------------------------------------------------------------
# 1. 群聊语境
# ---------------------------------------------------------------------------


class GroupContextStage:
    """把「这个桶里最近别人说过的话」注入成一块群聊语境。

    # 与原生实现的差异（如实）

    原生：``event_message_type(GROUP_MESSAGE)`` 收每条群消息进环形缓冲，
    请求时取「当前消息之前」的 N 条，且**消费式**（注入过的从缓冲删除）。

    这里：缓冲换成本管线的 ``HistoryStore``（``on_turn_end`` 写入）。因此

    * 只能看到**经过本宿主的轮次**（用户原话 + 最终回复），别人的群消息收不到；
    * 「消费式」用水位线实现（记住上次注入到的 ``rid``），语义等价：注入过的
      不再重复注入，即使进程不重启也不会。
    * 原生按群分桶，这里按 ``Scope.key`` 分桶。``group_id`` 缺席时降级为
      ``session:`` / ``user:``，并在注入块里**写一句说明**，让模型知道这段上下文
      的范围是「这个会话」而不是「这个群」—— 不写清楚模型会以为它看到了整个群。
    """

    key = "group_context"

    def __init__(self, *, inject_prefix: str = "") -> None:
        self.inject_prefix = inject_prefix
        #: key -> 已注入到的 rid。进程内有效。
        self._watermark: dict[str, str] = {}

    def missing(self) -> str:
        return ""

    def apply(self, request: Any, env: Any) -> StageResult:
        store = env.history
        if store is None:
            return StageResult(skipped="没有 HistoryStore")
        if not env.as_bool("gc_enabled", True):
            return StageResult(skipped="gc_enabled=false")
        if not request.scope.usable:
            return StageResult(skipped=f"无法分桶：{request.scope.reason}")

        # 去重：内置 group_icl 已注入过就不再塞一遍（原生判据，逐字保留）
        if env.as_bool("gc_skip_if_builtin", True):
            if BUILTIN_GROUP_MARK in system_text(request.messages):
                return StageResult(skipped="提示词里已有内置 group_icl 注入块")

        limit = max(1, env.as_int("gc_inject_count", 20))
        roles = ("user",) if not env.as_bool("gc_include_assistant", False) else ("user", "assistant")
        records = store.recent(
            request.scope.key,
            limit=limit,
            roles=roles,
            after_rid=self._watermark.get(request.scope.key) or None,
        )
        # 当前这句原话不重复注入：它在 messages 里已经在场。
        # （原生按「当前记录之前」截断，效果相同；这里按文本判，因为历史里
        #  rid 与当前消息没有对应关系 —— 当前消息根本没进过历史。）
        current = (request.user_text or "").strip()
        records = [r for r in records if not (current and current in r.text)]

        if not records:
            return StageResult(skipped="没有新的群聊记录可注入")

        lines = [r.text for r in records]
        block = GC_HEADER + "\n".join(lines) + GC_FOOTER
        if request.scope.degraded and env.as_bool("gc_note_degraded", True):
            block = self._degraded_note(request.scope) + block

        added = append_system(request.messages, block)
        self._watermark[request.scope.key] = records[-1].rid
        return StageResult(
            detail=f"注入 {len(records)} 条（桶 {request.scope.kind}:{request.scope.key}）",
            injected_chars=added,
            extra={"count": len(records), "scope_kind": request.scope.kind},
        )

    @staticmethod
    def _degraded_note(scope: Any) -> str:
        where = {"session": "当前会话", "sender": "当前用户的历史对话"}.get(scope.kind, "未知范围")
        return (
            f"<note>本段语境的收集范围是{where}（平台未提供群 id），"
            f"不代表群内全部发言。</note>\n"
        )


# ---------------------------------------------------------------------------
# 2. 跨群记忆
# ---------------------------------------------------------------------------


class CrossGroupMemoryStage:
    """同一用户在不同桶里的记录 + 「最近跟谁聊过」的互动记录。

    # 与原生实现的差异

    原生三路：``by_uid``（该用户在所有群的发言）、``pair_recs``（时间窗内与他
    共现的人）、``by_gid``（当前群）。这里的 ``by_uid`` / ``by_gid`` 由
    ``HistoryStore`` 的 ``_by_user`` / ``_by_key`` 直接提供；``pair_recs`` 用的是
    「同一桶、时间窗内、不同发送者」——与原实现的共现判定同义。

    原生注入的是「谁说了什么」，不带角色；这里保留 ``role`` 信息（user/assistant）
    但**不写进块**：块里只要发言内容，与原生格式保持一致（``[群:xxx] 内容``）。
    """

    key = "cross_group_memory"

    def missing(self) -> str:
        return ""

    def apply(self, request: Any, env: Any) -> StageResult:
        store = env.history
        if store is None:
            return StageResult(skipped="没有 HistoryStore")
        if not env.as_bool("cgm_enabled", True):
            return StageResult(skipped="cgm_enabled=false")
        uid = request.sender_id
        if not uid:
            return StageResult(skipped="ident 里没有 sender_id，无法做跨桶检索")
        if not request.scope.usable:
            return StageResult(skipped=f"无法分桶：{request.scope.reason}")

        user_limit = max(1, env.as_int("cgm_user_inject_count", 10))
        pair_limit = max(1, env.as_int("cgm_pair_inject_count", 6))
        group_limit = max(1, env.as_int("cgm_group_inject_count", 8))
        max_total = max(1, env.as_int("cgm_max_total_inject", 30))
        window = max(30, env.as_int("cgm_pair_window_seconds", 300))

        own = store.by_user(uid, limit=user_limit, exclude_key=request.scope.key)
        here = store.recent(request.scope.key, limit=group_limit, roles=(_ROLE_USER,))
        pair_uids = self._pair_candidates(store, request, window)
        pair_records: list[Record] = []
        for other in sorted(pair_uids):
            pair_records.extend(store.by_user(other, limit=pair_limit))

        merged: dict[tuple[str, str, str], Record] = {}
        for record in [*own, *pair_records, *here]:
            merged[(record.rid, record.key, record.text)] = record
        current = (request.user_text or "").strip()
        ordered = sorted(merged.values(), key=lambda r: r.ts)
        ordered = [r for r in ordered if not (current and current in r.text)][-max_total:]

        if not ordered:
            return StageResult(skipped="没有可注入的跨群记录")

        # 「跨群」只有在桶是群维度时才名副其实。降级成会话/用户维度时如实说明，
        # 否则模型会把「同会话的历史」当成「别的群知道的事」。
        same_bucket = all(r.key == request.scope.key for r in ordered)
        if same_bucket:
            label = "同一会话内的近期记录（尚无跨会话记录可互通）"
        elif request.scope.degraded:
            label = "会话级互通记录（平台未提供群 id，跨群粒度降级为会话级）"
        else:
            label = "跨群 / 跨会话互通记录"

        lines = [f"[{self._label(r, request.scope.key)}] {r.text}" for r in ordered]
        block = f"{CGM_START_MARK}\n（{label}）\n" + "\n".join(lines) + f"\n{CGM_END_MARK}"
        added = append_system(request.messages, block)
        return StageResult(
            detail=(
                f"注入 {len(ordered)} 条"
                f"（本人 {len(own)} / 互动用户 {len(pair_records)} / 当前桶 {len(here)}）"
            ),
            injected_chars=added,
            extra={"count": len(ordered), "pair_users": len(pair_uids)},
        )

    @staticmethod
    def _label(record: Record, current_key: str) -> str:
        if record.key == current_key:
            return "本会话"
        kind, _, name = record.key.partition(":")
        return {"group": f"群:{name}", "session": f"会话:{name}", "user": f"用户:{name}"}.get(
            kind, record.key
        )

    @staticmethod
    def _pair_candidates(store: Any, request: Any, window: int) -> set[str]:
        """时间窗内与当前用户共现过的其他发送者。

        与原实现同义：遍历**这个用户自己的记录**（``by_uid``），对每条记录去看
        它所在的那个桶（``by_gid[rec.gid]``），窗口内的其他人都是「互动用户」。
        所以互动关系可以来自任何桶，不限于当前这一个 —— 这正是「跨群」二字的意思。
        """
        if not request.sender_id:
            return set()
        own_records = store.by_user(request.sender_id, limit=20)
        if not own_records:
            return set()
        out: set[str] = set()
        seen_keys: set[str] = set()
        for anchor in own_records[-8:]:
            if not anchor.key or anchor.key in seen_keys:
                continue
            seen_keys.add(anchor.key)
            for other in store.recent(anchor.key, limit=200, roles=(_ROLE_USER,)):
                if not other.sender_id or other.sender_id == request.sender_id:
                    continue
                if abs(other.ts - anchor.ts) <= window:
                    out.add(other.sender_id)
        return out


# ---------------------------------------------------------------------------
# 3. 世界书
# ---------------------------------------------------------------------------


class WorldbookStage:
    """判决 → 挂载到会话 → 按 priority 注入。

    三段式与原实现一致（``_decide_entries`` → ``sessions.attach`` →
    ``_consume_entries``），只是把 ``umo`` 换成 ``Scope.key``。

    ``group_id`` 缺席时：``scope`` 里写群号的条目匹配不上（``group_id`` 是空串），
    这不是 bug 而是「不知道就判不中」的正确表现。状态里会写明这一点。
    """

    key = "worldbook"

    def __init__(self, *, lorebook: Lorebook | None = None, sessions: SessionCache | None = None) -> None:
        self.lorebook = lorebook
        self.sessions = sessions or SessionCache()
        self.wildcards = WildcardResolver()

    def missing(self) -> str:
        if self.lorebook is None:
            return "世界书未加载（lorebook 缺失）"
        return ""

    def apply(self, request: Any, env: Any) -> StageResult:
        lorebook = self.lorebook
        if lorebook is None:
            return StageResult(skipped="世界书未加载")
        if not env.as_bool("wb_enabled", True):
            return StageResult(skipped="wb_enabled=false")
        if not request.scope.usable:
            return StageResult(skipped=f"无法分桶：{request.scope.reason}")

        text = (request.user_text or "").strip()
        session_key = request.scope.key
        is_admin = bool(request.scratch.get("is_admin"))

        # Step 1：判决 + 挂载
        candidates = []
        for entry in lorebook.entries:
            try:
                hit = entry.check_activate(
                    text=text,
                    user_id=request.sender_id,
                    group_id=request.group_id,
                    session_id=request.session_id or session_key,
                    is_admin=is_admin,
                    now=request.now,
                    rng=env.rng,
                )
            except Exception:  # noqa: BLE001 - 单条目坏了不该毁掉整本书
                continue
            if hit:
                candidates.append(entry)
        if candidates:
            self.sessions.attach(session_key, candidates, now=request.now)

        # Step 2：取会话里仍然生效的条目
        active = self.sessions.get_sorted_active(session_key)
        if not active:
            return StageResult(skipped="没有生效中的世界书条目")

        scoped = [
            e
            for e in active
            if e.allow_consume(
                user_id=request.sender_id,
                group_id=request.group_id,
                session_id=request.session_id or session_key,
                is_admin=is_admin,
            )
        ]
        if not scoped:
            return StageResult(skipped="生效条目都不满足 use 阶段 scope")

        max_count = max(0, env.as_int("wb_max_inject_count", 5))
        injected = scoped[:max_count] if max_count else scoped

        context = WildcardContext(
            user_id=request.sender_id,
            user_name=str(request.scratch.get("sender_name") or ""),
            now=datetime.fromtimestamp(request.now) if request.now else datetime.now(),
        )
        sections: list[str] = []
        names: list[str] = []
        for entry in injected:
            rendered = self.wildcards.render(entry.content, context)
            sections.append(f"## [{entry.name}]\n{rendered}")
            names.append(entry.name)
            entry.on_consume()

        block = "\n\n".join(sections)
        added = append_system(request.messages, block)
        detail = f"注入 {len(injected)} 条: {', '.join(names)}"
        if request.scope.degraded:
            detail += "（group_id 缺席，按会话维度挂载）"
        return StageResult(
            detail=detail,
            injected_chars=added,
            extra={"entries": names, "candidates": [e.name for e in candidates]},
        )

    # -- 工具用 ----------------------------------------------------------

    def add_entry(self, *, name: str, content: str, keywords: Sequence[str] | None = None) -> tuple[bool, str]:
        if self.lorebook is None:
            return False, "世界书未加载"
        return self.lorebook.add_entry(name=name, content=content, keywords=keywords)

    def status(self) -> dict[str, Any]:
        if self.lorebook is None:
            return {"loaded": False}
        entries = self.lorebook.entries
        return {
            "loaded": True,
            "count": len(entries),
            "enabled": len([e for e in entries if e.enabled]),
            "active": len([e for e in entries if e.active]),
            "sessions": len(self.sessions.keys()),
            "warnings": list(self.lorebook.load_warnings[-10:]),
            "names": [e.name for e in self.lorebook.list_sorted()],
            "bad_patterns": {e.name: e._bad_patterns for e in entries if e._bad_patterns},
            "cron_entries": [e.name for e in entries if e.enabled_cron],
        }


# ---------------------------------------------------------------------------
# 4. 时间感知
# ---------------------------------------------------------------------------

_WEEKDAY_NAMES = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

_PLATFORM_DISPLAY = {
    "aiocqhttp": "QQ",
    "qq": "QQ",
    "telegram": "Telegram",
    "discord": "Discord",
    "weixin_official_account": "微信公众号",
    "wecom": "企业微信",
    "satori": "Satori",
    "misskey": "Misskey",
    "cli": "命令行",
}

#: 二十四节气（近似日期表，与原生实现同一张表）。原生也是近似，没有精确天文历。
_SOLAR_TERMS: tuple[tuple[int, int, str], ...] = (
    (1, 6, "小寒"), (1, 20, "大寒"),
    (2, 4, "立春"), (2, 19, "雨水"),
    (3, 6, "惊蛰"), (3, 21, "春分"),
    (4, 5, "清明"), (4, 20, "谷雨"),
    (5, 6, "立夏"), (5, 21, "小满"),
    (6, 6, "芒种"), (6, 21, "夏至"),
    (7, 7, "小暑"), (7, 23, "大暑"),
    (8, 7, "立秋"), (8, 23, "处暑"),
    (9, 8, "白露"), (9, 23, "秋分"),
    (10, 8, "寒露"), (10, 23, "霜降"),
    (11, 7, "立冬"), (11, 22, "小雪"),
    (12, 7, "大雪"), (12, 22, "冬至"),
)

#: 公历固定节日。农历节日（春节/端午/中秋）需要农历库，这里不编。
_SOLAR_FESTIVALS: tuple[tuple[int, int, str], ...] = (
    (1, 1, "元旦"),
    (2, 14, "情人节"),
    (3, 8, "妇女节"),
    (4, 1, "愚人节"),
    (5, 1, "劳动节"),
    (5, 4, "青年节"),
    (6, 1, "儿童节"),
    (7, 1, "建党节"),
    (8, 1, "建军节"),
    (9, 10, "教师节"),
    (10, 1, "国庆节"),
    (12, 24, "平安夜"),
    (12, 25, "圣诞节"),
)


def _time_period(hour: int) -> str:
    if 5 <= hour < 12:
        return "上午"
    if 12 <= hour < 14:
        return "中午"
    if 14 <= hour < 18:
        return "下午"
    if 18 <= hour < 22:
        return "晚上"
    return "深夜"


def solar_term_of(month: int, day: int) -> str:
    """当日/临近/刚过的节气。与原生同一套 ±2 天判据。"""
    for m, d, name in _SOLAR_TERMS:
        if month != m:
            continue
        if abs(day - d) <= 2:
            if day == d:
                return f"今日{name}"
            if day < d:
                return f"临近{name}"
            return f"{name}已过"
    return ""


def festival_of(month: int, day: int) -> str:
    for m, d, name in _SOLAR_FESTIVALS:
        if (m, d) == (month, day):
            return name
    return ""


class LlmPerceptionStage:
    """把「现在几点、周几、什么平台、在什么会话」插到用户原话前面。

    原生做的是 ``req.prompt = f"[{perception}]\\n{req.prompt}"``。Jarvis 没有
    ``req.prompt``，最后一条 user 消息就是那句原话，所以换成
    ``prepend_user_text``。

    ``missing()`` 只在配置全关时报告不可用 —— 这个阶段不依赖任何外部服务。
    """

    key = "llm_perception"

    def missing(self) -> str:
        return ""

    def apply(self, request: Any, env: Any) -> StageResult:
        if not env.as_bool("perception_enabled", True):
            return StageResult(skipped="perception_enabled=false")

        moment = datetime.fromtimestamp(request.now or env.clock())
        parts = [f"发送时间: {moment.strftime('%Y-%m-%d %H:%M:%S')}"]

        if env.as_bool("perception_holiday", True):
            weekday = _WEEKDAY_NAMES[moment.weekday()]
            kind = "周末" if moment.weekday() >= 5 else "工作日"
            parts.append(f"{weekday}({kind})")
            parts.append(_time_period(moment.hour))

        if env.as_bool("perception_festival", True):
            festival = festival_of(moment.month, moment.day)
            if festival:
                parts.append(festival)

        if env.as_bool("perception_solar_term", True):
            term = solar_term_of(moment.month, moment.day)
            if term:
                parts.append(term)

        if env.as_bool("perception_platform", True):
            if request.platform:
                parts.append(f"平台: {_PLATFORM_DISPLAY.get(request.platform, request.platform)}")
            scope_label = {"group": "群聊", "session": "会话", "sender": "私聊"}.get(
                request.scope.kind, ""
            )
            if scope_label:
                parts.append(scope_label)
            if request.scope.degraded and env.as_bool("perception_note_degraded", False):
                parts.append("范围未定(无群id)")

        perception = "[" + " | ".join(parts) + "]"
        added = prepend_user_text(request.messages, perception)
        if not added:
            return StageResult(skipped="没有 user 消息可前置")
        return StageResult(detail=perception, injected_chars=added, extra={"text": perception})


# ---------------------------------------------------------------------------
# 5. 主动回复提示词
# ---------------------------------------------------------------------------

#: 原生实现的定位锚：LTM 在提示词尾部追加 "please react to it …"。
ACTIVE_REPLY_ANCHOR = re.compile(r"(?i)please react to it.*\Z")


class ActiveReplyPromptStage:
    """把主动回复请求尾部的锚点段替换成配置里的提示词。

    原生判据有两步：``event.get_message_type() == GROUP_MESSAGE`` 且
    ``provider_ltm_settings.active_reply.enable``。第一个在 Jarvis 里没有等价物
    （请求里不带消息类型），第二个是「插件去读内核配置」——宿主不给。

    所以判据换成**请求自身的证据**：提示词尾部有 ``please react to it`` 就说明
    这是 LTM 生成的主动回复请求。这个锚点是原生实现自己用来定位的那段文本，
    用它当判据比猜「是不是群聊」更准：它就是「这一轮要不要主动回复」的产物。

    配置：``active_reply_prompt``（替换文本）、``active_reply_require_anchor``
    （默认 true；设为 false 时只要 ``active_reply_force=true`` 就无条件追加）。
    """

    key = "active_reply_prompt"

    def missing(self) -> str:
        return ""

    def apply(self, request: Any, env: Any) -> StageResult:
        if not env.as_bool("ap_enabled", True):
            return StageResult(skipped="ap_enabled=false")
        replacement = env.as_str("active_reply_prompt", "").strip()
        if not replacement:
            return StageResult(skipped="active_reply_prompt 配置为空")

        index = -1
        for i in range(len(request.messages) - 1, -1, -1):
            if isinstance(request.messages[i], Mapping) and str(request.messages[i].get("role")) == "user":
                index = i
                break
        if index < 0:
            return StageResult(skipped="没有 user 消息")

        text = content_of(request.messages[index])
        if not ACTIVE_REPLY_ANCHOR.search(text):
            if not env.as_bool("ap_force", False):
                return StageResult(skipped="提示词尾部没有主动回复锚点（非主动回复请求）")
            appended = f"{text}\n{replacement}" if text.strip() else replacement
            request.messages[index] = {"role": "user", "content": appended}
            return StageResult(
                detail="无锚点，按 ap_force 追加提示词",
                injected_chars=len(replacement),
            )

        ok = replace_tail(request.messages, ACTIVE_REPLY_ANCHOR, replacement)
        if not ok:  # pragma: no cover - 上面已判过有锚点
            return StageResult(skipped="锚点替换失败")
        return StageResult(
            detail="已替换主动回复提示词",
            injected_chars=len(replacement),
        )


# ---------------------------------------------------------------------------
# 6. 压缩
# ---------------------------------------------------------------------------


class PromptCompressStage:
    """把注入块按行/按字裁掉老内容，再做总长兜底。

    幂等，所以在**每个** LLM 请求阶段都跑（``stages=LLM_STAGES``）。这不只是
    「顺手」：``summarize`` 阶段的提示词里同样有上一轮注入残留，不压就会重复
    付费 —— 而 ``group_context`` 之类只认 ``decide``，它们不会重新注入，
    所以 ``summarize`` 里那块内容是「上一轮留下的」。
    """

    key = "prompt_compress"

    def missing(self) -> str:
        return ""

    def apply(self, request: Any, env: Any) -> StageResult:
        if not env.as_bool("compress_enabled", True):
            return StageResult(skipped="compress_enabled=false")

        text = system_text(request.messages)
        if not text.strip():
            return StageResult(skipped="没有 system 文本可压")

        new_text, stats = plc.compress_text(
            text,
            gc_max_lines=max(0, env.as_int("compress_gc_max_lines", 10)),
            gc_max_chars=max(0, env.as_int("compress_gc_max_chars", 1500)),
            cgm_max_lines=max(0, env.as_int("compress_cgm_max_lines", 8)),
            cgm_max_chars=max(0, env.as_int("compress_cgm_max_chars", 1200)),
            sp_max_chars=max(0, env.as_int("compress_sp_max_chars", 8000)),
        )

        saved_chars = stats["chars_before"] - stats["chars_after"]
        saved_tokens = stats["tokens_before"] - stats["tokens_after"]
        if saved_chars <= 0:
            return StageResult(
                skipped="无需压缩",
                detail=f"system {stats['chars_before']} 字 / ≈{stats['tokens_before']} token",
                extra=stats,
            )

        set_system_text(request.messages, new_text)
        detail = (
            f"{stats['chars_before']}→{stats['chars_after']} 字，"
            f"≈{stats['tokens_before']}→{stats['tokens_after']} token"
            f"（省 {saved_chars} 字 ≈{saved_tokens} token）"
        )
        blocks = {k: v for k, v in stats.items() if isinstance(v, Mapping) and "block_chars_before" in v}
        if blocks:
            detail += "；块: " + ", ".join(f"{k} {v['block_chars_before']}→{v['block_chars_after']} 字" for k, v in blocks.items())
        return StageResult(
            detail=detail,
            injected_chars=0,
            extra={"saved_chars": saved_chars, "saved_tokens": saved_tokens, **stats},
        )


# ---------------------------------------------------------------------------
# 占位阶段（self_learning，C 批）
# ---------------------------------------------------------------------------


class PlaceholderStage:
    """占位：位置留着，行为是明确的「本批不实现」。"""

    def __init__(self, key: str) -> None:
        self.key = key

    def missing(self) -> str:
        return "本批不实现（C 批：astrbot_plugin_self_learning，67,502 行）"

    def apply(self, request: Any, env: Any) -> StageResult:  # pragma: no cover - 永不调用
        return StageResult(skipped=self.missing())


def build_default_stages(env: Any) -> dict[str, Any]:
    """按缺省配置装配六个阶段 + 一个占位。返回 ``key -> 实例``。"""
    lorebook = env.lorebook
    return {
        "group_context": GroupContextStage(),
        "cross_group_memory": CrossGroupMemoryStage(),
        "self_learning": PlaceholderStage("self_learning"),
        "worldbook": WorldbookStage(lorebook=lorebook, sessions=env.sessions or SessionCache()),
        "llm_perception": LlmPerceptionStage(),
        "active_reply_prompt": ActiveReplyPromptStage(),
        "prompt_compress": PromptCompressStage(),
    }
