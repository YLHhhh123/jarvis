# Discord 适配器插件

Jarvis 适配器框架的**内置插件**：把 Discord 消息接进来，把回复发回去。

```
Discord
 ↕
Gateway (wss://)          ← 收：MESSAGE_CREATE，长连接 + 心跳 + 补发
REST  (https://)          ← 发：POST /channels/{id}/messages
 ↕
本插件                     DiscordAdapter / GatewayClient / DiscordAPI / convert
 ↕  IncomingMessage / OutgoingMessage
Jarvis 框架                 Router / Session / Brain / 分段
```

## 文件

| 文件 | 职责 |
|---|---|
| `plugin.toml` | 插件清单：name / version / entry / config_schema |
| `__init__.py` | 包说明。**不导出 adapter**，保证 `convert` 能被单独 import |
| `adapter.py` | `DiscordAdapter`：起 Gateway、转事件、`send()` |
| `gateway.py` | `GatewayClient`：WebSocket 协议（HELLO / IDENTIFY / 心跳 / RESUME / 重连） |
| `api.py` | `DiscordAPI`：REST 封装 + 每频道令牌桶 + 429 重试 |
| `convert.py` | `MESSAGE_CREATE` → `IncomingMessage`（本插件唯一独有的语义） |

## 依赖

```bash
pip install -r jarvis_adapter/builtin/discord/requirements.txt   # 只有 aiohttp
```

**不用 `discord.py`。** 我们只要「收消息 + 发消息」，自己实现的 Gateway 约
350 行，比拖进完整的命令框架 / 扩展系统 / cog 生命周期更可控。框架本身已经
依赖 aiohttp，所以这个插件**零新增依赖**。

## 配置

```toml
[adapters.discord]
enabled = true
bot_token = "MTIzNDU2Nzg5.GHIJKL.abcdefghijklmnopqrstuvwxyz0123456789"
command_prefix = "!"
gateway_url = ""                                  # 空 = 自动发现
api_base = "https://discord.com/api/v10"
allow_channel_ids = ""                            # 空 = 全部频道
intents = 37377                                   # 一般不用改
request_timeout_seconds = 10
```

| 键 | 说明 |
|---|---|
| `bot_token` | **必填、secret**。Developer Portal → Bot → Reset Token 拿到 |
| `command_prefix` | 指令前缀。Discord 社区习惯 `!`；空串 = 不识别 |
| `gateway_url` | 自建网关 / 测试用。空则由 `GET /gateway/bot` 自动发现 |
| `api_base` | REST 前缀。换 API 版本号时改这里 |
| `allow_channel_ids` | 只响应这些频道，逗号分隔。适合「只在一个频道跑」的部署 |
| `intents` | 位掩码，默认 37377。见下节 |
| `request_timeout_seconds` | 单次 REST 超时（秒） |

## Intents：为什么是 37377

Intents 是**位掩码**，算错就收不到消息。本插件用的是四个：

| Intent | 位 | 值 | 为什么需要 |
|---|---|---|---|
| `GUILDS` | `1 << 0` | `1` | 频道/服务器元数据。不给的话 `channel_id` 拿不到名字，且部分 GUILD_* 事件缺失 |
| `GUILD_MESSAGES` | `1 << 9` | `512` | **服务器频道里的消息**。不给就只有私信能收到 |
| `DIRECT_MESSAGES` | `1 << 12` | `4096` | **私信消息**。不给 DM 完全收不到 |
| `MESSAGE_CONTENT` | `1 << 15` | `32768` | **特权**。不给的话消息能收到但 `content` 是**空串** |

```
1 | 512 | 4096 | 32768 = 37377
```

**`MESSAGE_CONTENT` 是特权 intent**，必须在 Developer Portal 手动开启（下一节）。
没开的表现是「bot 在线、事件也进来了，但每条消息的正文都是空的」——
`convert.py` 会把空正文判成空消息丢掉，于是现象变成**bot 完全不说话**，
而日志里一条错误都没有。这是最常见、最难查的一个坑。

启动时如果 `intents` 里没有这一位，插件会打一条 WARNING 直接说明。

## 如何创建 Discord bot（完整步骤）

### 1. 建应用

1. 打开 <https://discord.com/developers/applications>
2. 右上角 **New Application** → 起个名字（这就是 bot 的初始用户名）→ 同意条款

### 2. 拿 token

1. 左侧 **Bot** 页
2. **Reset Token** → **Yes, do it**（如果之前没生成过，按钮是 **Add Bot**）
3. 复制那串 token。**它只显示一次**，关掉页面就再也看不到了，只能重 reset

token 形如 `MTIzNDU2Nzg5MDEyMzQ1Njc4.GHIJKL.abcdefghijklmnopqrstuvwxyz0123456789`。
它等价于 bot 的密码，进 `[adapters.discord] bot_token`，不要提交到仓库。

### 3. 开 MESSAGE_CONTENT 特权 intent（关键一步）

1. 同一页往下滚到 **Privileged Gateway Intents**
2. 三个开关：
   - **Presence Intent** —— 不需要（那是「谁在线」）
   - **Server Members Intent** —— 不需要（那是成员列表/成员变动）
   - **Message Content Intent** —— **必须打开** ← 就是这个
3. 拨到 ON → 出现确认弹窗 → **Save Changes**

> 未验证的 bot（在 100 个服务器以下）可以直接开。已上线的 bot 需要走审核，
> 自用部署不会碰到这一步。

### 4. 邀请 bot 进服务器

1. 左侧 **OAuth2** → **URL Generator**
2. **Scopes** 勾：`bot`
3. **Bot Permissions** 勾：
   - `View Channels`（看频道）
   - `Send Messages`（发消息）
   - `Read Message History`（读历史，回复引用要用）
   - `Embed Links` / `Attach Files`（可选，发链接/文件时需要）
4. 复制页面底部生成的 URL，浏览器打开 → 选服务器 → **Authorize**

权限码 `Send Messages` 是 `2048`，`View Channels` 是 `1024`，
`Read Message History` 是 `65536`，三个加起来 `68608`。如果只想拼 URL：

```
https://discord.com/api/oauth2/authorize?client_id=<APP_ID>&permissions=68608&scope=bot
```

`<APP_ID>` 在 **General Information** 页的 **Application ID**。

### 5. 拿频道 id

Discord 客户端 → **用户设置 → 高级 → 开发者模式** 打开 →
右键频道 → **复制频道 ID**。填进 `allow_channel_ids` 可以只在一个频道工作。

### 6. 验证

```bash
cd adapters/core
python -m jarvis_adapter --list-plugins     # 应该看到 discord v1.0.0 [builtin]
```

启动日志里应该出现：

```
[discord] 已发 IDENTIFY（intents=37377）
[discord] Gateway 就绪 bot=mybot(111111111111111111) session=xxxxxxxx guilds=1
[discord] Discord 适配器已启动（intents=37377，前缀='!'，频道过滤=全部）
```

然后在服务器频道里 `@mybot 你好`，或私信它。

## 分层：插件做了什么、没做什么

**做了**：

- 连 Gateway（自动发现地址 / 心跳 / 断线指数退避重连 / RESUME 补发）
- `MESSAGE_CREATE` → `IncomingMessage`
- 算三个布尔标记：`is_group` / `mentions_me` / `is_command`
- 清理正文：`<@id>` → `@名字`、`<#id>` → `#id`、`<@&id>` → `@&id`
- 附件转占位符：`[图片]` / `[文件: 名]`
- 防 bot 循环：`author.bot == true` 与自己的 id 一律丢弃
- `OutgoingMessage` → `POST /channels/{id}/messages`，`reply_to_id` 非空时带
  `message_reference`

**没做**（框架的事）：

- 要不要回（Router）
- session_id（框架统一 `discord:group:<channel_id>` / `discord:private:<channel_id>`）
- 调 Jarvis、长回复分段、发送重试

## Gateway 重连与恢复策略

三种断开分开处理：

| 触发 | 动作 | session |
|---|---|---|
| **OP 7 RECONNECT** | 立刻重连（服务端要求换连接） | 保留 → RESUME |
| **OP 9 INVALID_SESSION** `d=true` | 立刻重连 | 保留 → RESUME |
| **OP 9 INVALID_SESSION** `d=false` | 立刻重连 | **清空** → 重新 IDENTIFY |
| **连接断开 / 网络错** | 指数退避后重连 | 保留 → RESUME |
| **心跳连续 2 次无 ACK** | 主动关闭 → 退避重连 | 保留 → RESUME |

**退避**：`1 → 2 → 4 → 8 → 16 → 32 → 60` 秒封顶。连上后归位到 1 秒。
Discord 对频繁重连有惩罚（无效 session 过多会临时封 IP），所以宁可慢一点。

**为什么优先 RESUME**：RESUME 会补发断线期间漏掉的事件（Gateway 保留
一段时间的 replay buffer）。重新 IDENTIFY 会丢掉那几秒的消息，而且要重收
整个 READY（大 bot 的 READY 有几十 MB）。

**为什么 ACK 阈值是 2 而不是 1**：偶发丢包会让单个 ACK 迟到几百毫秒，
一次就断会变成「网络稍差就疯狂重连」。

## 限流

三个层级同时存在（全局 50 req/s、每路由、每频道 5 msg/5 s）。本实现：

1. **每频道滑动窗口令牌桶**（5 条 / 5 秒），把正常发送压在限速之下
2. **429 兜底**：读 `retry_after`（JSON 体 > `Retry-After` header >
   `X-RateLimit-Reset-After`），`await asyncio.sleep()` 后重试，最多 3 次
3. **401 / 403 直接抛**：token 错、没权限，重试一万次也不会好

用滑动窗口而不是「每 1 秒放一个令牌」：后者突发能力只有 1，而 Discord 允许
一次连发 5 条。用户看到「长回复被切成 4 段」时能一次性收到，而不是每 1 秒
收一段。

## 已知限制

### 1. 不支持 slash command（`/` 开头的官方指令）

Discord 的 `/help`、`/ping` 不是消息，而是 `INTERACTION_CREATE` 事件，
需要先 `PUT /applications/{id}/commands` 注册命令，再在 3 秒内回
`POST /interactions/{id}/{token}/callback`。**本插件第一版不做**：

- 它是一条完全独立的协议（签名验证、命令注册、延迟响应、组件交互）
- 与「收消息 → 问大脑 → 发回复」这条链路的重合度很低
- 前缀指令（`!help`）已经够用，而且对模型更自然

需要 `/` 指令时的替代方案：用 Discord 客户端自带的
**Integrations → Webhooks** 或者另写一个只处理 interaction 的小服务。

### 2. 频道提及只还原成 id

`<#456>` → `#456`，不是 `#general`。还原频道名要额外一次
`GET /channels/{id}`，每条消息一次往返会在高峰期放大延迟并吃掉限流额度。
需要名字时看 `raw`，自己查。

### 3. 不支持分片（sharding）

`GET /gateway/bot` 返回 `shards > 1` 时会打 WARNING 并只连一个连接。
Bot 在 2500 个服务器以下不需要分片；超过之后部分 guild 的事件会缺失。

### 4. 不剥指令前缀

`!help` 原样交给模型（`is_command=True`）。与 QQ 插件不同——那边群聊的
`/help` 会剥成 `help`。Discord 这边保留前缀是因为 `!` 同时也是正文的一部分
（`!` 在正常句子里很少出现在句首，产生的歧义小），而且模型看到命令名
`help` 比看到 `!help` 少一点上下文。

### 5. 类身份不能跨加载路径比较

框架通过合成包 `_JARVIS_plugin_discord` 动态加载 `adapter.py`。如果测试文件
里又静态 `import jarvis_adapter.builtin.discord.adapter`，同一个源文件会被导入
两次，得到**两个不同的类对象**。插件代码不能依赖
`issubclass(x, DiscordAdapter)` 这类跨路径身份判断；按 `x.name == "discord"`
或 `isinstance(x, AdapterPlugin)` 判断。

### 6. 回复不自动算「点名」

用户「回复」bot 的一条消息时，`reply_to_id` 会有值，但 `mentions_me` 仍是
`False`。Discord 用户经常顺手回复上一条，不代表在叫 bot。要不要回由 Router
按 `is_group` 与配置决定——这个判断不该由插件替 Router 做。

### 7. 附件只转占位符，不下载

`[图片]` / `[文件: a.png]`。要真正看图需要把 `attachments[].url` 拉下来
再喂给多模态模型——那是框架/大脑层的事，不是适配器层的。

## 测试

```bash
cd adapters/core
.venv/bin/python -m pytest tests/test_discord_plugin.py -v
```

85 个用例，**全部 mock，不需要真 token**：

| 层 | 用例 | 手段 |
|---|---|---|
| `convert` | 20+ | 纯函数，只喂 dict |
| `api` | 8 | **真** aiohttp 起本地假 Discord REST，真跑 HTTP 往返 |
| `gateway` | 15 | 假 WebSocket（`FakeWS`），断言我们发出的每一帧 |
| `adapter` | 12 | 替换 `_make_api` / `_make_gateway` |
| 清单/发现 | 4 | 真读 `plugin.toml` + 框架 `PluginManager.discover()` |

不打真 Gateway 的原因：要真 token，且 Discord 对频繁 IDENTIFY 有惩罚。
协议正确性靠「帧的内容」断言（`op`、`d.intents`、`d.seq`），不靠
「服务器接受了」。
