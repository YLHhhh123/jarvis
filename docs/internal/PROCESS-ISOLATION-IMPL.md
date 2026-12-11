# 进程隔离：实现记录

> 前一篇文章 [`PROCESS-ISOLATION-COST.md`](PROCESS-ISOLATION-COST.md) 算清了代价。
> 这篇记录怎么做的、验证到了什么程度、哪里还不完整。

## 一、为什么必须做

崩溃防护做了三层，前两层能拦 `panic`，第三层拦不住 `abort()`：

| 手段 | 能拦 `panic` | 能拦 `abort()` |
|---|---|---|
| `std::panic::catch_unwind` | ✅ | ❌ |
| `tokio::spawn` + `JoinError::is_panic` | ✅ | ❌ |
| 熔断器（连续 3 次） | ✅（止血） | ❌ |
| **独立进程** | ✅ | ✅ |

`abort()` 是进程级终止，不经过 unwinding，任何 in-process 手段都拦不住。
要真防住，插件必须跑在别的进程里 —— 它死了，我们重启它。

## 二、做了什么

三样东西，都在原有架构上加，没有改任何既有 trait：

### 1. 协议层 `crates/jarvis-proto/src/plugin.rs`

`PluginFrame` 枚举，八个变体：

```
Hello     →  握手请求（带协议版本）
Ready     →  握手应答（带已加载插件列表）
Chat      →  一次对话请求（带 request_id；stream 标志决定走哪条收尾）
ChatOk    →  非流式成功（带内容 + 用量 + 模型名）
ChatErr   →  失败（带错误分类 + 说明）
ChatChunk →  流式增量（一批文本，零到多帧）
ChatDone  →  流式收尾（完整正文 + 用量 + saw_finish + frames）
Bye       →  退出通知
```

**流式为什么是三个帧而不是一个**：`ChatChunk` 负责「逐字显示」，
`ChatDone` 负责「最终结果」。两者分开的理由 —— 增量可能被调用方丢弃
（前端不显示打字机效果），但完整正文永远需要；而用量只在最后才知道。

**为什么必须批量刷出**：逐 token 一帧会让跨进程开销占到 LLM 延迟的
**27%**，每 20 个一帧降到 **1.4%**。这是硬前提，不是优化项。

**为什么与执行部的 `Frame` 分开**：执行部协议是「任务生命周期」，
插件协议是「请求-响应」。混在一个枚举里，两边的演化会互相牵制。

**为什么显式带协议版本**：决策部与插件宿主是两个独立部署的二进制，
升级一个而另一个没跟上必然会发生在。没有版本号，症状是「某个字段解析失败」，
排查要翻两边代码。

### 2. 传输层复用 `crates/jarvis-proto/src/transport/`

`FrameTransport` 原本硬绑 `Frame`。加了个泛型参数：

```rust
pub trait FrameTransport<F = Frame>: Send + Sync { ... }
```

默认参数 `F = Frame` 保证所有现有用法（`Arc<dyn FrameTransport>`）
一个字都不用改 —— 实测 `cargo check -p jarvis-proto` 直接过。

新增 `stdio_generic::StdioFrameTransport<F>`：与 `StdioChildTransport`
是**兄弟**而非父子。重复约 60 行管道代码，换来互不影响。

**踩到的坑**：`Command` 用了 `std::process` 但字段是 `tokio::process` 的类型，
三个 `E0308`。改成 tokio 的 `Command` 即可（`Stdio` 仍从 `std` 取）。

### 3. 决策部侧 `crates/jarvis-brain/src/plugin/remote.rs`

`RemoteChatProvider` 实现现有 `ChatProvider`，所以上层**零改动**：

```rust
// 本地
let p: Arc<dyn ChatProvider> = Arc::new(LlmClient::new(...)?);
// 远程 —— Orchestrator 一行不用改
let p: Arc<dyn ChatProvider> = Arc::new(RemoteChatProvider::spawn(...).await?);
```

**请求如何配对**：一个宿主会并发服务多个请求。后台读循环按 `request_id`
把响应分发到各自的 `oneshot`。没有这个分发器，并发时 A 的请求会收到 B 的响应
（分帧传输是单一流，只能有一个读者）。

**崩溃如何察觉**：读循环发现 EOF → 标记 `dead` → 叫醒所有等待者。
关键是 `request()` 开头的 `is_dead()` 检查 —— 没有它，宿主崩溃后每个请求
要白等 120 秒，一轮对话 5 次调用 = 10 分钟，用户会以为服务挂了。

### 4. 宿主侧 `crates/jarvis/src/plugin_host.rs`

新增子命令 `jarvis plugin-host --provider <name>`。

三个 provider：
- `mock` —— 回显，测试用
- `openai` —— 真实客户端，从环境变量读端点与凭据
- `abort` —— **故意自杀**，用来验证隔离

`abort` 这个 provider 看着奇怪，但它是整个方案的证据来源。没有它，
「隔离能拦 abort」就只是文档里的一句断言，没有任何测试在验证。

### 5. 装配接线 `crates/jarvis/src/assemble.rs`

新配置项 `[llm] isolate = false`（默认关闭）。

打开后：起一个 `jarvis plugin-host` 子进程，`chat_provider` 是
`RemoteChatProvider`；`Assembled.llm` 变成 `None`（进程内确实没有 `LlmClient`）。

**为什么默认关闭**：隔离是额外一层。实测代价极小（0.4 ms/轮，0.05%），
但默认该保持最简形态，需要时显式打开。

## 三、验证到了什么程度

### 单元测试（12 条）

协议层 7 条：序列化往返、wire 格式稳定性（防有人改字段名）、
`is_response` 分类、缺省字段容忍。

`RemoteChatProvider` 8 条，其中三条是关键：

- `dead_host_fails_fast` —— 宿主死后**立刻**失败，实测 < 2 秒（断言），
  不是等 120 秒超时
- `version_mismatch_fails_handshake` —— 版本不匹配在握手就报错
- `invalid_json_is_rejected` —— JSON 模式返回垃圾要明确报错

### 集成测试（6 条，真起进程）

`crates/jarvis/tests/plugin_isolation.rs`：

```
test host_abort_is_detected_quickly_and_we_survive ... ok
test normal_host_roundtrip_works ... ok
test concurrent_requests_do_not_cross_wires ... ok
test version_mismatch_is_rejected_by_host ... ok
test host_exits_cleanly_on_stdin_eof ... ok
test abort_provider_is_available ... ok
```

**核心那条的实际输出**：

```
宿主已退出，检测耗时 109.0357ms；测试进程仍然存活 —— 隔离有效
```

109 ms 察觉到 `abort()`，测试进程活着。这就是整个方案要证明的东西。

`concurrent_requests_do_not_cross_wires` 也值得单说：连发 5 个请求，
逐个校验 `request_id` 后缀与内容里的序号一致。没有按 id 分发的话，
这条会炸 —— 而且那种 bug 在低并发下不出现，一上生产就炸，极难复现。

### 全量回归

**1,744 passed / 0 failed**（上一轮 1,706，新增 38）。

## 四、顺手修掉的一个测试隔离问题

跑全量时 `broken_plugins_lists_them` 偶发失败，单独跑却绿。

根因：`reset_panic_count()` 重置的是**进程级**全局计数器，而测试并行跑 ——
一个测试重置，另一个正在累加的断言就失败。这类「单独绿、一起红」
是最难查的一种。

修法：在 `guard.rs` 的 tests 模块加一把 `GLOBAL_STATE_LOCK`
（`tokio::sync::Mutex`，因为要跨 await；sync 测试用 `blocking_lock()`），
碰全局状态的 8 个测试全部串行化。

顺带发现 `broken_plugins_lists_them` 里的 `reset_panic_count()`
其实**多余** —— 它验的是「熔断后能列出来」，与 panic 总数无关。
去掉后并行也稳。

## 五、还不完整的地方（诚实清单）

### 1. 流式已接（原缺口，已补）

`ChatProvider::chat_stream` 加进来之后，协议补了 `ChatChunk` + `ChatDone`，
`RemoteChatProvider` 实现了真正的流式透传（不是降级成「拿全文再一次性给」）。

实现上有两个细节值得记：

**`oneshot` 必须换成 `mpsc`**。非流式请求只回一帧，`oneshot` 够用；
但流式要回多帧，`oneshot` 收完第一帧就关通道，后面的增量全丢。

**读循环不能「发完就删登记」**。判据必须是帧类型（`ChatOk` / `ChatErr` /
`ChatDone` 才是最后一帧），不是「发过了没」—— 后者在有多个 chunk 时
会让第二个 chunk 变成「无人认领」。

**中断时保留已收到的内容**。宿主崩溃时读循环会合成 `ChatErr(host_dead)`；
流被掐断时通道直接关闭。两种情况下已吐出去的字都是真实输出，丢掉会让
用户看到一半而调用方拿到空回复。所以这两种都返回部分内容 + `saw_finish=false`，
只有「一帧都没收到」才报错。

**双向兼容**：协议版本升到 2。老宿主不认识 `stream` 字段（有
`#[serde(default)]`），会照旧回 `ChatOk`，`RemoteChatProvider` 认这种收尾，
只是没有逐字效果。老决策部发 `Chat` 不带 `stream`，新宿主按非流式处理。
升级顺序不可控，这个兼容是刻意的。

### 2. 只隔离了主对话

`[llm] isolate = true` 只影响主对话那一条路。以下仍用进程内客户端：

- **团队委派**（`Supervisor::wire_with_plugins` 要具体的 `LlmClient`）
- **人格反思器**（同上）

装配里用 `placeholder` 客户端兜着。这是已知的不完整 —— 诚实记在这里，
而不是假装 team 也被隔离了。

### 3. 隔离模式下 `[llm]` 热字段失效

`apply_llm_hot` 需要活的 `LlmClient` 才能 `update_settings`。
隔离模式下 `Assembled.llm` 是 `None`，那几个 hot 字段会归到 `needs_restart`。

这是隔离的固有代价：要换端点得重启宿主进程。

### 4. 评估没覆盖的部分（沿用上一篇）

- 多插件并发（本文的集成测试覆盖了单宿主 5 并发，没覆盖多宿主）
- 跨调用状态（会话缓存、连接池）—— 这些可能比 IPC 代价本身更难处理
- 宿主重启策略（当前是「死了就报错」，没有自动重启）

## 六、已补上的两件事

### 1. `/v1/health` 报出插件层状态

崩溃防护做了三层，但此前**没有任何出口能看见它们的实际状态**。三个盲区：

- 插件崩了 10 次，日志里有，但 `curl` 一下什么都看不到
- 某个插件已熔断（后续调用全被拒绝），从外部看只是「变慢了」
- 进程隔离开没开，只能去翻配置文件

现在 `GET /v1/health` 多一个 `plugins` 块：

```json
{"panics_total":0,"broken":[],"isolated":true,
 "host_id":"llm-1","host_dead":false,"restarts":1,"given_up":false}
```

两种形态都实测过（真起 serve + curl）。

**设计上最要紧的一点**：`host_dead` / `restarts` / `given_up` 都是
`Arc<Atomic*>` 而不是值。装配期读一次存成快照，宿主崩了之后健康检查
还报「活着」—— 那比不报更糟，因为它让人以为一切正常。
`RemoteChatProvider::death_flag()` 与 `SupervisedChatProvider::restarts_flag()`
交出的都是**内部同一个** Arc。

`panics_total` / `broken` 每次读都现查全局（不缓存）—— 缓存会让
「刚刚崩的那一次」看不见。

### 2. 宿主自动重启

`RemoteChatProvider` 只管**一次**宿主生命：起进程、握手、发现死了就报错。
它诚实地反映「这一次宿主没了」，但不会自己再起一个。结果是任何原因
导致的退出（`abort()`、OOM、被 OOM killer 干掉、手滑 `kill`）都会让
对话功能永久失效，直到重启整个服务。

新增 `SupervisedChatProvider`（`plugin/supervised.rs`）补上这一段。

**为什么分两层而不是把重启塞进 `RemoteChatProvider`**：
后者的语义是「我连着一个宿主」。让它同时管重启，状态就变成
「可能连着，也可能在等重启」，每个方法都要处理中间态，代码会乱。
分层之后内层只管「连着的这个还活着吗」，外层只管「该不该再起一个」。

**重启策略**：指数退避 1s → 2s → 4s → 8s（封顶），连续失败 5 次放弃。

为什么不是无限重启：一个启动就崩的宿主（配置写错了）无限重启只会刷日志、
占 CPU，问题不会自己好。5 次足够区分「偶发崩溃」与「根本起不来」。

**判据是「连续」不是「累计」**：成功一次就归零。一个每天偶发崩一次、
但重启后都能干活的宿主是健康的，累计计数会让它第 5 天被误判为
「起不来」而永久放弃。

**实测证据**（真杀进程）：

```
WARN 插件宿主已死，准备重启 attempt=1 max=5 wait_ms=1000
INFO 插件宿主已重启 host="llm-1" total_restarts=1
```

`/v1/health` 的 `restarts` 同步从 0 变 1。

**已放弃时快失败**：`given_up` 置位后每次调用直接报错，不再等退避、
不再尝试起进程。否则「放弃」等于没放弃 —— 每次调用仍要等最长 8 秒，
用户体验与崩溃没区别。这条有测试守着（断言 < 100ms）。

## 七、顺手修的第二个并行竞争

全量跑时 `brain_stdin_e2e` 偶发 2 条失败（`handshake_then_one_chat_round`
断言「应恰好调一次 LLM」），单独跑全绿，6 次里挂 1 次。

根因：`TempDir::new` 只用 `SystemTime::now().as_nanos()` 做唯一化。
Windows 时钟分辨率约 100ns 级，并行测试在同一时间片里调用会拿到
**完全相同的纳秒值** → 撞同一个目录 → 后写的 `jarvis.toml` 覆盖前者 →
第一个测试的子进程连到了第二个测试的 mock LLM 端口 → `hits()` 计数乱。

修法：加进程内 `AtomicU64` 计数器，时间戳继续负责跨进程唯一。

这是本会话第二个「单独绿、一起红」的测试隔离问题（第一个是 `guard.rs`
的 `GLOBAL_STATE_LOCK`）。两次的共同点：**测试共享了进程级或文件系统级的
隐式状态，而唯一化手段的分辨率不够**。

## 八、下一步

1. **`host_dead` 不够精确**：`SupervisedChatProvider` 每次重启会换新的
   内部 `RemoteChatProvider`，所以它的死活标记是「会跟着换的」句柄，
   那不是 `Arc<AtomicBool>` 能表达的。目前 `host_dead` 反映的是装配期
   那个宿主。更可靠的信号是 `restarts`（会涨）。这一点写在代码注释里。
2. **`audio` 的合成路径没进注册表** —— 目前只接了识别（`SttRouter`）。
   TTS 仍走 `openai_compat` 里那条路，不进插件体系。

## 九、team / audio 也进注册表了

此前装配里只有 recall / tools / llm 走注册表，**team 与 audio 是绕开的**：
`[team]` 直接构造 `Supervisor` 塞进 `Deps.team`，`[audio.stt]` 直接构造
`SttRouter` 挂给 orch。后果是 `jarvis doctor` 与 `/v1/plugins` 里看不到它们，
运维问「团队开了没、语音配了没」只能翻配置。

### audio：让路由本身实现 `AudioBackend`

注册表的 `PluginInstance::Audio` 装的是**单个** `Arc<dyn AudioBackend>`，
而真实部署的语音能力是一个**路由**（多后端按优先级降级）。两种做法：

1. 让注册表能装多个 Audio 实例，装配方自己挑 —— 等于把降级逻辑搬到装配方，
   而装配方不该知道「谁先谁后」这种运行期策略。
2. 让路由自身满足 `AudioBackend` —— 从注册表视角看它就是「一个能转写的后端」，
   降级是它的内部事务。

选 2。约 20 行实现，换来「语音也是一个插件」，与 recall / tools / llm 形态一致。
另加 `install_audio_backend`（直接收 `AudioBackend`）—— 原有的
`install_stt_backend` 收的是 `SttBackend` 并包一层 `SttAsAudio`，
那会把路由拆成单后端、丢掉降级。

### team：`AgentRegistry` 是 `Arc` 内部，clone 不深拷贝

`AgentRegistry` 内部是 `Arc<RwLock<Vec<AgentSpec>>>`，所以 `clone()` 只加
引用计数 —— 注册表里那份与 `Supervisor` 手里那份是**同一个**对象，
运行期增删智能体两边都看得见。有测试守着这条（往装配方那份加一个，
注册表那份必须看到）。

### 踩到一个静默降级的坑

最初用 `first_of(Audio)` 取回刚装进去的 `stt-router`。但 `first_of`
按 id **字典序**取第一个，而配置里同时有 `audio-openai`（`load_all`
加载的单后端）—— `audio-openai` < `stt-router`，于是取到的是单后端。

**后果是静默降级**：日志显示「语音已接入」，实际行为从「多后端
按优先级降级」退化成「单后端硬扛」。不报错、不告警，只在第一个
后端挂掉时才暴露。

改成按 id 精确取（`get("stt-router")` / `get("team-default")`）。
并加测试 `first_of_picks_by_lexical_order_not_by_intent` 把这个陷阱
钉死 —— 那条测试**故意**断言 `first_of` 取到错的那个，就是为了让
将来想「用 first_of 简化一下」的人看到证据。

实测：

```
INFO 语音转文字已接入大脑（经插件注册表） plugin="stt-router"
INFO [team] 多智能体团队已装配 agents=3 max_delegations=3
INFO 团队已登记进插件注册表 agents=3 max_delegations=3
```

`plugin="stt-router"` 这个值就是证据：取到的是路由本体，不是单后端。
