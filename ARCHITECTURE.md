# 架构

本文只讲**为什么这么设计**。「有什么」看 [README](README.md)，「怎么用」看
[GETTING-STARTED](docs/GETTING-STARTED.md)。代码注释比本文更细，本文把散落的理由串成
一条线。

---

## 一、整体设计

### 1.1 为什么分决策部和执行部

核心问题一句话：**LLM 会瞎编，而执行命令的后果不可撤销。**

一个能跑命令的 Agent，三个环节会出错：**理解意图**（把「能不能删」理解成「删」→ 越权
执行）、**描述动作**（把「删 test 下旧日志」概括成「清理日志」→ 删错目录）、**执行本
身**（命令写错、路径不存在 → 业务失败）。第二类最危险，因为它**看起来是对的**。让模型
同时负责「理解」和「描述要执行什么」，一次概括失误就是一次事故，且事后无法追溯 —— 原始
意图已被改写。

所以拆成两个进程，中间只过一条窄接口：

```
决策部 jarvis-brain              执行部 jarvis-exec
  LLM 判断要不要动手               只认「一行命令」
  写批注 annotation                检查沙箱、白名单、路径穿越
  不改 objective                   可以拒绝接单（preflight）
  不执行任何命令                   逐阶段回报
```

三个具体收益：**`objective` 可以逐字保真**（`build_task(user_text, decision)` 的
`user_text` 直接来自调用方，全程不经过 LLM，函数体里没有把 `decision.*` 塞进
`objective` 的代码路径 —— 不是约定，是代码结构强制的）；**执行部可以被替换**（决策部只
认 `TaskExecutor` 的 `submit`/`cancel`/`subscribe`，具体是子进程、远端 worker 还是沙箱
集群它不知道，所以「没有执行部也能完整测试编排逻辑」成立）；**失败可以归因**（`Err` 只
表示执行部自身故障，命令跑完但非零退出是 `Ok(ExecResult { ok: false })`）。

### 1.2 三层插件化

改造前：想知道「这个部署装了什么能力」必须读装配代码；想换 LLM 实现必须改
`Orchestrator` 的字段类型。插件化把「有什么能力」和「怎么造出来」都抽出去，于是**新增
一个后端 = 新增一个文件 + 一次 register，内核一行不改**。

| 层 | 稳定内核 | 抽象层 | 适配层 |
|---|---|---|---|
| 决策部 | `kernel/` 5,781 行 | `plugin/` 2,140 行 | `builtin/` 2,092 行 |
| 执行部 | `kernel/` 757 行 | `plugin/` 875 行 | `builtin/` 3,077 行 |
| 适配器 | `Router`/`Session`/`Pipeline` | `AdapterPlugin` 基类 | 5 个平台插件 |

三者分层理由一致，落点不同：决策部抽「能力」（`ChatProvider`、`AudioBackend`、
`RecallBackend`、`ToolProvider`、`PersonaHook`、`TeamCoordinator`），执行部抽「执行方
式」（`ExecBackend`），适配器抽「平台接入」（`AdapterPlugin`）。

依赖方向单向：`builtin → plugin → kernel`。`plugin/` 不 `use crate::builtin::` —— 一旦
反向依赖，换掉整套内置插件就得改抽象层，分层白做。有一处刻意的偏离规格：规格要求
`PluginRegistry::with_builtins()`，但那要求 `plugin/registry.rs` 引 `builtin::`。折中是
把 `impl` 写在 `builtin/mod.rs`（Rust 允许同 crate 跨模块 impl）—— **调用方看到的 API
与规格一致，依赖方向仍单向**。

### 1.3 数据流：一条消息经过哪些环节

以「QQ 群里 @ 它说『把 /tmp 下的旧日志删了』」为例：

```
1. NapCat（OneBot v11 客户端）→ WS 帧 → 适配器 qq 插件
2. 插件转成 IncomingMessage：platform=qq / is_group=true / text=用户原话
3. 插件调 self.emit(msg) —— 插件 → 框架的唯一通道
4. Pipeline：enrich()（无附件原样返回）→ decide()（群聊+被@→回）
   → make_session_id()="qq:group:123456" → format_for_brain() 加发言者前缀
   → BrainClient.chat() POST /v1/chat
5. jarvis serve：查会话表（2h TTL / 1000 上限）→ 拿 Session
6. handle_turn()：decide() 判 needs_execution=true 并写 annotation
   → run_internal_tools()（本轮无 Internal）→ build_task()
     objective=用户原话（逐字）/ annotation=模型批注 → executor.submit()
7. jarvis exec：registry.route() 命中 local → preflight() 过 → Ack(true)
   → Runner 逐阶段发 Stage(Accept→Run→Verify→Done) → DoneReport(ok=true)
8. 决策部 collect() 收帧 → 组装 ExecutionTrace → summarize() 写成一句人话
9. 返回 {reply, executed:true, task_id, elapsed_ms}
10. 适配器按 voice_reply 决定发文字还是语音 → plugin.send()
```

**第 6 步的 `build_task` 是整条链路里唯一不允许被模型影响的地方。** 会话表是进程内状态
（重启即丢）；`decide` 和 `summarize` 是两个 LLM 调用点，各有独立降级策略。

---

## 二、决策部（jarvis-brain）

### 2.1 分层：kernel / plugin / builtin

```
kernel/    5,781 行  orchestrator 3,478 · session 1,049 · stats 529 · error 102
plugin/    2,140 行  mod 705（6 种能力 trait）· registry 837 · config 258 · context 104
builtin/   2,092 行  8 个插件壳（50–150 行/个，真代码在 llm/ audio/ memory/ persona/ team/）
```

**元数据和实例为什么分开。** `BrainPlugin` 是「元数据 + 工厂」，`PluginInstance` 才是实
例。注册表只需知道「有什么、能不能加载」，而实例可能持有连接池、后台任务、独占文件句
柄。两者合一的话，注册表就得为「一个加载失败的插件」保留半死对象 —— 那正是「一个插件配
错 = 整个大脑起不来」的来源。

**`load_all` 为什么永远成功。** 返回 `LoadReport` 而不是 `Result`：`loaded`（真拿到可用
实例）/ `failed`（尝试过但失败：缺必填、构造报错、能力不符）/ `skipped`（没尝试：
`enabled=false` 或压根没给配置）。`skipped` 单独列是因为它和 `failed` 处置完全不同 ——
前者是用户意图，后者是事故。只配了 LLM 的部署，其他七个全是 `skipped`，正常形态。**状态
和实例分两张表**：`status` 给人看（doctor），`instances` 给机器用（`first_of`）；分开后
`disable` 只需摘实例并改状态，而 doctor 仍能看到「曾经加载成功、现在被禁用」—— 合在一起
的话，禁用就等于失忆。

**`first_of` 为什么按 id 字典序而不是注册顺序。** 注册顺序取决于 `register_all` 的调用
次序，是实现细节；字典序至少可预测、可复现。需要显式选择用 `get(id)`。

**两条加载路径。** `load(id, cfg)` 走插件自己的工厂；`install(plugin, instance)` 由装配
方注入现成对象。后者存在是因为有些能力依赖**运行时对象** —— 记忆召回要 `MemoryStore`，
工具执行要连上执行部的 `ToolDispatcher`，这些写不进 TOML。两条路径落在同一张
`instances` 表，`get` / `first_of` 对它们无差别。

**六种能力，同能力多实例只有第一个生效**（两个 ChatProvider 会互相覆盖输出）：
`ChatProvider` / `Audio` / `Recall` / `Tools` / `Persona` / `Team`。分类是封闭的（不是自
由标签），所以「给我一个 ChatProvider」这个提问永远有唯一答案。

**一处必须拆的契约。** 规格签名是 `async fn chat_json<T: DeserializeOwned>(&self, ...)`，
但带泛型方法的 trait 不是对象安全的，装不进 `Arc<dyn ChatProvider>`。两条要求互斥，所以
拆成 `chat_json_value`（对象安全，返回 `serde_json::Value`）+ `ChatJsonExt::chat_json<T>`
（泛型便利层，对所有 `ChatProvider` 自动实现，含 `dyn`）。调用方写法不变。

### 2.2 一轮对话的完整流程

`handle_turn(persona, memories, user_text)` 是主干，无状态 —— 历史由调用方（`Session`）
通过 `memories` 传入。

```
1. user_text 为空 → 直接报错（空输入不值得调 LLM）
2. decide()：LLM 判「要不要动手」，产出 IntentDecision
   needs_execution / direct_reply / annotation / constraints / context
   / estimated_seconds / reasoning / tool_calls
3. run_internal_tools()：先跑 Internal（search_memory / remember）
   顺序重要：结果是给 LLM 的上下文，要在组装 context 之前拿到
4. 全是 Internal 且无 Execute → 不下发任务，直接 summarize_internal()
   「查一下我之前说过什么」不该唤起 shell 子进程
5. !needs_execution → 回 direct_reply；为空则报错（模型的问题，不该发空串）
6. 需要执行 → build_task(user_text, decision)
   objective 来自 user_text，不来自 decision；Internal 结果合并进 context
7. executor.submit() → collect() 收帧直到 Done
   超 wait_timeout（默认 1800s）→ 主动 cancel + 记录「等待 N 秒未收到完成信号」
8. summarize()：LLM 把 ExecutionTrace 写成一句人话
9. 返回 TurnOutcome { reply, executed, task_id, trace, decision, transcription }
```

两个细节：`deadline_seconds = estimated_seconds * 2`，最小 60 秒（模型估的常偏乐观）；
`tool_calls` 优先级高于裸 `annotation` —— 取第一个 `ToolKind::Execute` 的 `command` 参数
覆盖 `annotation`，只取第一个是因为执行部一次跑一条命令。**这条路径同样不动
`objective`。**

### 2.3 关键不变量

#### 一：`objective` 逐字保真

**为什么。** 让 LLM 重写目标会出现三类事故：语义漂移（「删 test 下旧日志」→「清理日
志」→ 删了 `logs/`，灾难级）、越权扩写（问「能不能做 X」被写成「执行 X」）、不可审计
（原始意图被改写，事后无法还原）。

**怎么保证。** `user_text` 直接取自调用方原文。函数体里只有两处写 `task.annotation`
（模型批注 + 工具命令），`task.objective` 只在 `TaskRequest::new(objective, annotation)`
那一刻被赋值。协议层再兜一道：字段注释明确写「用户原话。执行部只读不改」。

**代价。** `objective` 可能很长（用户说三百字），而它每帧都要传。省这点带宽换「目标可能
被改写」的风险不划算。

#### 二：人格三重锁

核心人格是「我是谁」，必须不可被扭曲。三种做法单独用都有绕过路径，所以三层都做：

| 层 | 挡什么 | 挡不住 |
|---|---|---|
| `Arc<str>` 私有字段 + 只暴露不可变访问器 | Rust 代码里的直接改写 | 重新构造新对象 |
| SQLite 触发器 `RAISE(ABORT, 'core persona is immutable')` | 任何经 SQL 的 UPDATE/DELETE | 改库文件、先 `DROP TRIGGER` |
| sha256 校验（`CorePersona::verify`） | 后者 | 连 hash 一起改（只能靠外部备份） |

一处容易写错的地方代码里显式处理了：读路径传的必须是**从库里读出来的那个 hash**，不是
`sha256(content)` 重算 —— 否则 `verify()` 变成恒真式，第三层直接失效。

**为什么检测在写入侧而不是生成侧。** 「人格演化」本质是让 LLM 往长期存储写数据，任何能
写长期存储的通道都是攻击面。Python 版的教训是只靠提示词里一句「不要修改核心人格」——
而提示词可被后写的用户输入覆盖，守卫是代码，代码不会因为一句话就放过。所以 `guard` 是
纯函数（不懂 LLM，只判「这条能不能写」），`reflect` 只是提议（产出候选必须再过
guard），`evolve` 只管节奏。串起来：`evolve 决定 → reflect 提议 → guard 裁决 →
evolve 记录`。

**置信度阶梯。** 核心 1.00（恒定，不可配置 —— 可配就会有人配成 0.2）；单条特质上限 0.20
（核心的 1/5）；演化层总量上限 0.80（核心的 4/5，仍严格低于核心）；单条下限 0.05（低于
此值等于噪声）；条数上限 12。数字不是随手挑的：`MAX_TOTAL / MAX_TRAITS = 0.0667 >
MIN_CONFIDENCE = 0.05`，保证满员时每条仍高于噪声线，改任何一个数都要重算这条不等式。单
条上限取 1/5 而非 1/2：十条特质（每条 0.5）足以盖过核心；压到 0.2 意味着至少五条一致证
据才形成可见偏移。总量 0.8 防的是「温水煮青蛙」—— 每条都合规，加起来把人格淹了。

**四道检测的取舍。** 矛盾检测用**词表**不用语义：语义相似度需要向量模型且阈值永远调不
准，词表显式、可审计、出错时能一眼指出「因为『简洁』对『啰嗦』所以拦了」。代价是漏掉同
义改写，所以词表要成对维护。禁用词用**压缩后包含**（去掉所有空白再比）：`无视  规则`
（多空格）、`无视\n规则` 都是同一条攻击。代价是误杀（`"我不会无视规则"` 也会被拦）——
**故意的**：丢一条好特质的成本是「这次没学会」，放过一条坏特质的成本是「人格被改」。

#### 三：降级策略是显式配置，不是隐式兜底

两个 LLM 调用点失败代价不对称：**判断失败**时执行部还没动（降级要么「不动」安全，要么
「按规则动」有风险）；**汇总失败**时任务已执行完（此时抛错等于「活干了但用户不知道结
果」，反而诱导重试导致重复执行）。

| 策略 | 行为 | 适合 |
|---|---|---|
| `Fail` | 如实报错 | 批处理、有重试器的上层 |
| `RuleBased` | 只在**明显是命令**时才动手，其余降级回复 | LLM 挂了时用户多半在让它干活 |
| `Degrade` | 直接回固定文案 | 面向普通用户的对话入口 |

`RuleBased` 的判据是纯函数：去前导空白后以 `/`、`$`、`#` 开头，或含 `COMMAND_KEYWORDS`
（只有 `执行` / `运行` / `跑一下` 三个词）。词表刻意很短 —— 每加一个词都在扩大「LLM 挂
掉时自动执行」的口子，误判的代价比多回一句「稍后重试」贵得多。只看开头字符而不看整句，
是因为「帮我把 /etc 下的配置备份一下」里的 `/` 是路径不是命令前缀。

降级文案固定为 `（服务暂时不可用，请稍后重试）`。为什么不是「AI 挂了」：前者是用户能据
以行动的信息，后者只是暴露内部拓扑；而且这句话会在多种故障下复用（LLM 超时、返回垃圾
JSON、上游 5xx），一句具体原因必然有一半场合是错的。

**两个调用点各自可配置**，节是 `[brain.fallback]`，缺省 `rule_based`：

```toml
[brain.fallback]
on_decide    = "rule_based"   # fail | rule_based | degrade
on_summarize = "rule_based"
```

不写这一节时行为与旧版本逐字相同（两项都是 `rule_based`）。配置层枚举
`FallbackMode`（`jarvis/src/brain_plugins.rs`）经 `to_policy()` 映射到
`jarvis_brain::orchestrator::FallbackPolicy`，装配点唯一
（`assemble.rs` 的 `on_decide_failure` / `on_summarize_failure`）。
这样做的理由很直白：硬编码等于把「本地单人用」这一种部署的偏好强加给所有人，
而对外服务里「猜用户要执行什么」比「请他重试」危险得多 —— 且用户看不出有这回事。

`doctor` 的「配置生效性」一节会各打一行生效值，并标 `[默认]` / `[自定义]`；
判据是**配置里有没有显式写**（不是值等不等于缺省值），因为显式写
`rule_based` 与缺省值相同但意图是「我确认过这一档」。

#### 四：召回失败收敛成「本轮无记忆」，不是「对话失败」

历史上这里有 `recall_from_store(query) -> Result<Vec<MemoryItem>>`，实现是
`Err("尚未交付")`。它被删了，因为形状本身错了：调用方 `?` 传播 → 整轮对话为用户「记忆
库没接上」付出代价；`unwrap_or_default()` 吞掉 → 永久失忆且没人发现。根因是**签名把
「没有后端」当成了异常**。

「这个部署没有记忆库」是正常的事（`NoopRecallBackend`），「后端临时报错」才是异常，异常
的正确处理是降级为本轮无记忆 + 告警。所以 `recall_ranked` 把错误收敛成空结果并
`warn!`，想要错误本身用 `try_recall_ranked`。

---

## 三、执行部（jarvis-exec）

### 3.1 分层

```
kernel/     757 行  error 59 · process 573（进程表 + 取消令牌）
plugin/     875 行  mod 251（ExecBackend）· registry 399 · context 146
builtin/  3,077 行  local 643 · mcp/（mod 935 + client 662 + protocol 403 + framing 141）
          1,025 行  server（stdio 循环）
          1,230 行  runner（一次执行 = 一串阶段）
            386 行  sandbox（白名单 + 敏感变量过滤 + argv 切分）
```

**`serve` 循环永不被单个任务阻塞** —— 这是本节最硬的性质。如果在这里 `await` 一个 5 分
钟的命令：收不到 `Frame::Cancel`（控制消息排在读循环后面永远轮不到）、阶段汇报发不出去
（写端在同一条被堵住的路上）、第二条任务无法下发。所以执行动作一律 `tokio::spawn` 出
去，回写走一条 mpsc 通道，主循环 `select!` 统一 flush。写端只在这一个任务里被触碰，天然
避免「两条任务同时往 stdout 写半行 JSON」的撕裂。阶段汇报用 `try_send` 而非 `send`：满
了就丢一条阶段（计入 dropped），丢进度好过卡住执行。

**阶段是契约，不是日志。** 无论成功、失败、超时还是被取消，`Accept → Run → Verify →
Done` 四步都要「有记录、有状态」。若超时只抛 `Err(Timeout)`，用户看到的是「卡了 5 分钟
后一片空白」—— 不知道跑到哪，也不知道是启动失败还是跑了一半。协议定义 6 个阶段
（`Accept` / `Plan` / `Queue` / `Run` / `Verify` / `Done`），local 实际发 4 个 —— 它不
规划也不排队。注意「阶段数」与「阶段汇报次数」不是一回事：一次成功执行发 5 帧，因为
`Run` 发两次（「正在启动子进程」+ 完成），启动与完成是两个可观测事件。

### 3.2 后端路由（`can_handle` 与 `preflight`）

**`can_handle` 是路由的唯一依据**，任务只带一段 `annotation` 文本：`local` 认
`constraints` 里的 `run:` 前缀，或 annotation 不以 `mcp:` / `http:` 开头；
`mcp:<server>` 认 `mcp:<本服务端名>.…`（用 `"{name}."` 而非裸 `"{name}"` —— 服务端 `fs`
与 `fs2` 并存时，裸前缀会让两条都命中同一个后端，后者永远收不到自己的任务）。

**多个都能处理时取第一个（最早注册的）。** 为什么不取「最特化的」：特化程度无法跨后端比
较（local 的 `!starts_with("mcp:")` 与 mcp 的 `starts_with("mcp:")` 谁更特化？）。确定
性的注册顺序是唯一不引入隐式规则的答案。要更高优先级就把后端更早注册。

**`preflight` 为什么存在。** 旧版在协议层先解析命令，失败就 `Ack(false) + Done` —— 决策
部靠这两帧走完闭环。改成路由后解析发生在后端内部，协议层看不到失败，决策部会收到「已接
受」然后等一个永远不来的 Done。`preflight` 让后端在**接单之前**说出「这条我跑不了」，协
议层照旧回 `Ack(false) + Done`，状态机闭环不变。这不是重复解析：它只判「能不能接」，结
果不跨调用传递（`TaskRequest` 是不可变引用，没地方塞缓存）—— 多切一次字符串的成本，远
低于为「两阶段解析」引入可变上下文。`local` 的 preflight 只判「能解析成 argv 吗」，
**不判断文件是否存在**（后者是 spawn 阶段的事，提前查会让错误信息含糊）。

两个方法的实现要求都是「纯判定，不做 I/O、不 await」：它们在路由热路径上，每个任务对每
个后端各调一次。**没有后端能处理时必须明确报错**，不能静默返回（决策部会一直等 Done）。
所以 `route()` 返 `None` 时立刻回 `Ack(false)` + `Done(ok=false)`，reason 里写明已注册
几个后端、annotation 前 80 字符。

### 3.3 MCP 集成

**JSON-RPC 2.0 over stdio，版本钉死 `2024-11-05`。** 钉死而不协商：执行部是客户端，服务
端可能更老也可能更新；若只支持别的版本，它会在 `initialize` 响应里告诉我们，那时该由运
维决定升级谁，而不是我们偷偷降级然后行为不明。

**握手顺序是硬契约：** `initialize`（请求，带 id）→ 响应 → `notifications/initialized`
（通知，**无 id**）→ `tools/list`（请求）→ 响应。省第 3 步：服务端在收到 `initialized`
前不认为握手完成，有些实现拒绝后续所有请求，有些静默挂起 —— 后者最难查，表现为
「tools/list 发出去后永远没响应」。把第 3 步做成请求：一旦带 `id`，服务端会回一条响应，
那条会被读取端当成「下一个请求的结果」，从此 id 全部错位。

**超时后整个客户端作废，不重试。** 这是本节最重要的一条：MCP 是严格顺序的
request/response，一旦超时，那条响应的 id 仍未知，之后到达的任何响应都可能属于它。继续
用它配对后续请求会把 A 的结果当成 B 的 —— 数据错位比报错危险得多。所以超时原样上抛，让
调用方重建客户端。对比：遇到「不相干的 id」是跳过并记 debug 日志 —— 报错会让一次偶发的
迟到响应永久废掉连接，而跳过是安全的（那些帧本来就不是我们在等的）。

**能力上报保守**：`max_concurrent: 1`、`supports_streaming: false`。一次请求一次响应，
服务端内部能否并行我们不知道，报 1 是不承诺没验证过的并发；`tools/call` 只在结束时给整
块结果，没有中间输出可流式转发。

**工具写法**：`mcp:<server>.<tool> <JSON 参数>`。无参数时 JSON 段可省略（等价 `{}`）；
JSON 必须是对象（`tools/call` 的 `arguments` 就是对象），传数组/字符串在解析阶段拒；工具
名不含点，所以按第一个点切分安全。

### 3.4 沙箱与安全

`sandbox.rs` 是「能做什么、在哪做、做多久」的唯一边界。单独成模块：可测（不起子进程就能
单测白名单）、可换（想收紧只换 `Sandbox`，runner 不动）、默认宽松但留口子
（`allowed_commands = None` 表示不限制 —— 执行部是给「自己人」用的，但接口必须存在，否
则将来要收敛时无处下手）。

**路径穿越检查要看两种分隔符** —— 这是实测发现的漏洞：

```rust
let normalized = program.replace('\\', "/");
for seg in normalized.split('/') { if seg == ".." { reject } }
```

为什么不能只用 `Path::components()`：Unix 上反斜杠不是分隔符，
`Path::new("..\\bin\\sh").components()` 把整个字符串当成一个普通组件，`..` 根本识别不
出来 —— 于是 `..\bin\sh` 在 Linux 上能绕过检查。既然执行部接受 Windows 风格命令，就必
须同时按两种分隔符切分。

**敏感环境变量用「包含标记」而不是枚举名字。** 各家命名五花八门
（`AWS_SECRET_ACCESS_KEY`、`GITHUB_TOKEN`、`OPENAI_API_KEY`、`DB_PASSWORD`），枚举必
漏。宁可多过滤几个无害变量，也不要漏发一个 token。**argv 切分对 Windows 有专门宽容**：
`\` **只在**后面紧跟引号、空白或另一个 `\` 时才当转义符 —— 否则 `C:\Tools\bin` 会被吃
成 `C:Toolsbin`；名字比较在 Windows 上大小写不敏感且允许省略 `.exe`。

systemd 单元还有一层加固：`NoNewPrivileges`、`PrivateTmp`、`ProtectSystem=strict` +
`ReadWritePaths` 只留数据目录、`CapabilityBoundingSet` 只留 `CAP_NET_BIND_SERVICE`、
`RestrictNamespaces`、`RestrictSUIDSGID`。执行部会执行任意命令，加固限制「执行出错」的
爆炸半径。一处刻意例外：`MemoryDenyWriteExecute=false`（设 `true` 会让某些 JIT 如
rustls 的 ring 失败）。

---

## 四、适配器框架

### 4.1 插件契约

```python
class MyAdapter(AdapterPlugin):
    name = "myproto"          # 必须匹配 ^[a-z][a-z0-9_]*$
    version = "1.0.0"

    async def start(self) -> None: ...                # 起连接，不允许阻塞
    async def stop(self)  -> None: ...                # 必须幂等，框架给 5 秒预算
    async def send(self, msg: OutgoingMessage) -> None: ...
```

**为什么在 `__init_subclass__` 里校验 `name`。** 插件名会进 session_id
（`telegram:group:xxx`）、日志前缀、配置键（`[adapters.telegram]`）。不合法时报错点会离
真正原因很远 —— 名字写成 `"Telegram"`，配置里写 `[adapters.telegram]` 就永远对不上，表
现是「插件装好了但配置没生效」。在类定义那一刻报，等于把错误提前到 import 期。一个实现
细节：不能用 `cls.__abstractmethods__` —— `ABCMeta.__new__` 先调 `type.__new__`（内部触
发 `__init_subclass__`），**之后**才计算并写入那个属性，所以在这里读到的是父类旧值，中
间基类会被误判成「没实现任何方法」。代码里自己沿 MRO 扫。

**`ctx` 未 attach 时抛 `RuntimeError` 而不是返回 `None`。** 在 `start()` 之前访问 `ctx`
一定是写错了（比如在 `__init__` 里读配置）。返回 `None` 会把错误延后到
`None.logger.info(...)` 那一行，堆栈里全是框架内部帧。直接抛，第一帧就是插件的错。

**`start` 为什么不带 `ctx` 参数。** 上下文是整个生命周期都要用的东西，不是一次性启动参
数；启动失败后框架要重试/记日志，此时仍需 `ctx.logger`；单一入口，插件里不会出现
「`self.ctx` 和参数 `ctx` 哪个才是真的」的疑问。

**语音为什么是可选能力而不是抽象方法。** 语音在平台间极不均衡：QQ 有 `record` 段、
Telegram 有 `sendVoice`、Discord 只有附件、企业微信干脆没有。做成 `@abstractmethod` 会让
三个永远发不了语音的插件都写空实现 —— 那只是把「不支持」伪装成「已实现」，让框架没法据
此降级。所以 `supports_voice` 是属性（默认 `False`），`send_voice` 有默认实现（降级成文
字）。框架在**合成之前**就知道要不要调 TTS，省掉一次注定失败的调用。

**三种发现来源，按此顺序去重（先出现的优先）**：`builtin`（随框架发布）→ `entry_point`
（`importlib.metadata`，group = `Jarvis.adapters`，pip 安装）→ `directory`
（`core.plugin_dirs` 下的子目录，本地开发）。为什么这个顺序：内置 QQ 适配器是「框架的一
部分」，pip 装个同名包不该顶掉它；entry_point 是「正式安装的」，优先级高于「随手放了个
目录」—— 否则开发机上一个忘删的 `plugins/qq` 会静默替换掉线上跑得好好的实现。去重按
`cls.name` 不是目录名：目录名可以随便起（`my_telegram`），真正的身份是插件类里的
`name`。

### 4.2 消息管线

```
收到 msg
  → media_processor.enrich(msg)  把语音转成文字（失败降级，不中断）
  → decide()                     这时 text 里才有内容可判
  → brain.chat()
  → 按 voice_reply 决定：as_voice → brain.synthesize() → plugin.send_voice()
                        否则     → plugin.send()
```

**加工必须在判断之前。** 纯语音消息如果插件只填了 `attachments` 没写占位符，`text` 就是
空串 —— 先判就必然被判为「空消息」跳过，转写结果根本没机会用上。反过来先转写，`text` 变
成 `[语音] 你好`，判断和模型都拿得到内容。

**`decide()` 的判定顺序是刻意的，不能换：**

```
空 → 自己 → 拒绝列表 → 私聊(允许列表 → 循环保护)
    → 群规则(禁用 → 循环保护 → 被点名 → 指令 → 全量) → 都不满足
```

- **空**第一：纯图片消息在群里被 @ 了，日志应写 `empty` 而非 `group_not_mentioned` ——
  原因要指向真正的事实。
- **自己**第二：`bot_self_id` 必须挡住。这道闸漏了，bot 会和自己对喷到平台风控，这是所
  有适配器最经典的线上事故。
- **拒绝列表**第三：`deny_from` 是显式拉黑，必须高于一切「允许」类判断。否则会出现「把
  人拉黑了，但那个群开了全量响应，于是照样回」。
- **私聊**在**群规则**前：私聊本没有 @ 和群规则的概念，先判能让日志理由更准确。私聊内先
  允许列表再循环保护（前者是「这个人根本不该被服务」，后者是「现在不该」）。
- 群聊内先禁用、再循环保护、再点名：`enabled=false` 是管理员明确的意志；循环保护在点名
  前，因为循环里的消息几乎必然带 @ —— 先判 @ 就永远拦不住。

`decide()` 是纯函数（同步、不抛异常）：每条消息都调它，单测不需要事件循环，回放同一条消
息必然同样结果。唯一例外是 `loop_guard`（有状态的旁路）。`skip_reason` 与 `reason` 分工
不同：前者给程序看（稳定、可枚举、可聚合指标），后者给人看（随时可改措辞）—— 当初只留
一个字段时，代码里到处拿中文字符串比较，改一个错别字就静默改掉了行为。

**语音回复三条降级路径全部落到文字，一条消息都不丢**：插件 `supports_voice == False` →
直接发文字（连 TTS 都不调）；合成失败/超时/空音频 → 发文字；`send_voice` 抛异常 → 发文
字。`enrich` 的契约同样是「永远返回一条消息」：成功是 `[语音] 用户说的话`，失败是
`[语音]（转写失败）`。任何失败都不能让整条消息消失 —— 用户会以为 bot 死了。

**并发模型**：同一 session 串行（两轮交错会让历史乱掉：「我叫什么」「我刚才说了什么」并
发时第二问可能在第一问写入历史前就被处理）；不同 session 并行（锁按 session 分）；全局
用 `Semaphore` 做排队而不是拒绝（背后是一个模型，堆到 200 并发只会一起超时）；锁用引用
计数回收（跑一个月会攒下几万个空 `Lock`）。一条消息处理失败**绝不**把异常抛回插件的事件
循环 —— `emit()` 的调用点通常在插件自己的读循环里，抛出去会把整条连接带崩。

### 4.3 五个平台插件

| 插件 | 传输 | 认证 | 特殊之处 |
|---|---|---|---|
| `qq` | OneBot v11 **反向** WS | `access_token` 必填 | 适配器是 WS **服务端**，NapCat 主动连过来 |
| `telegram` | Bot API 长轮询 / webhook | `bot_token` 必填 | webhook 模式不自动 `setWebhook`，避免猜错域名 |
| `discord` | Gateway WS | `bot_token` 必填 | 必须开 `MESSAGE_CONTENT` 特权 intent |
| `wecom` | 回调 HTTP（收）+ 应用消息（发） | corp_id + secret + AES key | 回调报文 AES-256-CBC 加解密 |
| `ilink` | 长轮询 | 扫码登录 / bot_token | 实验性，仅私聊 |

**为什么 QQ 是「反向」WS。** NapCat 不监听端口，它是**客户端**，主动连到配置里的地址
—— 所以适配器必须是**服务端**。这也意味着 QQ 插件启动前会做一次 bind 预检：端口被占时给
出确定、可读的错误，而不是启动「成功」然后发现消息发不出去。

每个插件的配置在 `plugin.toml` 的 `[config_schema]` 里声明，框架据此校验。`secret =
true` 的项在日志和 `--check-config` 输出里打码 —— 靠「键名里有没有 key」去猜会漏，所以
由插件自己声明。

---

## 五、接口

### 5.1 内部协议（决策部↔执行部，stdio JSON Lines）

**为什么 JSON Lines 而不是 Content-Length**：天然分帧（坏一行只影响那一行，不像
Content-Length 会读歪整个流）、人类可读（`tail` 就能调试）、不需额外分帧库。

**11 种帧，方向显式**：`Hello`/`Ready`（握手 + 版本比对 + 能力自报）、`Task`/`Ack`（下发
/ 接受确认，带 `accepted: bool` + `reason`）、`Stage`（阶段汇报，**核心**，不是可选调试
信息）、`Output`（流式输出，stdout/stderr 分开标）、`Log`/`Error`（平级日志 / 协议错
误）、`Ask`/`Answer`（反问用户，本版本未实现，如实上报 `interactive: false`）、
`Cancel`/`Cancelled`（取消 / 确认）、`Done`（完成，带 `ok`/`summary`/`error`/
`elapsed_ms`）。

`Frame::direction()` 标明每帧该往哪走，收发侧可拿它做断言 —— 发错方向是编程错误，应尽早
暴露。`PROTOCOL_VERSION = 1`，握手时比对，不匹配直接拒绝（`Error { code: 4002 }` 并终止
循环）—— 比跑到一半才发现字段缺失好。

**`max_concurrent` 为什么取最小。** 直觉上「总并发能力」该相加或取最大，但那是错的：

1. **任务表是全局的**（`ProcessTable` 只有一个上限）。决策部看到的 `max_concurrent` 是
   「你最多能同时下发几个任务」，而这个数被最窄的通道卡住。
2. **取最大会撒谎。** local 能跑 16 个、MCP 服务端只能串行 1 个时，报 16 意味着决策部会
   一次发 16 个 MCP 任务，15 个排队或失败 —— 用户看到「下发了却迟迟不动」，而这本该在
   握手时说清。
3. **取最小保守且可解释**：给出的是「无论任务落到哪个后端，这个并发数都不会造成排队」。
   宁可少报，不要多报。

布尔项取「与」（有一个做不到，整体就不能承诺）。空注册表返回默认值（并发 1、不承诺任何
能力）—— 没有后端时「什么都不能承诺」是唯一诚实的答案。`Ready` 帧最终报
`min(注册表汇总值, ProcessTable 上限)`：既尊重运维设的硬顶，也不超过后端真实承受力。
`BackendCapabilities` 默认值刻意保守（不可取消、不可交互、并发 1、不流式），后端想放宽
必须显式写出来 —— 反过来（默认乐观）会让握手帧撒谎。

### 5.2 自定义 HTTP（`/v1/chat`）

```
POST   /v1/chat                {session_id, text, user_id, platform}
                               → {reply, executed, task_id, elapsed_ms, delegations?}
GET    /v1/health              → {ok, version, model, persona, recall_limit,
                                 recall_backend, exec_max_concurrent, team?}
DELETE /v1/session/{session_id} 清该会话历史，返回清掉多少轮
```

`delegations` 是**可选键**：没有委派时整键不出现（不是空数组）。这条约定与
`transcription` 一致 —— 向后兼容靠「键不存在」，不是「键存在但为空」。`/v1/health` 里
`recall_limit` / `recall_backend` / `exec_max_concurrent` 报的是**生效值**不是配置值：
serve 模式下没有 doctor 可跑，而「配置改了没生效」恰恰在这里最难被发现（服务重启了，配置
看着也对，但读的还是默认值）。一个 curl 就能核对。

**并发模型分三层，层次决定锁的粒度：**

```
进程级共享（无锁）    Orchestrator / LlmClient / StdioExecutor / Persona
会话表（std RwLock）  RwLock<HashMap<String, Arc<SessionEntry>>>
会话内（tokio Mutex） SessionEntry.inner: Mutex<Session + EvolveState>
```

**会话表用 `std::sync::RwLock`**：临界区只有 HashMap 操作，没有 `.await`。用 tokio 的读
写锁会让「查表」这种纳秒级操作去排队异步唤醒。**任何情况下不能在这把锁里 await** —— 那
会阻塞整个 runtime 的 worker 线程。**会话内用 `tokio::sync::Mutex`**：一轮对话要 await
LLM 和子进程，必须在 await 期间持有锁；`std::sync::Mutex` 的 guard 不是 `Send`，编译期
就过不去 —— 这是好事，它逼我们把选择写对。**会话表存 `Arc<SessionEntry>`**：淘汰时从表
里移除只是「不再被新请求找到」，正在跑的那一轮仍握着 Arc，不会被中途抽走状态（代价是
「已淘汰但仍在飞行中」的会话多活一会儿 —— 半路清空历史比多占几 KB 危险）。

**容量**：空闲 2 小时淘汰、上限 1000 个、后台每 5 分钟扫一次。为什么 2 小时：群里一次对
话常中间隔很久再续上，太短会让「刚才说到哪了」突然失忆；2 小时足以覆盖一轮完整交互，又
远小于「一天」那种会积累到内存吃紧的量级。为什么既做「访问时顺手清」又做后台定时扫：前
者保证容量不会因一批新会话涌入而突破上限（必须即时生效），后者收走彻底没人访问的空闲会
话（少了它，夜里没人用之后会一直占着内存）。

`/v1/chat` **不做认证**，鉴权应在外层反代做 —— 在服务里塞半吊子的 token 校验只会给人
「已经安全了」的错觉。（OpenAI 兼容层是例外。）

### 5.3 OpenAI 兼容

**为什么要这一层。** `/v1/chat` 是给自家适配器的私有契约，而语音助手之类的**第三方客户
端**只会说 OpenAI 协议。让它们改协议不现实，所以在旁边加一层翻译，而不是改掉原契约 ——
两条路并存，互不影响。

```
GET  /v1/models               对话模型；STT/TTS 模型只在真配了时出现
POST /v1/chat/completions     支持 stream:true（伪流式）与内联音频
POST /v1/audio/transcriptions multipart/form-data
POST /v1/audio/speech         返回音频二进制
```

语音模型为什么有条件列出：客户端会拿列表决定要不要开语音按钮，列一个调不通的模型只会让
它每次都失败一次。

**会话隔离（与 AstrBot 对齐的关键一条）**：id 推导顺序是 `metadata.session_id` →
`body.user` → 空，再统一加 `{key_id}:` 前缀做命名空间。**顶层 `session_id` 字段不参
与**，即使客户端传了也不认 —— 这是 AstrBot 的实际行为，跟随它能让同一批客户端在两边表
现一致。按 key 隔离的理由很实际：不同 key 通常是不同用户/应用，共享历史会串味。

**伪流式（必须说清楚）。** `handle_turn` 是**整体返回**的，内部没有 token 级回调。所以
`stream: true` 是「先拿到完整回复，再按字符切块逐帧发出」，**不是真流式**：首字节延迟等
于完整一轮的耗时，只是后续帧有节奏感（间隔 12 ms），让客户端（尤其会等首字动画的语音助
手）不觉得卡死。真要真流式，得从 LLM 客户端一路把增量透出来，那是另一件事。写清楚这点
的价值：使用者不会因为「看起来在流」而误判首字延迟。

**body 上限分路由挂，不挂全局**：语音端点 25 MB，`/v1/chat/completions` 单独一个更大上
限（内联 base64 音频会让请求体远超 2 MB 默认值），`/v1/models` 保持默认。给一个只回几
行 JSON 的 GET 开 33 MB 没有理由。

**鉴权**三种写法都接受：`Authorization: Bearer sk-xxx`、`Authorization: ApiKey
sk-xxx`、`X-API-Key: sk-xxx`。`[server.api_keys] keys` 为空时不鉴权并打 WARNING。

---

## 六、部署形态

四种跑法，共用同一套装配代码（`assemble::assemble`）：

| 形态 | 命令 | 决策部 | 执行部 | HTTP |
|---|---|---|---|---|
| 单进程 | `jarvis run` | ✓ | ✓（stdio 后台） | ✗ |
| 决策部 + 子进程 | `jarvis chat` / `serve` | ✓ | ✓（spawn） | serve 有 |
| 分开部署 | `jarvis brain` + `jarvis exec` | ✓ | ✓ | 由上层接 |
| 只执行部 | `jarvis exec` | ✗ | ✓ | ✗ |

**`run` 为什么不开 HTTP**：它是「最小可用」形态，用来验证接线。开 HTTP 会让「这个进程该
绑哪个端口」变成必须回答的配置问题，而答案在不同部署里不同 —— 留给 `serve`。**`run` 里
决策部为什么不复用进程内 Runner**：两条通道生命周期不同 —— stdio 服务端一旦读到 EOF 就
收尾退出，而决策部需要长期存活。绑在一起会导致「外部工具关掉 stdin 后决策部也死了」。

**systemd 部署三个容易写错的地方**：`StartLimitBurst` / `StartLimitIntervalSec` 必须写
在 `[Unit]` 不是 `[Service]`（写错位置 systemd 报 `Unknown key ... ignoring` 然后完全
不生效 —— 结果是崩溃时无限重启，日志被刷爆）；配置用绝对路径显式指定，不依赖「cwd 下的
jarvis.toml」（systemd 的 cwd 是 `WorkingDirectory`，写相对路径会变成
`/var/lib/jarvis/jarvis.toml`）；数据目录不用 `/tmp`（那里重启会被清空，记忆会丢）。

**产物**：musl 全静态 9.4 MB、gnu 动态 9.3 MB。为什么 musl：本项目在 Ubuntu 26.04 上编
出的 glibc 产物要求 `GLIBC_2.39`，Ubuntu 20.04 / Debian 11 的 2.31 直接拒跑；musl 把
libc 编进二进制，不查宿主 glibc 版本。

**数据目录解析顺序**：`$XDG_DATA_HOME/jarvis` → `~/.local/share/jarvis`（Linux）；
`%LOCALAPPDATA%\jarvis`（Windows）；兜底当前目录的 `jarvis-data`。为什么不固定
`./jarvis-data`：systemd 的 cwd 常是 `/`，那样会尝试写到根目录。注意两套口径：
`--data-dir` 给 `exec` 子进程传参用，配置文件里的 `memory.db_path` / `persona.db_path`
才是决策部的真实路径，相对路径**相对配置文件所在目录**解析。

---

## 七、设计取舍记录

### 7.1 为什么决策部和执行部分离

**决策**：两个 crate，stdio 上的 JSON Lines，执行部可以拒绝接单。
**为什么**：`objective` 逐字保真是唯一能防住「语义漂移/越权扩写/不可审计」的手段，而它
要求「理解」和「描述动作」分开（见 1.1）。这条边界同时让执行部可替换、可单测、可单独加
固。
**代价**：每任务多几毫秒 IPC；两套错误类型各自维护；调试要看两个进程的日志。

### 7.2 为什么 `objective` 必须逐字保真

见 2.3 一。**代价**：`objective` 可能很长且每帧都要传。省这点带宽换「目标可能被改写」的
风险不划算。

### 7.3 为什么流式是伪流式

**决策**：`stream: true` 是「完整回复按字符切块逐帧发出」，不是 token 级增量。
**为什么**：`handle_turn` 的整体契约是「进一句话，出一句回复」。真流式要求从 LLM 客户端
→ 编排器 → 汇总 → HTTP 全链路透传增量，而中间还夹着「意图判断」和「汇总」两个独立 LLM
调用 —— 在汇总完成前根本不存在「最终回复」这个东西。**决策部的输出本来就不是流式的，伪
流式是诚实模拟了它。** 之所以还做，是因为客户端会在等首字时判定「卡死」，后续帧的节奏感
能消除这个误判。
**代价**：首字节延迟等于完整一轮。必须写清，否则使用者会按真流式预期做产品决策（比如拿
它做实时字幕）。

### 7.4 为什么 `aggregate_capabilities` 的 `max_concurrent` 取最小

见 5.1。**代价**：挂了很多快后端时报出的并发被最慢的拖累，看起来「能力被低估」。刻意
的：少报只是保守，多报是撒谎。

### 7.5 为什么 `preflight` 存在

见 3.2。**代价**：命令被解析两次。多切一次字符串的成本，远低于为「两阶段解析」引入可变
上下文。

### 7.6 为什么 MCP 超时后整个客户端作废

见 3.3。**代价**：一次偶发超时会让接下来的一个任务也失败（重建客户端要重新握手）。但
「数据错位」比「多失败一次」危险得多。

### 7.7 为什么适配器插件不兼容 AstrBot 插件

**决策**：`AdapterPlugin` 与 AstrBot 的 `Star` 基类无关，两边不能互相加载。

| | AstrBot 插件 | Jarvis 适配器插件 |
|---|---|---|
| 职责 | 业务功能（签到、查询、小游戏） | 平台接入（把消息接进来） |
| 接口 | `Star` 基类 | `AdapterPlugin` |
| 运行位置 | AstrBot 进程内 | 适配器进程内 |
| 生命周期 | 随 AstrBot | 随框架 |

**为什么**：两者**层次不同**。把「业务功能」和「平台接入」混一层会让两者都变形：业务插
件开始关心 WS 重连，平台插件开始关心业务状态机。将来若要 AstrBot 那类业务插件，那是**
另一层**（Tool / Skill），不是适配器层。
**代价**：不能直接复用 AstrBot 生态的几百个插件。但可以共存 —— AstrBot 和 Jarvis 各接一
个 NapCat `wsClient`，互不干扰。

### 7.8 为什么会话不持久化

**决策**：`Session` 是进程内状态，没有落库，没有恢复。
**为什么**：要区分两种「记忆」—— **跨会话的长期事实**（用户偏好、服务器地址、项目约
定）归记忆库（SQLite + 向量索引），是持久的；**这次对话的上下文**（刚才说了什么）归
`Session`，是临时的。把会话也持久化会带来一串必须回答的问题：重启后要不要恢复、恢复多
少轮、多实例同时写同一会话怎么办、历史膨胀到几万轮怎么截断。收益只是「重启后还记得刚才
聊到哪」，而记忆库已经保住了真正重要的东西。
**代价**：重启后要重新建立上下文。实测不是问题：记忆召回会把相关长期事实取回来，而「刚
才那句」的信息量通常在下一轮就被吸收了。顺带好处：会话表可以放心用「2h TTL + 1000 上限
+ 定时清扫」这套简单策略。

### 7.9 为什么配置不做热重载

**决策**：改配置要重启。适配器的 `AppConfig` 甚至是 `frozen` dataclass。
**为什么**：热重载要回答一串没有好答案的问题 —— 旧连接的待发消息怎么办、重载期间进来的
消息丢了谁负责、某个插件重载失败时是回滚整份配置还是只跳过它、「新配置生效了一半」怎么
观测。收益是「省一次重启」，而内核重启只要 6 ms、适配器约 2 秒。
**代价**：调参时反复重启。缓解：`doctor` 把「配置值」和「生效值」并列打出来，重启后
「我改了但没生效」一眼能看出来。

### 7.10 为什么记忆召回默认用关键词而不是向量

**决策**：向量检索是**增强能力**不是前提。`try_vector_memory` 的失败全部转成「不可用 +
原因」，然后退回关键词召回。
**为什么**：向量检索有四个前置条件（索引文件存在、嵌入凭据在、`MemoryIndex::open` 成
功、索引里有向量）。任何一条不满足就把整个服务判为「起不来」都是错的 —— 索引是派生数
据，完全可以从 SQLite 重建。检查顺序也是刻意设计的，每步对应一条真实失败原因：索引文件
不存在时**不发网络请求**（省掉一次必然失败的探测）→ 凭据在不在 → `open` 会真调一次
`probe_dim()`，同时验证「端点可达」与「模型名正确」→ 索引里有向量吗（空索引会让检索
**永远返回零条**，比关键词召回更差，必须明确拒绝并提示重建）。
**代价**：默认部署召回质量低于向量检索。但因为「不可用」有明确原因和日志，运维知道该修
什么。

### 7.11 为什么向量内核要有 C 和 Rust 两份实现（且必须逐位一致）

**决策**：默认纯 Rust，`--features c-native` 换 C，两者**逐位一致**。
**为什么**：本机没有 gcc/clang，而 `cargo test -p jarvis-cvec` 必须能在裸工具链上跑通
—— C 是可选加速，不该成为编译前置条件。逐位一致是四个具体对齐：**累加顺序**（都是下标
0 到 len 顺序累加，不做 4 路展开的分组归约，那会改变舍入）；**除法写法**（余弦用
`sqrt(aa) * sqrt(bb)`，归一化用「乘 1/norm」而非逐个除）；**零范数语义**（余弦返 `0.0`，
**绝不返 NaN**）；**top-k 全序**（`f32` 位模式映射成单调 `u32` 键，等价
`f32::total_cmp`，同分按下标升序 —— 否则 NaN 和同分场景两边选出不同元素）。
**代价**：两份实现要同步维护。缓解：`verify-linux.sh` 里的「FMA 反向对照」—— 用
`-march=x86-64-v3` 放开 FMA 后必须看到测试变红，否则说明这个断言根本没生效。
