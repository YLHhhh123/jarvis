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

`PluginFrame` 枚举，六个变体：

```
Hello   →  握手请求（带协议版本）
Ready   →  握手应答（带已加载插件列表）
Chat    →  一次对话请求（带 request_id）
ChatOk  →  成功（带内容 + 用量 + 模型名）
ChatErr →  失败（带错误分类 + 说明）
Bye     →  退出通知
```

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

### 1. 流式没接

现有 `ChatProvider` trait 本身没有流式方法（`chat` / `chat_json_value`
都是「给完整结果」）。所以协议里暂时没有 `ChatChunk`。

等 trait 真加了流式，必须**批量刷出**（每 20 个 token 一帧）。
评估数据：逐 token 一帧会让跨进程开销占到 LLM 延迟的 **27%**，
每 20 个一帧降到 **1.4%**。这是硬前提，不是优化项。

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

## 六、下一步

1. **宿主自动重启**：当前宿主死了就报错，上层要自己重建。应该有个
   supervisor 管它 —— 带退避、带次数上限。
2. **流式 + 批量刷出**：等 trait 加了流式再做，别提前造一个用不上的协议。
3. **把 `total_panics()` / `broken_plugins()` 挂到 `/v1/health`** ——
   这个从 guard 那轮就欠着。
4. **team / audio 装进注册表** —— 装配里目前只有 recall/tools/llm 走了注册表。
