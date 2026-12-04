# Nexus 架构总览

本文只讲一件事：**为什么这么设计**。要「有什么功能」看 `README.md`，
要「怎么装」看各部署文档。

每一节末尾的「取舍」是本文件重点 —— 那些是踩过坑之后定下来的，
不是照抄某个框架的默认做法。

---

## 一、整体架构

```
                          ┌───────────────┐
   用户 ──消息平台──▶      │  适配器进程    │
   (QQ/TG/Discord/微信)    │  Python       │
                          │  插件 → 框架   │
                          └───────┬───────┘
                                  │ HTTP  POST /v1/chat
                                  │       {session_id, text, user_id, platform}
                                  │ ◀──── {reply, executed, task_id, elapsed_ms}
                                  ▼
┌─────────────────────────────────────────────────────────────────────────┐
│  Nexus 进程（Rust）                                                      │
│                                                                         │
│  ┌──────────────────────────────┐   stdio    ┌───────────────────────┐  │
│  │  决策部 brain                │  JSON Lines │  执行部 exec          │  │
│  │                              │ ◀─────────▶ │                       │  │
│  │  LlmClient ──────────────┐   │  Frame 枚举 │  Sandbox              │  │
│  │  Orchestrator            │   │             │   └ Runner            │  │
│  │   ├ 记忆召回 Recall      │   │             │       └ 子进程 spawn   │  │
│  │   ├ 人格 Persona         │   │             │  ProcessTable         │  │
│  │   ├ 工具 ToolRegistry    │   │             │   └ 并发/取消/超时     │  │
│  │   ├ 会话 Session         │   │             │  ExecServer           │  │
│  │   └ 反思 Reflector       │   │             │   └ 阶段汇报          │  │
│  │                          │   │             │                       │  │
│  │  MemoryStore / PersonaStore（SQLite）      │                       │  │
│  │  VectorIndex（向量 + 半衰期）              │                       │  │
│  └──────────────────────────┘   │             └───────────────────────┘  │
│                                  │                                       │
│   ┌──────────────────────────────┴───────────────────────────────────┐   │
│   │  HTTP 层（axum）                                                  │   │
│   │   /v1/chat  /v1/health  /v1/session/{id}      ← 私有契约          │   │
│   │   /v1/chat/completions  /v1/models            ← OpenAI 兼容       │   │
│   │   /v1/audio/transcriptions  /v1/audio/speech  ← 语音              │   │
│   └──────────────────────────────────────────────────────────────────┘   │
└─────────────────────────────────────────────────────────────────────────┘
                    │                              │
                    ▼                              ▼
          ┌──────────────────┐          ┌────────────────────┐
          │ LLM 上游          │          │ Embedding / 语音上游 │
          │ (OpenAI 兼容)     │          │ (可不同家)          │
          └──────────────────┘          └────────────────────┘
```

关键边界：

| 边界 | 协议 | 为什么在这儿切 |
|---|---|---|
| 平台 ↔ 适配器 | 各平台原生协议 | 协议差异全在这一层，换平台不动框架 |
| 适配器 ↔ 内核 | HTTP `/v1/chat` | 两个进程、两种语言、可分别重启/升级 |
| 决策部 ↔ 执行部 | JSON Lines over stdio | 执行部可能被执行内容搞挂，决策部状态要保住 |
| 内核 ↔ 上游 | OpenAI 兼容 HTTP | 换模型/换网关只改配置 |

---

## 二、Nexus 内部

### 2.1 决策部 vs 执行部：为什么分离

**一句话**：想清楚要干什么 和 真的去干，是两种完全不同的失败模式。

| | 决策部 `nexus-brain` | 执行部 `nexus-exec` |
|---|---|---|
| 职责 | 调 LLM、拼提示词、召回记忆、守人格、决定要不要执行 | 起子进程、管超时/并发、收集输出、逐阶段汇报 |
| 状态 | 有（会话、记忆、人格） | 几乎无（进程表） |
| 失败后果 | 回答质量下降 | 可能把机器搞坏 |
| 重新部署频率 | 高（改 prompt、调模型） | 低（改沙箱策略才动） |

具体收益：

1. **执行部能被任何决策端驱动**。`nexus exec` 只是一个 stdio 服务端，
   讲同一套 `Frame` 协议就行。想用 AstrBot / 自己的 Python 服务当决策端，
   接上去即可 —— 不必用 Rust，也不必用这里的 LLM 逻辑。
2. **崩溃隔离**。执行部被恶意命令搞挂（OOM、段错误、死循环），
   决策部的会话历史和人格库还在。`run` 模式下执行部是**独立子进程**
   （`StdioExecutor::spawn(current_exe, ["exec", ...])`），父进程只握管道。
3. **两侧独立升级**。改执行策略不必重新调 prompt，反之亦然。

**取舍**：多了一次管道序列化和进程管理开销。单轮对话的 LLM 调用是秒级，
管道往返是微秒级 —— 这个开销可以忽略。真正的代价是**调试变复杂**
（要看两个进程的日志），所以协议层把「阶段汇报」做成一等公民：
执行部每推进一步就发 `Stage` 帧，决策部转发，上层能看到「跑到哪一步」，
而不是一个黑盒等 30 分钟。

**关于 `run` 模式的一个细节**：它并不构造 `Orchestrator`，
而是让执行部在后台监听 stdio、决策部等上层接线。原因是两条通道的
生命周期不同 —— stdio 服务端读到 EOF 就收尾退出，而决策部要长期存活。
绑在一起会变成「外部工具关掉 stdin，决策部也死了」。
真正的合一部署走 `nexus serve`（见 2.4）。

### 2.2 数据流：一次对话经历什么

以 `POST /v1/chat` 为例（`server_mode::handle_chat`）：

```
1. 反序列化 {session_id, text, user_id, platform}
2. 校验：text 非空 → session_id 非空（顺序固定，错误信息才稳定）
3. sessions.get_or_create(session_id)
     ├ 先 sweep 掉空闲超 TTL 的会话
     ├ 表里没有 → 新建 SessionEntry
     └ 超容量 → 淘汰最久未用的（LRU）
4. 锁住本会话（tokio Mutex）           ← 同 session 串行，不同 session 并行
5. handle_turn_in_session(...)：
     a. 记忆召回：拿 text 去召回 limit 条（默认 8，带半衰期衰减打分）
   ⚠ 当前装配用的是 RecallConfig::default()，不读 nexus.toml 的 top_k / half_life_hours
      （见 README「已知不一致」10.1）
     b. 拼提示词：人格段 + 记忆段 + 历史 + 本轮 user_text
     c. 调 LLM：拿回 decision JSON
        {needs_execution, direct_reply, annotation, tool_calls, ...}
     d. 分支：
        - needs_execution=false → 直接用 direct_reply
        - tool_calls 非空       → 按工具名分发（search_memory / remember 走内部；
                                  run_command 走执行部）
        - needs_execution=true  → 把 annotation 当命令下发执行部
6. 执行路径：TaskRequest → Frame::Task → 执行部
     ← Frame::Ack（接受）
     ← Frame::Stage（阶段汇报，可多条）
     ← Frame::Output（流式输出片段）
     ← Frame::Done（完成，带结果）
   期间决策部**不改 objective**（见 2.3）
7. 推一轮历史进 Session，更新 last_active
8. 解锁，返回 {reply, executed, task_id, elapsed_ms}
```

**为什么锁是「每会话一把」而不是全局一把**：A 群在跑 30 分钟的长任务时，
B 的私聊不该被堵住。反过来，同一会话**必须**串行 —— 两轮交错会让历史乱掉
（用户问「我叫什么」，第二问在第一问写入历史之前就被处理，模型答「你没说过」）。

**锁的粒度选择**：`Session` 与 `EvolveState` 用**同一把锁**。它们语义不同，
但总是成对推进（推一轮历史 + 可能反思一次）。拆成两把会出现
「历史推了、反思没跑」的中间态，而反思的触发条件恰恰是轮数 ——
那种错位只能事后靠日志猜。

### 2.3 关键不变量

这些是「改了就出事」的硬约束，代码里每一处都写了注释说明为什么。

#### (1) `objective` 逐字等于用户原话

`user_text` 进 `TaskRequest.objective` **一字不改**。包括：

- 工具调用路径：工具只影响 `annotation` / `tool_calls`，
  **不动 objective**（`orchestrator.rs` 里有两处显式注释）。
- 降级路径：`RuleBased` 决策器、规则兜底、LLM 失败重试，
  **三条路都不改 objective 的来源**。
  「降级路径不允许成为绕开逐字转交的后门」。

**为什么**：执行部是拿这条命令真去跑东西的。如果中间任何一层「润色」
了命令，用户以为自己让它跑 `ls`，实际跑的是别的东西 —— 这是最难查的一类事故，
而且用户永远无法通过读自己的输入来验证。

#### (2) 人格三重锁

核心人格是**只读锚点**，三道防线：

| 防线 | 拦什么 | 绕过难度 |
|---|---|---|
| 存储层不暴露 UPDATE API | 正常代码路径 | 改代码 |
| SQLite 触发器 `trg_core_no_delete` | 任何经过 SQL 的 UPDATE/DELETE | 直接改库文件、先 DROP TRIGGER |
| sha256 校验（导入时算一次，每次读取重算比对） | 后者 | 连 hash 一起改（此时只能靠外部备份） |

**为什么值得三道**：人格是「这个助手是谁」的定义。被静默改掉之后，
行为漂移是渐进的、无法归因的 —— 用户只会觉得「它最近怪怪的」。

**完整性校验失败时拒绝启动**，不是降级运行。宁可停机，也不带着假的自我设定回答。

#### (3) 演化层永远压不过核心

- 核心置信度 = `1.0`（`CORE_CONFIDENCE`）
- 单条特质上限 = `0.2`（`MAX_TRAIT_CONFIDENCE`）
- 特质总量上限 = `0.8`（`MAX_TOTAL_TRAIT_CONFIDENCE`）
- 特质条数上限 = `12`（`MAX_TRAITS`）
- 单条下限 = `0.05`（`MIN_TRAIT_CONFIDENCE`）

`0.8 / 12 ≈ 0.0667 > 0.05` —— 这几个数字是按「最后一条也要有实际权重」
反推出来的，不是随手挑的。`evolve_min_confidence` 默认 `0.15`
（高于结构性下限 `0.05`）：宁可少学一条，也不落一堆噪声。

**预算耗尽时拒绝而不是零权重落地**：夹紧后置信度低于下限的候选直接不入库。
「通过但零权重」等于没写，写进去只会让库变脏、让「这条是谁学来的」更难查。

#### (4) 会话不共享历史

`session_id` 由适配器生成，规则固定：

```
私聊：{platform}:private:{user_id}      每人一份独立记忆
群聊：{platform}:group:{channel_id}     整群共享一份
```

**群聊用 channel_id 而不是 user_id**：群里的 bot 应该像「群成员」，
而不是「同时和 50 个人各聊各的客服」。按人隔离会导致
「它对张三说过的话李四完全不知道」，表现出来就是「刚说的事它立刻忘了」。

**群聊把发言者写进文本**：群会话共享历史，但模型看到的是纯文本，
它不知道这句话是谁说的。框架在群聊里统一加 `[显示名(user_id)] ` 前缀，
用**文本**承载身份 —— 不改 session 语义，也不依赖模型去猜。
前缀里同时放名字和 id：名字可重名、可改，id 是稳定锚点。

**私聊必须隔离**：不隔离是隐私事故，不是体验问题。

### 2.4 三种运行模式与它们真正干什么

| 命令 | 做什么 | 用来干嘛 |
|---|---|---|
| `nexus serve` | 装配决策部 + 起 exec 子进程 + 挂 HTTP 路由 | **生产部署形态** |
| `nexus exec` | 只起执行部，stdio 收 `Frame` | 给外部决策端用 |
| `nexus brain` | 只起决策部，连一个外部执行部命令 | 单独调决策逻辑 |
| `nexus run` | 起执行部在后台监听 stdio，决策部等上层接线 | 协议自测、手工灌帧 |
| `nexus wired` | 决策部自连执行部，跑一次接线自检 | 装完验一下管道通不通 |
| `nexus doctor` | 查配置、数据层、协议往返、向量运算、执行器构造 | 装完自检、CI |
| `nexus chat` | 最小 REPL | 开发时试一句 |

`serve` 与 `chat` 共用 `assemble()`（`crates/nexus/src/assemble.rs`）：
起点凭据闸门 → 加载人格（完整性失败拒绝启动）→ 构造 `LlmClient` →
spawn 执行部 → 打开记忆库 → 装配召回后端与工具表。**同一个装配函数**
意味着「chat 能跑」和「serve 能跑」不会分叉。

---

## 三、适配器框架

### 3.1 插件契约

四个成员，其余全是框架的事：

```python
class MyAdapter(AdapterPlugin):
    name: ClassVar[str] = ""          # ^[a-z][a-z0-9_]*$，类定义即校验
    version: ClassVar[str] = "0.0.0"
    description: ClassVar[str] = ""
    config_schema: ClassVar[dict] = {}

    async def start(self) -> None: ...                    # 起连接，不允许阻塞
    async def stop(self)  -> None: ...                    # 收尾，必须幂等
    async def send(self, msg: OutgoingMessage) -> None: ...  # 发一段
    # emit() 继承自基类，是插件 → 框架的唯一通道
```

**为什么 `name` 在 `__init_subclass__` 里校验，而不是等 `register()`**：

插件名会进三处 —— `session_id`（`telegram:group:xxx`）、日志前缀、配置键
（`[adapters.telegram]`）。它一旦不合法，报错点会离真正的原因很远。
名字写成 `"Telegram"` 时，配置写 `[adapters.telegram]` 永远对不上，
现象是「插件装好了但配置没生效」，排查要花半小时。

`__init_subclass__` 在**类定义的那一刻**执行，等于把错误提前到 import 期 ——
第一次 `python -c "import my_plugin"` 就能看到
`PluginNameError: 插件名 ... 不合法`，而不是部署到服务器才发现。

**`name` 是空串也报错**：忘了填 name 是极常见的复制粘贴事故。不报错的话
session_id 会变成 `:group:123`（Nexus 侧解析出平台为空），
现象是「消息进来了但记忆全串在一起」。这种 bug 比启动失败难查一百倍。
**宁可启动就炸。**

**`ctx` 未 attach 时抛 `RuntimeError` 而不是返回 `None`**：插件在 `start()`
之前访问 `ctx` 一定是写错了（比如在 `__init__` 里读配置）。返回 `None`
会让错误延后到 `None.logger.info(...)` 那一行，堆栈里全是框架内部帧。
直接抛，堆栈第一帧就是插件的错。

**`start()` 不带 `ctx` 参数**：设计文档早期版本有一处不一致
（`start(self, ctx)` 与「attach(ctx)」并存）。这里定成
**`attach()` 先给上下文、`start()` 无参**：

- 上下文是「插件整个生命周期都要用的东西」，不是一次性启动参数；
- 启动失败后框架要重试/记日志，此时仍然需要 `ctx.logger`；
- 单一入口，插件里不会出现「`self.ctx` 和参数 `ctx` 哪个才是真的」的疑问。

**`PluginContext` 只给三样**：本插件的配置节、带前缀的 logger、`emit`。
**不给 `send`**：插件自己就是发送方，它持有连接，它知道「群发」和「私聊」
分别该调哪个 API。框架再包一层 `send` 只会做出一个谁都不好用的抽象，
还会把「重连后连接换了」这种状态问题推给框架 —— 可框架根本摸不到那条连接。

`logger` 已经带 `[插件名]` 前缀：日志是运维唯一的信息来源，
让插件自己拼前缀迟早有插件忘了拼，于是日志一半带一半不带，grep 起来很难受。

### 3.2 消息管线

`Pipeline.handle(msg)` 的完整链路：

```
IncomingMessage
   │
   ├─ 1. decide()：要不要回 + 为什么
   │     顺序固定：空 → 自己 → 黑名单 → 私聊(白名单/循环) → 群规则 → 循环 → @ → 指令 → 全量
   │     返回 Decision(should_reply, reason, skip_reason)
   │
   ├─ 2. MediaProcessor.enrich()：语音转写（有 audio 附件且 stt_enabled）
   │     契约：**永远返回一条消息**，转写失败降级成 [语音]（转写失败）
   │
   ├─ 3. make_session_id() + format_for_brain()
   │     私聊：{platform}:private:{user_id}
   │     群聊：{platform}:group:{channel_id}，文本前缀 [显示名(id)] 
   │
   ├─ 4. 会话闸门（每 session 一把 asyncio.Lock，带引用计数回收）
   │     └ 全局 Semaphore（max_concurrency）—— 排队而不是拒绝
   │
   ├─ 5. BrainClient.chat() → POST /v1/chat
   │     失败翻译成「这条不回」，绝不把异常抛回插件事件循环
   │
   └─ 6. _deliver()
         ├ split_text()：句末标点 → 逗号 → 字符，三级切分，保证 "".join == 原文
         ├ 每段 send()，失败重试 1 次（不退避，连接掉线不是靠等恢复）
         ├ 某段彻底失败 → 放弃后续段（防止用户看到残缺回答）
         └ 最后一段可能走 send_voice()（voice_reply 策略）
```

**判定顺序是刻意的，不能换**（`router.py` 模块注释）：

```
空 → 自己 → 黑名单 → 私聊 → 群规则 → 循环 → 被点名 → 指令 → 全量 → 都不满足
```

- **「空」排第一**：一条纯图片消息在群里被 @ 了，日志里应该写 `empty`
  （用户发了空内容）而不是 `group_not_mentioned`（判定逻辑错了）。
  日志的原因要指向真正的事实。
- **「自己」排第二**：`bot_self_id` 必须挡住。这道闸一旦漏了，
  bot 会和自己对喷到平台风控 —— 这是所有适配器最经典的线上事故。
- **「黑名单」排第三**：`deny_from` 是**显式拉黑**，优先级必须高于一切
  「允许」类判断（`allow_from` / 群规则 / 全量响应）。否则会出现
  「拉黑了但群里开了全量」而漏掉。
- **「私聊」排在「被点名」前面**：私聊本来就没有 @ 的概念，
  先判私聊能让日志理由更准确（`private` 而不是 `mentioned`）。
- **循环保护放在 @ 之前**：循环里的消息几乎必然带 @，先判 @ 就永远
  拦不住「互相 @」的两个 bot。

**`skip_reason` 与 `reason` 是两个字段**：前者是 `str` 枚举，稳定、可枚举、
可做指标聚合；后者是人话，进日志、随时可改措辞。
当初只留一个字段时，代码里到处拿中文字符串做比较，改个错别字就静默改掉了行为。

**分段不 `strip()`**：需求写死「保留原文，不丢字」。早期版本每段都 strip，
看起来更干净，但会吃掉段间空格和换行 —— 中文混排英文时
`"... end.  Next ..."` 会粘成 `"end.Next"`。
现在宁可让某段以空格开头，也不动字节。可测性质：`"".join(parts) == text`。

**失败绝不抛回插件的事件循环**：`emit()` 的调用点通常在插件自己的读循环里，
抛出去会把整条连接带崩。一条脏数据不该导致断线。

### 3.3 插件发现机制

三种来源，**优先级严格有序**：

| 优先级 | 来源 | 位置 |
|---|---|---|
| 1 | `builtin` | `nexus_adapter/builtin/<name>/plugin.toml` |
| 2 | `entry_point` | `[project.entry-points."nexus.adapters"]`（pip 安装的独立包） |
| 3 | `directory` | `core.plugin_dirs` 下的子目录，各自带 `plugin.toml` |

同名只保留第一个。

**为什么是这个顺序**：

- 内置的是「框架的一部分」，不该被随手放的目录顶掉；
- `entry_point` 是「正式安装的」，优先级高于「本地放了个目录」——
  否则开发机上一个忘删的 `plugins/qq` 会静默替换掉线上实现，日志里还看不出来。

**「没配 = 不启用」**：装了一堆插件包但只想跑一个时，不该要求用户给每个
不用的插件写 `enabled = false`。启用要**显式**。

**配了但没装的插件单独告警**：`[adapters.telegrm]` 这种拼写错误的现象是
「插件明明装了却一句话都没接」，静默忽略会让人以为插件在工作。
这条日志很值钱。

**`config_schema` 校验**：`required = true` 且缺/空 → `ConfigError`，
消息里带插件名、键名、以及环境变量写法。有 `default` 且缺 → 填默认。
类型不符 → `ConfigError`。schema 没声明的键**原样保留**
（插件可以有「文档没写但自己用」的键，强行丢弃会让老配置静默失效）。

**`secret = true` 只打码不删除**：日志里看到 `access_token='***'`
能确认「配了」；看到键完全缺失才知道是「没配」—— 这两种情况排查方向完全不同。
另有兜底：键名是 `token` / `access_token` / `password` / `secret` / `api_key`
时即使 schema 忘了标 secret 也打码。

---

## 四、接口

### 4.1 私有契约：`/v1/chat`

给自家适配器用。形状最简单，不追求 OpenAI 兼容。

```
POST /v1/chat
  { "session_id": "qq:group:123456", "text": "你好", "user_id": "10001", "platform": "qq" }
→ 200
  { "reply": "...", "executed": false, "task_id": null, "elapsed_ms": 1234 }

GET /v1/health
→ 200 { "ok": true, "version": "0.1.0", "model": "...", "persona": "main" }

DELETE /v1/session/{session_id}
→ 200 { "ok": true, "cleared": 7 }     ← 不存在的会话返回 cleared: 0，不是 404
```

**参数校验顺序固定**（text 优先）：契约里只把 text 的错误写在明面上，
适配器的单元测试按这条断言。先校验它能保证错误信息稳定。

**错误体形状统一**：`{"error": "...", "code": "..."}`。
`code` 用 `&'static str`（编译期常量）而不是 `String`，
避免随手拼出 `"Internal"` / `"internal"` 两种写法让适配器的大小写匹配失效。
默认的 `Json` 提取器在 body 非法时会返回 axum 自己的错误体，
所以 handler 用 `Result<Json<..>, JsonRejection>` 把 reject 也翻译成契约形状。

**清空会话是幂等的**：不存在的会话返回 `cleared: 0` 而不是 404。
适配器重试、双端同时清理都不该报错。

### 4.2 OpenAI 兼容：`/v1/chat/completions` 等

语音助手之类的第三方客户端只会说 OpenAI 协议。让它们改协议不现实，
所以在**旁边加一层翻译**，而不是把原有契约改掉 —— 两条路并存，互不影响。

```
GET  /v1/models                  → 列 chat 模型 +（配了才列）stt/tts 模型
POST /v1/chat/completions        → 标准 chat completion（支持 stream: true，见下）
POST /v1/audio/transcriptions    → multipart，25MB body 上限
POST /v1/audio/speech            → JSON 入参，二进制出参
```

**会话隔离（与 AstrBot 对齐的关键一条）**：

```
session_id = {key_id}:{metadata.session_id 或 body.user}
```

推导顺序 `metadata.session_id` → `body.user` → 空（空则 `openai-{key_id}`）。
**顶层的 `session_id` 字段不参与**，即使客户端传了也不认 ——
这是 AstrBot 的实际行为，跟随它可以让同一批客户端在两边表现一致。

按 key 隔离的理由很实际：不同 key 通常是不同用户/不同应用，
共享一份历史会串味（A 的私事出现在 B 的上下文里）。

`key_id` 是 key 的 FNV-1a 短哈希（`k` + 8 位十六进制）：会话 id 会进日志和
数据库的 source 字段，把 key 的任意可识别片段写进去等于泄漏。

**`system` / `developer` 消息拼进人格，不是拼进 `user_text`**：
Nexus 的提示词模板里，人格段与「用户本轮说的话」是两个不同位置。
把指令塞进 `user_text` 会被模型当成「用户在对我提要求」，权重完全不同。

**只取最后一条 user 消息**：多轮历史已经在 Nexus 的会话里了，
再把整串 `messages` 拼进去等于把同一段对话喂两遍。

**`usage` 全 0**：Nexus 拿不到上游的 token 计数（决策部只留 reply）。
编一个数字比留 0 更容易误导按 token 计费的客户端。

**鉴权**：`[server.api_keys] keys = [...]`，空表 = 不鉴权（明确支持的部署形态）。
三种头部写法都接受（`Authorization: Bearer` / `ApiKey` / `X-API-Key`），
也容忍 Authorization 里直接放裸 key。比较用逐字节 `constant_time_eq`
（成本为零，顺手做对）。

### 4.3 内部协议：决策部 ↔ 执行部

**JSON Lines over stdio**：每帧一行 JSON。

为什么不是别的：

- **天然分帧**：坏一行只影响那一行（不像 Content-Length 会读歪整个流）；
- **人类可读**：`cat` / `tail` 就能调试；
- **不需要额外分帧库**。

`Frame` 枚举带显式方向（`direction(): ToExec | ToBrain | Both`），
收发侧会断言 —— 发错方向属于编程错误，应尽早暴露。

| 帧 | 方向 | 用途 |
|---|---|---|
| `Hello` / `Ready` | → / ← | 握手，比对 `PROTOCOL_VERSION` |
| `Task` / `Ack` | → / ← | 下发任务 / 接受确认 |
| `Stage` | ← | **阶段汇报（核心）** |
| `Output` | ← | 流式输出片段 |
| `Log` | ↔ | 平级日志 |
| `Ask` / `Answer` | ← / → | 执行中请求用户决策 |
| `Cancel` / `Cancelled` | → / ← | 取消 |
| `Done` | ← | 完成报告 |
| `Error` | ↔ | 协议错误 |

**「阶段汇报是一等公民」**：`Stage` 不是可选调试信息，它是
「用户看得到进度」的唯一来源。执行部必须发，决策部必须转发。

**协议版本不匹配直接拒绝**：比跑到一半才发现字段缺失好。

### 4.4 伪流式（必须说清楚）

`/v1/chat/completions` 的 `stream: true` **不是真流式**。

`Orchestrator::handle_turn` 是**整体返回**的，内部没有 token 级回调。
所以这里的实现是「先拿到完整回复，再按字符切块、逐帧发出」：

- **首字节延迟 = 完整一轮的耗时**；
- 后续帧有节奏感（12ms 一帧），让客户端（尤其是会等首字动画的语音助手）
  不觉得卡死。

切块按字符走（`chars()`），**永远不会切断 UTF-8** —— 中文与 emoji 都在同一层，
不存在「半个 emoji」。规则：断句符单独成块；ASCII 累计到 8 字符；
其他字符 2 个一块。

响应头必须带 `Cache-Control: no-cache` + `x-accel-buffering: no`：
少了这两个，中间的 nginx 会把整段流攒完再发，客户端体感上和不开流式一样。

**真要真流式**，得从 LLM 客户端一路把增量透出来（`LlmClient` 现在是一次性
`resp.json()`），那是另一件事，当前没做。

---

## 五、部署形态

### 5.1 单机（Nexus + 适配器）

最简形态，也是默认：

```
┌─ 同一台机器 ─────────────────────────────┐
│  nexus serve       127.0.0.1:8787        │
│  nexus-adapter     :6221 / :8890 / :8891 │
│  NapCat/SnowLuma   （QQ 客户端）          │
│  LLM 上游         127.0.0.1:3000         │
└──────────────────────────────────────────┘
```

推荐目录布局：

```
/usr/local/bin/nexus                内核二进制（musl 静态）
/etc/nexus/nexus.toml               内核配置（640, nexus:nexus）
/etc/nexus/nexus.env                内核凭据（600）
/etc/nexus/personas/*.txt           人格模板
/var/lib/nexus/                     记忆库 + 人格库 + 向量索引

/opt/nexus-adapter/app/             适配器代码（root:root, go-w）
/opt/nexus-adapter/venv/            适配器虚拟环境
/etc/nexus-adapter/config.toml      适配器配置（640, nexus:nexus）
/etc/nexus-adapter/adapter.env      适配器凭据（600）
/var/lib/nexus-adapter/             状态：日志、iLink 登录态
```

### 5.2 systemd

两个 unit，都是 `Type=simple` + `Restart=on-failure`：

| unit | 关键点 |
|---|---|
| `nexus.service` | `ProtectSystem=strict` + `ReadWritePaths=/var/lib/nexus`；`MemoryDenyWriteExecute=false`（rustls 的 ring 要可写可执行页） |
| `nexus-adapter.service` | 同上 + `Environment=PYTHONPATH=/opt/nexus-adapter/app`（`-m` 要求包在 sys.path 上，而 cwd 是状态目录） |

两边都：

- **`StartLimitBurst` / `StartLimitIntervalSec` 写在 `[Unit]` 段**。
  写进 `[Service]` 会被静默忽略（`Unknown key ... ignoring`），
  结果是崩溃时无限重启刷爆日志。`systemd-analyze verify` 能查出来。
- **`EnvironmentFile=-`** （带减号）：凭据文件不存在也不算失败。
- **不自动 enable/start**（安装脚本层面）：装完还没填 token，
  起来只会刷一屏 401，排查成本比多敲两行命令高。

**适配器不能加网络隔离**：它要出网（连 Telegram / Discord / 企业微信 API）
也要入网（QQ 反向 WS、企业微信回调）。所以不能设 `PrivateNetwork` /
`IPAddressDeny`。

### 5.3 多平台

一个适配器进程可加载多个插件。**会话天然按平台隔离**（`session_id` 第一段
就是平台名），所以 QQ 群和 Telegram 群的记忆不会串。

要考虑的三件事：

1. **并发**：`[core.behavior] max_concurrency` 是**整个进程**的上限，
   不是每插件一份。接 5 个平台时这里要调大（默认 8）。
2. **端口**：各插件端口独立，不冲突（6221 / 8890 / 8891）。
3. **故障隔离**：一个插件 `start()` 失败只跳过它，其他照常启动
   （`manager.start_all()` 逐个 try）。但**如果全部失败**，进程退出。

---

## 六、设计取舍记录

这一节回答「为什么不做某个看起来显然该做的事」。

### 6.1 为什么决策部和执行部分离

见 2.1。补充一条不那么显然的：**执行部的进程表是独立的**。
`ProcessTable` 管并发、取消、超时，决策部只看 `Frame`。
这样「取消一个任务」不需要决策部知道 PID，只需发 `Frame::Cancel`。

### 6.2 为什么会话不做持久化

**当前实现**：会话历史在 `Sessions` 的 `HashMap<String, Arc<SessionEntry>>` 里，
纯内存。重启内核 = 所有会话清空。

理由：

1. **会话是短期的，记忆是长期的**。真正该跨重启保留的东西
   （用户偏好、稳定事实）已经进 `memory.db` 了。把逐字对话历史也持久化，
   得到的是一个越来越大的表 + 越来越慢的召回，收益很低。
2. **淘汰策略会变复杂**。内存版有 TTL（2 小时空闲淘汰）+ 容量上限（1000）
   + LRU。落到磁盘要处理「淘汰时删哪些行」「并发写」「半写状态」，
   复杂度翻几倍，而用户感知不到差别。
3. **重启本来就要重连**。内核重启时适配器会探活失败、首条消息重试 ——
   这个链路已经验证过。会话历史丢失是「刚才说到哪了」级别的损失，
   不是「记忆没了」级别的损失。

**代价**：`systemctl restart nexus` 会打断所有进行中的对话上下文。
所以内核的部署应该集中、低频，而不是每次改配置都重启。

**如果将来要做**：`Session` 已经是一个独立结构（`nexus-brain/src/session.rs`），
换一个带持久化的实现不需要动 orchestrator。

### 6.3 为什么适配器插件不兼容 AstrBot 插件

AstrBot 的插件是**事件处理器 + 命令注册**：拿到平台原始事件，
自己判断、自己回、自己管状态。它假设了「我要处理这个平台的特定协议」。

这里的插件是**连接器**：只负责「协议字节 ↔ `IncomingMessage`」，
判断要不要回、会话怎么分、长回复怎么切、失败怎么重试，全在框架里。

两者抽象层次不同。强行兼容的结果是：

- 要么框架被迫暴露原始事件（那 Router 就失效了，每个插件自己重写一遍判断）；
- 要么插件被迫放弃 AstrBot 的命令系统（那它就不是 AstrBot 插件了）。

**结论：不兼容，但可以共存**。同一个 QQ 号可以同时被 AstrBot 和 Nexus 接
（不同端口），只是两者各管各的会话。

### 6.4 为什么流式是伪流式

见 4.4。核心原因：`Orchestrator::handle_turn` 是整体返回的。

真流式要求 `LlmClient` 用 SSE 读上游、把增量一路透到 HTTP 层、
同时还要处理「流到一半决定要执行工具」这种分支 —— 而工具执行的输出
本身又是一条流。两股流合并、取消、错误传播，是一个独立的工程。

当前形态的收益（客户端不觉得卡死）已经拿到 80%，成本是 0。

### 6.5 为什么配置不做热重载

两边都是「启动时读一次」：

- 内核：`config_file::load()` 在 `main()` 里跑一次。
- 适配器：`AppConfig` 是 `frozen=True, slots=True` 的 dataclass。

理由：**运行期改配置是最常见的事故源**。改了一半、热加载到一半、
新配置只在部分组件生效 —— 这类问题无法从日志归因。
frozen 配置把「配置会不会中途变」这个问题彻底删掉了。

代价：改一行要 restart。但这本来就是运维该做的事
（`systemctl restart` 有明确的时间点，热重载没有）。

### 6.6 为什么记忆召回默认用关键词而不是向量

`assemble.rs` 里现在装配的是 `KeywordRecallBackend`：

```rust
let recall = Arc::new(
    nexus_brain::memory::recall::core_adapter::KeywordRecallBackend::new(store.clone())
        .with_scan_limit(512),
);
```

理由写在代码注释里：向量召回要先跑一次 rebuild 把已有记忆嵌进去
（4096 维 × N 条 API 调用），首次启动没有索引时用关键词至少还能按字面命中，
比失忆好。

**向量索引与向量运算是实现了的**（`nexus-cvec` 有 Rust + C 双实现，
逐位一致；`nexus-core/src/vector/` 有完整的索引与持久化）。
缺的是「启动时自动 rebuild」这一步。

### 6.7 为什么执行部的工具集很小

只有四个：`run_command` / `search_memory` / `remember` / `fetch_url`。

不是设计成「工具越多越强」，而是：**每个工具都是一条新的攻击面**。
`run_command` 已经能表达几乎所有操作（`ls`、`git`、`curl`、`python3 -c`），
再加 `write_file` / `read_file` / `http_post` 之类只是把同一件事
用更窄的接口重说一遍，同时多一批要审计的代码。

真正的扩展点应该是**命令白名单**，而不是工具数量。

**但白名单目前没接线**：`[exec] allowed_commands` 只被 `doctor` 展示，
`assemble.rs` 起的执行部只传 `--timeout` / `--cwd`，没传 `--allow`。
唯一真的生效的入口是手动 `nexus exec --allow ls`（实测：`whoami` 被拒，
`ls` 通过）。也就是说 `nexus serve` 当前的执行面是**全开**的 ——
这是部署时必须知道的一件事（见 README 10.1）。

### 6.8 为什么 `run` 模式不开 HTTP

见 2.1 末尾。一句话：stdio 服务端读到 EOF 就退出，而 HTTP 服务要长期存活，
两种生命周期绑在一起会互相拖死。生产用 `serve`。

### 6.9 为什么语音的 STT 和 TTS 是两份独立配置

实测环境里它们极可能落到**不同上游**：whisper 走 OpenAI 兼容渠道，
sambert 走阿里云语音桥。两边的 `base_url`、凭据、模型名都不一样。
硬塞进一份配置等于逼用户二选一。

两个方向也各自独立开关：只听（STT）或只说（TTS）都是真实需求。

### 6.10 为什么 `[audio]` 整节缺省是合法的

语音是可选能力。让「没配语音」变成启动错误会平白增加一类部署障碍。
纯文本助手是最常见的形态。

代价：语音端点会返回 `400 audio_not_configured` 而不是 500 ——
这是**正常状态**，handler 会明确说明缺什么。

---

## 七、代码地图

想改某个东西时看哪：

| 想改 | 去哪 |
|---|---|
| 提示词模板 / 决策 JSON 形状 | `crates/nexus-brain/src/orchestrator.rs` |
| LLM 调用（超时/重试/端点拼接） | `crates/nexus-brain/src/llm/client.rs` |
| 记忆召回打分 / 半衰期 | `crates/nexus-brain/src/memory/recall.rs` |
| 人格守卫（置信度夹紧/预算） | `crates/nexus-brain/src/persona/guard.rs` |
| 人格反思（何时触发/候选落地） | `crates/nexus-brain/src/persona/evolve.rs` |
| 工具定义 | `crates/nexus-brain/src/tools.rs` |
| 工具实现（记忆读写） | `crates/nexus-brain/src/tools_exec.rs` |
| 沙箱（cwd/超时/白名单） | `crates/nexus-exec/src/sandbox.rs` |
| 子进程执行与输出收集 | `crates/nexus-exec/src/runner.rs` |
| 协议帧 | `crates/nexus-proto/src/lib.rs` |
| HTTP 路由与会话表 | `crates/nexus/src/server_mode.rs` |
| OpenAI 兼容层与语音端点 | `crates/nexus/src/openai_compat.rs` |
| 配置字段与校验 | `crates/nexus/src/config_file.rs` |
| 装配（serve/chat 共用） | `crates/nexus/src/assemble.rs` |
| 适配器：要不要回 | `adapters/core/nexus_adapter/router.py` |
| 适配器：会话 id 与文本前缀 | `adapters/core/nexus_adapter/session.py` |
| 适配器：管线与分段发送 | `adapters/core/nexus_adapter/pipeline.py` |
| 适配器：调 Nexus（重试/超时） | `adapters/core/nexus_adapter/brain.py` |
| 适配器：语音转写 | `adapters/core/nexus_adapter/media.py` |
| 适配器：插件发现与校验 | `adapters/core/nexus_adapter/manager.py` |
| 适配器：插件基类契约 | `adapters/core/nexus_adapter/plugin.py` |
