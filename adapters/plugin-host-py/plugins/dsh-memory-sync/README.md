# dsh-memory-sync

把 DSH 的长期记忆（`~/.dsh/memories` 下的 markdown）同步进 Jarvis 知识库。
**状态：`complete`**（唯一降级项见文末「缺什么」）。

---

## 原插件做什么

`astrbot_plugin_dsh_memory_sync`（476 行）。DSH 把记忆写成 markdown：

```
~/.dsh/memories/projects/<项目>/memory/*.md     每条记忆一份
~/.dsh/memories/projects/<项目>/MEMORY.md       索引（可选）
~/.dsh/memories/projects/<项目>/memory_summary.md  摘要（可选）
```

这些文件只有人看得到，模型的语义检索碰不到。插件把它们推成知识库文档，
于是「上周那个决定」能用一句自然语言捞出来。三件事必须对：

1. **变更 = 先删后传** —— 直接重传改过的文件不会覆盖旧版
2. **删除会传播** —— 记忆文件删了，库里那份也得删，否则检索永远命中幽灵
3. **幂等** —— manifest 记 sha256，内容没变就一个字节都不写

## AstrBot 的什么机制迫使它那样实现

| AstrBot 机制 | 逼出来的写法 | 为什么 |
|---|---|---|
| `context.kb_manager`（多库） | `_get_kb()` 按 `kb_id` 找 → 按 `kb_name` 找 → 都找不到就 `create_kb()` 并把新 id 写回配置 | 知识库是一等对象、可多可建，插件必须自己保证"目标库存在" |
| `kb.list_documents(offset, limit, search)` | `_list_docs()` 写了 offset 翻页循环（10 页 × 200 条） | 内核默认 `limit=100` 会**静默截断**，不翻页就漏文档 |
| `kb.upload_document(file_name, file_content, file_type)` | 传 `bytes` + 文件名 + `"md"` | 接口吃字节，格式靠参数显式声明 |
| `AsyncIOScheduler` interval job | `initialize()` 里挂 15 分钟的 interval | AstrBot 进程常驻，插件有稳定的调度器 |
| `get_astrbot_data_path()` | manifest / state 落在 `data/plugin_data/<plugin>/` | 插件私有数据有官方落点 |
| `filter.command("dsh记忆同步")` | 三个斜杠命令 | AstrBot 的命令是一等公民 |

## 在 Jarvis 里换成什么做法

| 原实现 | Jarvis 做法 | 语义差异 |
|---|---|---|
| `kb_id` / `kb_name` / `create_kb` | **删掉**。`/v1/kb/*` 全库只有一个，没有库参数 | 配置里这两项不再存在：留着会让人以为能分库 |
| 翻页 `list_documents(offset, limit)` | `GET /v1/kb/documents` 一次给全部摘要 | 不分页、**不支持按名过滤**，按名找要自己过滤（`kb_client.find_by_title`） |
| `upload_document(bytes)` | `POST /v1/kb/documents` + `{title, format, content}` | JSON 走 `content`；`format` 只认 `txt`/`md`/`html` |
| `delete_document(doc_id)` | `DELETE /v1/kb/documents/{id}` | 幂等：不存在的 id 回 200 + `deleted=false`，不是 404 |
| APScheduler | 工具调用时检查 `sync_interval_minutes`；严格定时交给内核 cron | 宿主没有调度器 |
| `data/plugin_data/...` | 插件目录下 `var/` | 宿主只保证插件目录可写 |
| 斜杠命令 | 两个 `@tool` | 内核 v3 的 `ToolCall` 是唯一入口 |

### 关键：判重按内容 sha256，不按标题

`POST /v1/kb/documents` 命中已存在的 sha256 时返回 **HTTP 200 + `deduped=true`
+ 已有那份文档** —— 没有新建，也**没有更新标题**。所以：

- 内容变了 → 必须 `DELETE` 旧文档再传新的。只传等于什么都没做。
- 内容没变 → manifest 的 sha 拦住，连请求都不发（省一次分块 + 嵌入）。

`write_document()` 的返回值因此区分 `created` / `replaced` / `deduped` 三种，
`deduped` 明确表示「这次没有新文档」。

### 幂等与失败重试

- manifest 只在**写成功后**记录。写失败的那条不进 manifest → 下一轮自动重试。
- 孤儿清理（`sweep_orphans`）是 manifest 丢了的兜底：**只清带 `doc_prefix` 前缀的**
  文档。不带前缀的一律不动 —— 那是人工投稿的，删了没法恢复。

## 文案口径

`explain_kb_error()` 把三类错误分开说：

| 异常 | 用户看到 |
|---|---|
| `KbDisabled`（503 + `code=kb_disabled`） | 「知识库未启用…去配置里加 `[knowledge] enabled = true` 并重启」，**不说"失败"** |
| `KbError` + 401 | 「鉴权失败（401）：检查 `kb_api_key` 是否与 `[server.api_keys]` 一致」 |
| `KbError` + 其它 | 「知识库调用失败：HTTP N：<服务端 error 原文>」 |

## 配置

`plugin.toml` 的 `[config]` 表（也可用环境变量 `JARVIS_PLUGIN_DSH_MEMORY_SYNC_<KEY>` 覆盖）：

| 键 | 缺省 | 说明 |
|---|---|---|
| `enable_sync` | `false` | 总开关。关着时工具只回「未启用」，不扫不写 |
| `memories_path` | `~/.dsh/memories` | DSH 记忆根目录 |
| `doc_prefix` | `dsh_` | 写进库的标题前缀，也是孤儿清理的唯一判据 |
| `include_index` / `include_summary` | `true` | 是否带上 `MEMORY.md` / `memory_summary.md` |
| `dry_run` | `false` | 只统计不写 |
| `max_docs_per_sync` | `0` | 单轮最多写几份（0=不限）。被限流的下轮重试 |
| `sweep_orphans` | `true` | 清理带前缀但本地已不存在的文档 |
| `sync_interval_minutes` | `15` | 工具调用时的最小间隔（`0`=每次都跑） |
| `kb_base_url` | `http://127.0.0.1:8787` | Jarvis 服务地址 |
| `kb_api_key` | `""` | `[server.api_keys]` 非空时必须给 |
| `request_timeout` | `15.0` | 单次 HTTP 超时（秒） |

## 工具

| 工具 | 什么时候该用 |
|---|---|
| `dsh_memory_sync` | 「同步一下记忆」「把记忆刷新进知识库」 |
| `dsh_memory_status` | 「记忆同步到哪了」「知识库里有几份记忆」 |

## 缺什么（如实）

- **没有进程内定时器**。原来的 APScheduler 在这里没有等价物：
  `sync_interval_minutes` 只在**工具被调用时**检查，没人调就不跑。
  要真正的定时，让 Jarvis 内核的 cron 定期触发 `dsh_memory_sync`。
- **拿不到「哪些文档是本插件写的」以外的归属信息**。孤儿清理靠标题前缀，
  所以改 `doc_prefix` 会让旧前缀的文档变成无人管理的孤儿（需手工清）。
- **不做分块参数调优**。服务端有 `chunk_target` / `chunk_overlap`，
  这里不暴露 —— 记忆文件都很短，默认值够用。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest discover -s plugins -p "test_*.py" -v
```

34 条，全部打**本地回环假知识库**（`plugins/_shared/testing.py`，标准库
`http.server`），不碰生产服务器。覆盖：扫描命名、跨项目同名、差异计算、
先删后传、删除传播、孤儿清理、dry-run、判重、嵌入失败上报、写失败重试、
manifest 损坏降级、503/401/网络三类错误文案。
