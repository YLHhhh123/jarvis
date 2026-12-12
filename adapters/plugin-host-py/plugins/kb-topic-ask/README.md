# kb-topic-ask

新对话开场时告诉模型「这个用户有哪些话题记录」，并给一个召回工具。
**状态：`partial`** —— 匹配 / 提示 / 注入 / 缓存 / 新对话判定全部 `complete`，
取正文降级为检索片段，用户名要靠适配器提供。

---

## 原插件做什么

`astrbot_plugin_kb_topic_ask` v2.0.0（500 行）。

用户隔了很久又来聊天。知识库里可能有他过去的**话题记录**（由
`chat-memory-kb` 每日归档）。插件在**新对话**开场做两件事：

1. 往 system prompt 追加一段**轻量提示**：只列「日期 + 标题」，不含正文，
   并告诉模型「相关就调 `recall_topic_memory` 拿正文，无关就忽略」。
2. 提供 `recall_topic_memory(keyword)`：按关键词匹配**该用户的**文档名，
   返回命中文档正文。

关键设计：**不问用户「要不要参考」**。上一版会回「是/否」，用户烦；
这一版让模型自己判断 —— 提示里明写「无关则忽略，不要向用户提及本提示」。

## AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| `event.get_extra("activated_handlers")` 遍历过滤器 | 判「这条消息是不是命令触发的请求」只能反查处理器对象的 `CommandFilter` / `CommandGroupFilter`，**而且要比类名字符串**（过滤器类的 import 路径不稳定） |
| `kb.list_documents(offset, limit, search)` | 与 `chat_memory_kb` 同一个坑：默认 `limit=100` 静默截断，要翻 10 页 × 200 |
| `kb.get_chunks_by_doc_id(doc_id, limit=50)` | 「取文档正文」只能拼分块 |
| `doc.created_at.timestamp()` | 「新→旧」排序要读文档创建时间 |
| `sp`（会话级状态）+ 自己的 `state.json` | 「距上次互动多久」要持久化 |
| `_docs_cache` 300 秒 TTL + 64 条上限 | 每次新对话都全量列一遍知识库太贵 |
| `@filter.llm_tool` | 工具注册 |

## 在 Jarvis 里换成什么做法

| 原实现 | Jarvis | 差异 |
|---|---|---|
| `activated_handlers` 反查命令过滤器 | 文本判据：以指令前缀开头 | 近似但方向一致（见「缺什么 1」） |
| `event.unified_msg_origin` + `sender_id` 组键 | `ident.session_id` + `ident.sender_id` | 协议 v4 原生给 |
| `event.get_sender_name()` | `ident` 里**没有** sender_name | 见「缺什么 2」 |
| `kb.get_kb_by_name`（多库） | 单库 | `/v1/kb/*` 只有一个库 |
| 翻页 `list_documents` | 一次给全部 | 不分页 |
| `get_chunks_by_doc_id` 拼正文 | `search(doc_id=...)` 拿片段 | 见「缺什么 3」 |
| `req.system_prompt += hint` | `Modified(payload={"system_append": hint})` | 原生支持 |
| `_docs_cache` 300 秒 TTL | 同左，注入 `clock` | 测试不 sleep |
| `/话题记录`、`/话题开关` | 两个工具 | 内核 v3 只有 `ToolCall` |

### 完整保留的纯逻辑（原 `core/gate.py` 全部）

| 函数 | 作用 |
|---|---|
| `safe_name` | 与 `chat_memory_kb.safe_name` **逐字一致**（同一正则、同一默认截断 20） |
| `match_user_docs` | 档案**精确**匹配 + 其它**子串**匹配；名字短于 `min_name_len` 时关掉子串（防单字名匹上所有文档） |
| `build_hint_lines` | 档案排最前 + 其余按名倒序（名带日期前缀，倒序即新→旧） |
| `build_hint_block` | 拼提示块，**只列日期+标题，不含正文** |
| `build_inject_block` | 工具返回值，按总长截断；剩余不足 80 字就停 |
| `extract_latest_day` | 从 `yyyymmdd_` 前缀取最新日期 |
| `title_from_doc_name` / `date_from_doc_name` | 从文档名反解标题与日期 |
| `parse_keywords` / `match_decision` | 应答词解析（**整句精确匹配**，不劫持长句） |
| `GateState` | `last_active` 持久化 + 31 天清理 + `is_new_conversation` |

`is_new_conversation(prev, now, idle)` = `prev <= 0 or now - prev >= idle`。
**每条请求都要 `note_activity`**（哪怕最后不注入）—— 否则「上次活动时间」
永远停在第一次，每次都被判成新对话。

### 缓存为什么需要

每次新对话都全量列一遍知识库，文档多了以后一次几 MB。300 秒 TTL 够新、
又不会把请求打爆。淘汰策略是「按时间最旧」（原实现同）—— 不做 LRU 是因为
命中率本来就很低（每个用户每 300 秒最多一次）。

**新对话会先 `drop(key)` 再拉** —— 否则用户刚归档的记录要等 300 秒才可见。

## 配置

| 键 | 缺省 | 说明 |
|---|---|---|
| `enabled` | `true` | 总开关 |
| `hint_enabled` | `true` | 是否注入「可用清单」 |
| `tool_enabled` | `true` | 是否允许 `recall_topic_memory` |
| `idle_minutes` | `60` | 多久算「新对话」 |
| `hint_max_items` | `5` | 提示里最多列几条 |
| `min_name_len` | `2` | 名字短于此关掉子串匹配 |
| `tool_max_chars` | `3000` | 工具返回正文上限 |
| `cache_ttl_seconds` | `300` | 文档名缓存 |
| `cache_max_entries` | `64` | 缓存条数上限 |
| `yes_keywords` / `no_keywords` | `开,启用,1,…` / `关,关闭,0,…` | `/话题开关` 应答词 |
| `state_path` | `var/state.json` | `last_active` |
| `kb_base_url` / `kb_api_key` / `request_timeout` | — | 知识库连接 |

环境变量：`JARVIS_PLUGIN_KB_TOPIC_ASK_<KEY>`。

## 工具

| 工具 | 什么时候该用 |
|---|---|
| `recall_topic_memory` | 模型看到清单后按关键词/日期取正文 |
| `topic_list` | 「你有哪些关于我的记录」 |
| `topic_toggle` | 「关掉话题提示 / 打开」 |
| `topic_status` | 排查「有记录但没提示」 |

## 缺什么（三条，如实）

### 1. 「命令触发的请求」只能按文本近似

原实现遍历 `activated_handlers` 看有没有命令过滤器。Jarvis 的 payload
不带这个信息，所以退成「文本以指令前缀开头」。

差别：`@机器人 /话题记录` 这种「艾特 + 指令」在原实现里能被认出来，
这里认不出（文本以 `@` 开头）。方向是**多注入一次提示**（不是少注入），
影响可控 —— 提示里明写「无关则忽略」。

`topic_status` 的 `command_gate_supported=false`。

### 2. `ident` 里没有用户名

协议 v4 的 `ident` 只有 `sender_id` / `group_id` / `session_id` / `platform`。
原插件用 `event.get_sender_name()` 拿展示名（`张三`），而**文档名是按展示名建的**
（`20261212_用户_张三.md`）。

降级顺序：工具参数里的 `user_name` → `safe_name(sender_id)`。
**用 id 去匹配「张三」必然失败**，所以只给 id 时「按用户召回」是空的。

这是协议缺口，不是设计选择：`topic_status` 的 `user_name_available=false`、
`topic_list` 的 `name_source=sender_id` 都如实报。要修只能让适配器在
payload 里带上名字（或内核在 `ident` 加 `sender_name`）。

### 3. 知识库没有「取文档全文」的 API

`GET /v1/kb/documents/{id}` 只给前 5 块预览。原实现靠
`get_chunks_by_doc_id(limit=50)` 拼正文；这里只能用 `search(doc_id=..., query=...)`
拿命中片段。

后果：召回返回的是**检索片段**而不是全文。`tool_max_chars` 仍生效。
工具返回 `partial=true`、`topic_status` 的 `full_doc_read_supported=false`。

## 命名约定是跨插件契约

`chat-memory-kb` 写、本插件读。两边必须一致：

```
{yyyymmdd}_话题_{标题}_{用户1_用户2}.md
{yyyymmdd}_用户_{名字}.md
{名字}_记忆档案.md                       ← 无日期前缀（一直更新那一份）
{yyyymmdd}_{会话}_日总结.md
```

三条约束：

1. **日期前缀必须在最前** —— `_date_from_doc_name` 用 `^(\d{8})_`
2. **话题文档名里必须带参与用户** —— `match_user_docs` 靠子串召回
3. **`safe_name` 的截断长度必须都是 20** —— 差一个字符就失配

第 3 条最容易踩：两边代码各自都对，只是不匹配，表现为「有记录但召不回」。
测试里钉了 `safe_name` 与 `chat-memory-kb` 的等价性。

## 已知取舍（上游带过来的）

`title_from_doc_name("20261212_qq_1_日总结.md")` 返回 `qq` 而不是 `qq_1` ——
原实现的正则 `^\d{8}_(.+?)_(?:日总结|.+)$` 第一组是**非贪婪**的，
遇到 `qq_1` 会在第一个 `_` 处停。这是上游行为，逐字保留
（改它会让 `/话题记录` 的展示与旧版本不一致）。

`build_inject_block` 全是空正文时返回**空串**而不是「空壳」
（`【话题记录】…【话题记录结束】` 中间什么都没有会让模型以为有内容）。
这一点比原实现严格 —— 原实现会返回空壳。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest discover -s plugins/kb-topic-ask -p "test_*.py" -v
```

94 条。覆盖：`safe_name` 与 `chat-memory-kb` 的等价性、`match_user_docs`
（档案精确 / 子串 / 单字名保护 / 空名 / 空条目）、日期与标题反解（话题 / 总览 /
回退 / 非贪婪怪癖）、提示块（档案在前 / 新→旧 / 上限 / 无正文）、注入块
（定界符 / 空正文返回空串 / 截断 / 剩余不足就停）、关键词解析、应答词精确匹配、
新对话判定（首次 / 窗口内 / 超窗 / 边界）、命令文本判据（六种前缀）、
`GateState`（键含会话+用户 / `note_activity` 返回旧值 / 往返 / 坏文件 /
31 天清理 / **注入时钟与写入同轴**）、`DocCache`（命中 / 过期 / 换人失效 /
最旧淘汰 / drop / clear / 返回副本）、四个工具（清单 / 召回只捞本人的 /
开关进程内生效 / 状态含降级项）、钩子（注入 / `system_append` 不碰 messages /
同会话不重复 / 超窗再注入 / 命令跳过 / 关闭 / 无记录 / 无身份 / KB 挂掉放行 /
**跳过的请求也记活动** / `messages` 回退 / 新对话清缓存 / 不同会话各自判）、
身份解析（ident / 显式参数优先 / 空 / 无 ident 键）、注册表。

知识库走**本地回环假服务**（按类共享，每条用例清空 `documents`）。
