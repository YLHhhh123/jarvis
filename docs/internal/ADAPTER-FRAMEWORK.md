# Jarvis 适配器框架

> 每个适配器是一个插件。装插件就接入新的消息平台。
> 框架只管三件事：**收消息 → 问大脑 → 发回复**。协议细节归插件。

---

## 一、为什么是框架

一开始的做法是直接写「QQ 适配器」。写完之后发现问题：

```python
# dispatcher.py 里硬编码的东西
if message_type == "group":            # 群聊语义
    if not is_at_self(msg):            # @ 提醒
        if not msg.startswith("/"):    # 前缀指令
            return SKIP
```

这些判断**全是 QQ 特有的**。换成 Telegram（没有「群名片」、@ 方式不同）、
Discord（有线程、有子频道）、微信（前缀习惯不同）时一行都用不上。

所以抽一层：**框架定义「什么是一条消息」，插件负责「怎么把协议的字节变成消息」**。

---

## 二、分层

```
┌─────────────────────────────────────────┐
│  Adapter Plugin（插件）                  │
│  ├─ TelegramAdapter                     │
│  ├─ QQAdapter                           │
│  └─ 用户自己写的                         │
│  职责：连接协议、解析事件、发消息         │
└────────────────┬────────────────────────┘
                 │ IncomingMessage / OutgoingMessage
┌────────────────▼────────────────────────┐
│  Core（框架）                            │
│  ├─ Router      决定「要不要回」          │
│  ├─ Session     会话 id 与历史            │
│  ├─ BrainClient 调 Jarvis                 │
│  └─ PluginManager 发现/加载/卸载插件      │
└─────────────────────────────────────────┘
```

---

## 三、插件契约

### 3.1 最小实现

一个插件只需要这两样：

```python
from jarvis_adapter import AdapterPlugin, IncomingMessage, OutgoingMessage

class MyAdapter(AdapterPlugin):
    name = "myproto"
    version = "1.0.0"

    async def start(self, ctx: PluginContext) -> None:
        """起连接。框架调这个方法，不允许阻塞。"""
        ...

    async def stop(self) -> None:
        """收尾。必须幂等。"""
        ...

    # 收到消息时调它 —— 子类自己决定怎么调
    # await self.emit(IncomingMessage(...))
```

### 3.2 `IncomingMessage`：框架只认这个

```python
@dataclass(frozen=True, slots=True)
class IncomingMessage:
    # ---- 必填 ----
    platform: str           # 插件名，如 "telegram"
    channel_id: str         # 会话所在位置：群 id / 频道 id / 用户 id
    user_id: str            # 发言者
    text: str               # 已转成纯文本

    # ---- 框架用的语义标记 ----
    is_group: bool = False       # 群/频道 vs 私聊
    mentions_me: bool = False    # 是否点名了机器人
    is_command: bool = False     # 是否带指令前缀

    # ---- 插件可选的补充 ----
    user_name: str = ""          # 显示名（群名片 > 昵称）
    message_id: str = ""         # 原消息 id，用于回复引用
    reply_to_id: str = ""        # 被回复的消息 id
    raw: Any = None              # 原始事件，插件自用
    timestamp_ms: int = 0
```

**关键设计**：`is_group` / `mentions_me` / `is_command` 是**布尔标记，不是判断逻辑**。

框架不关心「Telegram 怎么 @ 人」或「QQ 群名片长什么样」，
只要插件把「这条消息算不算点名我」算成 `True/False` 交上来。

这样 Router 的判断是平台无关的：

```python
def should_reply(msg: IncomingMessage, cfg: BehaviorConfig) -> Decision:
    if not msg.text.strip():
        return Decision.skip("空消息")
    if not msg.is_group:
        return Decision.reply("私聊")           # 私聊总是回
    if msg.mentions_me:
        return Decision.reply("被点名")
    if msg.is_command:
        return Decision.reply("指令前缀")
    if cfg.group_respond_all:
        return Decision.reply("群全量响应")
    return Decision.skip("群聊未点名")
```

**同一份逻辑，所有平台通用。**

### 3.3 `OutgoingMessage`

```python
@dataclass(frozen=True, slots=True)
class OutgoingMessage:
    channel_id: str
    text: str
    is_group: bool = False
    reply_to_id: str = ""        # 想引用回复时填
```

框架负责**分段**（长回复切块），插件负责**发送**。

### 3.4 `PluginContext`：插件能用的东西

```python
@dataclass
class PluginContext:
    config: dict[str, Any]       # 本插件的配置节
    logger: logging.Logger       # 带插件名前缀
    emit: Callable[[IncomingMessage], Awaitable[None]]   # 上交消息
    send: Callable[[OutgoingMessage], Awaitable[None]]   # ← 不提供
```

**为什么不给 `send`**：插件自己就是发送方。
框架只调 `plugin.start()`，之后插件自己持有连接、自己发。
框架在收到 `IncomingMessage` 处理完后，调 `plugin.send(outgoing)`。

所以 `AdapterPlugin` 还有个必须实现的方法：

```python
async def send(self, msg: OutgoingMessage) -> None:
    """把回复发出去。失败要抛异常，框架会记日志重试一次。"""
    ...
```

### 3.5 完整的抽象基类

```python
class AdapterPlugin(ABC):
    name: ClassVar[str] = ""          # 必须唯一
    version: ClassVar[str] = "0.0.0"
    description: ClassVar[str] = ""

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None

    @property
    def ctx(self) -> PluginContext:
        if self._ctx is None:
            raise RuntimeError("插件未启动")
        return self._ctx

    def attach(self, ctx: PluginContext) -> None:
        """框架调，不要自己调。"""
        self._ctx = ctx

    async def emit(self, msg: IncomingMessage) -> None:
        """插件收到消息时调这个。"""
        await self.ctx.emit(msg)

    # ---- 子类实现 ----
    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def stop(self) -> None: ...

    @abstractmethod
    async def send(self, msg: OutgoingMessage) -> None: ...
```

---

## 四、插件怎么被发现

三种方式，按优先级：

### 4.1 entry_points（推荐，可 pip 安装）

插件打包成独立 PyPI 包，在 `pyproject.toml` 里声明：

```toml
[project.entry-points."jarvis.adapters"]
telegram = "jarvis_adapter_telegram:TelegramAdapter"
discord  = "jarvis_adapter_discord:DiscordAdapter"
```

框架启动时扫：

```python
from importlib.metadata import entry_points

for ep in entry_points(group="jarvis.adapters"):
    cls = ep.load()
    register(cls)
```

用户 `pip install jarvis-adapter-telegram` 就装好了。

### 4.2 目录扫描（本地开发/私有插件）

```
plugins/
├── telegram/
│   ├── plugin.toml       name/version/entry
│   └── adapter.py
└── my_custom/
    ├── plugin.toml
    └── adapter.py
```

`plugin.toml`：
```toml
name = "telegram"
version = "1.0.0"
description = "Telegram Bot API 适配器"
entry = "adapter:TelegramAdapter"
# 声明需要的配置项，框架会校验
[config_schema]
bot_token = { type = "string", required = true, secret = true }
```

### 4.3 内置（随框架发布）

QQ 适配器就是内置的，放在 `jarvis_adapter/builtin/qq/`。

---

## 五、配置

```toml
[core]
# 框架级配置
[core.behavior]
group_respond_all = false
max_reply_chars = 1500
max_concurrency = 8

[core.jarvis]
base_url = "http://127.0.0.1:8787"
timeout_seconds = 180

[core.logging]
level = "INFO"

# 每个插件一节，键名 = 插件 name
[adapters.qq]
enabled = true
port = 6221
access_token = "YOUR_ONEBOT_ACCESS_TOKEN"
group_prefix = "/"

[adapters.telegram]
enabled = false
bot_token = "123:ABC"
```

**为什么插件配置独立成节**：不同插件需要的参数完全不同，
放在一起会让配置变成一堆互不相关的键。

---

## 六、插件生命周期

```
启动
 ├─ 读配置
 ├─ 发现插件（entry_points + 目录 + 内置）
 ├─ 校验配置（按 config_schema）
 ├─ 对每个 enabled 的插件：
 │    ├─ 实例化
 │    ├─ attach(ctx)
 │    └─ await start()          ← 失败则记日志，不阻塞其他插件
 └─ 就绪

运行
 ├─ 插件 emit(msg)
 ├─ Router 判断要不要回
 ├─ Session 生成 session_id
 ├─ BrainClient.chat()
 ├─ 分段
 └─ plugin.send()              ← 失败重试一次

停止
 ├─ SIGTERM/SIGINT
 ├─ 对每个插件 await stop()    ← 带 5s 超时，超时强制放弃
 └─ 退出
```

---

## 七、会话 id 规则（框架统一）

```
{platform}:{scope}:{id}

私聊：  telegram:private:12345
群聊：  telegram:group:-1001234567890
频道：  discord:guild:987654321
```

**为什么框架定而不让插件定**：会话 id 决定记忆隔离。
如果每个插件自己拼，会出现「QQ 群里共享、Telegram 群里隔离」这种不一致，
导致同一个大脑在不同平台上行为不同，很难解释。

插件只需要提供 `platform` / `channel_id` / `is_group` 三个字段。

---

## 八、写一个新插件的完整示例

假设要接一个「HTTP Webhook」平台：

```python
# plugins/webhook/adapter.py
import aiohttp
from jarvis_adapter import AdapterPlugin, IncomingMessage, OutgoingMessage

class WebhookAdapter(AdapterPlugin):
    name = "webhook"
    version = "1.0.0"
    description = "通用 HTTP Webhook 适配器"

    def __init__(self) -> None:
        super().__init__()
        self._app: aiohttp.web.Application | None = None
        self._runner = None

    async def start(self) -> None:
        cfg = self.ctx.config
        self._app = aiohttp.web.Application()
        self._app.router.add_post("/incoming", self._handle)
        self._runner = aiohttp.web.AppRunner(self._app)
        await self._runner.setup()
        site = aiohttp.web.TCPSite(self._runner, cfg.get("bind", "0.0.0.0"), cfg["port"])
        await site.start()
        self.ctx.logger.info("webhook 监听 %s:%s", cfg.get("bind"), cfg["port"])

    async def _handle(self, request: aiohttp.web.Request) -> aiohttp.web.Response:
        body = await request.json()
        await self.emit(IncomingMessage(
            platform=self.name,
            channel_id=str(body["room"]),
            user_id=str(body["from"]),
            text=body["text"],
            is_group=body.get("is_group", False),
            # webhook 没有 @ 概念，靠显式字段
            mentions_me=body.get("to_bot", False),
            is_command=body["text"].startswith("/"),
            message_id=body.get("id", ""),
        ))
        return aiohttp.web.json_response({"ok": True})

    async def send(self, msg: OutgoingMessage) -> None:
        # 这里要回调到对方的 URL，简化起见略
        ...

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
```

`plugin.toml`：
```toml
name = "webhook"
version = "1.0.0"
entry = "adapter:WebhookAdapter"

[config_schema]
port = { type = "integer", required = true }
bind = { type = "string", default = "0.0.0.0" }
```

配置：
```toml
[adapters.webhook]
enabled = true
port = 9100
```

**就这么多。** 不用改框架任何代码。

---

## 九、和 AstrBot 插件的关系

**不兼容，但可以共存**。

AstrBot 的插件是「在 AstrBot 进程内跑的业务逻辑」（签到、查询、小游戏）。
Jarvis 的适配器插件是「把某个平台的消息接进来」。

两者层次不同：

| | AstrBot 插件 | Jarvis 适配器插件 |
|---|---|---|
| 职责 | 业务功能 | 平台接入 |
| 接口 | `Star` 基类 | `AdapterPlugin` |
| 生命周期 | 随 AstrBot | 随框架 |
| 能否共存 | — | 可以：AstrBot 和 Jarvis 各接一个 NapCat wsClient |

如果将来要 AstrBot 那类业务插件，那是**另一层**（Tool / Skill），
不是适配器层。混在一起会让两者都变形。

---

## 十、文件结构

```
jarvis_adapter/                 框架
├── __init__.py                公开 API
├── plugin.py                  AdapterPlugin 基类
├── message.py                 IncomingMessage / OutgoingMessage
├── router.py                  要不要回的判断
├── session.py                 会话 id
├── brain.py                   Jarvis HTTP 客户端
├── manager.py                 插件发现/加载/生命周期
├── config.py                  配置加载与校验
├── main.py                    入口
└── builtin/
    └── qq/                    QQ 适配器（内置插件）
        ├── plugin.toml
        └── adapter.py

plugins/                       用户插件目录（可选）
└── <name>/
    ├── plugin.toml
    └── ...
```

---

## 十一、设计取舍记录

**1. 为什么 `mentions_me` 是布尔而不是「被 @ 的 id 列表」**

框架不需要知道 `@` 了谁，只需要知道「要不要回」。
让插件算好交上来，Router 就不用为每个平台写分支。
需要原始信息时用 `raw` 字段。

**2. 为什么 `send` 在插件而不是框架**

发送方式差异极大：QQ 是 OneBot action，Telegram 是 HTTP API，
Discord 是 WS 帧。框架统一只会做出一个谁都不好用的抽象。
框架只负责「切段」，因为那个逻辑是通用的。

**3. 为什么会话 id 由框架生成**

见第七节。记忆隔离的一致性比插件的自由度重要。

**4. 为什么配置分 `[core.*]` 和 `[adapters.*]`**

插件参数互不相关，混在一起会变成大杂烩。
分节还便于「禁用某个插件时保留它的配置」。

**5. 为什么插件启动失败不阻塞其他插件**

一个平台挂掉不该让所有平台都停。
日志里记清楚哪个失败、为什么，其他继续跑。

**6. 为什么不做热重载**

热重载要处理「旧连接的待发消息怎么办」「重载期间的消息丢了谁负责」。
这些问题的成本远高于收益 —— 重启一次只要 2 秒。
