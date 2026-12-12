# kb-inbox

引用一条消息 → 审批 → 整理成文档 → 入公共知识库。
**状态：`partial`** —— 平台通知**已实现**，**仍缺**：引用入口与主动调模型。

**原缺什么**：`message.send_text` 没人实现，审批群通知发不出去。
**现在**：该动作是框架层通用动作；缺能力时仍如实报 `notified=false` + `notify_note`。

**仍缺的两条都不是平台动作**：
- **引用消息入口** —— 钩子 payload 只有 `user_text`，没有 `Reply.chain`。
  由适配器把消息链转成中间表示后调 `inbox_normalize`（该工具就是那个入口）；
- **主动调模型** —— 插件的 `@chat_provider` 是**被调用方**，没有「主动调模型」
  的通路；`inbox_approve` 只产出 prompt，内核调完再用 `inbox_polish` 回填。

---

原状态说明（保留）：类型判定 / 快照归一 / 状态机 / 判重 / KB 写入全部 `complete`，
「整理」需要内核调模型，「通知」与「引用入口」需要平台能力。

---

## 原插件做什么

`astrbot_plugin_kb_inbox`（1270 行）。七类内容都能投稿：

| 类型 | 来源 | 处理 |
|---|---|---|
| `file_direct` | `txt`/`md`/`rst`/`docx`/`xls`/`xlsx`/`epub`/`pdf` | 原样入库 |
| `file_convert` | 其它格式 / 指令指定 `md`、`txt` | 解析成文本 → 模型整理 |
| `text` | 纯文本 | 模型整理 |
| `image` | 图片 | 视觉模型转文字 → 整理 |
| `url` | 网页 | 抓正文 → 清洗 |
| `video` | 视频链接 / 组件 | 代下载后回发审批群，人工转写 |
| `forward` | 合并转发 | 拉取展开 → 整理 |

七条命令：`/入库`、`/入库审批`、`/入库同意`、`/入库拒绝`、`/入库状态`、
`/入库我的`、`/入库取消`、`/入库自检`。

## AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| **24 个消息组件类** | `snapshot.py` 是一个 300 行 `isinstance` 长链 —— 每个组件怎么文本化、要不要落盘、要不要 STT，逐个写。这是全插件最大的体量来源 |
| `Reply.chain` 嵌套 | 嵌套引用折叠成文本；合并转发要 `bot.api.call_action("get_forward_msg")` 拉 |
| NapCat 临时文件随时被清理 | 媒体**必须复制**进插件 data 目录，`snap` 里存相对文件名 |
| `context.kb_manager`（多库） | `resolve_kb()` 三步：按名找库 → 查 `kb_insts` → 查 `init_error` |
| `context.send_message(session)` | 审批群通知 + 投稿人回执 |
| `asyncio.Queue` 后台 worker | 提交立刻返回，处理异步跑 |
| `context.llm_generate(provider_id, image_urls)` | 整理与图片识别共用一条通路 |
| `get_astrbot_plugin_data_path()` | 记录 / 媒体 / 状态全在这里 |

## 在 Jarvis 里换成什么做法

### 1. 组件长链 → 一个 `normalize_segments()` 纯函数

原实现接收组件**对象**，只能 `isinstance`。Jarvis 没有组件类，所以约定
**中间表示**（由适配器产出）：

```json
{"type": "text", "text": "..."}
{"type": "at", "qq": "12345", "name": "小明"}
{"type": "image", "src": "https://… 或 base64://… 或 /path"}
{"type": "file", "name": "手册.pdf", "src": "…"}
{"type": "record", "src": "…", "transcript": "语音转写"}
{"type": "forward", "nodes": [{"sender_id","nickname","time","text"}]}
{"type": "json_card", "data": "{...}"}
{"type": "share", "title": "…", "content": "…", "url": "…"}
{"type": "reply", "id": "88", "chain": [...]}
{"type": "poke"} / {"type": "dice"} / {"type": "rps"} / {"type": "contact"}
```

`normalize_segments()` 产出与原 `snapshot_reply()` **同形的 snap**：
`text` / `images` / `files` / `videos` / `audios` / `forward_nodes` /
`has_forward` / `skipped` / `unknown`。

**`skipped` 与 `unknown` 分开**：前者是「认识这个类型但取不到内容」
（没来源地址），后者是「不认识这个类型」。混在一起以后没法判断该怪谁。

### 2. 七类判定逐字保留

`classify()` 的判定顺序改一个字就改语义：

1. **合并转发优先** —— 节点文本已拼好，往下走会被 `text` 分支抢走
2. **视频优先于文本** —— 含视频链接的文本该走视频流程
3. **文件优先于文本** —— 带附件就以附件为准，正文可能只是说明
4. **URL 在图片之前** —— 分享链接通常带缩略图，链接才是主体

`SUPPORTED_EXTS` / `TARGET_EXTS` / `VIDEO_HOSTS` / `VIDEO_EXTS` 四个常量一字未改。
`.doc` 老格式单独拒绝（提示转 `.docx`），这条也保留了。

### 3. 多库 → 单库

`/v1/kb/*` 整台机器**只有一个库**，`kb_name` / `create_kb` / `kb_insts` 全部删掉。
文档归属靠**标题前缀** `doc_prefix`（缺省 `inbox_`）区分：

| 前缀 | 来源 |
|---|---|
| `inbox_` | 人工投稿（本插件） |
| `dsh_` | DSH 记忆同步 |
| `learn_` | 学习工作流 |
| `chatmem_` | 每日聊天总结 |

前缀是孤儿排查的唯一判据 —— **绝不能**清掉不带自己前缀的文档。

### 4. `InboxStore` 完整保留

4 位短 ID（回绕、跳过占用）、六状态机、`ACTIVE_STATES`、`MAX_RECORDS=500`、
按 `(submitter_id, reply_id)` 判重、`list_pending` / `list_by_user` —— 全是纯逻辑。
`asyncio.Lock` 换 `threading.Lock`（工具可能在工作线程）。

状态机：

```
pending → approved → processing → done
   ├→ rejected（终态）
   └→ cancelled（终态）
processing → failed（终态）
```

`normalize_id()` 把 `3` / `"03"` / `"#3"` / `"＃3"` 都归成 `"0003"` ——
用户打 `/入库同意 3` 时传的是 `"3"`，而记录键是 `"0003"`。

### 5. 后台 worker → 就地同步 + `defer`

原实现 `submit(rid)` 丢队列、worker 异步跑。Jarvis 的工具本来就在线程池里，
**同步处理更简单且可测**。代价：一次审批要等整条处理链跑完，而工具超时是
60 秒 —— 长网页会撞上。

所以 `inbox_approve` 支持 `defer=true` 只改状态，真正的处理交给
`inbox_process`（内核 cron 或再点一次）。

### 6. 调模型这一步交出去

原实现 `context.llm_generate(...)` 是内核注入的模型通路。Jarvis 的插件**没有**
这条通路 —— `@chat_provider` 是**被调用方**，不是调用方。

整理拆成两段：

```
inbox_approve(rid)        → 改状态 + 返回 prompt（system + user）
   ↓ 内核拿 prompt 调模型
inbox_polish(rid, text)   → 吃模型结果，写进知识库
```

`direct` 类（支持格式的文件、纯文本直存）**不需要这一跳**，直接上传。
这样既不假装能调模型，也不撒谎说「已入库」。

## 配置

| 键 | 缺省 | 说明 |
|---|---|---|
| `enabled` | `true` | 总开关 |
| `doc_prefix` | `inbox_` | 标题前缀，也是孤儿排查的唯一判据 |
| `approve_chat_id` | `""` | 审批群 / 审批会话。留空 = 通知发不出去但记录照建 |
| `notify_submitter` | `true` | 拒绝时通知投稿人 |
| `admin_auto_approve` | `false` | 管理员投稿免审批 |
| `max_file_mb` | `50` | 单条媒体上限 |
| `video_max_mb` | `500` | 视频下载上限（当前不代跑） |
| `ytdlp_path` | `""` | yt-dlp 路径。留空 = 视频只能人工处理 |
| `state_path` | `var/records.json` | 记录表 |
| `media_dir` | `var/media` | 媒体目录 |
| `clean_prompt` | 见 toml | 整理的 system prompt |
| `kb_base_url` / `kb_api_key` / `request_timeout` | — | 知识库连接 |

环境变量：`JARVIS_PLUGIN_KB_INBOX_<KEY>`。

## 工具

| 工具 | 什么时候该用 |
|---|---|
| `inbox_normalize` | 适配器把引用内容转成快照时（先看看识别成什么） |
| `inbox_submit` | 「我要投稿 / 这个入库」 |
| `inbox_approve` | 管理员「同意 3」 |
| `inbox_process` | 处理 defer 过的 / 重试失败的 |
| `inbox_polish` | 模型整理完，回填正文 |
| `inbox_reject` | 管理员「拒绝 3 原因」 |
| `inbox_pending` | 「有什么待审」 |
| `inbox_status` | 「我的投稿到哪了」 |
| `inbox_mine` | 「我投过什么」 |
| `inbox_cancel` | 「撤回 3」 |
| `inbox_selfcheck` | 排查「投稿了没反应」 |

## 缺什么（四条，如实）

### 1. 没有「引用一条消息」这个入口

Jarvis 的钩子 payload 只有 `user_text`，没有 `Reply.chain`。所以「引用」必须
由**适配器**把消息链转成上面的中间表示，调 `inbox_normalize` 再调 `inbox_submit`。
`inbox_normalize` 就是那个入口 —— 它接受任意段类型并把不认识的记进 `unknown`，
所以适配器不需要把 24 种组件全实现，能转几种转几种。

### 2. 不能调模型

见上「6」。`inbox_approve` 只产出 prompt（`needs_polish=true`），
真正的整理由内核完成，再用 `inbox_polish` 回填。

### 3. 视频代下载做不到

原实现 shell 出 `yt-dlp` + `asyncio.create_subprocess_exec`，还带 900 秒超时。
宿主是零依赖、也不假设外部可执行存在。`ytdlp_path` 只做登记：
配了也只报「请管理员下载后把转写用 `inbox_polish` 回填」，不假装下过。

### 4. 审批群通知需要平台能力

缺 `message.send_text` 时 `notified=false` + `notify_note` 写明缺哪个动作，
但记录照常建立（记账与通知是两件事，不压成一个布尔）。

## 已知瑕疵（上游带过来的）

`extract_urls` 的正则是 `https?://[^\s<>"'）)]+` —— **不含中文句号**。
所以 `看 http://b.cn/y。` 里的句号会被吃进 URL。这是上游行为，逐字保留了
（改了会让 `url_ext` 的判定路径与原插件不一致）。真去抓的时候多半 404，
属于已知瑕疵，不是本插件引入的。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest discover -s plugins/kb-inbox -p "test_*.py" -v
```

125 条。覆盖：文本工具（URL/扩展名/文件名清洗/HTML/代码围栏/目标格式/JSON 卡片）、
消息段归一（全部 16 种段类型 + `skipped` 与 `unknown` 分流 + 节点上限 + 嵌套引用折叠）、
七类判定（含 `.doc` 拒绝、转发无节点、指令强制转换、三种 URL 分支）、
标题拼装（扩展名只能落在服务端认的三种）、整理提示词（按类型分任务 / 截断 / 来源链接）、
记录表（短 ID 回绕、`normalize_id` 四种写法、状态机、判重、`MAX_RECORDS` 裁剪、
坏文件备份、往返）、提交（判重 / 空内容 / 缺身份 / 管理员自动批准 / 通知四种结局）、
审批（defer / 直存上传 / 需要整理 / 视频缺 yt-dlp / 重试失败）、回填（围栏剥离 /
空正文 / 已结束拒绝 / 判重命中上报）、KB 错误三类（503 / 401 / 网络）、
拒绝与查询（权限 / 状态 / 撤回 / 自检）、注册表（11 个工具）。

知识库走**本地回环假服务**（`_shared/testing.py`），通知走 `RecordingClient`。
假服务**按类共享**（起一次约 40ms，125 条用例各自起会白花好几秒），
每条用例清空 `documents` 保证断言「库里恰好有几份」成立。
