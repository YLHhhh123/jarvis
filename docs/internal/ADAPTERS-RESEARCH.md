# 其他平台适配器调研

> 2026-12-05
> 结论：**QQ 已实现；微信需要分级推进；其余平台照插件契约定制即可。**

---

## 一、整体判断

我们的适配器框架和 **OpenClaw**（自托管网关 + 频道插件）是同一种架构。
这不是巧合 —— 两者的约束相同：

- 多个消息平台
- 一个大脑
- 平台差异要隔离在插件里

**OpenClaw 验证了这个方向是对的**，它已经有 20+ 频道插件在跑。

### 但不要直接抄它的插件

| | OpenClaw 插件 | 我们的插件 |
|---|---|---|
| 语言 | TypeScript | Python |
| 宿主 SDK | `openclaw` npm 包 | `jarvis_adapter` |
| 隔离方式 | 进程内 + 权限声明 | 进程内 |

OpenClaw 插件是 **npm 包，`peerDependencies: openclaw >= 2026.5.12`**，
脱离 OpenClaw 网关就跑不起来。所以只能**借鉴设计**，不能直接复用。

---

## 二、各平台可行性

### 2.1 QQ —— ✅ 已完成

**路径**：OneBot v11（NapCat / SnowLuma）反向 WebSocket

**状态**：已实现，234 项测试通过。

**为什么这条路好**：NapCat 是第三方协议实现，对上层暴露标准 OneBot 协议。
我们的适配器只认协议，不碰 QQ 登录本身。

---

### 2.2 微信 —— ⚠️ 三条路，差别极大

这是最难的一个，因为**微信没有给个人号开放官方接口**。

#### 方案 A：腾讯官方 iLink（`@tencent-weixin/openclaw-weixin`）

**调研结果**（实测 npm registry）：
```json
{
  "name": "@tencent-weixin/openclaw-weixin",
  "version": "2.4.10",
  "license": "MIT",
  "author": "Tencent",
  "dependencies": { "zod": "^4.3.6", "qrcode-terminal": "0.12.0" },
  "peerDependencies": { "openclaw": ">=2026.5.12" }
}
```

**由腾讯微信团队维护，MIT 许可，扫码登录，走 iLink API。**

优点：
- 官方，理论上不会因「协议异常」封号
- 扫码登录，用户操作简单
- 支持媒体

**限制（关键）**：
1. **`peerDependencies: openclaw`** —— 绑定 OpenClaw 宿主，不能独立用
2. OpenClaw 官方文档明确写：**能力元数据未声明支持群聊（仅私聊）**
3. 需要跑一个 OpenClaw 网关做中转

**能不能用**：可以，但架构变成
```
微信 → iLink → OpenClaw 插件 → OpenClaw 网关 → ??? → Jarvis
```
中间多一跳，且要维护 OpenClaw。

**更合理的用法**：**照它的思路自己写**。
iLink 是 HTTP API，扫码拿 token 后就是普通请求。理论上我们可以直接对接，
但要先逆向它的 API（插件代码是 MIT，可读）。

#### 方案 B：企业微信 / 公众号

**路径**：官方 API（企业微信应用消息、公众号客服消息）

优点：
- 完全官方，最稳
- 有完整文档
- 支持群（企业微信群机器人）

缺点：
- **不是「个人微信」** —— 用户得加企业微信/关注公众号
- 公众号有 48 小时会话窗口限制
- 企业微信需要企业认证

**适用场景**：给自己或小团队用，能接受「不是个人号」这个前提。

#### 方案 C：个人号 hook（padlocal / wechatferry）

**路径**：注入微信客户端（Windows PC 端或安卓）

优点：
- 真正的「个人微信号」
- 能收发群消息
- 功能最全

缺点：
- **有封号风险**（微信会检测异常登录/行为）
- 需要一台常开的 Windows 或安卓设备
- 协议随时可能失效（微信更新客户端）
- padlocal 是付费服务

**适用场景**：明确接受风险、有备用号的场景。

### 微信路线建议

```
优先级 1：企业微信/公众号（方案 B）
         → 稳、合法、有文档。缺点是「不是个人号」。
         → 如果目标是「我自己用」，这个够。

优先级 2：iLink 逆向（方案 A 变体）
         → 读 MIT 源码，自己对接 iLink API
         → 拿到「个人微信」体验，但依赖腾讯未公开的接口，可能变

优先级 3：个人号 hook（方案 C）
         → 最后手段。有封号风险，需常开设备。
```

**我的建议**：先做 **企业微信**。它是最确定能长期跑的一条，
而且我们框架的插件契约完全支持 —— 只是一个新的 `IncomingMessage` 来源。

---

### 2.3 Telegram —— ✅ 最简单

**路径**：Bot API（官方，HTTP 长轮询或 Webhook）

```python
# 伪代码，核心就这么点
url = f"https://api.telegram.org/bot{token}/getUpdates"
```

**为什么简单**：
- 官方 API，无需逆向
- 支持群（`message.chat.type == "group"/"supergroup"`）
- @ 检测：`entities[].type == "mention"` 或 `text` 含 `@botusername`
- 发送：`sendMessage`

**工作量估计**：300-400 行 + 测试。半天。

---

### 2.4 Discord —— 中等

**路径**：Discord Bot API（WebSocket Gateway + REST）

**要点**：
- 需要 `discord.py` 或裸 WebSocket
- 群 = Guild，子频道 = Channel（**会话 id 要用 channel_id 不是 guild_id**）
- @ 检测：`mentions` 数组含 bot 的 user id
- 需要处理 `MESSAGE_CREATE` 与 `MESSAGE_UPDATE`

**坑**：Discord 的 rate limit 很严（每频道 5 条/5 秒），要限流。

---

### 2.5 飞书 / Slack / Teams —— 中等

都是 Webhook + 官方 API，模式类似：
- 飞书：`/open-apis/im/v1/messages`，事件订阅需验签
- Slack：Socket Mode 或 Events API，需处理 `url_verification`
- Teams：Bot Framework，最复杂（要 Azure AD 注册）

---

### 2.6 其他国内平台

| 平台 | 可行性 | 说明 |
|---|---|---|
| 钉钉 | ✅ | 官方机器人 API，Webhook 模式，简单 |
| 企业微信 | ✅ | 同 2.2-B |
| 元宝 / 豆包 | ❌ | 无开放 API |
| 小红书 / 抖音 | ⚠️ | 需企业资质 |
| 知乎 | ❌ | 无开放 API |

---

## 三、优先级建议

| 优先级 | 平台 | 理由 | 预估 |
|---|---|---|---|
| **1** | 企业微信 | 官方、稳、有群支持 | 1 天 |
| **2** | Telegram | 最简单，官方 API | 半天 |
| **3** | 钉钉 | 官方，国内可用 | 1 天 |
| **4** | Discord | 用户基数大 | 1 天 |
| **5** | 飞书 | 官方，企业场景 | 1 天 |
| **6** | 微信个人号 | 风险高，最后做 | 3-5 天 |
| **7** | Slack/Teams | 企业场景，国内少用 | 各 1 天 |

---

## 四、每个适配器要做的事（清单）

以 Telegram 为例，写一个新插件的完整步骤：

### 4.1 目录

```
jarvis_adapter/builtin/telegram/
├── plugin.toml
├── __init__.py
├── adapter.py      主类
├── api.py          Telegram API 封装
└── convert.py      事件 → IncomingMessage
```

### 4.2 `plugin.toml`

```toml
name = "telegram"
version = "1.0.0"
description = "Telegram Bot API 适配器"
entry = "adapter:TelegramAdapter"

[config_schema]
bot_token = { type = "string", required = true, secret = true }
# 可选：只响应这些 chat id（空 = 全部）
allow_chat_ids = { type = "string", default = "" }
```

### 4.3 `convert.py`（核心）

```python
def update_to_message(update: dict, *, bot_username: str) -> IncomingMessage | None:
    msg = update.get("message")
    if not msg:
        return None

    chat = msg["chat"]
    chat_type = chat["type"]                    # private / group / supergroup / channel
    is_group = chat_type in ("group", "supergroup", "channel")

    text = msg.get("text", "")
    # @ 检测：entities 里有 mention，或 text 含 @bot_username
    mentions_me = any(
        e["type"] in ("mention", "text_mention")
        and (e.get("user", {}).get("id") == bot_id or f"@{bot_username}" in text)
        for e in msg.get("entities", [])
    )

    return IncomingMessage(
        platform="telegram",
        channel_id=str(chat["id"]),
        user_id=str(msg["from"]["id"]),
        text=text,
        is_group=is_group,
        mentions_me=mentions_me,
        is_command=text.startswith("/"),
        user_name=msg["from"].get("first_name", ""),
        message_id=str(msg["message_id"]),
        reply_to_id=str(msg["reply_to_message"]["message_id"]) if "reply_to_message" in msg else "",
        raw=update,
    )
```

### 4.4 `adapter.py`

```python
class TelegramAdapter(AdapterPlugin):
    name = "telegram"

    async def start(self) -> None:
        # 起长轮询任务（或 Webhook）
        self._task = asyncio.create_task(self._poll_loop())

    async def send(self, msg: OutgoingMessage) -> None:
        await self._api.send_message(int(msg.channel_id), msg.text)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
```

### 4.5 测试

复用 QQ 插件测试的模式：
- `convert.py` 的纯函数测试（重点，15-20 个 case）
- `adapter.py` 用 mock API 测 start/send/stop
- 端到端：mock Telegram API → 适配器 → 框架 → 假 Jarvis

---

## 五、关键：插件契约够不够用

写 Telegram 时验证一下我们的契约是否能覆盖：

| 需求 | 契约支持 | 备注 |
|---|---|---|
| 私聊/群区分 | `is_group` ✅ | |
| @ 检测 | `mentions_me` ✅ | 插件算好交上来 |
| 指令前缀 | `is_command` ✅ | |
| 引用回复 | `reply_to_id` ✅ | |
| 显示名 | `user_name` ✅ | |
| 发送到群/私聊 | `channel_id` + `is_group` ✅ | |
| 分段 | 框架做 ✅ | |
| **按钮/键盘** | ❌ 不支持 | Telegram inline keyboard 无处放 |
| **编辑消息** | ❌ 不支持 | 只能发新消息 |
| **删除消息** | ❌ 不支持 | |
| **表情回应** | ❌ 不支持 | |

**前四项全支持，后四项都不支持。**

那四项要不要加？我的建议：**先不加**。

理由：
- 「发文本」覆盖 95% 的使用场景
- 加了要么污染 `OutgoingMessage`（塞一堆可选字段）
- 要么做一套富消息 DSL，那是个大工程

真需要时，在 `OutgoingMessage` 加一个 `extra: dict` 逃生口，
插件自己解释它自己的字段。**只在有真实需求时加，不要提前设计。**

---

## 六、OpenClaw 值得抄的设计

调研中发现几个我们还没做的点：

### 6.1 机器人循环保护

如果 bot A 和 bot B 在同一个群互相 @，会无限循环。

**对策**：连续 N 轮都是 bot 触发 bot → 断开。

我们现在的实现没有这个。需要在框架层加：
```python
class LoopGuard:
    """检测 bot 互相触发的循环。"""
    def check(self, msg: IncomingMessage) -> bool:
        # 同一 session 连续 3 次都是「被 bot 触发」→ 拒绝
        ...
```

### 6.2 配对与允许列表

陌生人私聊 bot 时，先「配对」（输个验证码），批准后才响应。

我们的框架现在**私聊总是响应**，这在北京的 QQ 群里意味着任何陌生人私聊都会被回。
需要加 `allow_from` 配置。

### 6.3 群组规则（不同群不同策略）

```toml
[adapters.qq.groups."123456"]
require_mention = true
prefix = "/"
enabled = true

[adapters.qq.groups."*"]
require_mention = false      # 默认所有群都不需 @
```

我们现在只有全局 `group_respond_all`，粒度不够。

---

## 七、结论

1. **QQ 已通**，是模板
2. **微信最难**，建议先做企业微信（稳），个人号最后做
3. **Telegram/Discord/钉钉** 都是标准 API，照清单做一个就是一个
4. **契约基本够用**，缺的（富消息）先不做，要时加 `extra` 逃生口
5. **框架缺三块**：循环保护、允许列表、群级规则。这三个比多接一个平台更重要

---

## 八、下一步

如果要我继续，建议顺序：

1. **补齐框架缺的三块**（循环保护/允许列表/群级规则）——
   这直接影响现有 QQ 适配器的可用性（陌生人骚扰、bot 循环）
2. **Telegram**（最快能验证契约跨平台可用）
3. **企业微信**（国内实用）

要哪个？
