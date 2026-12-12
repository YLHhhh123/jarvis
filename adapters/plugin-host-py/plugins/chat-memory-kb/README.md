# chat-memory-kb

聊天记录 → 每日按话题 / 按用户总结 → 写入知识库 → 对话时检索注入。
**状态：`partial`** —— 采集 / 分段 / 四类文档拼装 / 命名约定 / 判重全部 `complete`，
「总结」与「读旧档案」需要外部条件（见文末四条）。

---

## 原插件做什么

`astrbot_plugin_chat_memory_kb` v1.1.0（1105 行）。

1. **采集**：每条消息（含机器人回复）落成 `logs/<会话>/<日期>.jsonl`。
   图片走视觉模型转成文字描述一起存 —— 否则「昨天那张截图」永远回忆不起来。
2. **总结**：每天 23:50 把当天记录按**话题**拆开让模型总结，长记录自动分段。
3. **归档**：四类文档写进知识库

   ```
   {yyyymmdd}_话题_{标题}_{用户1_用户2}.md    每个话题一份
   {yyyymmdd}_用户_{名字}.md                  每位用户当天一份
   {名字}_记忆档案.md                         滚动长期档案
   {yyyymmdd}_{会话}_日总结.md                总览
   ```

4. **检索注入**：对话时按「正常知识库流程」判断要不要检索，要才注入。
5. **工具**：`search_chat_memory` / `recall_user_profile`。

## AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| `APScheduler` + `CronTrigger` | 每天 23:50 定时；启动时 `_catchup` 补停机漏掉的 3 天 |
| `context.kb_manager`（多库 + 自动建库） | `_get_kb()`：按 `kb_id` 找 → 按 `kb_name` 找 → 都没有就 `create_kb()` 并把新 id 写回配置 |
| `kb.list_documents(offset, limit, search)` | 内核默认 `limit=100` **静默截断**，所以要写 10 页 × 200 条的翻页循环 |
| `kb.get_chunks_by_doc_id(doc_id, limit=500)` | 「读一份文档正文」只能靠拼分块 —— 知识库没有「取全文」的 API |
| `context.get_all_providers()` / `llm_generate` | 图片理解与总结各要一条模型通路 |
| `sp.session_get(umo, "kb_config")` + `cmd_config` 顶层键 | 「这次要不要检索」要读**会话级** `kb_ids`、**全局** `kb_names`、`kb_agentic_mode` 三处 |
| `filter.on_llm_request` | 注入点 |
| `get_astrbot_data_path()` | `logs/` 与 `state.json` |

`_kb_needed()` 最能说明问题：一个「要不要检索」的判断要拼三个来源，
因为内核把这件事拆在三个地方。

## 在 Jarvis 里换成什么做法

| 原实现 | Jarvis | 差异 |
|---|---|---|
| `APScheduler` 23:50 | `chatmem_run` 工具 + **间隔检查** | 宿主没调度器（见下） |
| `_catchup` 补 3 天 | `chatmem_run(days=[...])` | 同一条通路 |
| 多库 + `create_kb` | **单库**，`kb_name` / `kb_id` 删掉 | `/v1/kb/*` 只有一个库 |
| 翻页 `list_documents` | `GET /v1/kb/documents` 一次给全部 | 不分页 |
| `get_chunks_by_doc_id` 拼正文 | `search(doc_id=...)` 拿命中片段 | **语义不同**（见「缺什么 2」） |
| `_upsert_doc`（按名删再传） | `delete_by_title` + `upload_document` | 同口径 |
| `llm_generate` 总结 | `chatmem_run` 产出 prompt，`chatmem_polish` 回填 | 内核才是能调模型的那方 |
| `on_llm_request` 改 `req.system_prompt` | `Modified(payload={"system_append": ...})` | **协议原生支持**，不用改 messages |
| `sp.session_get` 门控 | `inject_enabled` + `inject_stages` + `inject_min_chars` | 保守退化（见「缺什么 3」） |

### 「每日」怎么在没有调度器的情况下做

```
chatmem_run(force=false)
  → 读 state.last_summary_at
  → now - last < interval_hours 且没 force → 返回「还没到点」
  → 否则：扫 logs/<会话>/<日期>.jsonl → 分段 → 产出总结任务
```

**严格定时需要内核 cron 调 `chatmem_run`。** `chatmem_status` 的
`scheduler_supported=false` 如实报。

关键细节：**没有记录时不记「已归档」**。记了以后当天的消息再也不会被总结 ——
那是最难发现的静默丢数据（早上跑一次就把一整天废掉）。

`chatmem_run` 本身是幂等的（同名文档先删后传），所以内核 cron 重复调用无害。

### 总结这一步同样交出去

```
chatmem_run(days=[...])     → 每个会话产出 transcript + 分段 + prompt
   ↓ 内核拿 prompt 调模型（要它输出 JSON 的 topics 数组）
chatmem_polish(day, topics) → 生成四类文档并上传
```

`extract_json()` 的三级兜底（代码围栏 → 整体 `json.loads` → 首尾大括号）
逐字保留 —— 模型返回裸 JSON 的比例并不高，只做围栏提取会全失败。

### 命名约定是跨插件契约

`kb_topic_ask` 靠**文档名子串匹配**找「这个用户的话题记录」。所以：

```
{yyyymmdd}_话题_{标题}_{用户1_用户2}.md     ← 日期前缀必须在最前
```

原因：`kb_topic_ask.core.gate._date_from_doc_name` 用 `^(\d{8})_` 取日期；
`match_user_docs` 用「文档名包含用户名」召回。**标题里的参与用户不能省**，
`safe_name` 的截断长度必须都是 20 —— 差一个字就失配，表现为「有记录但召不回」。

`chatmem_polish` 的文档命名与 `safe_name` 都与那边逐字对齐，测试钉了这几点。

### `_upsert` 为什么必须先删

知识库按**内容 sha256** 判重、**标题不唯一**。同标题下内容变了：

- 新内容 sha 也在库里 → `deduped=true`，**什么都不写**（旧版还在）
- 新内容 sha 不在库里 → **新建第二份同名文档**（一份旧一份新）

两种都不是「更新」。所以更新 = `delete_by_title` 再 `upload_document`。

## 配置

| 键 | 缺省 | 说明 |
|---|---|---|
| `enabled` | `true` | 总开关 |
| `logs_dir` | `var/logs` | `logs/<会话>/<日期>.jsonl` |
| `state_path` | `var/state.json` | `last_summary_at` + 已归档日期 |
| `summary_interval_hours` | `24` | 工具调用时的最小间隔。`0` = 每次都跑 |
| `summary_scope` | `today` | `today` / `yesterday` |
| `timezone_offset_hours` | `8` | 零依赖不引 tzdata，按固定偏移取「今天」 |
| `record_images` | `true` | 是否记录图片描述 |
| `record_private` | `true` | 是否记录私聊 |
| `exclude_sessions` | `[]` | 不记录的会话（按前缀） |
| `min_session_messages` | `1` | 单会话单日最少消息数 |
| `max_topics_per_day` | `0` | 话题数上限（0 = 不限） |
| `max_transcript_chars` | `30000` | 单次转写上限，超出自动分段 |
| `write_topic_files` / `write_user_files` / `profile_rollup` | `true` | 三类产出开关 |
| `inject_enabled` | `true` | 是否自动注入 |
| `inject_top_k` | `5` | 注入几条 |
| `inject_min_chars` | `2` | 查询短于此不注入 |
| `inject_stages` | `["decide"]` | 只在哪些 stage 注入 |
| `tool_max_chars` | `4000` | 工具返回值里记忆块的上限 |
| `kb_base_url` / `kb_api_key` / `request_timeout` | — | 知识库连接 |

环境变量：`JARVIS_PLUGIN_CHAT_MEMORY_KB_<KEY>`。

### 为什么只注入 `decide`

`summarize` / `summarize_internal` 阶段注入记忆会把「总结执行结果」变成
「回忆往事」，模型会跑题。原实现也把注入挂在 `on_llm_request` 上并靠门控
避开这些阶段 —— 这里用 `inject_stages` 显式表达。

## 工具

| 工具 | 什么时候该用 |
|---|---|
| `chatmem_record` | 内核/适配器记一条消息（`on_turn_end` 或收到消息时） |
| `chatmem_run` | 内核 cron 每天调一次；产出总结任务 |
| `chatmem_polish` | 模型总结完，回填 topics → 写四类文档 |
| `chatmem_search` | 「之前聊过什么 / 记不记得那次」 |
| `chatmem_profile` | 「你记得我什么 / 我的档案」 |
| `chatmem_status` | 排查「总结没跑 / 记忆召不回」 |
| `chatmem_list_docs` | 「知识库里有哪些记忆」 |

## 缺什么（四条，如实）

### 1. 没有调度器

宿主没有 `APScheduler`，插件也不该自己起线程定时。`summary_interval_hours`
只在**工具被调用时**检查。严格定时需内核 cron 每天调 `chatmem_run`。

### 2. 知识库没有「取文档全文」的 API

`GET /v1/kb/documents/{id}` 只给**前 5 块**预览。原实现靠
`get_chunks_by_doc_id(limit=500)` 拼全文，这里只能用 `search(doc_id=...)`
拿命中片段。

所以**滚动档案**降级：`_read_doc()` 拿不到全文时返回片段或空串，
`merge_profile_text(old=...)` 退化成「只写当天新增」。

- **不丢信息**（当天要点一定写进去）
- 但**档案不会越滚越全**（旧内容只剩检索命中的那几段）

`chatmem_status` 的 `full_doc_read_supported=false`、`chatmem_profile` 的
`partial=true` 都如实报。

### 3. 「要不要检索」的门控退化了

原实现读**会话级** `kb_config.kb_ids` → **全局** `kb_names` →
`kb_agentic_mode`，三级判定。Jarvis 的钩子 payload 不带会话配置，
所以退成：`inject_enabled` + `inject_min_chars` + `inject_stages`。

方向是**保守**（宁可少注入）：只在 `decide` 注入、查询太短不注入。
`chatmem_status` 的 `session_config_gate_supported=false`。

### 4. 模型调用

同 `kb_inbox`：插件的 `@chat_provider` 是**被调用方**，没有「主动调模型」的通路。
`chatmem_run` 只产出 prompt，`chatmem_polish` 回填结果。

## 已知取舍

- **`safe_name` 的截断长度 20 是跨插件契约**，不能为了「名字更完整」改大 ——
  `kb_topic_ask` 用同一个长度做子串匹配。
- **记录里的 `s` 字段存原始会话名**。落盘目录名被 `safe_name` 洗过
  （`qq:1` → `qq_1`），只看目录名已经拿不回原会话。原实现也存 `s`，保留了。
- **分段不拆行**。一条消息被拆两半会让模型看到两个残句，可能把同一件事
  总结成两个话题。
- **机器人自己不建档案**（`is_bot_name`），但它会出现在话题文档的参与者列表里
  —— 原实现也是这个行为。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest discover -s plugins/chat-memory-kb -p "test_*.py" -v
```

133 条。覆盖：`safe_name` 契约（清洗 / 默认截断 20 / 空值兜底）、JSON 三级提取、
记录行（两种截断 / 图片过滤 / 原始会话名保留）、跳过规则（空 / 指令 / 图片-only /
排除名单 / 空 pattern 不排任何东西）、日志存储（追加读排序 / 坏行跳过 /
目录名清洗 / 会话与日期枚举）、转写与分段（不拆行 / 不丢行 / 提示词形状）、
四类文档（命名约定 / 日期前缀在首 / 参与用户在名里 / 各小节 / 占位文案）、
按用户素材四路归集（facts / topics / quotes 半全角冒号 / details 子串归属）、
`build_docs` 顺序与开关、机器人排除、滚动档案（首次 / 追加 / 无日期前缀）、
间隔检查（四种情形）、注入门控（关闭 / stage 过滤 / 太短 / 空 stage）、
记忆块（定界符 / 空命中 / 截断）、采集（各类跳过）、总结（未到点 / 强制 /
无记录不记归档 / 分段多任务 / 最少消息 / 停用）、回填（三类文档 / 档案 / 
`model_output` 两种形态 / 空 topics / 丢掉无 summary 的 / 上限 / 同名先删后传 /
内容真被替换 / `deduped` 字段）、KB 错误四类、检索与档案与状态与列表、
注入钩子（system_append / 不碰 messages / 各条跳过路径 / 失败放行 / 
`messages` 回退 / 坏 payload）、状态持久化、注册表。

知识库走**本地回环假服务**（按类共享，每条用例清空 `documents`）。
