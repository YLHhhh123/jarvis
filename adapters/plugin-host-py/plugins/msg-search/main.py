"""群消息历史搜索。

# 原插件解决什么问题

群里有人问「谁 at 我」「刚才那句原话是谁说的」，得把历史翻出来**引用**那条消息。
`astrbot_plugin_msg_search` 干的就是这个：从当前往前翻，找「倒数第 N 条 @了某人 /
含某段文本」的消息，然后 `Reply(id=...)` 引用它。

关键细节是**倒数第 N**：不是第一条，是第 N 条。所以它要能跨页累计命中数 ——
一页 200 条里只出现 3 次，要找第 5 次就得往前翻第 2 页。

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| `event.bot.api.call_action("get_group_msg_history", **payload)` | 历史不在 AstrBot 里，是**通过 OneBot 协议向 NapCat 要**的 |
| `message_seq` + `reverseOrder=True` | 分页游标是**消息序号**：新的一页以本批最旧一条的 `message_id` 为游标往回走 |
| `event.get_messages()` + `Comp.At` / `Plain` | 一条消息是**段数组**，@ 和文本是不同 `seg["type"]`，得逐段扫 |
| `event.chain_result([Reply(id=...), Plain("↑")])` | 结论是「引用那条消息」，不是复述内容 —— 引用要 `message_id` |
| `AiocqhttpMessageEvent` | 类型标注直接绑死 aiocqhttp 平台，别的平台进不来 |

# 在 Jarvis 里换成什么做法

| 原实现 | Jarvis | 差距 |
|---|---|---|
| `call_action("get_group_msg_history")` | **没有等价能力** | Python 宿主没有「读平台群历史」的接口 |
| 标 `message_id` 供引用 | **没有 message_id** | host 的帧协议里没有任何「引用一条平台消息」的表达 |
| 段数组里找 `at` | **没有段结构** | `GET /v1/session/{id}` 的 turns 只有 `user` / `assistant` 纯文本 |
| `reverseOrder` 游标翻页 | 一次性返回全部 turns | 无分页参数，历史长度受内核压缩策略限制 |

**所以这个插件是 `partial`**，不是 `complete`。诚实的降级路径有两条：

1. **`search_session_turns`**（可用）：在 Jarvis **会话历史**里搜文本。
   `GET /v1/session/{id}` 返回 `turns: [{user, assistant, at_ms, executed}]`，
   还有被压缩掉的更早历史的 `summary`。这条能回答「我们之前是不是聊过 X」，
   **但不能回答「谁 at 我」**（会话历史里没有发送者 id，也没有 @ 段）。
2. **平台历史适配器**（缺）：真要做，得宿主补一个「读平台群消息历史」的能力位
   （见 README 的「缺什么」一节，写清了接口该长什么样）。

# 为什么仍然保留 `find_hit` 这套逻辑

`find_nth_hit()` 是原插件的**核心算法**（倒数第 N 条命中 + 跳过当前命令自身），
它是纯函数、与平台无关。留在 `main.py` 里：

- 平台历史能力补齐后，套上就能用；
- 单测能覆盖「倒数第 N」的边界（N 超出、跳过自身、跨页累计）。

# 状态

`partial`。缺：平台群消息历史读取、`message_id` 与引用发送、段结构（@ 识别）。
现有的 `search_session_turns` 是**换了个数据源**的同类查询，不是同一个功能。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

_SHARED = Path(__file__).resolve().parent.parent / "_shared"
if str(_SHARED) not in sys.path:
    sys.path.insert(0, str(_SHARED))

import http_json  # noqa: E402
import plugin_config  # noqa: E402
from plugin_api import plugin, tool  # noqa: E402

PLUGIN_ID = "msg-search"
VERSION = "1.0.0"
_MAIN_FILE = __file__

DEFAULTS: dict[str, Any] = {
    "page_size": 200,
    "max_query_rounds": 10,
    "allow_session_fallback": True,
    "session_id": "",
    "kb_base_url": "http://127.0.0.1:8787",
    "kb_api_key": "",
    "request_timeout": 15.0,
}

#: 原插件的命令名（保留作文档与将来的命令路由）。
COMMANDS = ("谁at我", "谁@我", "谁艾特我", "搜消息")


# ---------------------------------------------------------------------------
# 纯函数：原插件的核心算法
# ---------------------------------------------------------------------------


def segment_matches_at(segment: Mapping[str, Any], target_id: str) -> bool:
    """这个段是不是「@了 ``target_id``」。

    OneBot 的段形状是 ``{"type": "at", "data": {"qq": "123"}}``。
    只认 ``type == "at"``，其余一律 False —— 别把文本里的 ``@123`` 也算命中。
    """
    if str(segment.get("type") or "") != "at":
        return False
    data = segment.get("data")
    if not isinstance(data, Mapping):
        return False
    return str(data.get("qq") or "") == str(target_id)


def segment_contains_text(segment: Mapping[str, Any], needle: str) -> bool:
    """这个段是不是「文本且包含 ``needle``」。

    只看 ``type == "text"``：图片/表情段没有 ``text`` 字段，混进来会误命中。
    """
    if str(segment.get("type") or "") not in ("text", "plain"):
        return False
    data = segment.get("data")
    if isinstance(data, Mapping):
        text = str(data.get("text") or "")
    else:
        text = ""
    if not text:
        text = str(segment.get("text") or "")
    return bool(needle) and needle in text


def find_nth_hit(
    messages: Sequence[Mapping[str, Any]],
    *,
    target_id: str = "",
    target_text: str = "",
    nth: int = 1,
    skip_message_id: str = "",
) -> str:
    """找「倒数第 ``nth`` 条」命中的消息 id。找不到返回空串。

    ``messages`` 的**顺序约定**：新的在前。这正是 ``get_group_msg_history``
    带 ``reverseOrder=True`` 时返回的顺序，也是翻页时"更早的页排在后面"的顺序。
    所以这里**顺着列表走**，第 1 条命中就是最近那条。

    # 与原实现的一处有意偏离

    原插件写的是 ``for msg in reversed(round_messages)``。列表本身已经是
    新的在前，再 ``reversed`` 就变成从最旧往新数 —— 于是 ``nth=1`` 返回的是
    **这一页里最早**的那条 @，与它自己的文档「倒数第 idx 条」正好相反。
    那是实现 bug，不是意图：用户问「谁 at 我」要的是最近那条。

    这里按**文档意图**实现（从新往旧数），并在 README 里记下这处偏离。

    三个必须守住的细节：

    1. **从新往旧**。用户要「最近那条」，不是「最早那条」。
    2. **跳过命令自身**。正在发的这条 ``/谁at我`` 自己也可能是文本命中。
    3. **``nth`` 从 1 起**。``nth=2`` 是「倒数第二条」，不是「第二条」。

    ``target_id`` 与 ``target_text`` 二选一，``target_id`` 优先（与原插件一致）。
    """
    if nth < 1:
        return ""
    skip = str(skip_message_id or "")
    hit = 0
    for message in messages:
        message_id = str(message.get("message_id") or message.get("id") or "")
        if skip and message_id == skip:
            continue
        segments = message.get("message")
        if not isinstance(segments, list):
            segments = message.get("messages") if isinstance(message.get("messages"), list) else []
        matched = False
        for segment in segments:
            if not isinstance(segment, Mapping):
                continue
            if target_id:
                if segment_matches_at(segment, target_id):
                    matched = True
                    break
            elif target_text:
                if segment_contains_text(segment, target_text):
                    matched = True
                    break
        if matched:
            hit += 1
            if hit == nth:
                return message_id
    return ""


def cursor_of(messages: Sequence[Mapping[str, Any]]) -> str:
    """翻页游标：本批**最旧**一条的 id。

    ``reverseOrder=True`` 时网易面返回的顺序是新的在前，所以"更早的一页"
    要用列表末尾那条做游标 —— 用第一条会原地打转（反复取同一批）。
    """
    if not messages:
        return ""
    last = messages[-1]
    return str(last.get("message_id") or last.get("id") or "")


def count_hits(
    messages: Sequence[Mapping[str, Any]],
    *,
    target_id: str = "",
    target_text: str = "",
    skip_message_id: str = "",
) -> int:
    """这一批里有多少条命中。跨页累计时用它做加法。"""
    total = 0
    skip = str(skip_message_id or "")
    for message in messages:
        message_id = str(message.get("message_id") or message.get("id") or "")
        if skip and message_id == skip:
            continue
        segments = message.get("message")
        if not isinstance(segments, list):
            segments = message.get("messages") if isinstance(message.get("messages"), list) else []
        for segment in segments:
            if not isinstance(segment, Mapping):
                continue
            if target_id and segment_matches_at(segment, target_id):
                total += 1
                break
            if target_text and segment_contains_text(segment, target_text):
                total += 1
                break
    return total


def search_across_pages(
    pages: Iterable[Sequence[Mapping[str, Any]]],
    *,
    target_id: str = "",
    target_text: str = "",
    nth: int = 1,
    skip_message_id: str = "",
    max_rounds: int = 10,
) -> dict[str, Any]:
    """跨页找倒数第 ``nth`` 条。返回 ``{message_id, rounds, hits_seen, exhausted}``。

    累计命中数跨页加，不是每页各找一遍 —— 「第 5 次出现」可能分布在第 1、2 页。
    ``exhausted=True`` 表示翻到上限还没凑够 ``nth``（或某页空了）。
    """
    want = max(1, int(nth))
    seen = 0
    rounds = 0
    for page in pages:
        rounds += 1
        if rounds > max(1, int(max_rounds)):
            rounds -= 1
            break
        if not page:
            return {"message_id": "", "rounds": rounds, "hits_seen": seen, "exhausted": True}
        # 本页里有几条命中；够了就在这页里精确定位第 (want - seen) 条
        page_hits = count_hits(
            page, target_id=target_id, target_text=target_text, skip_message_id=skip_message_id
        )
        if seen + page_hits >= want:
            found = find_nth_hit(
                page,
                target_id=target_id,
                target_text=target_text,
                nth=want - seen,
                skip_message_id=skip_message_id,
            )
            return {
                "message_id": found,
                "rounds": rounds,
                "hits_seen": seen + page_hits,
                "exhausted": False,
            }
        seen += page_hits
    return {"message_id": "", "rounds": rounds, "hits_seen": seen, "exhausted": True}


# ---------------------------------------------------------------------------
# Jarvis 侧：会话历史检索（可用的降级路径）
# ---------------------------------------------------------------------------


class SessionClient:
    """``GET /v1/session/{id}`` 的薄封装。

    响应形状（``server_mode::SessionInfoResponse``）::

        {"ok": true, "session_id": "...", "exists": true, "turn_count": N,
         "turns": [{"user": "...", "assistant": "...", "at_ms": 1700, "executed": false}],
         "summary": {"text": "...", "covered_turns": 3} | 缺失,
         "last_active_ms": 1700}

    **``exists: false`` 不是 404**：不存在的会话回 200 + ``exists=false``，
    沿用「清理是幂等的」那条口径。所以「查不到」和「后端挂了」分得开。
    """

    def __init__(self, base_url: str, *, api_key: str = "", timeout: float = 15.0) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = (api_key or "").strip()
        self.timeout = float(timeout) if timeout else 15.0

    def info(self, session_id: str, *, timeout: float | None = None) -> dict[str, Any]:
        path = f"/v1/session/{http_json.quote_path(session_id)}"
        try:
            _status, payload = http_json.request_json(
                self.base_url,
                "GET",
                path,
                api_key=self.api_key,
                timeout=timeout or self.timeout,
            )
        except http_json.HttpTransportError as exc:
            raise SessionError(str(exc)) from None
        except http_json.HttpStatusError as exc:
            message = exc.args[0] if exc.args else f"HTTP {exc.status}"
            raise SessionError(
                f"读会话历史失败（HTTP {exc.status}）：{message}", status=exc.status
            ) from None
        if not isinstance(payload, dict):
            raise SessionError("会话接口返回的不是对象")
        return payload


class SessionError(RuntimeError):
    """读会话历史失败（网络/HTTP）。"""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def search_turns(
    turns: Sequence[Mapping[str, Any]],
    query: str,
    *,
    limit: int = 10,
    newest_first: bool = True,
) -> list[dict[str, Any]]:
    """在一份会话历史里模糊搜（子串匹配 ``user`` 与 ``assistant``）。

    ``at_ms`` 原样带回去：用户要的是「什么时候说的」，不是只有内容。
    """
    needle = (query or "").strip()
    if not needle:
        return []
    hits: list[dict[str, Any]] = []
    for index, turn in enumerate(turns):
        user = str(turn.get("user") or "")
        assistant = str(turn.get("assistant") or "")
        where: list[str] = []
        if needle in user:
            where.append("user")
        if needle in assistant:
            where.append("assistant")
        if not where:
            continue
        hits.append(
            {
                "index": index,
                "at_ms": int(turn.get("at_ms") or 0),
                "user": user,
                "assistant": assistant,
                "matched": where,
                "executed": bool(turn.get("executed")),
            }
        )
    if newest_first:
        hits.reverse()
    return hits[: max(1, int(limit))]


# ---------------------------------------------------------------------------
# 平台历史适配器（缺口，留接口）
# ---------------------------------------------------------------------------


class PlatformHistoryUnavailable(RuntimeError):
    """宿主没有「读平台群消息历史」的能力。

    这不是 bug，是**能力缺口**：宿主协议里没有这个帧/端点。真要做，得让
    宿主或内核补一个能力位（README 有接口草案）。
    """


class PlatformHistory:
    """平台群历史的**占位**适配器。

    刻意不实现、也不假装实现：留一个显式的 ``available == False``，
    工具据此回「这个功能在 Jarvis 里还缺一块」而不是回一个空结果让人误以为
    「群里没人 at 你」。
    """

    available = False

    def fetch_page(
        self, group_id: str, *, cursor: str = "", count: int = 200
    ) -> list[dict[str, Any]]:
        raise PlatformHistoryUnavailable(
            "Jarvis 的 Python 宿主没有「读平台群消息历史」的接口（原实现走 "
            "OneBot 的 get_group_msg_history）。要补这个能力，宿主得暴露一个"
            "带 message_id 与段结构的历史读取能力位。"
        )


# ---------------------------------------------------------------------------
# 文案
# ---------------------------------------------------------------------------


def format_hits(hits: Sequence[Mapping[str, Any]]) -> str:
    """把命中渲染成给人看的文本。时间戳转本地时间，空结果说清是「真没有」。

    展示的是**命中的那一侧**，不是固定展示 ``user``：命中的是 assistant 的回复时
    却只印用户的提问，用户会以为搜错了（内容里根本没有他要的词）。
    """
    if not hits:
        return "没有搜到相关会话记录。"
    lines = [f"找到 {len(hits)} 处命中（会话历史，最新在前）："]
    for hit in hits:
        stamp = _fmt_ms(int(hit.get("at_ms") or 0))
        where = [str(x) for x in (hit.get("matched") or [])]
        matched_user = "user" in where
        matched_assistant = "assistant" in where
        if matched_user and not matched_assistant:
            text = str(hit.get("user") or "")
        elif matched_assistant and not matched_user:
            text = str(hit.get("assistant") or "")
        else:
            # 两侧都命中：用箭头连起来，别只留一半
            text = f"{hit.get('user') or ''} → {hit.get('assistant') or ''}"
        text = " ".join(text.split())
        if len(text) > 120:
            text = text[:120] + "…"
        lines.append(f"- [{stamp}] ({'/'.join(where) or '?'}) {text}")
    return "\n".join(lines)


def _fmt_ms(value: int) -> str:
    if value <= 0:
        return "时间未知"
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(value / 1000.0))
    except (OSError, ValueError, OverflowError):  # pragma: no cover - 极端时间戳
        return "时间未知"


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="群消息历史检索（平台历史能力缺失，降级为 Jarvis 会话历史文本搜索）",
    capabilities=["tools"],
)
class MsgSearch:
    """两个工具：搜会话历史、报告能力缺口。"""

    def __init__(self) -> None:
        self.cfg = plugin_config.load_config(
            PLUGIN_ID,
            DEFAULTS,
            manifest_path=plugin_config.default_manifest_path(_MAIN_FILE),
        )

    def session_client(self) -> SessionClient:
        return SessionClient(
            str(self.cfg.get("kb_base_url") or "http://127.0.0.1:8787"),
            api_key=str(self.cfg.get("kb_api_key") or ""),
            timeout=float(self.cfg.get("request_timeout") or 15.0),
        )

    # -- 能力报告 --------------------------------------------------------

    def capability_report(self) -> dict[str, Any]:
        """如实说清哪些能做、哪些缺。给用户看的，不是给内核看的。"""
        return {
            "status": "partial",
            "available": [
                "在 Jarvis 会话历史里按文本检索（user / assistant 两侧都搜）",
                "跨轮次展示时间戳与被压缩历史的摘要",
                "倒数第 N 条命中的判定算法（跨页累计，跳过命令自身）",
            ],
            "missing": [
                "读平台（QQ 群）原始消息历史 —— 宿主协议里没有这个能力",
                "message_id —— 会话历史只有 user/assistant 文本，没有消息标识",
                "引用发送（Reply 一条具体消息）—— 帧协议里没有这种表达",
                "段结构（@ / 图片 / 表情）—— 拿到的只有拼好的纯文本",
                "群维度隔离 —— 会话按 session_id 分，没有「群」这一层",
            ],
            "why": (
                "原实现依赖 OneBot 的 get_group_msg_history（反向分页 + message_seq "
                "游标），Jarvis 的 Python 宿主没有等价能力；/v1/session/{id} 给的是"
                "LLM 对话轮次，不是群消息。"
            ),
            "commands_dropped": list(COMMANDS),
        }

    # -- 会话历史检索 ----------------------------------------------------

    def search_history(self, query: str, *, session_id: str = "", limit: int = 10) -> dict[str, Any]:
        sid = (session_id or str(self.cfg.get("session_id") or "")).strip()
        if not sid:
            return {
                "ok": False,
                "reason": "no_session",
                "message": "没给 session_id，配置里也没设缺省会话。这个工具要在有会话上下文时用。",
            }
        if not bool(self.cfg.get("allow_session_fallback")):
            return {
                "ok": False,
                "reason": "fallback_disabled",
                "message": "会话历史回退已被配置关闭（allow_session_fallback = false）。",
            }
        if not (query or "").strip():
            return {"ok": False, "reason": "empty_query", "message": "要给一个搜索词。"}

        try:
            info = self.session_client().info(sid)
        except SessionError as exc:
            return {"ok": False, "reason": "session_error", "message": str(exc)}

        if not info.get("exists"):
            return {
                "ok": False,
                "reason": "not_found",
                "message": f"会话 {sid} 不存在（后端按幂等口径回 exists=false，不是报错）。",
            }

        turns = info.get("turns") if isinstance(info.get("turns"), list) else []
        hits = search_turns(turns, query, limit=limit)
        summary = info.get("summary") if isinstance(info.get("summary"), dict) else None

        payload: dict[str, Any] = {
            "ok": True,
            "session_id": str(info.get("session_id") or sid),
            "turn_count": int(info.get("turn_count") or len(turns)),
            "hits": hits,
            "hit_count": len(hits),
            "message": format_hits(hits),
            "searched_scope": "jarvis_session_turns",
        }
        if summary:
            # 更早的历史被压缩成摘要了 —— 它也可能命中，但没法给到具体轮次。
            text = str(summary.get("text") or "")
            payload["summary"] = {
                "covered_turns": int(summary.get("covered_turns") or 0),
                "matched": bool(query in text),
                "text": text[:500],
            }
        return payload

    # -- 工具 ------------------------------------------------------------

    @tool(
        "msg_search_history",
        "在 Jarvis 的会话历史里检索一段对话：用户和 assistant 说过的话都会搜，"
        "按时间倒序返回命中的轮次。用户在问「我们之前是不是聊过 X」「刚才那句原话是什么」时用它。"
        "注意它搜的是 LLM 对话历史，不是 QQ 群里的原始消息。",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "要搜的文本（子串匹配）"},
                "session_id": {
                    "type": "string",
                    "description": "要搜哪个会话；留空则用配置里的缺省会话",
                },
                "limit": {"type": "integer", "description": "最多返回几条（缺省 10）"},
            },
            "required": ["query"],
        },
    )
    def tool_search(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        spec = args or {}
        try:
            limit = int(spec.get("limit") or 10)
        except (TypeError, ValueError):
            limit = 10
        return self.search_history(
            str(spec.get("query") or ""),
            session_id=str(spec.get("session_id") or ""),
            limit=max(1, min(limit, 50)),
        )

    @tool(
        "msg_search_capability",
        "报告群消息搜索能力现状：Jarvis 里哪些能做、哪些缺。"
        "用户问「你能帮我翻群聊天记录吗」「能不能引用那条消息」时用它，"
        "它会如实说明缺口而不是假装能查。",
        {"type": "object", "properties": {}},
    )
    def tool_capability(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.capability_report()

    @tool(
        "msg_search_find_nth",
        "在一批消息里找「倒数第 N 条」符合条件的那条（按 id 或按文本）。"
        "给定的是消息数组时用它；跨页累计请用返回值里的 hits_seen。",
        {
            "type": "object",
            "properties": {
                "messages": {
                    "type": "array",
                    "description": "消息数组，每项形如 {message_id, message:[{type,data}]}",
                    "items": {"type": "object"},
                },
                "target_id": {"type": "string", "description": "找 @ 了这个 id 的消息"},
                "target_text": {"type": "string", "description": "找含这段文本的消息"},
                "nth": {"type": "integer", "description": "倒数第几条（从 1 起）"},
                "skip_message_id": {"type": "string", "description": "跳过这条（命令自身）"},
            },
            "required": ["messages"],
        },
    )
    def tool_find_nth(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        spec = args or {}
        messages = spec.get("messages")
        if not isinstance(messages, list):
            return {"ok": False, "error": "messages 必须是数组"}
        target_id = str(spec.get("target_id") or "")
        target_text = str(spec.get("target_text") or "")
        if not target_id and not target_text:
            return {"ok": False, "error": "target_id 与 target_text 至少给一个"}
        try:
            nth = int(spec.get("nth") or 1)
        except (TypeError, ValueError):
            nth = 1
        found = find_nth_hit(
            [m for m in messages if isinstance(m, Mapping)],
            target_id=target_id,
            target_text=target_text,
            nth=nth,
            skip_message_id=str(spec.get("skip_message_id") or ""),
        )
        return {
            "ok": True,
            "message_id": found,
            "found": bool(found),
            "hits_in_batch": count_hits(
                [m for m in messages if isinstance(m, Mapping)],
                target_id=target_id,
                target_text=target_text,
                skip_message_id=str(spec.get("skip_message_id") or ""),
            ),
            "note": "这只是定位；Jarvis 里没有引用发送能力，拿到的 id 无法转成 Reply。",
        }