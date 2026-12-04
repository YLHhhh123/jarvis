# 消息平台适配器开发

读者：要给一个还没被支持的消息平台（飞书 / Slack / Matrix / 自研 IM）写适配器，或者换掉现有某一种实现的开发者。读完应做到三件事：知道接入新平台只需实现三个方法；知道哪些事框架已经替你做了、哪些必须你自己算；能照着范例写出一个可跑通 `convert → emit → send` 的插件。

签名逐字来自 `adapters/core/jarvis_adapter/`；标注「可运行」的代码块都在本仓库真跑过（见文末核实记录）。

---

## 一、插件能做什么（接入新平台 = 三个方法）

`AdapterPlugin` 的抽象方法只有三个：`start` / `stop` / `send`。加上继承来的 `emit`，构成全部契约。

```python
class AdapterPlugin(ABC):
    name: ClassVar[str] = ""            # 必须覆盖，^[a-z][a-z0-9_]*$
    version: ClassVar[str] = "0.0.0"
    description: ClassVar[str] = ""
    config_schema: ClassVar[dict[str, Any]] = {}

    @abstractmethod
    async def start(self) -> None: ...
    @abstractmethod
    async def stop(self) -> None: ...
    @abstractmethod
    async def send(self, msg: OutgoingMessage) -> None: ...

    # 框架用（插件不覆盖）
    @property
    def ctx(self) -> PluginContext: ...   # 未 attach 时抛 RuntimeError
    @property
    def is_attached(self) -> bool: ...
    def attach(self, ctx: PluginContext) -> None: ...
    def detach(self) -> None: ...
    async def emit(self, msg: IncomingMessage) -> None: ...

    # 可选能力：语音
    @property
    def supports_voice(self) -> bool: return False
    async def send_voice(self, msg: OutgoingMessage, audio: bytes) -> None: ...
```

`name` 的校验发生在**类定义那一刻**（`__init_subclass__`），不是等 `register`；规则是 `^[a-z][a-z0-9_]*$`（模块里的 `PLUGIN_NAME_RE`）。

为什么提前：插件名会进 `session_id`（`telegram:group:xxx`）、日志前缀、配置键（`[adapters.telegram]`）。写成 `"Telegram"` 的表现是「插件装好了但配置没生效」—— 报错点离真正的原因半小时。`__init_subclass__` 把错误提前到 `import` 期，第一次 `python -c "import my_plugin"` 就能看到 `PluginNameError`。

**空 `name` 也要报错**：忘了填是极常见的复制粘贴事故。不报错的话它会以 `""` 注册，`session_id` 变成 `:group:123`（Jarvis 侧解析出平台为空），现象是「消息进来了但记忆全串在一起」—— 比启动失败难查一百倍。宁可启动就炸。

---

## 二、最小适配器

可运行：不联网、不起端口，用 `asyncio.Queue` 当假平台，跑完打印框架收到的每条消息。

```python
"""文档第二章：内存假平台适配器（最小可运行）。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from jarvis_adapter.context import PluginContext, make_plugin_logger
from jarvis_adapter.message import IncomingMessage, OutgoingMessage
from jarvis_adapter.plugin import AdapterPlugin


class MemoryAdapter(AdapterPlugin):
    """把 asyncio.Queue 当成一个「平台」的适配器。"""

    name = "memory"
    version = "1.0.0"
    description = "内存假平台，用于演示与自测"

    def __init__(self) -> None:
        super().__init__()
        self._inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._reader: asyncio.Task[None] | None = None
        self._started = False

    async def start(self) -> None:
        """起连接。**不允许阻塞**：框架 await 它，卡住就卡住整个启动。"""
        if self._started:
            return
        self._started = True
        # 长跑的东西必须自己 create_task 并存句柄，否则 stop() 里没东西可取消。
        self._reader = asyncio.create_task(self._read_loop(), name="memory-reader")
        self.ctx.logger.info("内存平台已启动")

    async def stop(self) -> None:
        """收尾。**必须幂等**：框架可能因超时/异常再调一次。"""
        task, self._reader = self._reader, None
        self._started = False
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _read_loop(self) -> None:
        while True:
            event = await self._inbox.get()
            try:
                msg = self._convert(event)
            except Exception:
                # 一条脏数据不该把读循环带崩 —— 崩了整个账号就下线了。
                self.ctx.logger.exception("转换失败，已丢弃: %r", event)
                continue
            if msg is not None:
                # 插件 → 框架的唯一通道。不要直接调 BrainClient：
                # 那会绕开 Router（自问自答）和 Session（记忆串台）。
                await self.emit(msg)

    def _convert(self, event: dict[str, Any]) -> IncomingMessage | None:
        """原始事件 → IncomingMessage。**这就是 convert.py 的角色。**"""
        user_id = str(event.get("user_id") or "").strip()
        if not user_id:                                       # 拼不出 session
            return None
        if user_id == self.ctx.config.get("bot_self_id"):      # 自己发的
            return None
        text = str(event.get("text") or "")
        return IncomingMessage(
            platform=self.name,
            channel_id=str(event.get("channel_id") or user_id),
            user_id=user_id,
            text=text,
            is_group=bool(event.get("is_group", False)),
            mentions_me=bool(event.get("mentions_me", False)),
            is_command=text.strip().startswith("/"),
            raw=event,
        )

    async def send(self, msg: OutgoingMessage) -> None:
        """发一段回复。失败**必须抛异常**：框架会重试一次。"""
        if not self._started:
            raise RuntimeError("内存适配器未启动或已停止，无法发送")
        self.ctx.logger.info("发出 channel=%s len=%d: %s",
                             msg.channel_id, len(msg.text), msg.text[:40])

    async def push(self, **event: Any) -> None:
        """模拟平台推来一条事件（测试用）。"""
        await self._inbox.put(event)


async def _demo() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    seen: list[IncomingMessage] = []

    async def _emit(m: IncomingMessage) -> None:
        seen.append(m)

    a = MemoryAdapter()
    a.attach(PluginContext(config={"bot_self_id": "bot-1"},
                           logger=make_plugin_logger("memory"),
                           emit=_emit, plugin_name="memory"))
    await a.start()
    try:
        await a.push(user_id="u1", text="你好")
        await a.push(user_id="u2", channel_id="g1", is_group=True,
                     mentions_me=True, text="@bot 在吗")
        await a.push(user_id="u3", text="/help")
        await a.push(user_id="bot-1", text="我是 bot 自己")      # 会被丢弃
        await asyncio.sleep(0.1)
        await a.send(OutgoingMessage(channel_id="u1", text="收到"))
    finally:
        await a.stop()

    for m in seen:
        print(f"  channel={m.channel_id} user={m.user_id} group={m.is_group} "
              f"mention={m.mentions_me} cmd={m.is_command} text={m.text!r}")


if __name__ == "__main__":
    asyncio.run(_demo())
```

实测输出：

```text
[memory] 内存平台已启动
[memory] 发出 channel=u1 len=2: 收到
  channel=u1 user=u1 group=False mention=False cmd=False text='你好'
  channel=g1 user=u2 group=True mention=True cmd=False text='@bot 在吗'
  channel=u3 user=u3 group=False mention=False cmd=True text='/help'
```

注意 4 条输入只出来 3 条：`user_id="bot-1"` 那条在 `_convert` 里就被丢了 —— **防自问自答的第一道闸在插件层**，不用等框架的 Router。

四个不显眼但重要的点：

1. **`start()` 不阻塞**。框架 `await` 它，卡住就卡住整个启动。读循环必须 `create_task` 并把句柄存下来，否则 `stop()` 里没东西可取消，进程会挂在退出阶段。
2. **`stop()` 幂等**。框架可能因超时/异常再调一次；`manager.stop_all` 给每个插件 5 秒预算，超时记 WARNING 强制继续。
3. **`_read_loop` 里 `try/except` 包住每次转换**。一条脏数据不该把读循环带崩 —— 崩了整个账号就下线了，而现象是「bot 突然不理人」。
4. **`send()` 在 `stop()` 之后必须抛异常**，不能静默丢弃。框架收尾期可能还有残留分段要发；静默会让用户以为「模型没回」。

---

## 三、插件契约

### 3.1 AdapterPlugin（start/stop/send + supports_voice/send_voice）

**`async def start(self) -> None`** —— 起连接。**不允许阻塞**；需要长时间跑的东西自己 `create_task` 并保存句柄。失败直接抛异常：框架记 ERROR 并跳过这个插件，其他照常启动。重复 `start` 应当幂等（框架正常不会这么做，但 `restart_failed` 可能）。

**`async def stop(self) -> None`** —— 收尾。**必须幂等**；框架给 5 秒预算，超时记 WARNING 强制继续。所以这里不要做「等所有待发消息发完」这种没上界的事。稳妥做法是先 `await asyncio.wait_for(..., 3.0)` 自己限时，比框架的 5 秒更小。

**`async def send(self, msg: OutgoingMessage) -> None`** —— 把一段回复发出去。失败请抛异常：框架会记日志并**重试一次**；两次都失败则放弃这条分段（继续发下一段没有意义，用户会看到残缺的回答）。

**`supports_voice` / `send_voice`** —— 可选能力，做成属性 + 默认实现而不是 `@abstractmethod`。理由在源码里：语音在平台之间极不均衡（QQ 有 `record` 段、Telegram 有 `sendVoice`、Discord 只有附件、企业微信干脆没有），做成抽象方法会让所有插件都写一个空实现 —— 那只是把「不支持」伪装成「已实现」，让框架没法据此降级。

默认实现是**降级成文字**：重新构造一条 `as_voice=False` 的 `OutgoingMessage` 交给 `self.send()`，并记一条 WARNING。不抛 `NotImplementedError` —— 一条回复已经走完路由、问过大脑、拿到内容，最后因为「这个平台不支持语音」把整条丢掉，用户看到的是「bot 不理我」，那是最糟的失败模式。

**返回 `True` 就必须真的实现 `send_voice`**，否则框架会在发送时拿到 `NotImplementedError`，那比降级成文字糟得多。框架用 `supports_voice` 在**合成之前**做决定：不支持就不调 TTS，省一次上游调用，也省掉「合成好了才发现发不出去」。

**`ctx` 的三条纪律**（`PluginContext`）：`config` 是本插件的配置节（已按 `config_schema` 校验并填过默认值，`enabled` 不在里面）；`logger` 已带 `[name]` 前缀（不要自己拼，否则日志里一半带前缀一半不带）；`emit` 是插件 → 框架的**唯一**通道。`ctx` 未 attach 时访问会抛 `RuntimeError` —— 不要在 `__init__` 里读配置。

### 3.2 IncomingMessage 全字段

`@dataclass(frozen=True, slots=True)`，构造即校验。16 个字段，按定义顺序（**不能插在中间** —— 见 `role` 的说明）：

| 字段 | 类型 | 默认 | 谁填 | 干什么用 | 能否空 |
|---|---|---|---|---|---|
| `platform` | `str` | **必填** | 插件（一般就是 `self.name`） | `session_id` 第一段、日志前缀 | **不能**，strip 后非空 |
| `channel_id` | `str` | **必填** | 插件 | 会话位置：群 id / 频道 id / 用户 id | **不能** |
| `user_id` | `str` | **必填** | 插件 | 发言者 id | **不能** |
| `text` | `str` | **必填** | 插件 | 已转纯文本的正文 | **可以**（纯图片/表情，Router 判 `EMPTY`） |
| `is_group` | `bool` | `False` | 插件 | 群/频道（True）还是私聊 | — |
| `mentions_me` | `bool` | `False` | 插件**算** | 是否点名了 bot | — |
| `is_command` | `bool` | `False` | 插件**算** | 是否带指令前缀 | — |
| `user_name` | `str` | `""` | 插件 | 显示名；空则回落 `user_id` | 可以 |
| `message_id` | `str` | `""` | 插件 | 原消息 id，用于回复引用 | 可以 |
| `reply_to_id` | `str` | `""` | 插件 | 被回复的那条消息 id | 可以 |
| `raw` | `Any` | `None` | 插件 | 原始事件，框架**完全不看** | 可以 |
| `timestamp_ms` | `int` | `0` | 插件 | 消息时间戳；0 = 没提供 | 可以 |
| `attachments` | `tuple[MediaAttachment, ...]` | `()` | 插件 | 媒体附件（list 会被收敛成 tuple） | 可以 |
| `role` | `MemberRole` | `UNKNOWN` | 插件 | 结构化角色（权限判断） | 可以 |
| `handle` | `str` | `""` | 插件 | 平台侧稳定句柄（`@username`） | 可以（= 没有） |
| `is_bot` | `bool` | `False` | 插件 | 发言者是不是另一个机器人（平台事实） | — |

**`role` / `handle` / `is_bot` 三个要特别说**：

`role` 是 `MemberRole` 枚举（`OWNER` / `ADMIN` / `MEMBER` / `GUEST` / `BOT` / `UNKNOWN`）。用枚举而不是裸字符串，因为取值集合封闭 —— 字符串会让 `"管理员"` / `"Admin"` / `"administrator"` 悄悄扩散，下游每个 `if` 都要各猜一遍。构造时**容忍字符串**（`role="admin"` 会被收敛成枚举），非法值当场拒绝：

```python
role = self.role
if not isinstance(role, MemberRole):
    if isinstance(role, str):
        try:
            object.__setattr__(self, "role", MemberRole(role.strip().lower()))
        except ValueError as exc:
            raise InvalidMessageError(
                f"{cls}.role = {role!r} 非法，可选 {sorted(r.value for r in MemberRole)}"
            ) from exc
```

`GUEST` 与 `UNKNOWN` 是两个「非成员」，**不能合并**：`GUEST` 是**确定的**外部人员，`UNKNOWN` 是**没拿到**（Telegram/Discord 要额外一次 API 才知道权限，第一版不查）。合并会让「不知道」被当成「知道他是外人」，下游就没法区分「应该去查」和「就是访客」。

`handle` 是平台侧的稳定句柄。**空串表示「这个平台没有 / 这家伙没设」**，不要回落成 id（id 已经在 `user_id` 里了，再抄一遍只是重复）。QQ 与微信系平台恒空 —— 它们的 id 本身就是人话（QQ 号）。

`is_bot` 与 `role == MemberRole.BOT` 是**两件事**：`is_bot` 是**平台事实**（`author.bot` / `from.is_bot`），`role` 是**权限判断**。两者可能不同步（Telegram 的 bot 没有 role 信息，是 `UNKNOWN`，但 `is_bot` 一定准）。所以**判断「是不是 bot」看 `is_bot`，判断「他有没有权限」看 `role`**。

`role` / `handle` / `is_bot` 全部**追加在末尾**且都有默认值。源码的理由：这个类是按位置参数构造的（插件与测试都这么写），把新字段插在中间会让 `IncomingMessage("p", "c", "u", "t", True)` 的含义整体错位一格 —— 那种 bug 不会报错，只会静默地把 `is_group` 读成别的字段。

`frozen=True` 的理由：一条消息进了框架就是只读的历史事实。允许中途改 `text`，「日志里记的」和「真正发给 Jarvis 的」就可能不是一回事；要改文本（给群聊加发言者前缀）由 `format_for_brain()` 生成新字符串。`slots=True` 的理由：适配器是常驻进程，高峰期每秒几十上百个消息对象，`slots` 省掉每实例的 `__dict__`；顺手还能防止有人往消息对象上挂临时属性。`attachments` 用 `tuple` 同理 —— `list` 会让 `msg.attachments.append(...)` 绕开「构造即校验」。

**便捷属性**：`display_name`（`user_name` 优先、空则 `user_id`）、`is_empty`（正文是否为空）、`is_privileged`（`role in (OWNER, ADMIN)` —— 单给一个属性是因为这个判断会在提示词注入、权限门禁、审计日志三处各写一遍，写第三遍时就会有人忘了 `OWNER` 也算管理员）、`attachments_of(kind)`、`has_voice`（**看结构化附件，不看 `text` 里的 `[语音]`** —— 占位符是给人看的）、`replace_text(text)`（复制一条只换正文，转写后用）。

### 3.3 OutgoingMessage

```python
@dataclass(frozen=True, slots=True)
class OutgoingMessage:
    channel_id: str              # 必填：发到哪（语义与 IncomingMessage 一致）
    text: str                    # 必填：这一段正文（长度已由 split_text 保证）
    is_group: bool = False       # 走群发还是私聊
    reply_to_id: str = ""        # 引用回复时填原消息 id
    as_voice: bool = False       # 要发语音而不是文字
```

**不带 `platform`**：框架是按插件回调的（`plugin.send(msg)`），插件自己知道自己是哪个平台，再带一个字段只会出现「填错了平台」的新 bug。

`is_group` 决定插件选哪个 API（`send_group_msg` vs `send_private_msg`）。`as_voice` 只表达**意图**，音频字节由管线在发送前生成并交给 `send_voice()` —— 为什么不在消息里带音频：同一段文字可能被分段成多条，而语音只对**最后一段**有意义；把字节塞进消息对象会让「这条到底是文字还是语音」在分段逻辑里变成两套分支。**`send()` 的实现应当忽略 `as_voice`**。

---

## 四、框架替你做的事

这一节决定你**不需要**写什么。

**会话 id 生成**。`session.py::make_session_id` 返回 `{platform}:{private|group}:{id}`：私聊用 `user_id`、群聊用 `channel_id`。**群聊用 `channel_id` 而不是 `user_id`**：群里的 bot 应该像「群成员」而不是「同时和 50 个人各聊各的客服」；按人隔离的话，它对张三说过的话李四完全不知道，表现出来就是「刚说的事它立刻忘了」。**私聊必须隔离** —— 那是隐私事故，不是体验问题。

**要不要回**。`router.py::decide`，判定顺序刻意固定，不能换：

```text
空 -> 自己 -> 拒绝列表 -> 私聊(允许列表 -> 循环保护)
     -> 群规则(禁用 -> 循环保护 -> 被点名 -> 指令 -> 全量) -> 都不满足
```

逐条理由（源码写得很清楚，这里只挑最关键的）：**「空」排第一**因为一条纯图片消息在群里被 @ 了，日志里应该写 `empty`（用户发了空内容）而不是 `group_not_mentioned`（判定逻辑错了）；**「自己」排第二**因为 `bot_self_id` 这道闸一旦漏了，bot 会和 你对喷到平台风控；**「拒绝列表」排第三**因为 `deny_from` 是显式拉黑，优先级必须高于一切「允许」类判断；**循环保护放在点名之前**因为循环里的消息几乎必然带 @，先判 @ 就永远拦不住。

`SkipReason` 是 `str` 枚举（`empty` / `bot_self` / `denied` / `not_allowed` / `loop` / `group_disabled` / `group_not_mentioned`），给程序做指标聚合；`Decision.reason` 是人话，进日志。**两个字段分工**：当初只留一个时，代码里到处拿中文字符串做比较，改一个错别字就静默改掉了行为。

**长回复分段**。`router.py::split_text(text, limit)`，三级策略（越往后越难看，但保证不丢字）：按句末标点切成句子 → 句子仍超长就按逗号类标点切 → 仍超长就按字符硬切；最后贪心装箱。三个可测保证：`"".join(parts) == text` 一字不差、每段 `len <= limit`、每段都是完整的 `str`（按字符索引，永远不会切在汉字的两个字节中间）。

**分段不 `strip()`**：需求写死「保留原文，不丢字」。早期版本每段都 `strip()`，看起来更干净，但会吃掉段间空格 —— 中文混排英文时 `"... end.  Next ..."` 会粘成 `"end.Next"`，于是 `"".join(parts) == text` 这个可测性质也没了。

**语音转写**。`media.py::MediaProcessor::enrich(msg)`，**永远不抛异常**。管线里它跑在 `decide()` **之前** —— 一条纯语音消息如果插件只填了 `attachments` 没写占位符，`text` 就是空串，先判必然被 `EMPTY` 跳过，转写结果根本没机会用上。转写失败保留占位符并加一句「（转写失败）」；拿不到字节（没 url 也没 data）与转写失败分开记日志（前者重试有意义，后者大概率还是失败）。

**成员名册**。`identity.py::MemberDirectory` 被动记录每个说过话的人（`remember(msg)`），`session.py::format_context` 生成「本群成员」清单注入提示词。私聊返回空串（一对一没有「成员」概念）；**成员少于 2 人也返回空串**（只有一个人在说话的群，清单就是当前发言者的复制粘贴，纯浪费 token）。名册是**被动记录**的，只包含说过的成员 —— 没发过言的管理员不在清单里，要拿全量得调平台 API，那是各插件的事。

**并发控制**。`pipeline.py` 三层：**同一 session 串行**（两轮对话交错会让会话历史乱掉 —— 用户连发「我叫什么」「我刚才说了什么」，并发进 Jarvis 时第二问可能在第一问写入历史之前就被处理，模型会答「你没说过」）；**不同 session 并行**（A 群在等 60 秒长任务时，B 的私聊不该被堵住）；**全局并发上限**（`Semaphore` 做**排队**而不是拒绝 —— 用户宁可慢一点也不要收不到回话）。锁的引用计数回收：跑一个月会攒下几万个空 `Lock`。

**还有**：发送失败重试一次；`stop_all` 每个插件 5 秒预算；插件发现的三级来源（builtin > entry_point > directory）与配置 schema 校验；`loop_guard` 循环保护（识别「两个 bot 互相 @」的节奏特征）。

---

## 五、你必须自己做的事

**连平台**。`start()` / `stop()` 里的事，框架碰不到你的连接。

**事件 → IncomingMessage**。这是**唯一真正独有的语义逻辑**，也是唯一值得单独成文件的部分。Telegram 的 `builtin/telegram/convert.py` 是范本：只依赖 dict，不碰网络、不碰 aiohttp，因此可以离线单测与回放历史事件；`adapter.py` 里只剩下「连接 + 收发」。

**发消息**。`send()` 里的事。抽一个 `_send_segments()` 之类的公共部分给 `send` 与 `send_voice` 共用 —— 多账号/多连接的选择逻辑一旦分叉，迟早出现「文字能发、语音发不出去」这种只有语音用户才会遇到的 bug。

**三个语义标记全部由插件算，框架不猜**（它不知道 Telegram 怎么 @ 人、QQ 群名片长什么样）：

- **`mentions_me`**：`mentions_bot` 有三种命中（`mention` 实体、`text_mention` 实体、回复了 bot 的消息），第三种是 Telegram 上最常见的交互方式（手机端点一下气泡就回复了，用户根本不会去打 @bot），不认这条会有大量「它怎么不理我」。
- **`is_command`**：各平台差异明显。Telegram 的 `/` 是**平台语法**，所以剥掉 `@botusername` 但**保留** `/`（模型看到 `/start` 更容易理解这是命令）；QQ 的 `/` 是 Jarvis 自定义约定，`group_prefix` 可配，群里通常整个前缀都去掉。
- **`is_group`**：Telegram 有四种 `chat.type`，只有 `private` 不是群；**未知类型按群处理** —— 当群意味着 session 里带 `group` 段，最坏结果是「该回的时候没回」；当私聊则会把群内容写进某个人的私聊记忆，那是隐私事故。

---

## 六、平台差异怎么处理

五个内置插件的对照。差异最大的三列是 `role` / `handle` / 群聊语义。

| 插件 | `is_group` 判据 | `channel_id` | `role` | `handle` | `is_bot` | 群聊语义 |
|---|---|---|---|---|---|---|
| **qq** | `message_type == "group"` | 群聊 `group_id`；私聊 `user_id` | **真实映射**：`owner`→OWNER、`admin`→ADMIN、`member`→MEMBER，其余 UNKNOWN | 恒 `""`（QQ 号本身就是人话） | 恒 `False`（bot 事件在插件层就丢了） | 群里 `at` 到自己或 `at all`；指令前缀可配 |
| **telegram** | `chat.type != "private"`（四种里三种算群，未知按群） | `chat.id`；论坛话题为 `f"{chat.id}:{thread_id}"` | 恒 `UNKNOWN`（判管理员要每条消息调一次 `getChatMember`，第一版不做） | `@username`，没设则 `""` | `from.is_bot`（走到框架时实际恒 False） | `mention` / `text_mention` / **回复了 bot** 三种点名；`/cmd@otherbot` 必须丢 |
| **discord** | 有 `guild_id` | **`channel_id` 而不是 `guild_id`**（一个 guild 下多个频道，每个频道是独立会话） | 恒 `UNKNOWN`（要拉整张角色表，第一版不做） | `username` | `author.bot` | `mentions` 数组 + 前缀 |
| **wecom** | 恒 `False`（应用消息是私聊形态，**没有群概念**） | `FromUserName` | 恒 `MEMBER`（企业微信没有 owner/admin 之分） | 恒 `""` | 恒 `False` | 无 |
| **ilink** | 恒 `False`（私聊：会话位置 == 对方） | `from_user_id` | 恒 `MEMBER` | 恒 `""` | 恒 `False` | 无 |

三处值得学的平台特定处理：

**Telegram 的论坛话题**。开了话题的超级群，所有话题的 `chat.id` **完全相同**，只有 `message_thread_id` 不同。如果 `channel_id` 只用 `chat.id`：「技术讨论」话题里的提问会读到「闲聊」话题的上下文，模型答非所问；用户在某个话题里说「重新开始」，实际清掉的是整个群的记忆；两个话题并发提问会撞进同一个串行闸门。所以：

```python
channel_id = f"{chat.id}:{message_thread_id}"   # 话题消息
channel_id = chat.id                            # 普通消息
```

框架只给三个字段（platform / channel_id / is_group），没有「线程 id」这一层；用 `:` 把两个整数编码进一个字符串，既不改框架契约，也能在 `send()` 里原样拆回来（`parse_channel_id`）。用 `:` 是因为 Telegram 的 `chat_id` 是整数，天然不含 `:`。

**Telegram 的 UTF-16 偏移**。`entities` 的 `offset`/`length` 是 **UTF-16 码元**，不是 Python 字符。一条带 emoji 的消息会把偏移整体推后 1，`text[0:4]` 会切出 `"😀 /c"`，拿去和 `"/cmd"` 比永远不相等 —— 而且只在「有人发了 emoji」时复现。所以要按码元宽度逐字累加取子串（`slice_utf16`）。同类问题在**算点名**时更致命：`classify_command` 会剥掉 `/cmd@bot` 里的 `@bot`，正文长度变了之后 `entities` 的偏移就和正文对不上 —— 所以必须**先对原始正文算 `mentions_me`，再算指令**。

**Telegram 的三种 `is_group` 陷阱**。`private` 之外都算群；未知 `chat.type` 也按群（会话隔离优先）；`from` 可能不存在（频道帖子默认没有 `from`，发言者要从 `sender_chat` 兜底，否则整条消息会被丢）。

另外两处「防循环的第一道闸」都在插件层：Telegram 的 `from.is_bot == True` → 丢弃，QQ 的 `user_id == self_id` → 丢弃。这一层挡不住全部（有的平台没有 `is_bot` 标志，两个 Jarvis 实例互 @ 时双方都认为对面是普通用户，还有人用脚本伪装成人在刷），所以框架里还有 `LoopGuard` 作为最后一道闸。

---

## 七、完整范例：Webhook 适配器

可运行，带 `--live` 会真的监听端口并用 aiohttp 回打。这个例子把三种真实故障都写出来：平台重推同一条事件（需要幂等键）、事件体不是 JSON / 字段缺失（丢弃而不是崩）、发送失败（必须抛异常让框架重试）。

```python
"""文档第七章：Webhook 适配器（含离线与 --live 两种跑法）。"""

from __future__ import annotations

import asyncio
import hmac
import logging
import sys
from typing import Any, Mapping

from jarvis_adapter.context import PluginContext, make_plugin_logger
from jarvis_adapter.message import IncomingMessage, OutgoingMessage
from jarvis_adapter.plugin import AdapterPlugin

PLATFORM = "webhook"
DEDUP_CAPACITY = 512          # 平台没收到 200 就会重推，这是常态


class WebhookAdapter(AdapterPlugin):
    """最小可用的 Webhook 平台适配器。"""

    name = PLATFORM
    version = "1.0.0"
    description = "Webhook 平台适配器（示例）"

    def __init__(self) -> None:
        super().__init__()
        self._runner: Any = None
        self._seen: list[str] = []
        self._seen_set: set[str] = set()
        self._started = False

    # -- 生命周期 -------------------------------------------------------- #

    async def start(self) -> None:
        if self._started:
            return
        from aiohttp import web          # 局部导入：只有这个模式需要
        cfg = self.ctx.config
        bind = str(cfg.get("bind", "0.0.0.0") or "0.0.0.0")
        port = int(cfg.get("port", 8899) or 8899)
        path = str(cfg.get("path", "/hook") or "/hook")

        app = web.Application()
        app.router.add_post(path, self._on_hook)
        # 健康检查单独一条：探活打到 webhook 路径上会被当成一条事件。
        app.router.add_get(path, self._on_health)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            await web.TCPSite(runner, bind, port).start()
        except OSError as exc:
            await runner.cleanup()
            raise RuntimeError(f"监听 {bind}:{port} 失败: {exc}") from exc

        self._runner, self._started = runner, True
        self.ctx.logger.info("webhook 已监听 http://%s:%d%s", bind, port, path)

    async def stop(self) -> None:
        """幂等。框架给 5 秒总预算，这里自己限在 3 秒内。"""
        self._started = False
        runner, self._runner = self._runner, None
        if runner is None:
            return
        try:
            await asyncio.wait_for(runner.cleanup(), 3.0)
        except asyncio.TimeoutError:
            self.ctx.logger.warning("webhook 清理超时，已放弃等待")

    # -- 收消息 ---------------------------------------------------------- #

    async def _on_health(self, request: Any) -> Any:
        from aiohttp import web
        return web.json_response({"ok": True, "platform": PLATFORM})

    async def _on_hook(self, request: Any) -> Any:
        """收一条推送。**永远回 200**：非 2xx 会让平台重推，重推又被处理一遍。"""
        from aiohttp import web
        secret = str(self.ctx.config.get("secret", "") or "")
        # compare_digest：普通 == 会在第一个不同字符处提前返回，泄漏前缀长度。
        if secret and not hmac.compare_digest(
                request.headers.get("X-Signature", ""), secret):
            return web.json_response({"ok": False}, status=403)
        try:
            event = await request.json()
        except Exception:
            self.ctx.logger.warning("请求体不是 JSON，已忽略")
            return web.json_response({"ok": True})
        if isinstance(event, Mapping):
            try:
                await self._dispatch(event)
            except Exception:
                # 抛出去会让 aiohttp 回 500 → 平台重推 → 我们重复处理。
                self.ctx.logger.exception("处理事件失败（连接保持）")
        return web.json_response({"ok": True})

    async def _dispatch(self, event: Mapping[str, Any]) -> None:
        """幂等去重 + 转换 + 上交。"""
        event_id = str(event.get("event_id") or "").strip()
        if event_id and event_id in self._seen_set:
            return                                    # 重复事件，直接丢
        if event_id:
            self._seen.append(event_id)
            self._seen_set.add(event_id)
            while len(self._seen) > DEDUP_CAPACITY:
                self._seen_set.discard(self._seen.pop(0))
        msg = self.convert(event)
        if msg is not None:
            await self.emit(msg)

    # -- 事件 → IncomingMessage（本文件的核心） -------------------------- #

    def convert(self, event: Mapping[str, Any]) -> IncomingMessage | None:
        """一条平台事件 → 框架消息；不该处理的返回 None。**不抛异常。**"""
        if str(event.get("type") or "") != "message":
            return None                                    # 加好友/撤回/回执全丢
        sender = event.get("sender")
        if not isinstance(sender, Mapping):
            return None
        user_id = str(sender.get("id") or "").strip()
        if not user_id:
            return None                                    # 拼不出 session
        if user_id == str(self.ctx.config.get("bot_self_id", "") or ""):
            return None                                    # 自己发的
        if sender.get("is_bot"):
            return None                                    # 别的 bot：防循环

        # 会话位置：群聊用群 id，私聊用对方 id —— 这条约定决定记忆隔离。
        chat = event.get("chat")
        chat = chat if isinstance(chat, Mapping) else {}
        is_group = str(chat.get("type") or "private") in ("group", "channel")
        channel_id = str(chat.get("id") or "").strip() or user_id

        text = str(event.get("text") or "")
        prefix = str(self.ctx.config.get("command_prefix", "/") or "/")
        return IncomingMessage(
            platform=self.name,
            channel_id=channel_id,
            user_id=user_id,
            text=text,
            is_group=is_group,
            # 私聊不算「被点名」：Router 对私聊无条件回，标了只会让日志理由不准。
            mentions_me=bool(event.get("mentions_bot")) and is_group,
            is_command=bool(prefix) and text.strip().startswith(prefix),
            user_name=str(sender.get("name") or ""),
            message_id=str(event.get("message_id") or ""),
            raw=event,
            handle=str(sender.get("handle") or ""),
        )

    # -- 发消息 ---------------------------------------------------------- #

    async def send(self, msg: OutgoingMessage) -> None:
        """发一段回复。失败**必须抛异常**：框架会重试一次。"""
        if not self._started:
            raise RuntimeError("适配器未启动或已停止，无法发送")
        if not str(self.ctx.config.get("api_base", "") or ""):
            raise RuntimeError("配置缺少 api_base，无法发送")
        # 真实实现：aiohttp POST 到 {api_base}/send。示例用 sleep(0) 代替。
        await asyncio.sleep(0)
        self.ctx.logger.info("已发送 chat=%s group=%s len=%d",
                             msg.channel_id, msg.is_group, len(msg.text))


def _make(emitted: list[IncomingMessage], **extra: Any) -> WebhookAdapter:
    cfg = {"bot_self_id": "bot-9", "command_prefix": "/",
           "api_base": "https://api.example.com"}
    cfg.update(extra)

    async def _emit(m: IncomingMessage) -> None:
        emitted.append(m)

    a = WebhookAdapter()
    a.attach(PluginContext(config=cfg, logger=make_plugin_logger(PLATFORM),
                           emit=_emit, plugin_name=PLATFORM))
    return a


async def _offline() -> None:
    emitted: list[IncomingMessage] = []
    a = _make(emitted)
    a._started = True                       # 跳过端口，只验 convert 与去重
    for ev in [
        {"event_id": "e1", "type": "message", "sender": {"id": "u1", "name": "小明"},
         "chat": {"type": "private", "id": "u1"}, "text": "你好"},
        {"event_id": "e2", "type": "message",
         "sender": {"id": "u2", "name": "小红", "handle": "@hong"},
         "chat": {"type": "group", "id": "g1"}, "text": "/help", "mentions_bot": True},
        {"event_id": "e2", "type": "message", "sender": {"id": "u2"},
         "chat": {"type": "group", "id": "g1"}, "text": "/help"},   # 重复 → 丢
        {"event_id": "e3", "type": "message", "sender": {"id": "bot-9"}},  # 自己 → 丢
        {"event_id": "e4", "type": "message",
         "sender": {"id": "u5", "is_bot": True}},                   # 别的 bot → 丢
        {"event_id": "e5", "type": "notice", "sender": {"id": "u1"}},  # 非 message → 丢
    ]:
        await a._dispatch(ev)
    for m in emitted:
        print(f"  channel={m.channel_id} user={m.user_id} group={m.is_group} "
              f"mention={m.mentions_me} cmd={m.is_command} text={m.text!r}")
    await a.send(OutgoingMessage(channel_id="u1", text="收到"))


async def _live(port: int = 18899) -> None:
    """真起端口 + 真发 HTTP。"""
    import aiohttp
    emitted: list[IncomingMessage] = []
    a = _make(emitted, port=port)
    await a.start()
    await a.start()                                     # 幂等
    try:
        body = {"event_id": "live-1", "type": "message", "sender": {"id": "u1"},
                "chat": {"type": "private", "id": "u1"}, "text": "真 HTTP"}
        async with aiohttp.ClientSession() as s:
            for note, kw in [("POST", {"json": body}), ("重复 POST", {"json": body}),
                             ("非 JSON", {"data": b"not json"})]:
                async with s.post(f"http://127.0.0.1:{port}/hook", **kw) as r:
                    print(f"{note} → {r.status} {await r.text()}")
            async with s.get(f"http://127.0.0.1:{port}/hook") as r:
                print(f"健康检查 → {r.status} {await r.text()}")
    finally:
        await a.stop()
        await a.stop()                                  # 幂等
    print("收到:", [(m.channel_id, m.text) for m in emitted])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    asyncio.run(_live() if "--live" in sys.argv else _offline())
```

离线跑（6 条输入，只有 2 条通过）：

```text
  channel=u1 user=u1 group=False mention=False cmd=False text='你好'
  channel=g1 user=u2 group=True mention=True cmd=True text='/help'
[webhook] 已发送 chat=u1 group=False len=2
```

`--live` 模式实测（真起端口 + 真发 HTTP）：

```text
POST → 200 {"ok": true}
重复 POST → 200 {"ok": true}          ← 同一 event_id，被去重，框架只收到 1 条
非 JSON → 200 {"ok": true}            ← 记 WARNING 但回 200
健康检查 → 200 {"ok": true, "platform": "webhook"}
收到: [('u1', '真 HTTP')]
```

四条要记住的设计：

**永远回 200**。业务失败也回 200 —— 非 2xx 会让平台重推，而重推的那条我们会再处理一遍。宁可丢一条，也不要让它变成自我复制的循环（Telegram 的 webhook handler 也是这个约定，理由一模一样）。

**幂等键**。`event_id` 的定长 set + 保序 list：`DEDUP_CAPACITY=512`，超了从头淘汰。比「按时间过期」简单，且不会随时间无限涨。

**健康检查单独一条路由**。监控探活打到 webhook 路径上会被当成一条事件，然后因字段缺失刷一堆 WARNING。

**`hmac.compare_digest` 而不是 `==`**。普通 `==` 会在第一个不同字符处提前返回，泄漏前缀长度。低频路径也没有理由不用对的写法。

---

## 八、测试

`tests/test_telegram_plugin.py` 是范本，三层：

**第 1 层：`convert` 纯函数**。只喂 dict，不需要事件循环。覆盖 `chat.type` 四种、论坛话题、@ 的三种形态、指令的四种形态、媒体占位符、丢弃规则、UTF-16 偏移。写法就是「给定 update → 断言 msg 的字段」，测试名即断言意图：

```python
def test_supergroup_negative_100_id() -> None: ...
def test_forum_topic_channel_id_has_thread_suffix() -> None: ...
def test_group_command_for_other_bot_is_dropped() -> None: ...
def test_mention_with_emoji_before_it_uses_utf16_offsets() -> None: ...
```

**第 2 层：`api` 层用真 server**。起一个真的 aiohttp 假 Bot API server（本地随机端口），真跑一遍 HTTP 往返。**为什么不用 patch 掉 `ClientSession.post`**（测试文件头原话）：

> patch 掉 `ClientSession.post` 会掩盖「chat_id 到底序列化成什么了」「timeout 参数有没有传下去」这类错误 —— 而那些正是这一层唯一要保证的事。

**第 3 层：`AdapterPlugin` 用桩**。不碰任何端口（webhook 模式除外），验证轮询启动、`emit`、offset 递增、`channel_id` 拆分、`stop` 幂等。

**桩怎么写**。两个关键手法。一是把「构造外部客户端」抽成独立方法（`_make_api(...) -> TelegramAPI`），测试里覆盖它返回 `StubAPI`（记录调用、按队列吐 update）—— 业务逻辑一行不用改就能测。二是手工造 `PluginContext`：

```python
def make_ctx(config: dict[str, Any], emitted: list[IncomingMessage]) -> PluginContext:
    async def _emit(m: IncomingMessage) -> None:
        emitted.append(m)
    return PluginContext(config=config, logger=make_plugin_logger("telegram"),
                         emit=_emit, plugin_name="telegram")
```

`PluginContext` 只有三个必需字段（`config` / `logger` / `emit`），`emit` 换成一把收集用的 list，就得到了一个「只差框架」的插件运行环境。

`tests/conftest.py` 里还有一个通用的 `RecordingPlugin`（记录 start/stop/send 调用、可配置 `start_error` / `send_error` / `stop_delay`），用来测 `PluginManager` 的行为（启动失败不影响其他、`stop` 超时、幂等）。写新插件时可以照它写自己的 `Recording*`。

---

## 九、调试

```bash
python -m jarvis_adapter.main --list-plugins     # 只列插件，不启动
python -m jarvis_adapter.main --check-config     # 校验配置后退出
python -m jarvis_adapter.main --config config.toml
```

`--list-plugins` 打印一张对齐的表（插件 / 版本 / 来源 / 说明 / 是否启用）。`--check-config` 走完「读配置 → 发现 → schema 校验」就退出，不启动任何连接 —— 改完配置先跑一次，比启动后看日志快。**配置校验在这里，不在插件里**：插件作者容易忘校验，忘了就变成「启动了但拿不到 token，连上才 401」。框架统一按 `config_schema` 校验，错误信息带上插件名和键名。规则：`required = true` 且缺/空 → `ConfigError`（`secret` 字段额外提示「日志里不会显示值」）；有 `default` 且缺 → 填默认；类型不符 → `ConfigError`；**schema 没声明的键原样保留**（插件可以有「文档没写但自己用」的键，强行丢弃会让老配置静默失效）。

**日志**。格式 `2026-12-05 10:00:00 [INFO] [qq] 消息` —— `[INFO]` 与 `[插件名]` 分两个方括号，grep 好切。插件名靠 `PrefixedLogger` 拼进消息前缀，不是靠 formatter 的 `%(plugin)s`（后者一改格式串前缀就丢）。

**五种排查要点**：

| 现象 | 先看哪里 |
|---|---|
| 插件装好了但配置没生效 | `--list-plugins` 的 `[已启用]` 列；配置节名是否等于 `cls.name`（不是目录名） |
| `[adapters.xxx]` 写了但没反应 | 启动日志里的 `配置里有 [adapters.xxx] 但没有发现同名插件（拼写错误？）` |
| 消息进来了但 bot 不回 | `跳过消息 … reason=… skip=…` 那行（DEBUG 级）：`empty` 说明正文空、`group_not_mentioned` 说明 `mentions_me` 没算对、`loop` 说明循环保护触发 |
| bot 一句话回两次 | 插件层没挡自己的消息（`user_id == bot_id`），或 `event_id` 没做幂等 |
| 群里永远不理人 | `convert` 里 `mentions_me` 恒 False —— 最常见是启动时没拿到 `bot_id` / `bot_username` |

最后一条值得展开：Telegram 的 `convert` 需要 `bot_id` 与 `bot_username` 才能判断点名，而它们来自 `start()` 里的 `getMe`。如果 `start()` 没调或失败了，`mentions_me` 会全判 False，现象是「私聊能回、群里永远不理」—— 很难往 token 上联想。所以 `getMe` 必须在起收消息循环**之前**，失败就直接抛。

**`manager.py` 的两级失败**：**发现/加载失败**（toml 坏、entry 指向不存在的类）意味着插件根本不存在；**启动失败**（`start()` 抛异常，通常是端口被占、token 失效）意味着插件对象是好的、只是这次没起来。两者都记 ERROR 跳过，不影响其他插件 —— 这就是「一个平台挂掉不该让所有平台都停」的落地。

---

## 十、API 速查

`AdapterPlugin` 的完整成员见 3.1，`IncomingMessage` / `OutgoingMessage` 全字段见 3.2 / 3.3，不重复抄。下面只列其余需要直接调用的形状。

```python
PLUGIN_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

# ---- 上下文 ----
@dataclass(slots=True)
class PluginContext:
    config: dict[str, Any]       # 已校验 + 填过默认值；不含 enabled
    logger: logging.Logger       # 已带 [name] 前缀
    emit: EmitFn                 # Callable[[IncomingMessage], Awaitable[None]]
    plugin_name: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
def make_plugin_logger(name: str, base: logging.Logger | None = None) -> logging.Logger: ...

# ---- 框架替你做的事 ----
def make_session_id(msg: IncomingMessage) -> str: ...      # {platform}:{private|group}:{id}
def format_for_brain(msg: IncomingMessage, *, roles: bool = True) -> str: ...
def format_context(msg: IncomingMessage, directory: MemberDirectory,
                   *, max_members: int = 20) -> str: ...
def decide(msg: IncomingMessage, cfg: BehaviorConfig, *,
           bot_self_id: str = "", loop_guard: LoopGuard | None = None) -> Decision: ...
def split_text(text: str, limit: int) -> list[str]: ...

@dataclass(frozen=True, slots=True)
class BehaviorConfig:
    group_respond_all: bool = False
    max_reply_chars: int = 1500
    max_concurrency: int = 8
    voice_reply: str = "never"        # never | always | when_input_is_voice
    allow_from: tuple[str, ...] = ()
    deny_from: tuple[str, ...] = ()
    loop_guard_threshold: int = 3
    group_rules: Mapping[str, GroupRule] = field(default_factory=dict)
    default_group_rule: GroupRule = field(default_factory=GroupRule)
    def wants_voice_reply(self, msg: IncomingMessage) -> bool: ...

@dataclass(frozen=True, slots=True)
class GroupRule:
    enabled: bool = True
    require_mention: bool = True

@dataclass(frozen=True, slots=True)
class Decision:
    should_reply: bool
    reason: str                            # 人话，进日志
    skip_reason: SkipReason | None = None  # 机器可读
    @classmethod
    def reply(cls, reason: str) -> "Decision": ...
    @classmethod
    def skip(cls, reason: str, skip_reason: SkipReason) -> "Decision": ...

class SkipReason(str, Enum):    # EMPTY / BOT_SELF / DENIED / NOT_ALLOWED
    EMPTY = "empty"; BOT_SELF = "bot_self"; DENIED = "denied"
    NOT_ALLOWED = "not_allowed"; LOOP = "loop"
    GROUP_DISABLED = "group_disabled"; GROUP_NOT_MENTIONED = "group_not_mentioned"

# ---- 插件管理 ----
class PluginManager:
    def discover(self) -> list[PluginInfo]: ...
    def load(self, name: str, config: dict[str, Any]) -> AdapterPlugin: ...
    async def start_all(self) -> None: ...       # 单个失败不影响其他
    async def stop_all(self) -> None: ...        # 每个 5 秒预算
    async def restart_failed(self) -> None: ...
    @property
    def started_names(self) -> list[str]: ...

@dataclass(frozen=True, slots=True)
class PluginInfo:
    name: str; version: str; description: str
    source: str                       # "builtin" | "entry_point" | "directory"
    cls: type[AdapterPlugin]
    schema: dict[str, Any] = field(default_factory=dict)

def validate_config(plugin_name: str, config: Mapping[str, Any],
                    schema: Mapping[str, Any]) -> dict[str, Any]: ...
def mask_secrets(config: Mapping[str, Any], schema: Mapping[str, Any]) -> dict[str, Any]: ...

ENTRY_POINT_GROUP = "jarvis.adapters"
STOP_TIMEOUT_SECONDS = 5.0
SCHEMA_TYPES = frozenset({"string", "integer", "boolean", "secret"})
FRAMEWORK_KEYS = frozenset({"enabled"})
```

**五个内置插件**：

| 插件 | 版本 | 收消息方式 | 语音 | 群聊 |
|---|---|---|---|---|
| `qq` | 2.0.0 | OneBot v11 反向 WS（我们是服务端，`/ws`） | 支持（`record` 段，**不做 SILK 转码**） | 有 |
| `telegram` | 1.0.0 | 长轮询（默认）/ Webhook | 不支持 | 有（含论坛话题隔离） |
| `discord` | 1.0.0 | Gateway WS | 不支持 | 有（按频道隔离） |
| `wecom` | 1.0.0 | 回调服务（加密信封）+ 群机器人 webhook（只发不收） | 不支持 | **无** |
| `ilink` | 1.0.0 | 纯 HTTP 轮询 | 不支持 | **无** |

---

## 附：本文的核实记录

代码来源（`adapters/core/jarvis_adapter/`）：`plugin.py`（328 行）、`message.py`（491 行）、`router.py`（510 行）、`session.py`（208 行）、`context.py`（89 行）、`identity.py`（324 行）、`pipeline.py`（622 行）、`manager.py`（807 行）、`media.py`（435 行）、`loop_guard.py`（304 行）、`builtin/{telegram,qq,discord,wecom,ilink}/convert.py`。

**真跑通过的完整程序**：第二章 `MemoryAdapter`（离线，打印框架收到的每条消息与插件发出的每条消息）、第七章 `WebhookAdapter`（离线 + `--live` 真端口真 HTTP，含重复 `event_id` 去重、非 JSON 容错、`GET` 健康检查、`start`/`stop` 幂等）。两者的输出即文中「实测输出」。

**逐个 API 核实过**（一个临时脚本，导入真实包并打印）：`AdapterPlugin.__abstractmethods__` 恰为 `{start, stop, send}`；`IncomingMessage` 的 16 个字段与默认值、`frozen=True` / `slots=True`；三态校验（空 `platform` / 空白 `channel_id` 抛 `InvalidMessageError`，空 `text` 通过）；`role="admin"` 收敛成枚举、`role="老板"` 抛错；`make_session_id` 给出 `memory:private:u1` / `memory:group:g1`；`format_for_brain` 群聊给出 `[admin 张三(u2)] hi`、`roles=False` 给出 `[张三(u2)] hi`；`decide` 八种情形（私聊 / 被点名 / 未点名 / 空 / 自己 / 拉黑 / 群禁用 / 群全量）；`split_text` 在 limit=8/12/100 下均满足 `"".join(parts) == text` 且每段不超限；`VOICE_REPLY_MODES` 三档对文字/语音消息的 `wants_voice_reply` 取值；`PluginContext` 的字段与 logger 前缀。

**逐字摘录、未独立成程序的块**：`plugin.py` 的类定义与 `send_voice` 默认实现、`message.py` 的字段声明、`router.py` 的 `decide` 判定顺序、`session.py` 的 `make_session_id`、`manager.py` 的配置校验规则。它们是签名与逻辑对照。

