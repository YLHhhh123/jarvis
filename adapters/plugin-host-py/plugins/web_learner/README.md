# web_learner —— 上网自学（网页 → 正文 → 知识库）

> 由 `astrbot_plugin_web_learner` v2.0.0（629 行）移植。
> 状态：**partial**。

## 原插件做什么

「这个链接讲得好，帮我学下来」。原插件是个**薄客户端**：

```
/自学 <链接>                自动识别类型
/自学 视频 <链接|BV号>       强制按视频处理
/自学 文章 <链接>            强制按网页正文
/自学 订阅 <feed> [N]        学订阅源最新 N 条
/自学 批量 <列表页> [N]      跟随列表页批量学
/自学 文档 <URL>             PDF/Word/电子书
/自学 状态 /历史 /重试 /探测 /帮助
```

外加一个 LLM 工具 `web_learn`，让模型自己提交链接。

## 关键事实：真正干活的是那台服务

原插件**一行解析代码都没有**。抓取、正文提取（`trafilatura`）、字幕/转写/
画面分析（`ytdlp`）、PDF 解析（`pypdf`）、LLM 整理，全部在服务器上独立跑的
learn-workflow 服务里（默认 `http://127.0.0.1:8765`）。插件只做四件事：

1. `POST /jobs` 提交 URL；
2. 每 8 秒 `GET /jobs?limit=50` 轮询；
3. 完成后 `GET /jobs/{id}/doc` 取回 markdown；
4. 上传进 AstrBot 知识库 + 回群通知。

README 里那句「本插件不占用 AstrBot 主进程的模型路由」就是这件事的自述。

## Jarvis 里怎么移植

**没有那台服务，所以抓取与提取搬进插件自己。** 这是本次移植最大的改动，
也是最需要说清代价的一处。

| 原实现 | 这里 | 代价 |
|---|---|---|
| 服务端 `trafilatura` 提正文 | `extract_readable()`：正则剥 `script/style/注释` → 块级标签转换行 → 剥标签 → 实体反转义 → 空白规整 | **不如 trafilatura**：不做 DOM 权重，导航栏/页脚可能混进正文 |
| 服务端 `ytdlp` + 转写 + 画面分析 | **不支持**，返回 `unsupported_format` | 见下 |
| 服务端 `pypdf` | **不支持**，同上 | 见下 |
| 服务端 feed 展开 | **不支持**，同上 | 见下 |
| 服务端 LLM 整理 | **没有整理**，直接存提取出的正文 | 插件 API 没有「调模型」的通道，不假装有 |
| `kb_manager.get_kb_by_name`（多库 + 实例缓存，兼容两代 API） | `POST /v1/kb/documents`（`_shared/kb_client`） | Jarvis 只有一个库，没有名字 |
| `notified.json` 落盘去重 | 进程内最近 20 条（只给 `web_learn_recent`） | **不落盘**，重启即失；不假装是持久历史 |
| 每 8 秒轮询 + `context.send_message` 回群 | **工具式**，一次调用同步返回 | 宿主无主动出站通道 |
| `/自学` 十个子命令 | 四个工具 | 内核 v3 只有 `ToolCall` |

### 明确不支持的四类（显式报错，绝不空成功）

原插件靠工作流服务实现，这里没有等价能力，所以一律返回
`{"ok": false, "error_kind": "unsupported_format", "unsupported": "<kind>",
"workflow_service_required": true}`：

| 类别 | 判据 | 原因 |
|---|---|---|
| `video` | 域名命中 `bilibili.com` / `b23.tv` / `youtube.com` / `youtu.be` / `douyin.com` …，或响应头是 `video/*` / `audio/*` | 要下载 + 字幕 + 画面分析 |
| `binary` | 扩展名 `.pdf/.doc(x)/.epub/.mobi/.ppt(x)/.xls(x)/.zip/…`，或响应头 `application/pdf` 等 | 要 PDF/Office 解析器（第三方依赖） |
| `feed` | `.rss/.atom/.xml`、路径含 `/feed` 或 `/rss`，或响应头 `application/rss+xml` | 要 feed 解析 + 批量提交 |
| `batch`（列表页） | —— | 要跟随页面链接抓 N 篇；`web_learn` 只学单篇 |

视频/二进制/订阅的判定在**抓取之前**就做（省一次外网请求）；响应头能不能
推翻 URL 猜测，靠 `content_kind()` 再判一次（实测：URL 不带 `.pdf` 但响应头是
`application/pdf` 的情况真的存在，见测试 `test_pdf_by_content_type`）。

## 抓取的四条硬约束

1. **默认拒绝内网/回环地址。** `allow_private_hosts=false` 时
   `http://127.0.0.1:8787/...` 直接拒（`error_kind=private_host`）。
   理由：抓取会把页面正文写进知识库，等于把本机接口内容上传；默认不该允许。
   要抓本机页面得显式打开这个开关。
2. **不做 DNS 解析。** 挡不住「公网域名解析到内网」——那需要宿主侧的 egress
   控制，插件进程无权做。**不假装做了。**
3. **读盘有上限。** `max_bytes`（默认 4 MiB）+ 1 字节探测是否超限，超了标
   `fetch_truncated`。
4. **charset 三级降级。** 响应头 charset → body 前 2 KB 的 `meta charset` →
   `utf-8` strict → `gb18030` → `utf-8` replace。中文站点把编码写在 meta 里
   而不是响应头，是常态（原插件的服务端也是这么处理的，只是它用 httpx 的
   自动探测）。

## 入库的判重语义（照 `kb_api.rs`）

- 服务端按**内容 sha256** 判重，不看 title：同一份字节重传返回
  `HTTP 200 + deduped=true + 已有文档`，**既不新建也不更新**；
- 所以 `force=true` 的正确做法是**先按标题全删再传**（`kb_client.delete_by_title`），
  直接重传等于什么都没做；
- `embed_error` 非空表示「文档进去了但向量没生成 → 语义检索命中不到」，原样
  透出成 `warning`，不当成功也不当失败；
- 503 + `code=kb_disabled` 单独译成「知识库未启用」，其余 `KbError` 报
  「入库失败（HTTP xxx）」。

## 工具清单（4 个）

| 工具 | 参数 | 说明 |
|---|---|---|
| `web_learn` | `url`*, `title`, `force` | 抓 + 提取 + 入库 |
| `web_learn_probe` | `url`* | 只探测类型/可抓性/正文长度，**不入库** |
| `web_learn_status` | — | KB 地址、抓取上限、`/v1/kb/stats`、不支持清单 |
| `web_learn_recent` | `limit` | 进程内最近记录（明确标 `persistent: false`） |

失败统一带 `error_kind`：`bad_url` / `private_host` / `transport_error` /
`http_error` / `empty_content` / `unsupported_format` / `kb_disabled` / `kb_error`。

## 配置（`plugin.toml` 的 `[config]`）

| 键 | 默认 | 说明 |
|---|---|---|
| `kb_base_url` | `http://127.0.0.1:8787` | Jarvis 服务 |
| `kb_api_key` | `""` | 知识库鉴权 |
| `timeout` | `20` | 抓取超时（秒） |
| `max_bytes` | `4194304` | 单页读盘上限 |
| `doc_prefix` | `""` | 入库标题前缀，用来区分来源 |
| `max_doc_chars` | `120000` | 单篇正文上限，0 = 不截 |
| `allow_private_hosts` | `false` | 是否允许抓内网/本机 |
| `user_agent` | `jarvis-plugin-web_learner/0.1.0` | 请求头 |

改配置走 `instance.reconfigure({...})`（会重算派生字段）。

## 与 `plugins/workflow-learner` 的关系

`workflow-learner` 是**同一个 learn-workflow 服务**的另一个客户端
（`astrbot_plugin_workflow_learner` 的移植），它保留「调服务」这条路：
提交 `/jobs`、轮询、取 doc、导入 KB，全部靠那台服务。

本插件走「自己抓」，不依赖那台服务。两者**目标不同**（一个要求有服务、
一个要求没有），按 `DECISIONS.md` 规则 2 核实过：**不是重复实现**。
两条路都留着 —— 有服务的部署用 `workflow-learner`（能处理视频/PDF），
没服务的部署用本插件（只能处理网页）。

## 缺什么（partial 的具体内容）

1. **视频 / PDF / 订阅 / 批量**四类 —— 需要工作流服务或第三方解析库，
   本插件显式报 `unsupported_format`，不返回空成功；
2. **服务端 LLM 整理** —— 提取出的是原始正文，没有「按某个方向整理」；
3. **持久历史 / 主动通知** —— 宿主没有出站通道与常驻调度器，只有进程内记录
   与同步返回；
4. **正文提取质量** —— 没有 `trafilatura` 的 DOM 权重，导航栏可能混进正文。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest plugins.web_learner.test_main -v
```

45 条。**不发任何外部请求**，起两个本地假服务：

- `FakeSite`：假网页站（正常文章 / og:title / GBK / 无 charset 的 GBK /
  纯 JS 空页 / markdown / RSS / PDF / 超大页 / 404 / 302 重定向）；
- `_shared/testing.FakeKbServer`：假 Jarvis 知识库（503 `kb_disabled`、
  sha256 判重、`embed_error`）。

再覆盖纯函数：类型分类、URL 守卫、正文提取、实体反转义、块级换行、
charset 三级降级、`max_bytes` 截断、`max_doc_chars` 截断。

## 踩过的坑

1. **全角空格被折叠。** `re.sub(r"\s+", " ", title)` 会吃掉 `U+3000`
   （中文标题里那个「全角空格」），于是 `零依赖抓网页　的几个坑` 变成
   `零依赖抓网页 的几个坑`。改成只折叠 ASCII 空白 `[ \t\r\n]`。
2. **`<p>` 之间是空行，不是单换行。** 每个块级标签各产生一个 `\n`，
   所以 `</p><p>` 变成 `\n\n`。这其实是**对的**（正文段落就该空行分隔），
   第一版测试写错成期望单换行。
3. **内网守卫要返回而不是抛。** `learn_one()` 承诺「不抛业务异常」，但
   第一版把 `_guard_url()` 的 `LearnError` 直接漏出去了，工具层收到异常
   而不是 `{"ok": false}`。改成 `try/except` 转成结构化返回。
