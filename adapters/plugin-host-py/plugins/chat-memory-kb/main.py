"""聊天记录 → 每日按话题/按用户总结 → 写入知识库（由
`astrbot_plugin_chat_memory_kb` v1.1.0 移植，1105 行）。

# 原插件解决什么问题

让机器人在知识库里长出自己的长期记忆：

1. **采集**：把群聊 / 私聊的每条消息（含机器人自己的回复）落成
   `logs/<会话>/<日期>.jsonl`。图片走视觉模型转成文字描述一起存 ——
   否则「昨天那张截图」永远回忆不起来。
2. **总结**：每天 23:50 把当天记录按**话题**拆开用模型总结，长记录自动分段。
3. **归档**：产出四类文档写进知识库 ——
   - `{日期}_话题_{标题}_{用户1_用户2}.md`（每个话题一份）
   - `{日期}_用户_{名字}.md`（每位用户当天一份）
   - `{名字}_记忆档案.md`（滚动长期档案）
   - `{日期}_{会话}_日总结.md`（总览）
4. **检索注入**：对话时按「正常知识库流程」判断要不要检索，要才检索并注入。
5. **工具**：`search_chat_memory` / `recall_user_profile`。

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| `APScheduler` + `CronTrigger` | 每天 23:50 定时总结；启动时还要 `_catchup` 补停机期间漏的 |
| `context.kb_manager`（多库 + 自动建库） | `_get_kb()`：按 `kb_id` 找 → 按 `kb_name` 找 → 都没有就 `create_kb()` 并把新 id 写回配置 |
| `kb.list_documents(offset, limit, search)` | 内核默认 `limit=100` 会**静默截断**，所以要写 10 页 × 200 条的翻页循环 |
| `kb.get_chunks_by_doc_id(doc_id, limit=500)` | 「读一份文档的正文」只能靠拼分块 —— 知识库没有「取文档全文」的 API |
| `context.get_all_providers()` / `llm_generate` | 图片理解与总结各要一条模型通路 |
| `sp.session_get(umo, "kb_config")` + `cmd_config` 顶层键 | 「这次要不要检索」要看会话配置再退回全局配置，两级 |
| `filter.on_llm_request` | 注入记忆的地方 |
| `get_astrbot_data_path()` | `logs/` 与 `state.json` |

`_kb_needed()` 那段最能说明问题：它要读**会话级** `kb_config.kb_ids`、
再读**全局** `kb_config.kb_names`、再读 `kb_agentic_mode`，三个来源拼一个
「要不要检索」的判定 —— 因为内核把这件事拆在三个地方。

# 在 Jarvis 里换成什么做法

| 原实现 | Jarvis | 差异 |
|---|---|---|
| `APScheduler` 每日 23:50 | `chatmem_run(scope=...)` 工具 + **间隔检查** | 宿主没有调度器（见下） |
| `_catchup` 补 3 天 | `chatmem_run` 支持 `days` 参数 | 同一条通路 |
| 多库 + `create_kb` | **单库**，`kb_name` / `kb_id` 删掉 | `/v1/kb/*` 只有一个库 |
| 翻页 `list_documents(offset, limit)` | `GET /v1/kb/documents` 一次给全部 | 不分页 |
| `get_chunks_by_doc_id` 拼正文 | `GET /v1/kb/documents/{id}`（带前 5 块预览）+ `search` 按 `doc_id` 限定 | **语义不同**（见「缺什么 2」） |
| `_upsert_doc`（按名删再传） | `delete_by_title` + `upload_document` | 同口径：先删后传 |
| `llm_generate` 总结 | `chatmem_polish(day, payload)` 回填 | 内核才是能调模型的那方 |
| `on_llm_request` 注入 | `system_append`（`Modified` payload 字段） | **协议原生支持**，不用改 messages |
| `sp.session_get` 门控 | 配置项 `inject_scope` + 工具参数 | 见「缺什么 3」 |

## 「每日」怎么在没有调度器的情况下做

宿主没有 `APScheduler`，也**不该**让插件自己起线程定时。做成：

```
chatmem_run(force=false)
  → 读 state.last_summary_at
  → now - last < interval_hours 且没 force → 直接返回「还没到点」
  → 否则：扫 logs/<会话>/<日期>.jsonl → 分段 → 产出总结任务
```

**严格定时需要内核 cron 调用 `chatmem_run`。** README 与 `chatmem_status`
的 `scheduler_supported=false` 都写清了。

好处不只是「宿主没调度器」：`last_summary_at` 落盘以后，**重启不会重跑**
（原实现的 `_catchup` 会重跑，靠 `state.days` 去重），也不会因为一次跑一半
就永久漏掉 —— `chatmem_run` 是幂等的（同名文档先删后传）。

## 总结这一步同样交出去

原实现 `_call_llm(SUMMARIZE_SYSTEM, transcript)` 直接调模型。Jarvis 的插件
没有这条通路，所以：

```
chatmem_run(days=[...])     → 对每个会话产出 transcript + 分段 + prompt
   ↓ 内核拿 prompt 调模型（要它输出 JSON 的 topics 数组）
chatmem_polish(day, results) → 吃模型返回的 topics，生成四类文档并上传
```

`_extract_json` 的三级兜底（代码围栏 → 整体 `json.loads` → 首尾大括号）逐字保留，
因为模型返回裸 JSON 的比例并不高。

## 文档命名约定必须与 `kb_topic_ask` 严格一致

`kb_topic_ask` 靠**文档名子串匹配**找「这个用户的话题记录」。所以命名规则
是跨插件的契约：

```
{yyyymmdd}_话题_{标题}_{用户1_用户2}.md
{yyyymmdd}_用户_{名字}.md
{名字}_记忆档案.md
{yyyymmdd}_{会话}_日总结.md
```

`safe_name()` 的清洗正则与截断长度（默认 20）也和 `kb_topic_ask` 逐字一致 ——
不一致会让子串匹配失配，表现为「有记录但召不回」。

# 状态

`partial`：

- **采集**（记录落盘、排除会话、私聊开关、图片描述位、`/` 开头过滤）—— complete
- **分段**、**四类文档拼装**、**命名约定**、**去重与先删后传** —— complete
- **间隔检查与幂等** —— complete
- **summarize**（调模型）—— 需要内核，`chatmem_polish` 回填
- **注入** —— `system_append` 原生支持，但「要不要注入」的门控简化了（见「缺什么 3」）

# ⚠️ 缺什么（四条）

1. **没有调度器**。见上。严格定时需内核 cron。
2. **知识库没有「取文档全文」的 API**。`GET /v1/kb/documents/{id}` 只给前 5 块预览。
   原实现靠 `get_chunks_by_doc_id(limit=500)` 拼正文，这里只能用
   `search(doc_id=...)` 间接取（命中关键词才拿得到）。所以
   **「读旧档案再合并」这一步降级**：`chatmem_polish` 的滚动档案走
   「旧档案按标题前缀 + 检索片段近似」，拿不到全文时退化成「只写当天新增」
   —— 不会丢信息，但档案不会越滚越全。`chatmem_status` 的
   `full_doc_read_supported=false` 如实报。
3. **「要不要检索」的门控简化了**。原实现读会话级 `kb_config` + 全局
   `kb_names` + `agentic_mode` 三处。Jarvis 的钩子 payload 不带会话配置，
   所以门控退成：`inject_enabled` 开关 + `inject_min_chars` 最短查询长度 +
   `inject_stages`（只在哪些 `stage` 注入）。这是**保守**方向（宁可少注入）。
4. **模型调用**。见上。
"""

from __future__ import annotations

import json
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

_PLUGIN_DIR = Path(__file__).resolve().parent
_SHARED = _PLUGIN_DIR.parent / "_shared"
for _p in (str(_PLUGIN_DIR), str(_SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, str(_p))

import kb_client  # noqa: E402
import plugin_config  # noqa: E402
from plugin_api import Continue, Modified, hook, plugin, tool  # noqa: E402

PLUGIN_ID = "chat-memory-kb"
VERSION = "1.1.0"
_MAIN_FILE = __file__

#: 写作前缀。与 `kb_topic_ask` 的匹配约定无关（那边按 `_话题_` / `_用户_` 匹配），
#: 但前缀能让孤儿排查区分「本插件写的」与「人工投稿的」。
#: 命名规约里的日期前缀 `yyyymmdd_` **必须在最前**，否则 `kb_topic_ask`
#: 的 `_date_from_doc_name` 取不到日期。
DEFAULT_PREFIX = "chatmem_"

#: 四类文档的后缀（与 `kb_topic_ask.core.gate` 逐字一致）。
TOPIC_MARK = "话题"
USER_MARK = "用户"
PROFILE_SUFFIX = "记忆档案"
OVERVIEW_MARK = "日总结"

#: 记忆注入块的定界符。
MEMORY_HEADER = (
    "【长期记忆 · 历史聊天知识库】以下是从历史聊天中检索到的相关记忆，回答时可以自然地参考："
)
MEMORY_FOOTER = "【长期记忆结束】"

#: 总结用的 system prompt（原实现的 `SUMMARIZE_SYSTEM`，逐字保留）。
SUMMARIZE_SYSTEM = (
    "你是聊天记录归档员，任务是把一天的群聊/私聊整理成「日后能靠它回忆起当时发生了什么」的长期记忆。\n"
    "输入每行格式为「HH:MM:SS 发言者: 内容」；若该条消息带图片，会在内容后附"
    "「[图片：<视觉模型对该图的详细描述>]」，这是图片的真实内容，必须当作聊天内容一并理解，"
    "不要忽略、不要写成「发了张图」。\n\n"
    "请按话题拆分，并严格遵守：\n"
    "1. 覆盖完整：所有消息都要归入某个话题，不得遗漏；寒暄、斗图、表情包互动也要保留为话题。\n"
    "2. 标题要具体：title 用 8~16 字，必须体现**这件事到底是什么**，"
    "禁止「群组闲聊」「寒暄互动」「日常聊天」这类空洞标题——要写成"
    "「讨论雷电将军抽卡配队」「吐槽道法课没人听」「分享原神新版本截图」这种可检索的具体说法。\n"
    "3. 总结要有信息量：summary 用 4~8 句、约 150~350 字，必须写清：\n"
    "   · 起因/背景是什么；\n"
    "   · 具体聊了哪些内容（涉及的人名、游戏名、作品名、地点、数字、结论都要写出来）；\n"
    "   · 有没有分歧、笑点、结论或待办；\n"
    "   · 图片/截图里出现了什么（若该话题有图片，必须在 summary 里说明图片内容）。\n"
    "   禁止写「大家聊得很开心」「内容比较零散」这类没有信息的填充句。\n"
    "4. 引用原话：quotes 里挑 1~3 条最有代表性/最好笑的原始发言，逐字照抄（不要改写），"
    "格式「发言者: 原话」，每条不超过 60 字。\n"
    "5. 关键细节：details 用 2~6 条短句列出可检索的事实点"
    "（如「张三说周五要考高数」「群里在传一个新表情包」），每条不超过 40 字。\n"
    "6. 参与者：users 列出该话题的发言者名字（用记录里的名字）。\n"
    "7. 用户画像：user_facts 记录每人长期有效的信息（喜好/计划/事件/承诺/关系/状态），"
    "每人最多 4 条，写得具体（「喜欢雷电将军，攒了 80 抽」而不是「喜欢游戏」）。\n"
    "8. 关键词：keywords 给 4~10 个便于日后检索的词（人名、作品名、事件名、梗名）。\n"
    "9. 图片索引：image_notes 列出该话题涉及的图片内容一句话摘要，没有就留空数组。\n\n"
    '只输出 JSON：{"topics":[{"title":"...","time":"HH:MM-HH:MM","users":["..."],'
    '"summary":"...","quotes":["..."],"details":["..."],"user_facts":{"用户":["..."]},'
    '"keywords":["..."],"image_notes":["..."]}]}\n'
    '若整段确实毫无信息量，输出 {"topics":[]}'
)

#: 图片描述的 prompt（原实现 `IMAGE_CAPTION_PROMPT`，逐字保留 —— 这段提示词是
#: 实测调出来的，换措辞会让描述质量掉下来）。
IMAGE_CAPTION_PROMPT = (
    "请用中文描述这张图片，用于日后检索与回忆。要求：\n"
    "1. 先一句话说明这是什么（截图/照片/表情包/二次元插画/图表等）；\n"
    "2. 描述画面主体：人物/角色、场景、动作、明显情绪；\n"
    "3. 若是游戏或软件界面，说明是什么软件/游戏、界面上有哪些元素、正在发生什么；\n"
    "4. 若是表情包/梗图，说明它的梗与想表达的情绪；\n"
    "5. 如果画面里有清晰的大字标题/公告/数值，原样抄下来；\n"
    "   若看不清文字，就说明「文字模糊」即可，**不要编造文字内容**。\n"
    "只输出描述正文，不要客套话，不要超过 200 字。"
)

#: 滚动档案合并用的 system prompt。
PROFILE_SYSTEM = (
    "你是记忆档案管理员。把某位用户的旧记忆档案与今日新增要点合并为一份新的档案 Markdown。"
    "要求：保留仍然有效的旧信息；新增内容所属日期会标注在输入中，合并时带上该日期；"
    "删除明显过时或重复的内容；用「## 小节 + 列表」组织（如 喜好/重要事件/近况/约定）；"
    "总长度不超过900字；直接输出档案正文，不要任何解释。"
)

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "logs_dir": "var/logs",
    "state_path": "var/state.json",
    "summary_interval_hours": 24,
    "summary_scope": "today",
    "timezone_offset_hours": 8,
    "record_images": True,
    "record_private": True,
    "exclude_sessions": [],
    "min_session_messages": 1,
    "max_topics_per_day": 0,
    "max_transcript_chars": 30000,
    "write_topic_files": True,
    "write_user_files": True,
    "profile_rollup": True,
    "inject_enabled": True,
    "inject_top_k": 5,
    "inject_min_chars": 2,
    "inject_stages": ["decide"],
    "tool_max_chars": 4000,
    "kb_base_url": kb_client.DEFAULT_BASE_URL,
    "kb_api_key": "",
    "request_timeout": 15.0,
}

#: 文档名前缀：`yyyymmdd_` 或 `名字_`。
_DATE_PREFIX_RE = re.compile(r"^(\d{8})_")


# ---------------------------------------------------------------------------
# 名字清洗（必须与 kb_topic_ask.core.gate.safe_name 逐字一致）
# ---------------------------------------------------------------------------

_SAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t ]+')


def safe_name(text: Any, max_len: int = 20) -> str:
    """把任意文本转成文件名安全片段。

    **默认 `max_len=20` 是跨插件契约**：`kb_topic_ask` 也用 20 做子串匹配，
    改一个就会失配。
    """
    cleaned = _SAFE_NAME_RE.sub("_", str(text or "")).strip("._ ")
    return (cleaned or "未知")[:max_len]


# ---------------------------------------------------------------------------
# JSON 提取
# ---------------------------------------------------------------------------


def extract_json(text: str) -> Any:
    """从模型回复里尽力抠出 JSON。

    三级兜底（原实现 `_extract_json`）：

    1. 代码围栏 ```json ... ```
    2. 整体 `json.loads`
    3. 首个 `{` 到末个 `}` 之间

    为什么三级都要：模型返回裸 JSON 的比例不高，常带「好的，这是结果：」
    前缀；而只做围栏提取会在它不围栏时全失败。
    """
    raw = (text or "").strip()
    match = re.search(r"```(?:json)?\s*(.+?)```", raw, re.S)
    if match:
        raw = match.group(1).strip()
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        pass
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(raw[start : end + 1])
        except (ValueError, TypeError):
            return None
    return None


# ---------------------------------------------------------------------------
# 采集：记录
# ---------------------------------------------------------------------------


def record_line(
    *,
    text: str,
    user: str,
    session: str = "",
    uid: str = "",
    role: str = "user",
    images: Sequence[str] = (),
    at: str = "",
    max_text: int = 1500,
    max_bot_text: int = 600,
) -> dict[str, Any]:
    """把一条消息转成记录行。原实现的 `_append_log` 记录形状。

    两个截断长度是刻意的：用户消息 1500 字（要留够上下文），机器人回复
    600 字（它只是「互动痕迹」，不是主要信息源）。

    ``s`` 字段存**原始会话名**：落盘目录名被 `safe_name` 洗过（`qq:1` → `qq_1`），
    只看目录名已经拿不回原会话了。原实现也存了 `s`，保留它。
    """
    cap = max_bot_text if role == "bot" else max_text
    return {
        "t": at or datetime.now().strftime("%H:%M:%S"),
        "s": str(session or ""),
        "role": role,
        "user": str(user or ""),
        "uid": str(uid or ""),
        "text": str(text or "")[:cap],
        "images": [str(x) for x in (images or ()) if str(x).strip()],
    }


def is_skippable(text: str, images: Sequence[str] = ()) -> bool:
    """这条消息该不该跳过。

    两个条件（原实现同）：

    - **空消息**：既没文字也没图片 —— 记下来只会污染总结
    - **指令**：以 `/` 开头。指令是「操作」不是「聊天内容」，进总结会变成噪音
    """
    body = str(text or "").strip()
    if not body and not images:
        return True
    if body.startswith("/"):
        return True
    return False


def session_excluded(session: str, patterns: Iterable[str]) -> bool:
    """会话是否在排除名单里。按**前缀**匹配（原实现 `startswith`）。"""
    text = str(session or "")
    for pattern in patterns or ():
        marker = str(pattern or "").strip()
        if marker and text.startswith(marker):
            return True
    return False


class LogStore:
    """``logs/<会话>/<日期>.jsonl``。追加写，读时按时间排序。

    为什么用 JSONL 而不是一个 JSON：追加是 O(1)，而且一行坏了只丢一行。
    原实现同口径。
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def path_for(self, session: str, day: str) -> Path:
        return self.root / safe_name(session, 120) / f"{day}.jsonl"

    def append(self, session: str, day: str, record: Mapping[str, Any]) -> Path:
        path = self.path_for(session, day)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(dict(record), ensure_ascii=False) + "\n")
        return path

    def read_day(self, session: str, day: str) -> list[dict[str, Any]]:
        """读某会话某天的记录，按 ``t`` 排序。

        坏行跳过（原实现同）：一条被截断的行不该让整天的总结失败。
        """
        path = self.path_for(session, day)
        if not path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        try:
            raw = path.read_bytes().decode("utf-8", "replace")
        except OSError:
            return []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                rows.append(item)
        rows.sort(key=lambda r: str(r.get("t", "")))
        return rows

    def sessions(self) -> list[str]:
        """所有出现过记录的会话名（目录名）。"""
        if not self.root.is_dir():
            return []
        return sorted(p.name for p in self.root.iterdir() if p.is_dir())

    def days_of(self, session: str) -> list[str]:
        directory = self.root / session
        if not directory.is_dir():
            return []
        return sorted(p.stem for p in directory.glob("*.jsonl"))

    def available_days(self) -> list[str]:
        """所有会话里出现过的日期（去重升序）。"""
        days: set[str] = set()
        for session in self.sessions():
            days.update(self.days_of(session))
        return sorted(days)


# ---------------------------------------------------------------------------
# 转写与分段
# ---------------------------------------------------------------------------


def line_of(record: Mapping[str, Any]) -> str:
    """一条记录 → 一行转写。格式：``HH:MM:SS 发言者: 内容 [图片：描述]``。

    图片描述**拼在正文后面**而不是单独一行 —— 模型看到「这句话 + 这张图」
    才能把图和话题关联起来（原实现的 `_summarize_session` 同）。
    """
    body = str(record.get("text") or "")
    for desc in record.get("images") or ():
        body += f" [图片：{desc}]"
    return f"{record.get('t', '')} {record.get('user', '?')}: {body}"


def build_transcript(
    records: Sequence[Mapping[str, Any]],
    *,
    max_chars: int = 30000,
) -> list[list[str]]:
    """把记录切成若干段，每段字符数不超过 `max_chars`。

    原实现按行累加、超了就切。**不拆行** —— 一条消息被拆两半会让模型看到
    两个残句，它可能把同一件事总结成两个话题。

    返回「若干段，每段是行列表」。空记录返回空列表。
    """
    chunks: list[list[str]] = []
    current: list[str] = []
    size = 0
    limit = max(1, int(max_chars))
    for record in records:
        line = line_of(record)
        current.append(line)
        size += len(line) + 1
        if size >= limit:
            chunks.append(current)
            current = []
            size = 0
    if current:
        chunks.append(current)
    return chunks


def build_summary_prompt(
    session: str,
    day: str,
    lines: Sequence[str],
    *,
    system: str = SUMMARIZE_SYSTEM,
) -> dict[str, Any]:
    """一段转写 → 一个总结任务（system + user）。"""
    user = f"会话: {session}\n日期: {day}\n\n聊天记录：\n" + "\n".join(lines)
    return {"system": system, "user": user, "session": session, "day": day, "lines": len(lines)}


# ---------------------------------------------------------------------------
# 四类文档拼装
# ---------------------------------------------------------------------------


def topic_doc(
    session: str,
    day: str,
    topic: Mapping[str, Any],
    *,
    ts: str = "",
) -> dict[str, str]:
    """一个话题一份文档。原实现 `_topic_doc` 逐行保留。

    **标题里的参与用户不能省**：`kb_topic_ask` 靠「文档名包含用户名」找到
    「这个用户的话题记录」。省了它，那个插件的召回就全空。
    """
    title = str(topic.get("title") or "杂记")
    users = [str(u) for u in (topic.get("users") or []) if str(u).strip()]
    # max_len=20 必须显式传，与 kb_topic_ask.safe_name 的默认值严格一致，
    # 否则子串匹配会因截断长度不同而失配。
    user_part = "_".join(safe_name(u, 20) for u in users)
    # 日期前缀在最前：kb_topic_ask 的 `_date_from_doc_name` 用 `^(\d{8})_`。
    base = f"{day.replace('-', '')}_{TOPIC_MARK}_{safe_name(title, 20)}"
    name = f"{base}_{user_part}.md" if user_part else f"{base}.md"

    lines = [f"# {title}", ""]
    lines.append(f"- 日期: {day}")
    lines.append(f"- 来源会话: {session}")
    if topic.get("time"):
        lines.append(f"- 时间: {topic['time']}")
    lines.append(f"- 相关用户: {'、'.join(users) or '群友'}")
    keywords = topic.get("keywords") or []
    if keywords:
        lines.append(f"- 关键词: {'、'.join(str(k) for k in keywords)}")
    lines += ["", "## 内容总结", str(topic.get("summary") or "").strip() or "（无）"]

    details = [str(d) for d in (topic.get("details") or []) if d]
    if details:
        lines += ["", "## 关键细节"]
        lines += [f"- {d}" for d in details]

    quotes = [str(q) for q in (topic.get("quotes") or []) if q]
    if quotes:
        lines += ["", "## 原话摘录"]
        lines += [f"> {q}" for q in quotes]

    image_notes = [str(n) for n in (topic.get("image_notes") or []) if n]
    if image_notes:
        lines += ["", "## 图片内容"]
        lines += [f"- {n}" for n in image_notes]

    facts = topic.get("user_facts") or {}
    if isinstance(facts, Mapping) and facts:
        lines += ["", "## 用户相关记忆"]
        for user, items in facts.items():
            for item in items or []:
                lines.append(f"- {user}: {item}")
    lines += ["", f"> 由 {PLUGIN_ID} 于 {ts or datetime.now().strftime('%Y-%m-%d %H:%M')} 自动归档。"]
    return {"name": name, "content": "\n".join(lines)}


def user_day_doc(
    uname: str,
    day: str,
    facts: Sequence[str],
    topics: Sequence[str],
    quotes: Sequence[str] = (),
    details: Sequence[str] = (),
    *,
    ts: str = "",
) -> dict[str, str]:
    """一位用户当天一份。原实现 `_user_day_doc`。"""
    name = f"{day.replace('-', '')}_{USER_MARK}_{safe_name(uname, 20)}.md"
    lines = [f"# {uname} · {day} 聊天记录", ""]
    if topics:
        lines.append(f"- 参与话题: {'、'.join(str(t) for t in topics)}")
    lines += ["", "## 当天要点"]
    real_facts = [str(f) for f in facts if f]
    if real_facts:
        lines += [f"- {f}" for f in real_facts]
    else:
        lines.append("- （当天无长期有效信息）")
    real_details = [str(d) for d in details if d]
    if real_details:
        lines += ["", "## 相关细节"]
        lines += [f"- {d}" for d in real_details]
    real_quotes = [str(q) for q in quotes if q]
    if real_quotes:
        lines += ["", "## 原话摘录"]
        lines += [f"> {q}" for q in real_quotes]
    lines += ["", f"> 由 {PLUGIN_ID} 于 {ts or datetime.now().strftime('%Y-%m-%d %H:%M')} 自动归档。"]
    return {"name": name, "content": "\n".join(lines)}


def overview_doc(session: str, day: str, topics: Sequence[Mapping[str, Any]], *, ts: str = "") -> dict[str, str]:
    """日总结总览。原实现 `_overview_doc`。"""
    name = f"{day.replace('-', '')}_{safe_name(session, 20)}_{OVERVIEW_MARK}.md"
    lines = [f"# {day} 聊天日总结（{session}）", ""]
    for topic in topics:
        lines.append(
            f"- **{topic.get('title') or '杂记'}**（{topic.get('time', '')}）：{topic.get('summary', '')}"
        )
    lines += ["", f"> 由 {PLUGIN_ID} 于 {ts or datetime.now().strftime('%Y-%m-%d %H:%M')} 自动归档。"]
    return {"name": name, "content": "\n".join(lines)}


def profile_doc_name(uname: str) -> str:
    """滚动档案的文档名。**不带日期前缀** —— 它是「一直更新的那一份」。"""
    return f"{safe_name(uname, 20)}_{PROFILE_SUFFIX}.md"


def merge_profile_text(
    uname: str,
    day: str,
    facts: Sequence[str],
    *,
    old: str = "",
) -> str:
    """把当天要点并进旧档案。

    **模型可用时**这一步交给 `PROFILE_SYSTEM` 让模型合并（原实现）。模型不可用时
    走这里的确定性合并：保留旧内容 + 追加 `## <日期>` 小节。

    为什么保留确定性路径：档案是**会一直涨的**，某天模型挂了就直接丢当天内容
    是不可接受的。确定性合并的结果不如模型合并干净，但不会丢东西。
    """
    new_block = "\n".join(f"- {f}" for f in facts if f)
    if not old.strip():
        return f"# {uname} 记忆档案\n\n## {day}\n{new_block}"
    return f"{old.strip()}\n\n## {day}\n{new_block}"


# ---------------------------------------------------------------------------
# 聚合：topics → 四类文档
# ---------------------------------------------------------------------------


def collect_user_material(topics: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, list[str]]]:
    """从 topics 里抽出「按用户」的素材。

    三路归集（原实现 `_summarize_day` 里那段）：

    - `user_facts`：模型直接给的「某人长期有效信息」
    - `user_topics`：某人参与了哪些话题（靠 `users` 字段）
    - `user_quotes`：原话里 `名字: 原话` 形态的，按冒号前的人名归到该人名下
    - `user_details`：细节里出现了某人名字的，归给那个人

    最后一跳是**子串匹配**（`str(u) in d`）—— 粗糙，但原实现就这样。
    好处是不用让模型重复标注；坏处是「小明」会把「小明和小红」的细节也吃进去。
    """
    material: dict[str, dict[str, list[str]]] = {}

    def bucket(name: str) -> dict[str, list[str]]:
        return material.setdefault(
            name, {"facts": [], "topics": [], "quotes": [], "details": []}
        )

    for topic in topics:
        title = str(topic.get("title") or "")
        users = [str(u) for u in (topic.get("users") or []) if str(u).strip()]
        for user in users:
            if title:
                bucket(user)["topics"].append(title)

        for quote in topic.get("quotes") or ():
            text = str(quote)
            speaker = text.split(":", 1)[0].split("：", 1)[0].strip()
            if speaker:
                bucket(speaker)["quotes"].append(text)

        for detail in topic.get("details") or ():
            text = str(detail)
            for user in users:
                if user and user in text:
                    bucket(user)["details"].append(text)

        facts = topic.get("user_facts") or {}
        if isinstance(facts, Mapping):
            for user, items in facts.items():
                if isinstance(items, (list, tuple)):
                    for item in items:
                        if item:
                            bucket(str(user))["facts"].append(str(item))
    return material


def is_bot_name(name: str) -> bool:
    """机器人自己的名字不建档案（原实现 `u.startswith("机器人")`）。"""
    return str(name or "").startswith("机器人")


def build_docs(
    session: str,
    day: str,
    topics: Sequence[Mapping[str, Any]],
    *,
    write_topic_files: bool = True,
    write_user_files: bool = True,
    profile_rollup: bool = True,
    ts: str = "",
) -> list[dict[str, str]]:
    """把 topics 摊成「要写进知识库的文档」列表。**不含滚动档案**。

    滚动档案要读旧内容（`merge_profile_text(old=...)`），依赖知识库，
    所以单独走 `chatmem_polish` 的 `profiles` 分支。这里只产出「一天一档」
    的那三类 —— 它们的正文完全由 topics 决定，纯函数可测。

    顺序是刻意的：话题 → 日总览 → 用户。日总览在用户之前，因为它是
    「这一天发生了什么」的索引，之后才是按人的切片。
    """
    docs: list[dict[str, str]] = []
    if write_topic_files:
        for topic in topics:
            docs.append(topic_doc(session, day, topic, ts=ts))
    docs.append(overview_doc(session, day, topics, ts=ts))
    if write_user_files:
        material = collect_user_material(topics)
        for user in sorted(material):
            if not user or is_bot_name(user):
                continue
            data = material[user]
            docs.append(
                user_day_doc(
                    user,
                    day,
                    data["facts"],
                    data["topics"],
                    data["quotes"],
                    data["details"],
                    ts=ts,
                )
            )
    return docs


def profile_targets(topics: Sequence[Mapping[str, Any]]) -> list[tuple[str, list[str]]]:
    """需要滚动档案更新的人与他们的当天要点。"""
    material = collect_user_material(topics)
    out: list[tuple[str, list[str]]] = []
    for user in sorted(material):
        if not user or is_bot_name(user):
            continue
        facts = material[user]["facts"]
        if facts:
            out.append((user, facts))
    return out


# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------


class MemState:
    """``{last_summary_at, days: {day: timestamp}, sessions: {...}}``。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self.last_summary_at: float = 0.0
        self.days: dict[str, str] = {}
        self.load_error = ""

    def load(self) -> "MemState":
        with self._lock:
            if not self.path.is_file():
                return self
            try:
                raw = json.loads(self.path.read_bytes().decode("utf-8"))
            except (OSError, ValueError) as exc:
                self.load_error = f"状态读不出来（按空状态处理）：{exc}"
                return self
            if not isinstance(raw, dict):
                self.load_error = "状态结构异常（期望对象）"
                return self
            try:
                self.last_summary_at = float(raw.get("last_summary_at") or 0.0)
            except (TypeError, ValueError):
                self.last_summary_at = 0.0
            days = raw.get("days")
            if isinstance(days, dict):
                self.days = {str(k): str(v) for k, v in days.items()}
            return self

    def save(self) -> None:
        with self._lock:
            payload = {"last_summary_at": float(self.last_summary_at), "days": self.days}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_bytes(
                json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
            )
            tmp.replace(self.path)

    def mark_done(self, day: str, *, when: str = "") -> None:
        with self._lock:
            self.days[day] = when or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.last_summary_at = datetime.now().timestamp()


# ---------------------------------------------------------------------------
# 时间与范围
# ---------------------------------------------------------------------------


def local_now(offset_hours: float = 8.0) -> datetime:
    """按固定偏移取「本地时间」。

    为什么不用 `zoneinfo`：宿主零依赖就要能跑，而 `zoneinfo` 在部分 Windows
    Python 上需要额外装 tzdata。固定偏移对「按天归档」够用 ——
    跨时区的部署把 `timezone_offset_hours` 调一下即可。
    """
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=float(offset_hours))


def target_day(scope: str, now: datetime) -> str:
    """`today` / `yesterday` → `YYYY-MM-DD`。未知值按 today。"""
    marker = str(scope or "").strip().lower()
    if marker in ("yesterday", "prev", "昨日", "昨天"):
        return (now - timedelta(days=1)).strftime("%Y-%m-%d")
    return now.strftime("%Y-%m-%d")


def due_for_summary(
    last_at: float,
    now_ts: float,
    interval_hours: float,
) -> tuple[bool, str]:
    """该不该跑一轮总结。返回 ``(是否该跑, 原因)``。

    `interval_hours <= 0` 表示**每次都跑**（调试用）。
    """
    if interval_hours <= 0:
        return True, "间隔为 0，每次都跑"
    if last_at <= 0:
        return True, "从未跑过"
    elapsed = (now_ts - last_at) / 3600.0
    if elapsed >= interval_hours:
        return True, f"距上次 {elapsed:.1f} 小时，已超过 {interval_hours:.1f} 小时"
    return False, f"距上次 {elapsed:.1f} 小时，未到 {interval_hours:.1f} 小时"


# ---------------------------------------------------------------------------
# 注入
# ---------------------------------------------------------------------------


def build_memory_block(chunks: Sequence[Mapping[str, Any]], *, max_chars: int = 4000) -> str:
    """把检索命中拼成注入块。

    带定界符（`MEMORY_HEADER` / `MEMORY_FOOTER`）是有意的：模型需要知道
    「这段是检索来的历史，不是用户刚说的话」，否则它会把记忆当指令执行。
    """
    if not chunks:
        return ""
    lines = [MEMORY_HEADER]
    used = 0
    for hit in chunks:
        title = str(hit.get("doc_title") or hit.get("doc_id") or "")
        text = str(hit.get("text") or "").strip()
        if not text:
            continue
        block = f"- 〔{title}〕{text}"
        if used + len(block) > max_chars:
            remain = max_chars - used
            if remain < 80:
                break
            block = block[:remain] + "…"
        lines.append(block)
        used += len(block)
        if used >= max_chars:
            break
    lines.append(MEMORY_FOOTER)
    return "\n".join(lines) if len(lines) > 2 else ""


def should_inject(
    text: str,
    *,
    enabled: bool = True,
    stage: str = "",
    stages: Sequence[str] = ("decide",),
    min_chars: int = 2,
) -> tuple[bool, str]:
    """这次要不要检索注入。返回 ``(是否, 原因)``。

    **保守门控**：只在指定的 `stage` 注入（缺省只 `decide`），查询太短不注入。
    理由：`summarize` 阶段注入记忆会把「总结执行结果」变成「回忆往事」，
    模型会跑题。原实现的 `_kb_needed()` 三来源判定在协议层拿不到，
    这里退成显式配置。
    """
    if not enabled:
        return False, "注入已关闭（inject_enabled = false）"
    marker = str(stage or "").strip()
    allowed = {str(s).strip() for s in (stages or ()) if str(s).strip()}
    if marker and allowed and marker not in allowed:
        return False, f"stage={marker} 不在注入阶段里（{sorted(allowed)}）"
    if len(str(text or "").strip()) < max(1, int(min_chars)):
        return False, f"查询太短（< {min_chars} 字）"
    return True, "通过"


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="每日按话题/按用户总结聊天写入知识库；对话时按正常知识库流程检索注入"
    "（采集/拼装/命名 complete，总结需内核调模型）",
    capabilities=["hooks", "tools"],
)
class ChatMemoryKbPlugin:
    """两个工具（采集 / 总结）+ 一个钩子（注入）+ 四个查询工具。"""

    def __init__(self) -> None:
        self.cfg = plugin_config.load_config(
            PLUGIN_ID,
            DEFAULTS,
            manifest_path=plugin_config.default_manifest_path(_MAIN_FILE),
        )
        logs = Path(str(self.cfg.get("logs_dir") or "var/logs"))
        if not logs.is_absolute():
            logs = _PLUGIN_DIR / logs
        state_path = Path(str(self.cfg.get("state_path") or "var/state.json"))
        if not state_path.is_absolute():
            state_path = _PLUGIN_DIR / state_path
        self.logs = LogStore(logs)
        self.state = MemState(state_path).load()
        self.clock = datetime.now

    # -- 配置 ---------------------------------------------------------------

    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled", True))

    def client(self) -> kb_client.KbClient:
        return kb_client.KbClient(
            str(self.cfg.get("kb_base_url") or kb_client.DEFAULT_BASE_URL),
            api_key=str(self.cfg.get("kb_api_key") or ""),
            timeout=float(self.cfg.get("request_timeout") or 15.0),
        )

    def now(self) -> datetime:
        return local_now(float(self.cfg.get("timezone_offset_hours") or 8))

    # -- 工具：采集 ---------------------------------------------------------

    @tool(
        "chatmem_record",
        "记录一条聊天消息到当天的日志（供每日总结用）。内核在 on_turn_end 或适配器"
        "收到消息时调用。指令（以 / 开头）与空消息会被跳过。",
        {
            "type": "object",
            "properties": {
                "session": {"type": "string", "description": "会话标识"},
                "text": {"type": "string", "description": "消息正文"},
                "user": {"type": "string", "description": "发言人展示名"},
                "uid": {"type": "string", "description": "发言人 id"},
                "role": {"type": "string", "description": "user 或 bot"},
                "images": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "图片的文字描述（由视觉模型产出）",
                },
                "day": {"type": "string", "description": "覆盖日期 YYYY-MM-DD（缺省今天）"},
            },
            "required": ["session"],
        },
    )
    def tool_record(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        if not self.enabled():
            return {"ok": False, "reason": "disabled", "message": "聊天记忆未启用。"}
        session = str(data.get("session") or "").strip()
        if not session:
            return {"ok": False, "reason": "no_session", "message": "缺少 session。"}

        patterns = self.cfg.get("exclude_sessions") or []
        if session_excluded(session, patterns):
            return {"ok": True, "skipped": True, "reason": "excluded", "message": f"会话 {session} 在排除名单里。"}

        role = str(data.get("role") or "user").strip()
        images = [str(x) for x in (data.get("images") or []) if str(x).strip()]
        text = str(data.get("text") or "")

        if is_skippable(text, images):
            return {"ok": True, "skipped": True, "reason": "skippable", "message": "空消息或指令，已跳过。"}

        if not bool(self.cfg.get("record_images", True)) and images:
            images = []

        day = str(data.get("day") or "").strip() or target_day("today", self.now())
        record = record_line(
            text=text,
            user=str(data.get("user") or ""),
            session=session,
            uid=str(data.get("uid") or ""),
            role=role,
            images=images,
            at=self.now().strftime("%H:%M:%S"),
        )
        path = self.logs.append(session, day, record)
        return {
            "ok": True,
            "skipped": False,
            "day": day,
            "session": session,
            "path": str(path),
            "images": len(images),
            "message": f"已记录到 {day}（{role}）。",
        }

    # -- 工具：总结 ---------------------------------------------------------

    @tool(
        "chatmem_run",
        "跑一轮每日总结：扫当天日志、按会话分段、产出总结任务（prompt）。"
        "未到配置间隔时（summary_interval_hours）直接返回，force=true 强制跑。"
        "严格定时需要内核 cron 每天调一次。",
        {
            "type": "object",
            "properties": {
                "force": {"type": "boolean", "description": "忽略间隔强制跑"},
                "scope": {"type": "string", "description": "today / yesterday"},
                "days": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "直接指定日期列表（YYYY-MM-DD），覆盖 scope",
                },
            },
        },
    )
    def tool_run(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        if not self.enabled():
            return {"ok": False, "reason": "disabled", "message": "聊天记忆未启用。"}

        now = self.now()
        interval = float(self.cfg.get("summary_interval_hours") or 24)
        if not bool(data.get("force")):
            due, why = due_for_summary(self.state.last_summary_at, now.timestamp(), interval)
            if not due:
                return {
                    "ok": True,
                    "ran": False,
                    "reason": "not_due",
                    "message": f"还没到总结时间：{why}。要立即跑请用 force=true。",
                    "next_hint": f"间隔 {interval:.1f} 小时",
                }

        explicit = data.get("days")
        if isinstance(explicit, list) and explicit:
            days = [str(d).strip() for d in explicit if str(d).strip()]
        else:
            days = [target_day(str(data.get("scope") or self.cfg.get("summary_scope") or "today"), now)]

        min_messages = max(1, int(self.cfg.get("min_session_messages") or 1))
        max_chars = max(1000, int(self.cfg.get("max_transcript_chars") or 30000))
        max_topics = int(self.cfg.get("max_topics_per_day") or 0)

        tasks: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        for day in days:
            for session in self.logs.sessions():
                records = self.logs.read_day(session, day)
                if len(records) < min_messages:
                    if records:
                        skipped.append(
                            {"session": session, "day": day, "reason": f"只有 {len(records)} 条，低于 {min_messages}"}
                        )
                    continue
                chunks = build_transcript(records, max_chars=max_chars)
                for index, lines in enumerate(chunks):
                    task = build_summary_prompt(session, day, lines)
                    task["limit"] = max_topics
                    task["chunk"] = index
                    task["chunks"] = len(chunks)
                    tasks.append(task)

        if not tasks:
            # **不记「已归档」**：这一天可能只是还没有消息（现在是上午，或者
            # 日志刚被清过）。记了以后当天的消息就再也不会被总结 —— 那是最难
            # 发现的静默丢数据。
            return {
                "ok": True,
                "ran": True,
                "days": days,
                "tasks": [],
                "skipped": skipped,
                "message": f"{'、'.join(days)} 没有可总结的聊天记录。",
            }

        return {
            "ok": True,
            "ran": True,
            "days": days,
            "needs_model": True,
            "tasks": tasks,
            "skipped": skipped,
            "message": (
                f"已产出 {len(tasks)} 个总结任务。把每个 task 的 system/user 交给模型，"
                "再把返回的 topics 传给 chatmem_polish。"
            ),
        }

    @tool(
        "chatmem_polish",
        "把模型总结出的 topics 落成四类文档并写入知识库：话题文档 / 日总览 /"
        "用户当天文档 / 用户滚动档案。同名文档先删后传。",
        {
            "type": "object",
            "properties": {
                "session": {"type": "string", "description": "会话标识"},
                "day": {"type": "string", "description": "日期 YYYY-MM-DD"},
                "topics": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "模型输出的 topics 数组",
                },
                "model_output": {
                    "type": "string",
                    "description": "模型原文（给了就自己抠 JSON，优先于 topics）",
                },
            },
            "required": ["session", "day"],
        },
    )
    def tool_polish(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        session = str(data.get("session") or "").strip()
        day = str(data.get("day") or "").strip()
        if not session or not day:
            return {"ok": False, "reason": "bad_args", "message": "需要 session 与 day。"}

        topics = data.get("topics")
        if isinstance(data.get("model_output"), str) and data["model_output"].strip():
            parsed = extract_json(str(data["model_output"]))
            if isinstance(parsed, Mapping) and isinstance(parsed.get("topics"), list):
                topics = parsed["topics"]
            elif isinstance(parsed, list):
                topics = parsed
        if not isinstance(topics, list):
            return {"ok": False, "reason": "bad_topics", "message": "topics 必须是数组（或给 model_output）。"}

        clean_topics = [dict(t) for t in topics if isinstance(t, Mapping) and (t.get("summary") or t.get("title"))]
        limit = int(self.cfg.get("max_topics_per_day") or 0)
        if limit > 0:
            clean_topics = clean_topics[:limit]

        if not clean_topics:
            return {
                "ok": True,
                "written": 0,
                "message": "模型判定这段没有信息量（topics 为空），不写任何文档。",
            }

        docs = build_docs(
            session,
            day,
            clean_topics,
            write_topic_files=bool(self.cfg.get("write_topic_files", True)),
            write_user_files=bool(self.cfg.get("write_user_files", True)),
            profile_rollup=bool(self.cfg.get("profile_rollup", True)),
        )

        written: list[dict[str, Any]] = []
        errors: list[str] = []
        client = self.client()
        for doc in docs:
            outcome = self._upsert(client, doc["name"], doc["content"])
            if outcome is None:
                errors.append(f"{doc['name']}: 写入失败")
            else:
                written.append(outcome)

        profiles: list[dict[str, Any]] = []
        if bool(self.cfg.get("profile_rollup", True)):
            for user, facts in profile_targets(clean_topics):
                old = self._read_doc(client, profile_doc_name(user))
                body = merge_profile_text(user, day, facts, old=old)
                outcome = self._upsert(client, profile_doc_name(user), body)
                if outcome is None:
                    errors.append(f"档案 {user}: 写入失败")
                else:
                    profiles.append(outcome)

        self.state.mark_done(day)
        self.state.save()
        return {
            "ok": True,
            "session": session,
            "day": day,
            "topics": len(clean_topics),
            "written": len(written),
            "profiles": len(profiles),
            "errors": errors,
            "docs": written,
            "message": (
                f"{day} 归档完成：{len(clean_topics)} 个话题、{len(written)} 份文档、"
                f"{len(profiles)} 份档案"
                + (f"；{len(errors)} 项失败" if errors else "")
            ),
        }

    def _upsert(self, client: kb_client.KbClient, title: str, content: str) -> dict[str, Any] | None:
        """先删同名再传。返回 ``{title, mode, doc_id, deduped}``；失败返回 None。

        **为什么必须先删**：知识库按内容 sha256 判重。同一标题下内容变了，
        直接重传会命中「已存在那一份」（如果新内容的 sha 恰好也在库里，会
        `deduped=true` 什么都不写；如果不在，会**新建第二份同名文档**）。
        两种结果都不是「更新」。所以更新 = 删掉旧的再传新的。
        """
        try:
            kb_client.delete_by_title(client, title)
            result = client.upload_document(title, content, "md")
        except kb_client.KbDisabled:
            raise
        except kb_client.KbError:
            return None
        document = result.get("document") if isinstance(result, Mapping) else {}
        return {
            "title": title,
            "doc_id": str((document or {}).get("id") or ""),
            "deduped": bool(result.get("deduped")) if isinstance(result, Mapping) else False,
            "chunks": int((document or {}).get("chunk_count") or 0),
        }

    def _read_doc(self, client: kb_client.KbClient, title: str) -> str:
        """尽力读一份旧文档的正文。

        **这是本插件最大的降级点**：知识库没有「取全文」的 API。
        能做的是：

        1. `search(doc_id=..., query=<标题关键词>)` 拿命中片段
        2. 片段拼起来当旧内容

        拿不到时返回空串 → `merge_profile_text` 走「只写当天新增」分支
        （不丢信息，但档案不会越滚越全）。
        """
        try:
            docs = [d for d in client.list_documents() if str(d.get("title") or "") == title]
        except kb_client.KbDisabled:
            raise
        except kb_client.KbError:
            return ""
        if not docs:
            return ""
        doc_id = str(docs[0].get("id") or "")
        if not doc_id:
            return ""
        keyword = title.rsplit(".", 1)[0]
        try:
            hits = client.search(keyword, top_k=20, doc_id=doc_id)
        except kb_client.KbDisabled:
            raise
        except kb_client.KbError:
            return ""
        return "\n".join(str(h.get("text") or "") for h in hits if h.get("text"))

    # -- 工具：检索 ---------------------------------------------------------

    @tool(
        "chatmem_search",
        "在长期记忆知识库里检索历史聊天总结。用户问「之前聊过什么 / 记不记得那次」时用它。",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索语句"},
                "top_k": {"type": "integer", "description": "返回条数，缺省用配置"},
            },
            "required": ["query"],
        },
    )
    def tool_search(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        query = str(data.get("query") or "").strip()
        if not query:
            return {"ok": False, "reason": "empty_query", "message": "请提供检索语句。"}
        top_k = max(1, min(50, int(data.get("top_k") or self.cfg.get("inject_top_k") or 5)))
        try:
            hits = self.client().search(query, top_k=top_k)
        except kb_client.KbDisabled as exc:
            return {"ok": False, "reason": "kb_disabled", "message": explain_kb_error(exc)}
        except kb_client.KbError as exc:
            return {"ok": False, "reason": "kb_error", "message": explain_kb_error(exc)}
        if not hits:
            return {"ok": True, "count": 0, "hits": [], "message": "长期记忆里没有相关内容。"}
        lines = [f"命中 {len(hits)} 条："]
        for hit in hits:
            lines.append(
                f"- 〔{hit.get('doc_title')}〕第 {hit.get('chunk_ordinal')} 段："
                f"{str(hit.get('text') or '')[:120]}"
            )
        return {
            "ok": True,
            "count": len(hits),
            "hits": hits,
            "block": build_memory_block(hits, max_chars=int(self.cfg.get("tool_max_chars") or 4000)),
            "message": "\n".join(lines),
        }

    @tool(
        "chatmem_profile",
        "读某个用户的长期记忆档案。用户问「你记得我什么 / 我的档案」时用它。",
        {
            "type": "object",
            "properties": {"username": {"type": "string", "description": "用户名"}},
            "required": ["username"],
        },
    )
    def tool_profile(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        name = str(dict(args or {}).get("username") or "").strip()
        if not name:
            return {"ok": False, "reason": "bad_args", "message": "请提供用户名。"}
        title = profile_doc_name(name)
        try:
            docs = [d for d in self.client().list_documents() if str(d.get("title") or "") == title]
        except kb_client.KbDisabled as exc:
            return {"ok": False, "reason": "kb_disabled", "message": explain_kb_error(exc)}
        except kb_client.KbError as exc:
            return {"ok": False, "reason": "kb_error", "message": explain_kb_error(exc)}
        if not docs:
            return {"ok": True, "found": False, "message": f"没有找到「{name}」的记忆档案。"}
        text = self._read_doc(self.client(), title)
        return {
            "ok": True,
            "found": True,
            "doc_id": str(docs[0].get("id") or ""),
            "title": title,
            "text": text[: int(self.cfg.get("tool_max_chars") or 4000)],
            "partial": True,
            "message": (
                f"「{name}」的档案（片段拼接，非全文）：\n{text[: int(self.cfg.get('tool_max_chars') or 4000)]}"
                if text
                else f"「{name}」有档案，但知识库取不到正文片段。"
            ),
        }

    @tool(
        "chatmem_status",
        "聊天记忆的自身状态：开关、日志目录与条数、最近归档日期、注入配置、"
        "以及当前有哪些能力降级。排查「summary 没跑 / 记忆召不回」时用它。",
        {"type": "object", "properties": {}},
    )
    def tool_status(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        sessions = self.logs.sessions()
        days = self.logs.available_days()
        today = target_day("today", self.now())
        per_session = {}
        for session in sessions:
            per_session[session] = len(self.logs.read_day(session, today))
        info: dict[str, Any] = {
            "ok": True,
            "enabled": self.enabled(),
            "logs_dir": str(self.logs.root),
            "logs_dir_exists": self.logs.root.is_dir(),
            "sessions": len(sessions),
            "session_names": sessions[:20],
            "days": len(days),
            "latest_day": days[-1] if days else "",
            "today": today,
            "today_records": per_session,
            "last_summary_at": self.state.last_summary_at,
            "summary_interval_hours": float(self.cfg.get("summary_interval_hours") or 24),
            "archived_days": len(self.state.days),
            "inject_enabled": bool(self.cfg.get("inject_enabled", True)),
            "inject_stages": list(self.cfg.get("inject_stages") or []),
            # -- 降级项，如实报
            "scheduler_supported": False,
            "full_doc_read_supported": False,
            "session_config_gate_supported": False,
        }
        if self.state.load_error:
            info["state_error"] = self.state.load_error
        notes: list[str] = []
        if not info["logs_dir_exists"]:
            notes.append("日志目录还不存在：还没有任何消息被采集")
        if not info["scheduler_supported"]:
            notes.append("宿主无调度器：严格定时需内核 cron 每天调 chatmem_run")
        notes.append("知识库没有取全文 API：滚动档案只能读检索片段（档案不会越滚越全）")
        notes.append("「要不要检索」退化为 inject_enabled + inject_stages（原实现读会话级 kb_config）")
        try:
            info["kb"] = self.client().stats()
            info["kb_available"] = True
        except kb_client.KbDisabled as exc:
            info["kb_available"] = False
            info["kb_note"] = explain_kb_error(exc)
            notes.insert(0, "知识库未启用：总结能产出文档，但写不进去")
        except kb_client.KbError as exc:
            info["kb_available"] = False
            info["kb_note"] = explain_kb_error(exc)
            notes.insert(0, "知识库调用失败：写不进去")
        info["notes"] = notes
        info["message"] = "\n".join(
            [
                f"聊天记忆 {'已启用' if info['enabled'] else '已停用'}",
                f"会话 {info['sessions']} 个，今日记录 {sum(per_session.values())} 条",
                f"已归档 {info['archived_days']} 天，最近 {info['latest_day'] or '无'}",
                f"知识库：{'可用' if info['kb_available'] else '不可用'}",
            ]
            + [f"· {n}" for n in notes]
        )
        return info

    @tool(
        "chatmem_list_docs",
        "列出本插件写进知识库的记忆文档（按标题前缀过滤）。用户问「知识库里有哪些记忆」时用它。",
        {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "最多显示几条，缺省 30"},
                "day": {"type": "string", "description": "只看某天（YYYYMMDD 前缀）"},
            },
        },
    )
    def tool_list_docs(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        limit = max(1, min(200, int(data.get("limit") or 30)))
        day = str(data.get("day") or "").strip().replace("-", "")
        try:
            docs = self.client().list_documents()
        except kb_client.KbDisabled as exc:
            return {"ok": False, "reason": "kb_disabled", "message": explain_kb_error(exc)}
        except kb_client.KbError as exc:
            return {"ok": False, "reason": "kb_error", "message": explain_kb_error(exc)}
        titles = sorted(str(d.get("title") or "") for d in docs if d.get("title"))
        if day:
            titles = [t for t in titles if t.startswith(day)]
        shown = titles[:limit]
        return {
            "ok": True,
            "count": len(titles),
            "shown": len(shown),
            "titles": shown,
            "message": "\n".join(shown) if shown else "没有匹配的记忆文档。",
        }

    # -- 钩子：注入 ---------------------------------------------------------

    @hook("on_llm_request", priority=50)
    def inject_memory(self, ctx: Any) -> Any:
        """把检索到的记忆追加进 system prompt。

        用 `Modified(payload={"system_append": ...})` 而不是改 `messages`：
        协议 v4 的 `system_append` **原生支持**「追加到第一条 system 消息末尾」，
        不用自己找 system 消息、也不怕没有 system 消息时插错位置。
        """
        payload = getattr(ctx, "payload", None)
        if not isinstance(payload, Mapping):
            return Continue()
        if not self.enabled():
            return Continue()

        stage = str(payload.get("stage") or "")
        text = str(payload.get("user_text") or "")
        if not text:
            messages = payload.get("messages")
            if isinstance(messages, list):
                for message in reversed(messages):
                    if isinstance(message, Mapping) and message.get("role") == "user":
                        text = str(message.get("content") or "")
                        break

        ok, _why = should_inject(
            text,
            enabled=bool(self.cfg.get("inject_enabled", True)),
            stage=stage,
            stages=self.cfg.get("inject_stages") or ("decide",),
            min_chars=int(self.cfg.get("inject_min_chars") or 2),
        )
        if not ok:
            return Continue()

        try:
            hits = self.client().search(text, top_k=int(self.cfg.get("inject_top_k") or 5))
        except kb_client.KbError:
            # 钩子失败按放行处理（协议要求：钩子是加分项，不能拖垮一轮）
            return Continue()
        block = build_memory_block(hits, max_chars=int(self.cfg.get("tool_max_chars") or 4000))
        if not block:
            return Continue()
        return Modified(payload={"system_append": block})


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
