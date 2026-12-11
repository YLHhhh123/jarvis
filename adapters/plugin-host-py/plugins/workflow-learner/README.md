# workflow-learner

把 B站视频 / linux.do 帖子 / 网页交给 learn-workflow 服务处理，产出的知识文档导入 Jarvis 知识库。
**状态：`complete`**（两条降级项见文末，都不影响闭环）。

---

## 原插件做什么

`astrbot_plugin_workflow_learner`（410 行）是个**薄客户端**：

1. 把 B站视频/BV号、linux.do 帖子/板块、普通网页提交给服务器上独立跑的
   learn-workflow 服务（默认 `http://127.0.0.1:8765`）
2. 后台轮询任务状态
3. 完成后取回产出的 markdown，上传进知识库
4. 回群通知

抓取、字幕/转写/画面分析、LLM 整理**全在工作流服务里**。插件自己一点模型都不用 ——
原注释写明这是为了「规避『未找到可用的文本模型』问题」。

## AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 | 代价 |
|---|---|---|
| `context.kb_manager`（多库 + 实例缓存） | `_upload_kb()` 四步走：`get_kb_by_name` → `kb_insts[kb_id]` → 查 `init_error` → `upload_document` | 知识库是"对象"，找库属于插件职责 |
| `asyncio.create_task` 常驻循环 | `_poll_loop()` 每 8 秒轮询；`_auto_loop()` 每 N 小时自动提交 | 要进程常驻 |
| `context.send_message(umo, chain)` | 完成后主动回群通知 | 要有出站通道 |
| `event.unified_msg_origin` | 任务里存 `session`，完成时按它回消息 | umo 是 AstrBot 会话地址 |
| `get_astrbot_plugin_data_path()` | `notified.json` 去重 | 插件私有数据目录 |
| `@filter.llm_tool(name="flow_learn")` | 让对话模型自己提交链接 | LLM 工具是一等公民 |
| `/工作流` 命令族（8 个子命令） | 用户手动提交/查状态/重试 | 命令是一等公民 |

## 在 Jarvis 里换成什么做法

| 原实现 | Jarvis 做法 | 语义差异 |
|---|---|---|
| `kb_manager.get_kb_by_name(kb_name)` + `kb_insts[kb_id]` | **删除**。`/v1/kb/*` 只有一个库，没有名字也没有实例句柄 | 配置项从 `kb_name` 换成 `doc_prefix`（用标题前缀区分来源） |
| `helper.upload_document(name, bytes, "md")` | `POST /v1/kb/documents` + `{title, format:"md", content}` | 字节 → JSON 字符串 |
| 同库可能存在同名文档（AstrBot 按 doc_id 区分） | **先 `DELETE` 同标题再上传** | Jarvis 判重按内容 sha256：不先删，重学不会覆盖旧版 |
| 每 8 秒 `create_task` 轮询 | `workflow_poll` **工具**，由内核 cron 调 | 宿主无常驻调度器 |
| `_auto_loop` 定时提交 | `workflow_auto_submit` 工具，由 cron 调 | 同上 |
| `context.send_message` 主动通知 | `workflow_poll` 返回 `[{session_id, text}]`，**不发** | 宿主无主动出站通道 |
| `httpx.AsyncClient` | `urllib.request`（`_shared/http_json`） | 零第三方依赖 |
| `/工作流` 8 个子命令 | 6 个工具 | 内核 v3 只有 `ToolCall` |

### 两处有意纠正（原实现的 bug）

**1. `?p=2` 被丢掉。** 原插件 `_classify` 先查 BV 号，命中就把 URL 改写成
`https://www.bilibili.com/video/<BV>` —— 分P信息没了，学到的是第 1 集。
这里**完整链接优先于 BV 号**，保住查询串。

**2. `session` / `requested_by` 必须放顶层。** 原实现的 body 里它们是顶层字段。
如果把 `session` 塞进 `options`，服务端读顶层字段读不到，通知就发不出去。
`WorkflowClient.submit()` 显式分成两个参数，`options` 里不会混进这两个键。

### 重学必须"先删后传"

学习结果会随模型/字幕/画面分析变化。Jarvis 的 KB 按内容 sha256 判重：

- 不删旧版 → 新旧两版都在库里，语义检索同时命中两份，答案会互相矛盾
- 删了再传 → 只有一份，而且是新的

`import_document()` 每次先 `delete_by_title()`，返回值里 `replaced` 是删掉的份数。

### 通知为什么"只生成不发送"

`workflow_poll` 的契约：

- **只挑有 `session` 的任务**。自动任务（`session == ""`）是运维跑的，没有人在等
  结果，通知无处可发（原插件同样跳过）
- 已完成的任务**直接入库**，然后生成通知文本
- 入库失败也照样生成通知（"提交了没下文"比"失败了"更糟）
- `notified.json` 去重，第二次 poll 不会重复通知

### 工作流服务是外部依赖

`/jobs`、`/jobs/{id}`、`/jobs/{id}/doc`、`/health`、`/config` **不是 Jarvis 的端点**，
是 learn-workflow 服务的。服务不在就一个任务都提不了，文案会明说
「连不上工作流服务 … learn-workflow 是独立服务，没起就提不了任务」。

`/jobs/{id}/doc` 返回**裸 markdown**（不是 JSON），所以 `fetch_doc()` 绕开
`http_json.request_json`，直接读字节 —— JSON 解析器在这里会报错。

## 配置

| 键 | 缺省 | 说明 |
|---|---|---|
| `workflow_url` | `http://127.0.0.1:8765` | learn-workflow 地址 |
| `submit_timeout` | `90.0` | 提交任务超时（要排队） |
| `fetch_timeout` | `60.0` | 取产出文档超时 |
| `doc_prefix` | `learn_` | 入库标题前缀，`<前缀><job_id>.md` |
| `poll_limit` | `40` | 一次 poll 查多少任务 |
| `notified_keep` | `2000` | 去重记录保留条数 |
| `llm_model` / `vision_model` / `llm_base_url` / `llm_api_key` | `""` | 模型覆盖，**空值不下发**（空串会覆盖服务端默认） |
| `kb_base_url` / `kb_api_key` / `request_timeout` | — | Jarvis 服务 |

## 工具

| 工具 | 什么时候用 |
|---|---|
| `workflow_learn` | 「帮我学一下这个链接」「收藏这个」 |
| `workflow_retry_import` | 上次导入失败 / 想覆盖旧版 |
| `workflow_status` | 「工作流在跑吗」 |
| `workflow_history` | 「最近学了什么」 |
| `workflow_poll` | **cron 周期调**：检查 + 入库 + 出通知内容 |
| `workflow_auto_submit` | **cron 周期调**：按 `auto_watch` 批量提交 |

## 缺什么（如实）

两条降级项，都不破坏闭环：

1. **轮询与自动学习靠内核 cron**。原插件的 `_poll_loop` / `_auto_loop` 是
   常驻 `asyncio` 任务，宿主没有调度器。要真定时，让内核 cron 每 N 秒调
   `workflow_poll`、每 N 小时调 `workflow_auto_submit`。
2. **通知不发**。工具只把 `[{session_id, text}]` 交出去，需要内核侧
   「按 session_id 主动推送」的能力。

另有一处**能力收窄**（非缺陷）：原插件的 `/工作流 板块 <分类名>` 支持用中文分类名
（由工作流服务解析），这里直接透传字符串，不做本地校验 —— 认不认识由服务端决定。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest discover -s plugins -p "test_*.py" -v
```

48 条。假服务器同时扮演 Jarvis（`/v1/kb/*`）与 learn-workflow（`/jobs*`）。
覆盖：链接识别（BV/分P保留/短链/帖子 id/板块/普通 URL/顺序）、文档标题、
历史渲染、通知挑选（无 session 不通知 / 已通知跳过 / failed 可选）、
提交（顶层 session 字段 / 模型覆盖空值不下发 / 被拒 / 去重 / 服务不可达 /
坏链接不发请求）、导入（入库 / 重学覆盖 / 未完成拒绝 / 空文档 / KB 未启用
独立报错 / doc 404）、轮询（入库 + 通知 / 幂等 / 失败通知 / 板块不导入 /
导入失败仍通知 / import_done=false）、状态（服务+KB 双侧 / KB 关闭时仍报服务）、
自动提交（空 watch / 多分类 / 无 session）。
