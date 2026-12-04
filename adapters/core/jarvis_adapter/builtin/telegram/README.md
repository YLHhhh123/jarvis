# Telegram 适配器插件（Bot API）

Jarvis 适配器框架的**内置插件**：把 Telegram 消息接进来，把回复发回去。

```
Telegram
 ↕
Bot API（官方 / 自建 server / 国内中转）    HTTPS
 ↕
本插件                                     长轮询（默认）或 Webhook
 ↕  IncomingMessage / OutgoingMessage
Jarvis 框架                                 Router / Session / Brain / 分段
```

**零额外依赖**：只用框架已经依赖的 `aiohttp`。

## 文件

| 文件 | 职责 |
|---|---|
| `plugin.toml` | 插件清单：name / version / entry / config_schema |
| `__init__.py` | 包说明。**不导出 adapter**，保证 `convert` 能被单独 import |
| `adapter.py` | `TelegramAdapter`：起轮询/webhook、收 update、`send()` |
| `api.py` | Bot API 的 HTTP 封装：重试 / 429 限流 / 错误翻译 |
| `convert.py` | `Update` → `IncomingMessage`（本插件唯一独有的语义） |
| `requirements.txt` | 空的，说明「不需要额外装东西」 |

## 配置

```toml
[adapters.telegram]
enabled = true
bot_token = "123456789:AAH...你的 token"
mode = "polling"                 # polling（默认，无需公网）| webhook
base_url = "https://api.telegram.org"
poll_timeout = 30
command_prefix = "/"

# 只有 webhook 模式才用
webhook_bind = "0.0.0.0"
webhook_port = 8891
webhook_path = "/tg/webhook"
webhook_secret = "一串随机字符串"   # 强烈建议设，见下
webhook_url = "https://你的域名/tg/webhook"   # 留空则本进程不自动 setWebhook
```

### 怎么拿 bot_token

1. 在 Telegram 里搜 **@BotFather**（注意是带蓝勾的那个），发 `/start`。
2. 发 `/newbot`，按提示给一个**显示名**（随便，中文也行）和一个
   **username**（必须全局唯一、以 `bot` 结尾，如 `my_JARVIS_bot`）。
3. BotFather 会回一条：

   ```
   Use this token to access the HTTP API:
   123456789:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
   ```

   那一串就是 `bot_token`。**它等于这个 bot 的密码**：拿到的人可以以 bot 身份
   收发所有消息。不要贴到公开的地方，不要进 git。
4. （可选）发 `/setdescription`、`/setcommands` 配置介绍和指令菜单。
5. （可选）发 `/setprivacy` → `Disable`。
   **只有关掉 privacy mode，bot 才能看到群里的普通聊天**；
   默认开启时它只能看到 `/指令` 和 @ 它的消息。本适配器的 `mentions_me`
   与 `is_command` 逻辑两种模式都工作，但想让它「读懂群聊上下文」就得关掉。

然后把 bot 拉进群，或者直接私聊它。**私聊必须先由用户发起**
（Telegram 不允许 bot 主动开私聊；`send` 到一个没聊过的人会返回
`403 Forbidden: bot can't initiate conversation with a user`）。

### 两种模式的选型

| | 长轮询 `polling` | Webhook `webhook` |
|---|---|---|
| 需要公网 IP | 否 | 是 |
| 需要 HTTPS 证书 | 否 | 是（Telegram 只往 443/80/88/8443 发） |
| 延迟 | 0~1s（长轮询本身就是推送） | 更低 |
| 多实例 | 不行（会互相抢 update） | 可以 |
| 适用 | 家用宽带 / NAT / 内网服务器 | 有域名和证书的正式部署 |

**默认长轮询**，因为它不需要任何网络基础设施就能跑起来。

## 分层：插件做了什么、没做什么

**做了**：

- 连 Bot API（`getMe` 验 token + 拿 bot id/username）
- 长轮询 `/getUpdates`（处理 offset 确认、429、409）或起 HTTP 服务收 webhook
- `message` → `IncomingMessage`，算三个布尔标记
- **话题隔离**：论坛话题的 `channel_id = "{chat_id}:{thread_id}"`
- **剥掉 `/cmd@botusername` 里的 `@botusername`**
- 媒体 → 占位符（图片/文件/语音/贴纸/位置/投票/…）
- `OutgoingMessage` → `sendMessage`（拆 `chat_id` + `thread_id`，带引用回复）

**没做**（框架的事）：

- 要不要回（Router）
- session_id（框架统一 `telegram:group:<channel_id>` / `telegram:private:<user_id>`）
- 调 Jarvis、长回复分段、发送重试
- 4096 字符限制（框架的 `split_text` 已按 `max_reply_chars` 切好）

## 设计取舍

### 1. 论坛话题用 `chat_id:thread_id` 编码进 `channel_id`

**这是本插件最容易写错的一处。**

框架的 session_id 是 `{platform}:{scope}:{channel_id}`，也就是 `channel_id`
就是**记忆的隔离键**。一个开了「话题」（Forum Topic）的超级群，所有话题的
`chat.id` **完全相同**，只有 `message_thread_id` 不同。

如果只用 `chat.id`：

- 「技术讨论」话题里的提问会读到「闲聊」话题的上下文，模型答非所问；
- 用户在某个话题里说「重新开始」，实际清掉的是整个群的记忆；
- 两个话题并发提问会撞进同一个串行闸门，互相排队。

所以 `is_topic_message == true` 时 `channel_id = f"{chat_id}:{thread_id}"`，
`send()` 里再拆回来（`parse_channel_id`）。这样既不改框架契约
（框架只给 platform / channel_id / is_group 三个字段），又能让每个话题
各自一份历史。

**为什么不是所有带 `message_thread_id` 的消息都加后缀**：那个字段也出现在
「对某条消息的回复线程」里，此时 `is_topic_message` 为假——那些消息本来就
该在同一个群会话里。以标记为准、id 作校验，两个条件都满足才隔离。

### 2. `entities` 的 offset/length 是 **UTF-16 码元**

不是 Python 字符。一条 `😀 @mybot` 里 `@mybot` 的 offset 是 3（emoji 占 2），
而 `text[3:]` 会切出 `ybot`。所以用 `slice_utf16()` 按码元宽度走一遍。

同样的坑在剥 `/cmd@bot` 时也存在——用 `split_at_utf16()` 而不是 `text[:n]`。

### 3. 「回复 bot 的消息」也算点名

Telegram 手机端的交互是**点一下气泡回复**，不是去打 `@mybot`。
只认 `mention` 实体会导致大量「它怎么不理我」。所以
`reply_to_message.from.id == bot_id` 也置 `mentions_me = True`。

### 4. `mention` 实体**不要求 offset == 0**

Telegram 客户端会在 `@` 前插一个空格（offset=1），中文后直接 @ 也不加空格
（offset=2）。卡 `offset == 0` 会漏掉一半。而「正文里随便提一句 bot 名字」
根本不会生成 `mention` 实体（纯文本 `@mybot` 不带实体），所以不构成误判风险。

### 5. 群里 `/cmd@otherbot` 直接判成「不是指令」

一个群能装十几个 bot。`/help@pricemonitor` 明显不是问我们，照单全收会让
每次别人敲指令我们都多回一句废话。判成 `is_command = False` 后，
这条消息在群聊里会走「未点名」被 Router 跳过；正文**原样保留**（不改别人的话）。

### 6. 剥掉 `@botusername` 但**保留 `/`**

与 QQ 插件「整个前缀都去掉」不同：QQ 的 `/` 是 Jarvis 自定义的约定，
Telegram 的 `/` 是平台语法。模型看到 `/start` 更容易理解这是命令；
`@mybot` 是纯路由信息，留着会让模型回答「你说谁？」。

### 7. 429 照着 `retry_after` 等，不做指数退避

Telegram 的 429 语义是「你被限流了，N 秒后再来」，N 是服务端算好的
（1~30 秒）。用 0.5/1/2 秒去打，结果是一串注定失败的请求还额外消耗配额。
连续 429 超过 `max_429_retries`（默认 2）就抛出去——那时基本等于
「同一 token 被别的实例用光了」，再等也没用。

### 8. 启动时无条件删一次 webhook（polling 模式）

webhook 与 getUpdates 在 Telegram 侧互斥。上一轮部署配了 webhook 后改成
polling，服务端仍记着那个 URL，getUpdates 永远返回
`409 Conflict: can't use getUpdates method while webhook is active`。
这条错误看起来像「网络被墙」，实际是配置残留。启动时删一次，把坑挡在启动阶段。

运行期遇到 409 也会自动删一次再继续（见 `_poll_loop`）。

### 9. 轮询异常不退出循环

Telegram 会偶发 5xx、连接重置。一条异常就退出意味着「网络抖一下 bot 就永久
静默」，而进程还活着，监控看不出来。所以：记 ERROR → 睡 3 秒 → 继续。
只有 `stop()` 的 cancel 才结束循环。

**先推进 offset 再处理**也是刻意的：即使某条 update 处理时抛异常，
也已经向 Telegram 确认过了，不会下一轮重复拿到。重复处理（用户看到两条一样的
回复）比漏处理危险。

### 10. `sendMessage` 不带 `parse_mode`

模型输出的 Markdown 经常不平衡（`**` 只出现一次），带
`parse_mode = Markdown` 会让整条消息以 `can't parse entities` 失败。
宁可让用户看到 `**粗体**` 的字面量，也不要一条都发不出去。

### 11. 不自动猜 `webhook_url`

公网 URL 只有部署的人知道。猜一个会让 Telegram 那边一直重试失败，
而且报错出现在 Telegram 侧，本地日志干净得很——非常难查。
留空时只监听 + 打一条 WARNING 告诉你该执行什么命令。

## 已知限制

### 1. 只有文本与媒体占位符，不支持多模态

图片只转 `[图片]`，不下载。第一版不做视觉理解，这样 Jarvis 侧永远拿不到外链，
也就不会因为拉图超时把整轮对话拖死。

### 2. 不支持内联键盘 / 按钮回调

`callback_query` 直接丢弃（用户点了按钮不会触发对话）。
真要做需要新增一层「按钮 → 文本」的映射，属于业务逻辑，不该在适配器里。

### 3. 不支持 `edited_message`

编辑过的消息不会重新送给模型。Telegram 的编辑事件不带原文，
硬要处理会让「用户改错别字」变成一轮新对话。

### 4. 群里的服务消息会产生空文本

入群/退群/改群名这类系统消息也会走 `message`，本插件把它们渲染成空串，
由 Router 判 `EMPTY` 跳过。所以它们不会触发回复，但 `convert` 确实返回了一个
非 `None` 的消息对象（`text == ""`）。

### 5. 多实例共用一个 token 会互相抢 update

Telegram 的 `getUpdates` 是「谁确认谁的」，两个实例同时轮询会把消息切成两半。
需要水平扩展就用 webhook 模式。

### 6. `offset` 不落盘

`stop()` 保留实例内的 offset，但进程重启后从 0 开始，会重新拉一遍
Telegram 侧尚未确认的 update（最多 24 小时内的积压）。真要「重启不重复」
需要把 offset 写文件，那是部署层的事。

### 7. 类身份不能跨加载路径比较

框架通过合成包 `_JARVIS_plugin_telegram` 动态加载 `adapter.py`。
如果测试里又静态 `import jarvis_adapter.builtin.telegram.adapter`，同一个源文件
会被导入两次，得到**两个不同的类对象**。判断请用 `x.name == "telegram"`
或 `isinstance(x, AdapterPlugin)`，不要用 `issubclass`。

### 8. 频控只做到「不自己打自己」

`api.py` 有 50ms 的最小请求间隔（≈20 req/s），比 Telegram 的 30 msg/s 保守。
但**真正的配额由服务端决定**：同一 chat 1 msg/s、群 20 msg/min。
框架分段后连发多条长回复仍可能触发 429（此时会照 `retry_after` 等）。

## 测试

```bash
cd adapters/core
.venv/bin/pytest tests/test_telegram_plugin.py -v
```

116 个用例，三层：

- **`convert`**（纯函数）：chat.type 四种、论坛话题（含「两个话题不同会话」
  的正面断言）、mention 的三种形态、指令的四种形态、媒体占位符表、
  丢弃规则、UTF-16 偏移、显示名三级回落。
- **`api`**：起**真的** aiohttp 假 Bot API server（本地随机端口），真跑 HTTP
  往返。验证 `ok:false` 抛错（含 HTTP 200 + ok:false）、429 等够
  `retry_after`、网络错误按 0.5/1.0 退避、503+ok:false **不**重试、
  `chat_id` 负号没丢、`thread_id` 传参、token 不出现在异常里。
- **`TelegramAdapter`**：假 API 桩 + 假时钟，不碰真实网络（webhook 模式除外，
  那里真的起服务并 POST 一条 update 进来）。验证轮询启动、emit、offset 跨批递增、
  处理失败也推进 offset、异常不退出循环、`channel_id` 拆分、stop 幂等且任务真停、
  409 自动删 webhook、webhook secret 校验（403/200）、端口冲突启动失败。

## 与 QQ 插件的差异

| | QQ（OneBot v11） | Telegram（Bot API） |
|---|---|---|
| 连接方向 | 我们是服务端，客户端连进来 | 我们是客户端（轮询）；或服务端（webhook） |
| 连接库 | `aiocqhttp`（Quart + hypercorn） | 只要 `aiohttp` |
| 「@ 我」的形态 | `at` 段 | `mention` / `text_mention` / 回复 bot |
| 指令 | `/cmd`（前缀自定义） | `/cmd` 或 `/cmd@bot`（平台语法） |
| 剥前缀 | 整个前缀去掉 | 只剥 `@bot`，保留 `/` |
| 会话分裂 | 群 / 私聊 | 群 / 私聊 / **论坛话题** |
| 发送限流 | 平台侧宽松 | 有硬限（429 + `retry_after`） |
