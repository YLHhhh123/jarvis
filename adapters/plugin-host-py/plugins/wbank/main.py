"""词库自动回复（由 `astrbot_plugin_wbank` v1.0.0 移植）。

# 原插件解决什么问题

管理员往一个 JSON 词库里喂「关键词 → 若干条回复」，群里有人说这个词就回一条
（随机取），可以配别名、可以按群启停、每个关键词有词条数上限。另外合并了老
`reply` 插件的语法（`关键字|回复内容`）。

数据结构（`wbank_data.py` 的 `KeywordReplyDB`）：

    {
      "关键词": {
        "entries": ["回复1", "回复2"],
        "enabled_groups": ["123456"],   // 空数组 = 全局启用
        "alias": ["别名1"]
      }
    }

匹配是**完全相等**：`get_reply(keyword=event.message_str.strip(), ...)`。
一条消息要么整体等于某个关键词（或别名），要么不匹配。

# AstrBot 的什么机制迫使它那样实现

1. **匹配靠 `event.message_str` 全等。** AstrBot 把消息转成一个字符串交给
   插件，插件拿它当 key 查字典。所以「包含」「正则」这两种更自然的匹配方式
   在原插件里根本不存在 —— 想「消息里出现这个词就回」只能把整句话登记成关键词。
2. **按群启停挂在消息事件上。** `enabled_in_group` 靠
   `event.get_group_id()`，是群聊语义；私聊没有群号，`enabled_groups` 非空
   时私聊永远不命中。
3. **配置页走 `register_web_api`。** 三个配置项（need_prefix / recall_time /
   words_limit）由 AstrBot 的 WebUI 表单改，插件注册 `/astrbot_plugin_wbank/config`
   的 GET/POST 去读写 `self.config`。
4. **发完可以撤回。** `recall_time > 0` 时 `asyncio.sleep(n)` 再
   `delete_msg(message_id=...)` —— 依赖 aiocqhttp 的 `send_msg` 返回 message_id。

# Jarvis 里换成什么

- **本插件是纯逻辑，可以完整实现。** 词库、别名、按群启停、词条上限、
  随机取回复全部保留。
- **匹配策略升级成三档**，因为 `on_llm_request` 钩子拿到的是完整用户输入，
  没有「全等」这个限制：
  - `exact` —— 与原插件一致（整句等于关键词或别名）
  - `contains` —— 句子里出现关键词（原插件想要但做不到的效果，设为默认）
  - `regex` —— 关键词当正则用（编译失败在写入时就拒绝，不留坏数据）
- **用 `on_llm_request` 钩子拦下，返回 `Blocked(reason=回复内容)`。**
  `Blocked.reason` 会直接给到用户，正好是「预设回复」的语义；拦下之后
  LLM 不再被调用，也就不会出现「预设回复 + 一段莫名其妙的 AI 回复」双发。
- **群维度用 payload 里的 `group_id`**（没有就当全局/私聊）。AstrBot 的
  `get_group_id()` 换成读 payload 字段，语义不变。
- **`need_prefix`（是否要唤醒才回）落不到插件里**：Jarvis 的钩子在
  「内核已经决定要调 LLM」之后才跑，前缀判定属于内核的唤醒逻辑。
  这个配置项如实标注为不可移植。
- **`recall_time`（发完撤回）没有对应能力**：宿主只回一段文本，
  没有 message_id，也没有删除消息的接口。标注为缺口。
- 配置页 WebUI 不要了：宿主不给插件开 HTTP，改成工具调用改配置。

# 状态

partial —— 词库与匹配是 complete；`need_prefix` 与 `recall_time` 两个
纯平台特性没有对应能力，README 里逐条说明。
"""

from __future__ import annotations

import json
import os
import random
import re
import threading
from pathlib import Path
from typing import Any, Iterable

import plugin_api
from plugin_api import Blocked, Continue, hook, plugin, tool

PLUGIN_ID = "wbank"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: 匹配策略。原插件只有 exact；这里给三档。
MATCH_EXACT = "exact"
MATCH_CONTAINS = "contains"
MATCH_REGEX = "regex"
MATCH_MODES: tuple[str, ...] = (MATCH_EXACT, MATCH_CONTAINS, MATCH_REGEX)

#: 一个关键词最多几条词条。原插件默认 10。
DEFAULT_WORDS_LIMIT = 10

#: 词库文件名（原实现叫 default_word_bank.json，名字保留）。
DEFAULT_BANK_NAME = "default_word_bank.json"


def _load_config() -> dict:
    """读同目录 `plugin.toml` 的 `[config]` 段（宿主不注入配置）。"""
    try:
        raw = (PLUGIN_DIR / "plugin.toml").read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:
        return {}
    section = data.get("config")
    if not isinstance(section, dict):
        return {}
    return {k: v for k, v in section.items() if not isinstance(v, dict)}


def _as_int(value: Any, default: int) -> int:
    """配置里的数字可能是字符串（TOML 里写引号就会），统一转一次。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


class KeywordBank:
    """词库的存储与查询。**纯逻辑，不碰平台**。

    原实现的 `KeywordReplyDB` 有一堆隐式副作用（每个写方法内部 `self.save()`），
    这里拆开：写方法只改内存并返回是否需要落盘，由调用方决定何时 `save()`。
    批量操作（比如导入 200 条）就不会写 200 次文件。
    """

    def __init__(self, path: Path | str | None = None, data: dict | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self._lock = threading.Lock()
        self.data: dict[str, dict] = dict(data) if data else self._load()

    # -- 载入 / 落盘 ------------------------------------------------------

    def _load(self) -> dict[str, dict]:
        """读词库。文件不存在 = 空词库；**解析失败也当空**，但要留警告。

        一个坏 JSON 不该让插件加载失败（那会让群里彻底收不到回复），
        也不该静默覆盖 —— 所以把原文件挪成 `.bad`，保住用户的数据。
        """
        if self.path is None or not self.path.is_file():
            return {}
        try:
            raw = self.path.read_bytes().decode("utf-8")
        except OSError:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            self._quarantine(raw)
            return {}
        if not isinstance(parsed, dict):
            self._quarantine(raw)
            return {}
        return {str(k): self._normalize_entry(v) for k, v in parsed.items()}

    def _quarantine(self, raw: str) -> None:
        """把坏词库留档成 `<name>.bad`，不删原文件。"""
        if self.path is None:
            return
        try:
            (self.path.with_suffix(self.path.suffix + ".bad")).write_bytes(
                raw.encode("utf-8")
            )
        except OSError:
            pass

    def save(self) -> bool:
        """原子落盘（写临时文件再 `os.replace`）。返回是否写成功。"""
        if self.path is None:
            return False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            payload = json.dumps(self.data, ensure_ascii=False, indent=2)
            tmp.write_bytes(payload.encode("utf-8"))
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False

    @staticmethod
    def _normalize_entry(value: Any) -> dict:
        """把一条记录补齐成标准形状。

        老词库可能缺字段（只有 `entries`），也可能把 `enabled_groups` 写成
        `enable_groups`（原插件没有这个键，但手改过的文件里出现过）。
        这里一次性对齐，后面所有代码就不用每种形状都判一遍。
        """
        src = value if isinstance(value, dict) else {}
        entries = src.get("entries")
        if not isinstance(entries, list):
            entries = []
        groups = src.get("enabled_groups")
        if not isinstance(groups, list):
            groups = src.get("enable_groups")
        if not isinstance(groups, list):
            groups = []
        alias = src.get("alias")
        if not isinstance(alias, list):
            alias = []

        mode = src.get("match")
        if mode not in MATCH_MODES:
            mode = None  # 交给 bank 的默认策略

        return {
            "entries": [str(e) for e in entries],
            "enabled_groups": [str(g) for g in groups],
            "alias": [str(a) for a in alias],
            "match": mode,
        }

    # -- 关键词解析 -------------------------------------------------------

    def keys(self) -> list[str]:
        """全部关键词（不含别名），保持插入序。"""
        return list(self.data)

    def all_names(self) -> list[str]:
        """关键词 + 别名（原插件的 `get_all_keywords`）。"""
        names: list[str] = []
        for key, value in self.data.items():
            names.append(key)
            names.extend(value.get("alias") or [])
        return names

    def resolve(self, name: str) -> str | None:
        """关键词或别名 → 真关键词。找不到返回 None。"""
        if name in self.data:
            return name
        for key, value in self.data.items():
            if name in (value.get("alias") or []):
                return key
        return None

    def info(self, name: str) -> dict | None:
        resolved = self.resolve(name)
        return self.data.get(resolved) if resolved else None

    # -- 写操作（只改内存） ----------------------------------------------

    def ensure(self, keyword: str) -> dict:
        if keyword not in self.data:
            self.data[keyword] = {
                "entries": [],
                "enabled_groups": [],
                "alias": [],
                "match": None,
            }
        return self.data[keyword]

    def add_entry(self, keyword: str, content: str, *, limit: int) -> tuple[bool, str]:
        """加一条词条。返回 `(是否改动, 说明)`。

        去重与原插件一致（同内容不重复加）；上限也一致（到了就拒）。
        """
        entry = self.ensure(keyword)
        if content in entry["entries"]:
            return False, f"词条已存在：{keyword} -> {content}"
        if len(entry["entries"]) >= limit:
            return False, f"关键词【{keyword}】的词条数量已达上限（{limit}）"
        entry["entries"].append(content)
        return True, f"已添加：{keyword} -> {content}"

    def remove_entry_by_index(self, keyword: str, index: int) -> tuple[bool, str]:
        resolved = self.resolve(keyword)
        if resolved is None:
            return False, f"关键词【{keyword}】不存在"
        entries = self.data[resolved]["entries"]
        if not (0 <= index < len(entries)):
            return False, f"序号越界：{keyword} 有 {len(entries)} 条词条（从 1 数）"
        removed = entries.pop(index)
        return True, f"已删除关键词【{resolved}】的第 {index + 1} 条词条：{removed}"

    def remove_entry(self, keyword: str, content: str) -> tuple[bool, str]:
        resolved = self.resolve(keyword)
        if resolved is None:
            return False, f"关键词【{keyword}】不存在"
        entries = self.data[resolved]["entries"]
        if content not in entries:
            return False, f"关键词【{resolved}】里没有这条词条：{content}"
        entries.remove(content)
        return True, f"已删除词条：{resolved} -> {content}"

    def delete_keyword(self, keyword: str) -> tuple[bool, str]:
        if keyword not in self.data:
            return False, f"关键词【{keyword}】不存在"
        del self.data[keyword]
        return True, f"已删除关键词：{keyword}"

    def set_alias(self, keyword: str, aliases: Iterable[str]) -> tuple[bool, str]:
        entry = self.ensure(keyword)
        cleaned = [str(a).strip() for a in aliases if str(a).strip()]
        entry["alias"] = cleaned
        return True, f"已设置关键词【{keyword}】的别名：{cleaned or '（清空）'}"

    def set_match(self, keyword: str, mode: str) -> tuple[bool, str]:
        if mode not in MATCH_MODES:
            return False, f"未知匹配策略 {mode!r}，可用：{', '.join(MATCH_MODES)}"
        entry = self.ensure(keyword)
        entry["match"] = mode
        return True, f"关键词【{keyword}】的匹配策略设为 {mode}"

    def enable_in_group(self, keyword: str, group_id: str) -> tuple[bool, str]:
        entry = self.ensure(keyword)
        if group_id in entry["enabled_groups"]:
            return False, f"群({group_id})已启用关键词：{keyword}"
        entry["enabled_groups"].append(group_id)
        return True, f"群({group_id})已启用关键词：{keyword}"

    def disable_in_group(self, keyword: str, group_id: str) -> tuple[bool, str]:
        resolved = self.resolve(keyword)
        if resolved is None:
            return False, f"关键词【{resolved or keyword}】不存在"
        groups = self.data[resolved]["enabled_groups"]
        if group_id not in groups:
            return False, f"群({group_id})本来就没启用关键词：{keyword}"
        groups.remove(group_id)
        return True, f"群({group_id})已禁用关键词：{keyword}"

    def set_global(self, keyword: str, enabled: bool) -> tuple[bool, str]:
        """清空 enabled_groups = 全局启用（原实现的语义）。"""
        entry = self.ensure(keyword)
        entry["enabled_groups"] = []
        return True, (
            f"关键词【{keyword}】已设为全局启用" if enabled else f"关键词【{keyword}】已清空群列表"
        )

    # -- 匹配 -------------------------------------------------------------

    def enabled_in(self, keyword: str, group_id: str | None) -> bool:
        """某关键词在某个群是否生效。`enabled_groups` 空 = 全局生效。"""
        info = self.info(keyword)
        if info is None:
            return False
        groups = info.get("enabled_groups") or []
        if not groups:
            return True
        return (group_id or "") in groups

    def match(self, text: str, *, group_id: str | None, default_mode: str = MATCH_CONTAINS):
        """找出这段文本命中哪些关键词，返回 `(关键词, 命中的名字, 策略)` 列表。

        匹配只做一次遍历：每个关键词先按它自己的策略试，没配就跟随 `default_mode`。
        **`regex` 策略下关键词本身就是模式**，`exact/contains` 下关键词是字面量。
        """
        if not isinstance(text, str) or not text.strip():
            return []
        needle = text.strip()
        hits: list[tuple[str, str, str]] = []
        for keyword, info in self.data.items():
            if not self.enabled_in(keyword, group_id):
                continue
            mode = info.get("match") or default_mode
            names = [keyword] + list(info.get("alias") or [])
            for name in names:
                if not name:
                    continue
                if _name_matches(name, needle, mode):
                    hits.append((keyword, name, mode))
                    break
        return hits

    def pick_reply(self, keyword: str, *, rng: random.Random | None = None) -> str | None:
        """随机取一条回复（原插件 `choice(entries)`）。"""
        info = self.data.get(keyword)
        if not info:
            return None
        entries = info.get("entries") or []
        if not entries:
            return None
        return (rng or random).choice(entries)

    # -- 导入导出 ---------------------------------------------------------

    def export(self) -> str:
        return json.dumps(self.data, ensure_ascii=False, indent=2)

    def import_json(self, text: str, *, replace: bool = False) -> tuple[bool, str]:
        """从 JSON 导入。默认合并（同关键词追加词条），`replace=True` 整体替换。"""
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            return False, f"不是合法 JSON：{exc}"
        if not isinstance(parsed, dict):
            return False, "顶层必须是对象：{\"关键词\": {...}}"

        incoming = {str(k): self._normalize_entry(v) for k, v in parsed.items()}
        if replace:
            self.data = incoming
            return True, f"已整体替换词库：{len(incoming)} 个关键词"

        added = 0
        for keyword, info in incoming.items():
            entry = self.ensure(keyword)
            for content in info["entries"]:
                if content not in entry["entries"]:
                    entry["entries"].append(content)
                    added += 1
            for alias in info["alias"]:
                if alias not in entry["alias"]:
                    entry["alias"].append(alias)
            for gid in info["enabled_groups"]:
                if gid not in entry["enabled_groups"]:
                    entry["enabled_groups"].append(gid)
            if info.get("match") and not entry.get("match"):
                entry["match"] = info["match"]
        return True, f"已合并导入：{len(incoming)} 个关键词，新增 {added} 条词条"


def _name_matches(name: str, text: str, mode: str) -> bool:
    """单个名字对一段文本的匹配。三档策略的唯一定义处。"""
    if mode == MATCH_EXACT:
        return text == name
    if mode == MATCH_CONTAINS:
        return name in text
    if mode == MATCH_REGEX:
        try:
            return re.search(name, text) is not None
        except re.error:
            # 模式本身坏了：当作不匹配。写入时已经校验过，这里是手改文件的兜底。
            return False
    return False


def _last_user_text(messages: Iterable[dict]) -> str:
    """取最后一条 user 消息的 content。钩子 payload 的 `messages` 就是对话历史。"""
    for message in reversed(list(messages or [])):
        if isinstance(message, dict) and message.get("role") == "user":
            return str(message.get("content") or "")
    return ""


class WbankPlugin:
    """词库自动回复。"""

    def __init__(self, config: dict | None = None) -> None:
        merged = _load_config()
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.config = merged

        self.words_limit = _as_int(merged.get("words_limit"), DEFAULT_WORDS_LIMIT)
        if self.words_limit <= 0:
            self.words_limit = DEFAULT_WORDS_LIMIT
        self.default_mode = str(merged.get("match_mode") or MATCH_CONTAINS).strip().lower()
        if self.default_mode not in MATCH_MODES:
            self.default_mode = MATCH_CONTAINS

        bank_path = str(merged.get("bank_path") or "").strip()
        self.bank_path = self._resolve_bank_path(bank_path)
        self.bank = KeywordBank(self.bank_path)

        #: 最近一次命中的摘要。`Blocked` 只有一个 reason 字符串，
        #: 没法带结构化数据回内核，所以留在这里给 `wbank_stats` 工具用。
        self.last_hit: dict[str, Any] = {}

    def _resolve_bank_path(self, configured: str) -> Path:
        """词库落点：配置值 > 插件目录/data/default_word_bank.json。

        原插件用 `StarTools.get_data_dir()`，那是 AstrBot 的 data 树。
        Jarvis 没有那个树，所以默认放插件目录下的 `data/`，
        并且尊重 `$JARVIS_DATA_DIR`（宿主/部署方约定的数据根）。
        """
        if configured:
            candidate = Path(configured)
            if not candidate.is_absolute():
                candidate = PLUGIN_DIR / candidate
            return candidate
        data_root = os.environ.get("JARVIS_DATA_DIR")
        if data_root:
            return Path(data_root) / PLUGIN_ID / DEFAULT_BANK_NAME
        return PLUGIN_DIR / "data" / DEFAULT_BANK_NAME

    # -- 钩子 -------------------------------------------------------------

    @hook("on_llm_request", priority=50)
    async def keyword_gate(self, ctx):
        """命中词库就拦下，把预设回复当 `Blocked.reason` 返回。

        为什么 priority=50（比默认 100 靠前）：词库命中是要「替掉 AI」的，
        应该排在其它注入类钩子之前跑，省得白白算一遍上下文。

        payload 形状（见 README 速查表）：`{"messages": [...], "stage": "decide"}`。
        `group_id` 不在标准 payload 里，但内核/适配器加上时会用上；
        没有就按「全局」处理 —— 与 `enabled_groups` 为空的语义一致。
        """
        messages = ctx.get("messages") or []
        text = _last_user_text(messages)
        if not text.strip():
            return Continue()

        group_id = ctx.get("group_id")
        if group_id is not None:
            group_id = str(group_id)

        hits = self.bank.match(text, group_id=group_id, default_mode=self.default_mode)
        if not hits:
            return Continue()

        keyword, matched_name, mode = hits[0]
        reply = self.bank.pick_reply(keyword)
        if reply is None:
            # 命中了但没词条：不拦，让 AI 正常答。拦了用户会看到空白。
            return Continue()

        self.last_hit = {
            "keyword": keyword,
            "matched": matched_name,
            "mode": mode,
            "group_id": group_id or "",
            "text": text[:120],
            "candidates": [h[0] for h in hits],
        }
        return Blocked(reason=reply)

    # -- 工具：查询 -------------------------------------------------------

    @tool(
        "wbank_list",
        "列出词库里的关键词。不传 keyword 时列出全部关键词名；传了就列出该关键词的词条、别名、启用的群与匹配策略。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "关键词或别名，留空列出全部"},
            },
            "required": [],
        },
    )
    async def wbank_list(self, args):
        keyword = str(args.get("keyword") or "").strip()
        if not keyword:
            keys = self.bank.keys()
            return {
                "ok": True,
                "count": len(keys),
                "keywords": keys,
                "default_mode": self.default_mode,
                "bank_path": str(self.bank_path),
            }
        info = self.bank.info(keyword)
        if info is None:
            return {"ok": False, "error": f"未找到关键词【{keyword}】"}
        resolved = self.bank.resolve(keyword) or keyword
        return {
            "ok": True,
            "keyword": resolved,
            "entries": [f"{i + 1}. {e}" for i, e in enumerate(info["entries"])],
            "alias": info.get("alias") or [],
            "enabled_groups": info.get("enabled_groups") or [],
            "match": info.get("match") or f"（跟随全局：{self.default_mode}）",
        }

    @tool(
        "wbank_match",
        "试跑一次匹配：给一段文本，看它会命中哪个关键词、会回什么。用于调词库，不会真的回复。"
        "不传 group_id 时按全局规则匹配。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要试的文本"},
                "group_id": {"type": "string", "description": "群号，可省略"},
            },
            "required": ["text"],
        },
    )
    async def wbank_match(self, args):
        text = str(args.get("text") or "")
        group_id = args.get("group_id")
        if group_id is not None:
            group_id = str(group_id)
        hits = self.bank.match(text, group_id=group_id, default_mode=self.default_mode)
        if not hits:
            return {"ok": True, "hit": False, "mode": self.default_mode}
        keyword, matched_name, mode = hits[0]
        return {
            "ok": True,
            "hit": True,
            "keyword": keyword,
            "matched_name": matched_name,
            "mode": mode,
            "reply": self.bank.pick_reply(keyword),
            "all_hits": [{"keyword": h[0], "matched": h[1], "mode": h[2]} for h in hits],
        }

    @tool(
        "wbank_stats",
        "查看词库统计：关键词数、词条总数、词库文件路径、上一次命中的是哪个关键词。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def wbank_stats(self, args):
        total = sum(len(info["entries"]) for info in self.bank.data.values())
        return {
            "ok": True,
            "keywords": len(self.bank.data),
            "entries": total,
            "aliases": sum(len(info.get("alias") or []) for info in self.bank.data.values()),
            "bank_path": str(self.bank_path),
            "default_mode": self.default_mode,
            "words_limit": self.words_limit,
            "last_hit": self.last_hit,
        }

    # -- 工具：写入 -------------------------------------------------------

    @tool(
        "wbank_add",
        "往词库里加一条词条。同一个关键词可以有多条词条，命中时随机取一条。"
        "group_id 省略表示全局生效（所有群都回）。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "关键词"},
                "content": {"type": "string", "description": "命中的回复内容"},
                "group_id": {"type": "string", "description": "只在这个群生效，可省略"},
                "match": {
                    "type": "string",
                    "enum": list(MATCH_MODES),
                    "description": "匹配策略，可省略（跟随全局）",
                },
            },
            "required": ["keyword", "content"],
        },
    )
    async def wbank_add(self, args):
        keyword = str(args.get("keyword") or "").strip()
        content = str(args.get("content") or "")
        if not keyword:
            return {"ok": False, "error": "keyword 不能为空"}
        if not content.strip():
            return {"ok": False, "error": "content 不能为空"}

        changed, message = self.bank.add_entry(keyword, content, limit=self.words_limit)
        if not changed:
            return {"ok": False, "error": message}

        group_id = args.get("group_id")
        if group_id is not None and str(group_id).strip():
            self.bank.enable_in_group(keyword, str(group_id).strip())

        mode = args.get("match")
        if mode:
            ok, detail = self.bank.set_match(keyword, str(mode))
            if not ok:
                return {"ok": False, "error": detail}

        return {"ok": True, "message": message, "saved": self.bank.save()}

    @tool(
        "wbank_remove",
        "从词库删除。给 index（从 1 数）删单条词条；给 content 删指定内容；"
        "给 delete_keyword=true 删掉整个关键词。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "关键词或别名"},
                "index": {"type": "integer", "description": "词条序号，从 1 数"},
                "content": {"type": "string", "description": "要删的词条内容"},
                "delete_keyword": {"type": "boolean", "description": "删掉整个关键词"},
            },
            "required": ["keyword"],
        },
    )
    async def wbank_remove(self, args):
        keyword = str(args.get("keyword") or "").strip()
        if not keyword:
            return {"ok": False, "error": "keyword 不能为空"}

        if args.get("delete_keyword"):
            ok, message = self.bank.delete_keyword(keyword)
        elif "index" in args and args.get("index") is not None:
            try:
                index = int(args["index"])
            except (TypeError, ValueError):
                return {"ok": False, "error": "index 必须是整数"}
            ok, message = self.bank.remove_entry_by_index(keyword, index - 1)
        elif args.get("content") is not None:
            ok, message = self.bank.remove_entry(keyword, str(args["content"]))
        else:
            return {"ok": False, "error": "要给 index / content / delete_keyword 之一"}

        if not ok:
            return {"ok": False, "error": message}
        return {"ok": True, "message": message, "saved": self.bank.save()}

    @tool(
        "wbank_config",
        "改词库配置：设置别名、设置匹配策略、在某个群启用/禁用、设为全局生效。"
        "一次只用一种操作。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "关键词"},
                "action": {
                    "type": "string",
                    "enum": ["alias", "match", "enable", "disable", "global"],
                    "description": "alias=设别名；match=设匹配策略；enable/disable=按群启停；global=全局生效",
                },
                "aliases": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "action=alias 时的别名列表",
                },
                "match": {
                    "type": "string",
                    "enum": list(MATCH_MODES),
                    "description": "action=match 时的策略",
                },
                "group_id": {"type": "string", "description": "enable/disable 时的群号"},
            },
            "required": ["keyword", "action"],
        },
    )
    async def wbank_config(self, args):
        keyword = str(args.get("keyword") or "").strip()
        action = str(args.get("action") or "").strip()
        if not keyword:
            return {"ok": False, "error": "keyword 不能为空"}

        if action == "alias":
            aliases = args.get("aliases")
            if not isinstance(aliases, list):
                return {"ok": False, "error": "aliases 必须是字符串数组"}
            ok, message = self.bank.set_alias(keyword, aliases)
        elif action == "match":
            mode = str(args.get("match") or "").strip()
            if not mode:
                return {"ok": False, "error": "match 不能为空"}
            # 正则模式先编译一次，坏的直接拒 —— 别等运行时才发现这条永远不命中。
            if mode == MATCH_REGEX:
                try:
                    re.compile(keyword)
                except re.error as exc:
                    return {"ok": False, "error": f"关键词当不了正则：{exc}"}
            ok, message = self.bank.set_match(keyword, mode)
        elif action in ("enable", "disable"):
            group_id = str(args.get("group_id") or "").strip()
            if not group_id:
                return {"ok": False, "error": f"{action} 需要 group_id"}
            if action == "enable":
                ok, message = self.bank.enable_in_group(keyword, group_id)
            else:
                ok, message = self.bank.disable_in_group(keyword, group_id)
        elif action == "global":
            ok, message = self.bank.set_global(keyword, True)
        else:
            return {"ok": False, "error": f"未知 action {action!r}"}

        if not ok:
            return {"ok": False, "error": message}
        return {"ok": True, "message": message, "saved": self.bank.save()}

    @tool(
        "wbank_import",
        "从 JSON 文本导入词库。默认合并（追加词条），replace=true 时整体替换。"
        "格式：{\"关键词\": {\"entries\": [...], \"alias\": [...], \"enabled_groups\": [...]}}",
        {
            "type": "object",
            "properties": {
                "json": {"type": "string", "description": "词库 JSON 文本"},
                "replace": {"type": "boolean", "description": "true=整体替换"},
            },
            "required": ["json"],
        },
    )
    async def wbank_import(self, args):
        text = str(args.get("json") or "")
        if not text.strip():
            return {"ok": False, "error": "json 不能为空"}
        ok, message = self.bank.import_json(text, replace=bool(args.get("replace")))
        if not ok:
            return {"ok": False, "error": message}
        return {"ok": True, "message": message, "saved": self.bank.save()}

    @tool(
        "wbank_export",
        "导出整个词库为 JSON 文本，用于备份或搬到别的实例。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def wbank_export(self, args):
        return {"ok": True, "json": self.bank.export(), "bank_path": str(self.bank_path)}


WbankPlugin = plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="词库自动回复：关键词/别名/正则命中就拦下 LLM 并回预设内容",
    capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
)(WbankPlugin)
