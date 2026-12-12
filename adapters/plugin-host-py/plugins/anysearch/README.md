# anysearch —— Anysearch 实时联网搜索

> 由 `astrbot_plugin_anysearch` v1.0.0（562 行：`main.py` 339 / `client.py` 133 /
> `tools.py` 168）移植。
> 状态：**complete**。

## 原插件做什么

给模型装一只「眼睛」。两条出口：

```
/anysearch 关键词                 （别名 /搜索 /websearch）
/anysearch extract https://...   抓网页正文
/anysearch batch 关键词1,关键词2  批量并行搜
/anysearch help                  用法
```

外加三个 LLM 工具，模型可以在对话里自己调：

| 工具 | 作用 |
|---|---|
| `anysearch_search` | 搜一次 |
| `anysearch_extract` | 抓一个网页的可读正文 |
| `anysearch_batch_search` | 一次搜 1–5 个查询 |

结果太长时按 `command_result_chunk_size`（默认 1200，夹在 300–1400）切成多条
发送，私聊默认切、群聊默认不切；QQ 官方机器人通道单轮最多 5 条，超出部分
**合并进最后一条**（`_cap_chunks`，绝不丢内容）。

## 上游是什么协议

`https://api.anysearch.com/mcp` 是 **MCP 的 HTTP 端点**，JSON-RPC 2.0：

```json
POST /
{"jsonrpc":"2.0","id":1,"method":"tools/call",
 "params":{"name":"search","arguments":{"query":"猫粮","max_results":5}}}
```

响应里正文在 `result.content[]` 中第一个 `type == "text"` 的 `text`。
「搜索」「抓正文」「批量」「垂直库」「列领域」全都是**同一个端点、同一个
`tools/call` 方法**，只换 `params.name`。原插件的 `AnySearchClient` 就是这件
事的 90 行封装，这里逐方法照搬（`search` / `vertical_search` /
`list_domains` / `batch_search` / `extract`）。

## 怎么移植的

| 原实现 | 这里 | 说明 |
|---|---|---|
| `aiohttp.ClientSession` | `urllib.request.urlopen` | 宿主零第三方依赖 |
| `AnySearchError`（单一类型） | 同名单类型，但消息分三种 | HTTP 非 2xx 带 body 片段 / 连不上 / 返回不是 JSON |
| `@filter.command("anysearch")` + `yield` | **不做命令族** | 见下「分条发送」 |
| 三个 `FunctionTool` 子类 | 三个 `@tool` 方法 | 参数与 schema 逐字照抄 |
| `context.add_llm_tools()` | `@plugin(capabilities=["tools"])` | 注册由 loader 完成 |
| `_split_plain_text` / `_cap_chunks` | 同名纯函数，**算法一字未改** | `split_plain_text` / `cap_chunks` |

### 参数归一化三条（原样保留）

- `clamp_max_results`：1–100，非法值退回默认 5；`bool` 不算整数。
- `normalize_content_types`：只放行 `web/news/code/doc/academic/data/image/video/audio`，
  未知值静默丢弃（上游收到未知枚举会直接报错）。
- `normalize_freshness`：只认 `day/week/month/year`。

### `is_safe_http_url` 保留，理由写清

`extract` 的 URL 会**交给上游去抓**。如果用户贴 `http://127.0.0.1:8787/v1/kb/stats`
进来，而插件不挡，那就成了一次把本机接口指纹送出去的路径。所以本地先挡：
scheme 只认 http(s)，`localhost` / 私网 / 回环 / 链路本地 / 组播 / `0.0.0.0` 一律拒。

> 边界：这里**不做 DNS 解析**，所以挡不住「公网域名解析到内网」那种情况。那需要
> 宿主侧的 egress 控制，插件进程无权做 —— 不要在 README 里假装做了。

## 分条发送：这里只能给数据，不能自己发

Jarvis 的 `on_llm_response` **只能返回一个 `text`**，也不存在「一次 yield 一条消息」
的命令生成器。所以原插件「切完直接发」这件事在 Jarvis 里没有落点。

处理方式（不是假装它生效）：

1. `split_plain_text(text, chunk_size)` 与 `cap_chunks(chunks, limit)` 作为**纯函数**
   完整保留，可单测、可复用；
2. 新增工具 `anysearch_split_result` 把结果以 `chunks: string[]` 交出去，
   并在返回里明确写「这些 chunks 需要由适配器逐条发送」；
3. README 与本文件都写明：**真正的多段发送要适配器按 `chunks` 逐个 send**。

也就是说：切分算得对，发送权不在插件手里。工具不会自己调 `message.send_text`。

## 工具清单（7 个）

| 工具 | 参数 | 说明 |
|---|---|---|
| `anysearch_search` | `query`*, `max_results`, `freshness`, `content_types` | 单次搜索 |
| `anysearch_extract` | `url`* | 抓正文；先过 URL 安全判定 |
| `anysearch_batch_search` | `queries`*（JSON 数组或逗号分隔）, `max_results`, `freshness`, `content_types` | 1–5 个，超出截断 |
| `anysearch_vertical_search` | `query`*, `domain`*, `sub_domain`*, `zone`, `max_results`, `freshness` | 垂直库 |
| `anysearch_domains` | `domain`, `domains[]` | 列出可用垂直库 |
| `anysearch_split_result` | `text`*, `chunk_size`, `platform_limit` | 分段，返回 `chunks` |
| `anysearch_status` | — | 端点 / 是否配 Key / 超时 / 分段配置 |

`*` = 必填。失败统一 `{"ok": false, "error": "人话"}` —— 与
`ToolResult.ok=false` 的语义一致（模型要能看到「试过了但没成」）。

## 配置（`plugin.toml` 的 `[config]`）

| 键 | 默认 | 说明 |
|---|---|---|
| `endpoint` | `https://api.anysearch.com/mcp` | 上游 MCP 端点 |
| `api_key` | `""` | 可选；留空走匿名额度 |
| `timeout` | `30` | 秒 |
| `command_result_chunk_size` | `1200` | 0 = 不分段；正数夹到 300–1400 |
| `chunk_private_command_results` | `true` | 原插件默认 |
| `chunk_group_command_results` | `false` | 原插件默认（避免刷屏） |
| `user_agent` | `jarvis-plugin-anysearch/0.1.0` | 请求头 |

用 `instance.reconfigure({...})` 改配置会**重算派生字段**；直接写 `instance.cfg`
只改字典，不改 `endpoint` / `timeout` / `chunk_size`（测试里踩过，见下）。

## 缺什么

无。搜索 / 抓正文 / 批量 / 垂直库 / 分段 / 状态全部可用且可测。
唯一与原文的差异是「分条发送」变成「交出 `chunks`」，原因见上一节。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest plugins.anysearch.test_main -v
```

37 条。**不发任何外部请求**：

- 本地 `http.server` 起假 MCP 端点，真跑 `urllib`（验 JSON-RPC 信封、
  `params.name`、`result.content[].text` 提取、`Authorization` 头）；
- `mock.patch("urllib.request.urlopen")` 造 429 / URLError / 非 JSON；
- 纯函数直断（URL 安全、三段降级切分、`cap_chunks` 合并、参数夹紧）。

## 踩过的坑

**改 `instance.cfg` 不改行为。** 第一版测试直接 `instance.cfg["endpoint"] = srv.url`，
结果派生字段 `self.endpoint` 还是 `plugin.toml` 里的公网地址，测试**真的往
`api.anysearch.com` 发了请求**并拿到 `invalid_api_key`。修法：派生字段只在
`reconfigure()` 里算，测试走 `reconfigure`。这条同时是个安全边界 —— 测试绝不该
碰公网。
