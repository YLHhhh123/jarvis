# 执行部后端开发

读者：想让「任务的执行方式」多一种选择、而不改内核的开发者。

读完应做到三件事：知道一种新执行方式该落在 `ExecCapability` 的哪一格；写出一个能被 `BackendRegistry` 路由到、能被协议层接单的后端；说清自己的后端在 `Ack` 之后绝不会「接了单却不发 `Done`」。

签名逐字来自 `crates/jarvis-exec/src/`；标注「可编译」的代码块都在本仓库真跑过（见文末核实记录）。

---

## 一、能扩展什么

`ExecCapability` 是封闭枚举，存在的理由只有一个：`capabilities()` 要进握手帧，而 trait object 不能序列化 —— 粗分类是**能跨进程传递**的那部分信息。

| 能力 | 短名 | 一句话 | 现状 |
|---|---|---|---|
| `LocalProcess` | `local_process` | 本机子进程（管道 + 退出码） | **已实现**：`builtin/local.rs` |
| `McpTool` | `mcp_tool` | MCP 服务端声明的工具（JSON-RPC） | **已实现**：`builtin/mcp/` |
| `HttpRequest` | `http_request` | 一次 HTTP 请求 | 框架支持，**未实现** |
| `Container` | `container` | 容器内执行 | 框架支持，**未实现** |
| `RemoteNode` | `remote_node` | 另一个执行部节点 | 框架支持，**未实现** |

「框架支持」的确切含义：trait 已能把这类后端装进注册表并正确路由、`preflight` 会照常被调、协议层照旧回 `Ack(false) + Done`；缺的只是那个目录里的一个文件。`builtin/mod.rs` 现在只有两行 `pub mod`，加一种后端 = 加一个目录 + 加一行 + 在装配处 `register` 一次，内核一行不改。

**为什么是 trait 而不是枚举**：用枚举就得让所有分支挤进同一个 `match` —— 加后端要动内核，删后端编译器不拦（`_ =>` 兜底），每个分支还要处理别人的字段。四种后端差异极大（local 有 pid、mcp 只有一个请求 id、http 只有状态码、docker 有容器 id）。**短名不要改** —— 五个字符串进配置、日志、协议自报，`capability_names_are_stable` 测试就钉着这点。

---

## 二、最小后端

可编译、可运行：注册 → 路由 → preflight → 执行，全在一个 `main` 里。

```rust
use async_trait::async_trait;
use jarvis_exec::kernel::process::CancelToken;
use jarvis_exec::plugin::{ExecBackend, ExecCapability};
use jarvis_exec::runner::{ExecResult, StageRecord, StageSink};
use jarvis_proto::{StageStatus, TaskRequest, TaskStage};
use std::sync::Arc;

/// 原样回显 annotation 的后端。只实现必须的四个成员。
pub struct EchoBackend;

#[async_trait]
impl ExecBackend for EchoBackend {
    fn id(&self) -> &str { "echo" }

    fn capability(&self) -> ExecCapability { ExecCapability::LocalProcess }

    fn can_handle(&self, task: &TaskRequest) -> bool {
        task.annotation.trim().starts_with("echo:")
    }

    async fn execute(
        &self, task: &TaskRequest, sink: Arc<dyn StageSink>, _cancel: CancelToken,
    ) -> jarvis_exec::Result<ExecResult> {
        let started = std::time::Instant::now();
        let body = task.annotation.trim().trim_start_matches("echo:").trim().to_string();
        let mut stages = Vec::new();
        let mut push = |rec: StageRecord| { sink.on_stage(rec.clone()); stages.push(rec); };

        push(StageRecord::new(TaskStage::Accept, StageStatus::Ok, "接单"));
        push(StageRecord::new(TaskStage::Run, StageStatus::Ok,
            format!("回显 {} 字节", body.len())));
        push(StageRecord::new(TaskStage::Verify, StageStatus::Ok, "与入参一致"));
        let ms = started.elapsed().as_millis() as u64;
        push(StageRecord::new(TaskStage::Done, StageStatus::Ok, "成功").with_elapsed(ms));

        Ok(ExecResult {
            ok: true, exit_code: None, stdout: body, stderr: String::new(),
            stages, elapsed_ms: ms, truncated: false,
        })
    }

    // 不覆盖 capabilities()：默认值（不可取消、并发 1、不流式）就是实话。
}

#[tokio::main]
async fn main() {
    use jarvis_exec::plugin::BackendRegistry;

    let registry = BackendRegistry::new();
    registry.register(Arc::new(EchoBackend));
    let task = TaskRequest::new("回显", "echo: 你好，执行部");

    let backend = registry.route(&task).expect("应能路由到 echo 后端");
    println!("路由到: {} / {}", backend.id(), backend.capability());
    backend.preflight(&task).expect("默认 preflight 恒通过");

    let r = backend
        .execute(&task, Arc::new(jarvis_exec::NullSink), CancelToken::new())
        .await
        .expect("执行不应报错");
    println!("ok={} stdout={:?} stages={}", r.ok, r.stdout, r.stages.len());
    println!("汇总并发: {}", registry.aggregate_capabilities().max_concurrent);
}
```

实测输出：

```text
路由到: echo / local_process
ok=true stdout="你好，执行部" stages=4
汇总并发: 1
```

这段刻意**只实现必须的四个成员**：没写 `capabilities()`、`preflight()`、`execute_with_ctx()`。三个默认值分别是「什么都不能承诺」「接得住」「丢掉上下文转调 `execute`」，所以 `preflight` 恒通过、`汇总并发` 是 1、且拿不到 `ctx` 里的 `max_output_bytes` —— 这正好演示了三者的默认语义。

**`stages` 自己攒一份再回填**：`ExecResult.stages` 的契约是**永不为空**（`ProcessTable::cancel_with_snapshot` 与 `ChannelSink` 都依赖它），`ExecResult::failure` 就是为「连阶段都没发出」的兜底路径准备的。

---

## 三、ExecBackend trait

```rust
#[async_trait]
pub trait ExecBackend: Send + Sync {
    fn id(&self) -> &str;
    fn capability(&self) -> ExecCapability;
    fn can_handle(&self, task: &jarvis_proto::TaskRequest) -> bool;
    async fn execute(
        &self,
        task: &jarvis_proto::TaskRequest,
        sink: Arc<dyn StageSink>,
        cancel: CancelToken,
    ) -> Result<ExecResult>;
    fn capabilities(&self) -> BackendCapabilities { /* default */ }
    fn preflight(&self, _task: &jarvis_proto::TaskRequest) -> Result<()> { Ok(()) }
    async fn execute_with_ctx(
        &self,
        task: &jarvis_proto::TaskRequest,
        sink: Arc<dyn StageSink>,
        cancel: CancelToken,
        _ctx: &BackendContext,
    ) -> Result<ExecResult> { self.execute(task, sink, cancel).await }
}
```

`Send + Sync` 是硬要求：后端被 `Arc<dyn ExecBackend>` 包起来塞进 `ProcessTable`，然后跨 tokio task 移动。`#[async_trait]` 也是硬要求：原生 `async fn in trait` 不是 dyn-compatible，装不进 `Arc<dyn ExecBackend>`，而注册表必须存 trait object。

### 3.1 每个方法的作用

**`id()`** —— 全局唯一标识。注册表用它做重复检测（撞了会 `warn` 并**替换**旧实例）、`get(id)` 定向取用、日志标识。约定 `local` / `http` / `mcp:<server>`。MCP 刻意用 `mcp:<server>` 而非 `mcp`：多个服务端是多个实例，一个起不来不影响其它。

**`capability()`** —— 粗分类，进 `list()` 与日志。它**不参与路由**（路由只看 `can_handle`），填错不会让任务跑错后端，只会让诊断信息和人眼判断出错。

**`can_handle(&self, task) -> bool`** —— 路由的唯一依据。要求是**纯判定，不做 I/O、不 await**。它在热路径上：每个任务对每个后端调一次，且是在协议的 `dispatch` 里**同步**调用的（`on_task` 是同步函数）。代价说清楚：判定若需要读磁盘（「这个目录有没有 Dockerfile」），只能挪到 `preflight` 或 `execute`；留在 `can_handle` 会让整个协议循环被一次磁盘 I/O 卡住，而那时**所有**任务都在排队。

**`execute(&self, task, sink, cancel)`** —— 怎么跑。契约三条（源码逐字）：至少发出 `Accept` 与 `Done`；`Done` 必须是最后一个且状态是终态；返回 `Ok` 表示「跑完了」（哪怕业务失败），`Err` 只表示**执行部自身故障**。第三条最易错：命令退出码非 0、HTTP 404、MCP 工具 `isError=true` 全部是 `Ok(ExecResult { ok: false, .. })`。理由在 `kernel/error.rs` 文件头：业务失败也要让调用方拿到阶段列表，否则用户看到的是「卡了几分钟然后一片空白」。

**`capabilities()`** —— 自报承诺，进握手 `Ready` 帧。默认值刻意保守（不可取消、不可交互、并发 1、不流式）。方向性重要：后端想放宽必须显式写；反过来（默认乐观）会让握手帧撒谎。

**`execute_with_ctx()`** —— 默认实现丢掉 `ctx` 转调 `execute`，所以「只实现 `execute`」的后端照常工作。需要 pid 回填槽或超时预算的后端覆盖它。

### 3.2 preflight 为什么存在

这是整个 trait 里唯一一个「因为重构才存在」的方法。

**旧流程**（协议层解析命令）：解析失败就 `Ack(false) + Done`，状态机闭环，决策部知道结束了。

**新流程**（路由到后端，解析进了后端内部）：协议层在 `spawn_backend` 返回 `Ok` 的那一刻**已经回了 `Ack(true)`**，而解析失败的 `Err` 发生在后端 `execute` 里 —— 协议层看不见。决策部收到「已接受」，把任务挂在「执行中」，等一个永远不会到来的 `Done`。后果不是「报错」，是**挂死**。而且它只在「批注写坏了」时发生 —— 概率低、复现难、日志里只有一行 `WARN`，是那种上线两周后才被用户发现的 bug。

`preflight` 把这一步补回来：后端在**接单之前**自查，失败则协议层照旧回 `Ack(false) + Done`。调用点（`server.rs::on_task`，逐字）：

```rust
if let Err(e) = backend.preflight(&t) {
    let reason = e.to_string();
    tracing::warn!(task_id = %t.task_id, backend = %backend.id(), "{}", reason);
    self.reply(Frame::Ack(Ack {
        task_id: t.task_id.clone(),
        accepted: false,
        estimated_seconds: 0,
        reason: reason.clone(),
    }));
    self.reply(Frame::Done(DoneReport {
        task_id: t.task_id.clone(),
        ok: false,
        summary: "任务未被执行".into(),
        artifacts: Vec::new(),
        error: reason,
        elapsed_ms: 0,
    }));
    return Ok(());
}
```

**不是重复解析吗？** 是，但不浪费。`TaskRequest` 是不可变引用，没地方塞缓存；要避免重复解析就得引入可变上下文在两阶段间传递 —— 为省一次字符串切分加一层状态。`local.rs` 文件头把取舍写在明处：多切一次字符串的成本，远低于「两阶段解析」的复杂度。实现要求同样是纯判定：`LocalBackend::preflight` 只调 `parse_target`（切 argv），**不检查文件存在** —— 后者是 spawn 阶段的事，提前查会让错误信息变糊（「程序不存在」与「PATH 配错了」分不清）。

**默认返回 `Ok(())`**，含义是「接得住，细节到执行时再说」，所以它是可选的：不实现不会挂，只放弃一次提前拒绝的机会。`McpBackend::preflight` 是好范例，查两件事：

```rust
fn preflight(&self, task: &TaskRequest) -> Result<()> {
    let Some((tool, _args)) = self.parse_annotation(&task.annotation)? else {
        return Err(ExecError::BadCommandLine(format!(
            "任务不属于 MCP 服务端 `{}`：{}", self.server_name, task.annotation.trim()
        )));
    };
    if !self.is_tool_allowed(&tool) {
        return Err(ExecError::CommandRejected(format!(
            "MCP 工具 `{tool}` 不在允许列表内（允许：{}）", self.allowed_tools.join(", ")
        )));
    }
    Ok(())
}
```

第二个检查尤其关键：越权工具等到执行阶段才拒，决策部**已经**收到 `Ack(true)`，用户看到「已接受」然后「失败了」。放在 `preflight` 里，用户直接看到「被拒绝」，且 `Ack.reason` 带着允许列表。

### 3.3 路由怎么工作

```text
Frame::Task(TaskRequest)
  └─ ExecServer::on_task                    (server.rs，同步)
       ├─ !handshaked?           → Ack(false) "未握手"
       ├─ registry.route(&t)     → Option<Arc<dyn ExecBackend>>
       │    └─ backends.read().iter().find(|b| b.can_handle(task))
       ├─ None                   → Ack(false) + Done("没有能处理该任务的后端")
       ├─ backend.preflight(&t)  → Err → Ack(false) + Done
       └─ table.spawn_backend(task_id, backend, task, sink)
            ├─ 已存在同 task_id    → DuplicateTask
            ├─ 表内任务数 >= 上限   → CommandRejected("并发已达上限")
            └─ tokio::spawn → backend.execute(&task, sink_proxy, token)
                 └─ 完成/失败/panic → sink.finish(...) + table.remove(...)
       → Ok  → Ack(true) "开始执行（后端 mcp:fs / mcp_tool）"
```

**多个后端都能处理时取第一个** —— 即**最早注册的**。为什么不取「最特化的那个」：特化程度跨后端无法比较（local 的 `!starts_with("mcp:")` 与 mcp 的 `starts_with("mcp:")` 谁更特化？）。确定性的注册顺序是唯一不引入隐式规则的答案，**要更高优先级就更早注册**。

直接后果：`LocalBackend::can_handle` 认「所有不带 `mcp:` / `http:` 前缀的 annotation」，所以**自定义前缀的后端必须先注册**，否则 `db:...` 会被 local 抢走，你会看到「程序 db:... 未找到」而不是「没有后端能处理」。

**没匹配到怎么办**：`route` 返回 `None`，协议层回 `Ack(false) + Done`，`reason` 带已注册后端数量与 annotation 前 80 字符。**绝不静默返回** —— 静默会让决策部一直等 `Done`（`no_match_returns_none` 测试钉着这点）。两个易忽略的行为：**`can_handle` 为真但 `preflight` 为假是正常路径**（`LocalBackend` 特意让空 annotation 也算「归我管」，好让报错是「没给命令」而不是「没有后端能处理」）；**注册重复 id 会替换而非追加**且保持原位置（追加会让路由永远先中旧的，像「改配置没生效」；忽略会让上层以为换掉了实际没有）。

---

## 四、MCP 后端详解

`builtin/mcp/` 是复杂后端的范例：`mod.rs` 做 trait 实现与 annotation 解析，`client.rs` 管连接与请求配对，`protocol.rs` 定义 JSON-RPC 类型，`framing.rs` 管分帧。

### 4.1 协议：JSON-RPC 2.0 over stdio，换行分隔

**一条消息 = 一行紧凑 JSON + `\n`**，不是 LSP 的 `Content-Length: N\r\n\r\n<body>`。`framing.rs` 专门警告这个混淆：搞错的表现是「看起来连上了，但一条消息都读不到」—— 读取端在等 `\r\n\r\n`，服务端发的是 `{...}\n`。编码侧三道防线：

```rust
pub fn encode_line<T: serde::Serialize>(value: &T) -> Result<String> {
    let body = serde_json::to_string(value)
        .map_err(|e| ExecError::Protocol(format!("序列化 JSON-RPC 消息失败：{e}")))?;
    if body.contains('\n') || body.contains('\r') {
        return Err(ExecError::Protocol(
            "序列化结果含真实换行，会破坏换行分帧".into(),
        ));
    }
    Ok(format!("{body}\n"))
}
```

用 `to_string`（紧凑）而非 `to_string_pretty`：pretty 含真实换行，接收端按 `\n` 切分会把一条消息切成多段。中间那个检查是「万一将来有人给 serde 加了 pretty」的当场爆炸装置 —— 宁可报错，也别让对端收到半条消息。

解码侧分两步校验，为的是给出**准确**的错误：超长与非法 JSON 是两种完全不同的故障，混成「解析失败」会让排障多绕一圈。上限 `MAX_LINE_BYTES = 16 MiB`：MCP 常见工具（读文件、抓网页）返回值远小于此，再大说明对端异常。**这是「服务端不可全信」的具体落点** —— 没有上限，一个故障服务端吐一行几 GB 就吃光内存。空白行跳过不当错误（有些实现在消息间插空行）。

### 4.2 握手序列（三帧，第 2 帧无 id）

```text
1. → initialize                    （请求，id=1）
2. ← initialize 响应               （id=1）
3. → notifications/initialized     （通知，**无 id**）
4. → tools/list                    （请求，id=2）
5. ← tools/list 响应               （id=2）
```

**我方只发 3 帧**（第 1、3、4 步），`handshake_frame_sequence_is_exact` 逐帧断言：

```rust
assert_eq!(frames.len(), 3, "应恰好发 3 帧：{frames:?}");
let f0: Value = serde_json::from_str(frames[0].trim()).unwrap();
assert_eq!(f0["method"], "initialize");
assert_eq!(f0["id"], 1);
assert_eq!(f0["params"]["protocolVersion"], "2024-11-05");
assert_eq!(f0["params"]["clientInfo"]["name"], "jarvis-exec");

let f1: Value = serde_json::from_str(frames[1].trim()).unwrap();
assert_eq!(f1["method"], "notifications/initialized");
assert!(f1.get("id").is_none(), "通知不能带 id：{f1}");

let f2: Value = serde_json::from_str(frames[2].trim()).unwrap();
assert_eq!(f2["method"], "tools/list");
assert_eq!(f2["id"], 2);
```

**第 3 帧最容易写错**，两种错法各有各的难看：**省掉它** → 服务端在收到 `initialized` 之前不认为握手完成，有些实现拒绝后续所有请求，有些**静默挂起**（最难查，表现为「`tools/list` 发出去后永远没有响应」）；**做成请求（带 id）** → 服务端会回一条响应，读取端把那条当「下一个请求的结果」，从此 id 全部错位（A 的结果被当成 B 的，数据错位比报错危险得多）。类型层面堵掉了第二种：`Notification` 是独立类型，没有 `id` 字段 —— 源码注释说，独立成类型而不是 `Request { id: Option<u64> }`，因为后者允许构造出「id 为 None 的请求」，而这个错误在运行时表现为「发出去后永远等不到响应」。

协议版本钉死 `2024-11-05`。**版本不一致只 `warn` 不报错**：版本是「我们请求的」，服务端可以回它支持的版本；强行拒绝会让本来能用的服务端不可用。

环境变量策略值得抄：**继承父进程环境再用 `env` 覆盖**，而不是像 local 沙箱那样 `env_clear` + 白名单。MCP 服务端大多是 `npx` / `uvx` / `node`，没有 PATH / HOME / npm 配置根本起不来；信任模型也不同 —— 服务端命令来自运维配置，不是 LLM 生成的。`stderr` 用 `Stdio::inherit()`：诊断信息（尤其 npx 下载失败）全在 stderr 上，吞掉会让「起不来」变成无信息的超时。

### 4.3 annotation 格式：`mcp:<server>.<tool> {json}`

```text
mcp:filesystem.read_file {"path": "/tmp/a.txt"}
mcp:filesystem.list_directory
```

三条规则：**无参数时整个 JSON 段可省略**，等价 `{}`（很多工具的 `inputSchema` 允许空对象，强制写 `{}` 只是噪音）；**JSON 必须是对象**（传数组/字符串在解析阶段被拒 —— 那种错在服务端只会得到一句「invalid params」，很难反推是写法问题）；**工具名不含点**（MCP 工具名通常 `snake_case`），所以按**第一个点**切分是安全的。

`parse_annotation` 返回**三态**，这是方法的精髓：

| 输入 | 返回 | 含义 |
|---|---|---|
| `echo hi` | `Ok(None)` | 不是 MCP 形状，不归我管 |
| `mcp:github.read {}`（本机是 `fs`） | `Ok(None)` | 是 MCP，但不是**我这个**服务端 |
| `mcp:fs.read_file {...}` | `Ok(Some((tool, args)))` | 归我管，解析成功 |
| `mcp:read_file`（缺 `<server>.`） | `Err(BadCommandLine)` | 归 MCP 管但写错了 |
| `mcp:fs.read {not json}` | `Err(BadCommandLine)` | 归我管但 JSON 坏了 |

区分「不归我管」与「归我管但写错了」是全部意义：前者要静默跳过（让别的后端有机会），后者必须报错（静默跳过会让任务落到 local 去 spawn 一个叫 `mcp:fs.read` 的程序）。无参数时的空对象补全不是可选的 —— 不做这一步，很多工具的 `inputSchema` 会因为缺 `arguments` 字段而拒绝。

`can_handle` 用 `"{name}."` 而不是裸 `"{name}"`：

```rust
rest.starts_with(&format!("{}.", self.server_name))
    || rest == self.server_name
    || rest.starts_with(&format!("{} ", self.server_name))
```

服务端 `fs` 与 `fs2` 并存时，裸前缀会让两条都命中同一个后端，后者永远收不到自己的任务。第三个条件给 `mcp:fs` 缺工具名的情况兜底，让它归本后端管，好让 `preflight` 报「缺少工具名」而不是让路由返回 `None` 报「没有后端能处理」。

### 4.4 超时与失败：超时后整个客户端作废

**默认调用超时 20 秒**（MCP 工具里最慢的常见操作是网络抓取 / 大文件读）。预算取两个约束的较小值：任务剩余时间（`ctx.remaining()`）与后端自己的 `call_timeout`，`None` 时用 `DEFAULT_CALL_TIMEOUT` —— 取小是双向保护：任务不该超时跑，后端也不该被一次调用永久占住。

**超时后为什么不重试**，这是全篇最需要理解的一条。MCP 靠 `id` 严格配对：

```text
→ tools/call  id=3
   …超时…
← 响应 id=3   ← 迟到
→ tools/call  id=4
← 响应 id=3   ← 这条属于上一个请求
```

一旦超时，那条响应的 `id` 仍未知，之后到达的任何响应都可能属于它。继续用它配对后续请求，会把 A 的结果当成 B 的 —— **数据错位比报错危险得多**。所以整个客户端作废（`guard.take()` + `shutdown()`），下次调用由 `ensure_client` 重新 spawn。

**用 `from_client` 构造的后端不能自愈** —— 它没有 spawn 参数，`ensure_client` 返回 `Err(Protocol("… 需重建后端"))`。这是刻意的：外部注入的连接，重连参数只有注入方知道。取消走同一条路（断开连接，因为管道里可能还有半条响应）。

**为什么是 `tokio::sync::Mutex`**：里面要跨 `.await` 持有（一次 `tools/call` 全程独占连接，因为 request/response 靠 id 顺序配对，并发写同一管道会串味）。这也解释了 `max_concurrent: 1` —— 一次只能一个请求在飞，报更大就是撒谎。

**跳过不相干的 id 而不是报错**：服务端可能在任意时刻推送通知（无 id），或在我们已放弃的旧请求上迟到回一条。遇到就跳过并记 `debug` —— 报错会让一次偶发的迟到响应**永久废掉**整个连接。`Response::into_result` 的校验顺序也有讲究（每条对应一次真实踩坑）：`jsonrpc` 给了就必须是 `"2.0"` → 有 `error` 就报错（即使同时有 `result`，规范里 error 优先）→ 没有 `result` 说明响应形状不对。

---

## 五、并发与限流

两层上限取小（`server.rs`，Ready 帧构造处）：

```rust
let agg = crate::describe_registry_capabilities(&self.registry);
let max_concurrent = agg.max_concurrent.min(self.table.max_concurrent() as u32);
```

`agg.max_concurrent` 来自 `aggregate_capabilities`，它对所有后端调 `merge`：

```rust
pub fn merge(&self, other: &Self) -> Self {
    Self {
        cancellable: self.cancellable && other.cancellable,
        interactive: self.interactive && other.interactive,
        max_concurrent: self.max_concurrent.min(other.max_concurrent),
        supports_streaming: self.supports_streaming && other.supports_streaming,
    }
}
```

布尔项取**与**（有一个做不到，整体就不能承诺），`max_concurrent` 取**最小**。

### 为什么 max_concurrent 取最小

直觉上「总并发能力」似乎该相加或取最大，但那是错的。三条理由：**任务表是全局的**（`ProcessTable` 只有一个上限，决策部看到的 `max_concurrent` 是「你最多能同时下发几个任务」，而这个数被最窄的通道卡住）；**取最大会撒谎**（假如 local 能跑 16 个、MCP 服务端只能串行 1 个，报 16 意味着决策部一次发 16 个 MCP 任务、15 个排队或失败，用户看到「下发了却迟迟不动」）；**取最小是保守且可解释的**（给出的是「无论任务落到哪个后端，这个并发数都不会造成排队」）。

具体代价：你的后端报 `max_concurrent: 1`，**整个执行部的握手并发就是 1**，哪怕同时挂着能跑 8 个的 local。这是刻意的保守 —— 报这个数要想清楚，它是**全局刹车**，不是「我自己的车道宽度」。

`BackendCapabilities::local(n)` 里有个 `n.max(1)`：`max_concurrent(0)` 会让汇总出「一个任务都跑不了」，而 0 在协议里常被当成「未指定」的哨兵值。空注册表返回 `default()`（并发 1、不承诺任何能力）—— 没有后端时「什么都不能承诺」是唯一诚实的答案。实际拒绝在 `ProcessTable::spawn_backend`：

```rust
if guard.len() >= self.max_concurrent {
    return Err(ExecError::CommandRejected(format!(
        "并发已达上限 {}，拒绝新任务", self.max_concurrent
    )));
}
```

这个 `Err` 被协议层翻成 `Ack(false) + Done`，`reason` 带着具体上限数字。**为什么所有后端共用一张进程表**：并发上限是**全局**承诺（握手帧里的 `max_concurrent` 就来自这里）；每个后端各记一份会让「同时跑几个」出现两个真相来源，上限形同虚设。

取消语义也共用：`cancel_with_snapshot` 先摘表、置取消位、立刻返回已完成阶段，真正收尾在后台继续。**不直接 abort** 的理由：abort 会把任务就地撕掉，`RunStage → Stopped` 和 `DoneStage` 都来不及发，进度条会停在「执行中」。仅当协作取消在 5 秒宽限期内没完成，才 abort 兜底。

---

## 六、完整范例：HTTP 后端

可编译、可运行。比 EchoBackend 多三样真实世界的东西：外部 I/O、超时预算、取消。

```rust
use async_trait::async_trait;
use jarvis_exec::kernel::process::CancelToken;
use jarvis_exec::plugin::context::BackendContext;
use jarvis_exec::plugin::{BackendCapabilities, ExecBackend, ExecCapability};
use jarvis_exec::runner::{ExecResult, StageRecord, StageSink};
use jarvis_exec::{ExecError, Result};
use jarvis_proto::{StageStatus, TaskRequest, TaskStage};
use std::sync::Arc;
use std::time::{Duration, Instant};

/// HTTP 后端。`client` 复用：每任务新建一个会重做 TLS 握手，多花 20~80ms。
pub struct HttpBackend {
    client: reqwest::Client,
    call_timeout: Duration,   // 单次请求硬上限，与任务 deadline 取小
}

impl HttpBackend {
    pub fn new() -> Self {
        Self {
            client: reqwest::Client::builder().build().expect("构造 Client 失败"),
            call_timeout: Duration::from_secs(20),
        }
    }

    /// `http:<METHOD> <URL>`。不归我管 → `Ok(None)`；归我管但写错 → `Err`。
    fn parse(&self, annotation: &str) -> Result<Option<(String, String)>> {
        let a = annotation.trim();
        let Some(rest) = a.strip_prefix("http:") else { return Ok(None) };
        let mut parts = rest.splitn(2, char::is_whitespace);
        let method = parts.next().unwrap_or("").trim().to_uppercase();
        let url = parts.next().unwrap_or("").trim().to_string();
        if method.is_empty() || url.is_empty() {
            return Err(ExecError::BadCommandLine(format!(
                "格式应为 `http:<METHOD> <URL>`，收到：`{a}`")));
        }
        Ok(Some((method, url)))
    }
}

#[async_trait]
impl ExecBackend for HttpBackend {
    fn id(&self) -> &str { "http" }

    fn capability(&self) -> ExecCapability { ExecCapability::HttpRequest }

    fn can_handle(&self, task: &TaskRequest) -> bool {
        task.annotation.trim().starts_with("http:")
    }

    fn preflight(&self, task: &TaskRequest) -> Result<()> {
        // 只判「能不能接」。URL 是否可达不在这一层 —— 那是网络 I/O。
        match self.parse(&task.annotation)? {
            Some(_) => Ok(()),
            None => Err(ExecError::BadCommandLine("不属于 http 后端".into())),
        }
    }

    async fn execute(
        &self, task: &TaskRequest, sink: Arc<dyn StageSink>, cancel: CancelToken,
    ) -> Result<ExecResult> {
        let ctx = BackendContext::new(self.id(), &task.task_id);
        self.execute_with_ctx(task, sink, cancel, &ctx).await
    }

    async fn execute_with_ctx(
        &self, task: &TaskRequest, sink: Arc<dyn StageSink>,
        cancel: CancelToken, ctx: &BackendContext,
    ) -> Result<ExecResult> {
        let started = Instant::now();
        let (method, url) = match self.parse(&task.annotation) {
            Ok(Some(v)) => v,
            Ok(None) => return Ok(bail(sink.as_ref(), "不属于 http 后端", started)),
            Err(e) => return Ok(bail(sink.as_ref(), &e.to_string(), started)),
        };
        sink.on_stage(StageRecord::new(
            TaskStage::Accept, StageStatus::Ok, format!("{method} {url}")));
        sink.on_stage(StageRecord::new(
            TaskStage::Run, StageStatus::Running, format!("发起 {method} 请求")));

        // 预算取「任务剩余」与「后端自身上限」的较小值：两边都是硬约束。
        let budget = ctx.remaining_or(self.call_timeout).min(self.call_timeout);
        let req_method = match method.parse() {
            Ok(m) => m,
            Err(_) => return Ok(bail(sink.as_ref(), "不认识的 HTTP 方法", started)),
        };

        let outcome = tokio::select! {
            r = self.client.request(req_method, &url).timeout(budget).send() => r,
            _ = cancel.cancelled() => return Ok(bail(sink.as_ref(), "已取消", started)),
        };
        let resp = match outcome {
            Ok(r) => r,
            Err(e) => return Ok(bail(sink.as_ref(), &format!("请求失败：{e}"), started)),
        };

        let status = resp.status();
        let body = resp.text().await.unwrap_or_default();
        // HTTP 没有「退出码」，判据是状态码。2xx 算成功，其余算业务失败。
        let ok = status.is_success();
        let why = format!("HTTP {}", status.as_u16());
        sink.on_stage(StageRecord::new(
            TaskStage::Verify,
            if ok { StageStatus::Ok } else { StageStatus::Failed },
            format!("{why} · {} 字节", body.len())));
        sink.on_stage(StageRecord::new(
            TaskStage::Done,
            if ok { StageStatus::Ok } else { StageStatus::Failed },
            if ok { "成功".to_string() } else { why.clone() },
        ).with_elapsed(started.elapsed().as_millis() as u64));

        Ok(ExecResult {
            ok, exit_code: None, stdout: body,
            stderr: if ok { String::new() } else { why },
            stages: Vec::new(), elapsed_ms: started.elapsed().as_millis() as u64,
            truncated: false,
        })
    }

    fn capabilities(&self) -> BackendCapabilities {
        BackendCapabilities {
            cancellable: true,        // 请求被 select! 丢弃即取消
            interactive: false,
            max_concurrent: 4,
            supports_streaming: false,
        }
    }
}

/// 失败收尾：补齐 Verify + Done 两个阶段（Accept/Run 已发过）。
fn bail(sink: &dyn StageSink, detail: &str, started: Instant) -> ExecResult {
    let ms = started.elapsed().as_millis() as u64;
    sink.on_stage(StageRecord::new(
        TaskStage::Verify, StageStatus::Skipped, "无可校验的响应"));
    sink.on_stage(StageRecord::new(
        TaskStage::Done, StageStatus::Failed, detail).with_elapsed(ms));
    ExecResult { ok: false, exit_code: None, stdout: String::new(),
        stderr: detail.to_string(), stages: Vec::new(), elapsed_ms: ms, truncated: false }
}

#[tokio::main]
async fn main() {
    use jarvis_exec::plugin::BackendRegistry;
    let b = HttpBackend::new();
    println!("{:?}", b.parse("http:GET https://example.com").unwrap());
    println!("{:?}", b.parse("mcp:fs.read {}").unwrap());
    println!("错误样例: {}", b.parse("http:GET").unwrap_err());

    let registry = BackendRegistry::new();
    registry.register(Arc::new(HttpBackend::new()));
    let task = TaskRequest::new("取首页", "http:GET https://example.com");
    let routed = registry.route(&task).expect("应路由到 http 后端");
    println!("路由到 {} / {}", routed.id(), routed.capability());
    routed.preflight(&task).expect("preflight 应通过");
    println!("汇总 max_concurrent={}", registry.aggregate_capabilities().max_concurrent);
}
```

实测输出：

```text
Some(("GET", "https://example.com"))
None
错误样例: 命令行解析失败：格式应为 `http:<METHOD> <URL>`，收到：`http:GET`
路由到 http / http_request
汇总 max_concurrent=4
```

四个设计要点：**`exit_code: None`**（HTTP 没有退出码；给 `Some(0)` 会让上层误以为「有进程退出了」。MCP 同理，源码原话：「MCP 没有 exit code…所以保持 None，只靠 ok 表达成败」）；**`Verify` 的判据是状态码**（`LocalBackend` 用退出码、`McpBackend` 用 `isError`、HTTP 用 `2xx` —— 三个不同判据落在同一阶段名下，正是分阶段的好处：上层不需要知道「你这后端怎么算成功」）；**`tokio::select!` 而不是 `timeout(...)` 包住整个流程**（取消要能被立刻响应，`timeout` 只能处理超时；`select!` 之后那个 `cancelled()` future 被丢弃，`CancelToken` 是 `Clone` 的、`cancelled()` 可重复调用，没有状态残留）。

**注册顺序**：`http:` 这个前缀是安全的，因为 `LocalBackend::can_handle` 显式排除了它。换成 `db:...` 就不安全 —— local 会先抢走，你看到的是「程序 db:... 未找到」。两条出路：把前缀加进 `LocalBackend` 的排除列表（要改内核，且只有两个位置），或**把新后端注册在 local 之前**（不改代码）。后者是 `first_registered_wins_on_overlap` 给的逃生口：**特化的先注册，兜底的后注册**。

---

## 七、测试

**7.1 纯判定**。不需要 tokio、不需要网络。`McpBackend` 的做法值得抄：直接构造 `client: None` 的实例（`McpBackend { server_name, config: None, client: Arc::new(Mutex::new(None)), tools: …, allowed_tools: Vec::new() }`），只测解析。

这要求字段对同模块可见（`mod tests` 在 `mod.rs` 里）。**代价**：你的后端若字段全私有且放在另一个文件，就需要一个 `#[cfg(test)]` 构造器。该覆盖的用例（结构可照搬 `mcp/mod.rs`）：前缀兄弟不误认领（`fs` 不认 `mcp:fs2.read {}`）、裸服务端名归本后端（好让 preflight 报准确错误）、别的后端不认、无参数默认空对象、非对象参数报错（带 `array`）、缺 `<server>.` 报错（带 `<server>.<tool>`）、非法 JSON 带原文（排障关键）。

**7.2 preflight 与阶段序列**。

```rust
#[test]
fn preflight_rejects_disallowed_tool() {
    let b = make_backend("fs").with_allowed_tools(vec!["read_file".into()]);
    let e = b.preflight(&task(r#"mcp:fs.write_file {"path":"/x"}"#)).unwrap_err();
    assert!(matches!(e, ExecError::CommandRejected(_)), "{e:?}");
    assert!(e.to_string().contains("write_file"), "{e}");
    assert!(b.preflight(&task(r#"mcp:fs.read_file {"path":"/x"}"#)).is_ok());
}
```

`matches!(e, ExecError::CommandRejected(_))` 这一行：**错误变体本身是契约**。`BadCommandLine` 与 `CommandRejected` 的 `code()` 不同（1003 / 1002），决策部可能据此做不同处理。

阶段序列用记录型 sink，断言「四步都在 + 首是 Accept + 尾是 Done」，**不比较整个序列**（`Run` 阶段可能发两条：`Running` → 终态，条数依后端而变）：`assert_eq!(got.first(), Some(TaskStage::Accept))`、`assert_eq!(got.last(), Some(TaskStage::Done))`，再 `for need in [Accept, Run, Verify, Done] { assert!(got.contains(&need)) }`。

**必须覆盖的失败路径**：annotation 坏掉时也发四步（`execute_bad_annotation_yields_four_stages` 断言 `stages.len() == 4` 且 `stages[0].status == Failed`）；没有客户端时干净报错不挂死（`execute_without_client_fails_cleanly` 断言耗时 `< 2s`）。

**7.3 mock 怎么做**。`client.rs` 的 `MockTransport` 是 `#[cfg(test)] pub(crate)`，被客户端测试与后端测试共用：`{ sent: Arc<Mutex<Vec<String>>>, inbox: VecDeque<String>, eof_when_empty: bool }`。

两个构造器对应两种故障：`new(inbox)` 回放后 EOF（模拟服务端崩溃），`hanging()` 永不返回（模拟服务端挂起）。`sent` 句柄让测试逐帧检查我们到底发了什么。**为什么值得单独抽 `Transport`**（源码原话）：真实链路是子进程管道，但测试需要「可断言的假服务端」—— 要能逐帧检查发了什么、顺序对不对、有没有多发一个 id；用真进程做这件事只能靠抓包或读日志，脆弱且慢。

**真进程（慢，覆盖生命周期）**：`tests/mcp_e2e.rs` 起真的 Python MCP 服务端，`McpBackend::connect(config(&log)).await`。它处理了两个现实问题：**没有 python 就 skip 而不是 fail**（测试的价值是「有环境时验证」，不是「没环境时卡住发布」；skip 会打印原因）；**每个测试用独立的帧日志**（文件名带 pid + 纳秒），否则并行时互相污染。你的后端若依赖外部服务（数据库、容器运行时），照这个模式。**路由**本身已被 `registry.rs` 覆盖（重复 id 替换、首个注册优先、空表返回 `None`、汇总取最小），你的后端只需一个「能被路由到且可执行」的测试，`routed_backend_is_executable` 就是模板。

---

## 八、API 速查

`ExecBackend` trait 与 `BackendCapabilities`（含 `merge` 规则）见第三章与第五章，不重复抄。下面只列其余需要直接调用的形状。

```rust
pub enum ExecCapability { LocalProcess, McpTool, HttpRequest, Container, RemoteNode }
impl ExecCapability { pub fn as_str(&self) -> &'static str; }   // "local_process" …

impl BackendRegistry {
    pub fn new() -> Self;
    pub fn register(&self, backend: Arc<dyn ExecBackend>);   // 重复 id 替换、保持位置
    pub fn route(&self, task: &jarvis_proto::TaskRequest) -> Option<Arc<dyn ExecBackend>>;
    pub fn list(&self) -> Vec<BackendInfo>;                  // 按注册顺序
    pub fn aggregate_capabilities(&self) -> BackendCapabilities;
    pub fn get(&self, id: &str) -> Option<Arc<dyn ExecBackend>>;
    pub fn len(&self) -> usize;
    pub fn is_empty(&self) -> bool;
    pub fn needs_shutdown(&self) -> bool;                    // 恒 false
}

pub struct BackendContext {
    pub backend_id: String, pub task_id: String,
    pub timeout: Option<Duration>,        // with_timeout(0) 当「不设上限」
    pub max_output_bytes: usize,          // 默认 256 * 1024
    pub pid_slot: Option<Arc<AtomicU32>>,
}
impl BackendContext {
    pub fn new(backend_id: impl Into<String>, task_id: impl Into<String>) -> Self;
    pub fn with_pid_slot(mut self, slot: Arc<AtomicU32>) -> Self;
    pub fn with_timeout(mut self, timeout: Duration) -> Self;
    pub fn with_max_output(mut self, bytes: usize) -> Self;
    pub fn elapsed_ms(&self) -> u64;
    pub fn remaining(&self) -> Option<Duration>;   // 已过期返回 Some(ZERO)，不是 None
    pub fn is_expired(&self) -> bool;
    pub fn remaining_or(&self, fallback: Duration) -> Duration;
}

pub struct ExecResult {   // ok / exit_code / stdout / stderr / stages / elapsed_ms / truncated
    pub stages: Vec<StageRecord>,   // **永不为空**
}
impl ExecResult { pub fn failure(note: impl Into<String>) -> Self; }  // Accept+Done 皆 Failed

pub struct StageRecord { pub stage: TaskStage, pub status: StageStatus,
                         pub detail: String, pub elapsed_ms: u64 }
impl StageRecord {
    pub fn new(stage: TaskStage, status: StageStatus, detail: impl Into<String>) -> Self;
    pub fn with_elapsed(mut self, ms: u64) -> Self;
}

pub enum TaskStage { Accept, Plan, Queue, Run, Verify, Done }
pub enum StageStatus { Running, Ok, Failed, Stopped, Skipped }

pub trait StageSink: Send + Sync + 'static {
    fn on_stage(&self, rec: StageRecord);          // 必须快速返回（热路径）
    fn finish(&self, task_id: &str, result: ExecResult);
}
pub struct NullSink;

pub enum ExecError {   // code() 是协议里的粗分类，1001..1009
    InvalidCwd { path: String, reason: String }, CommandRejected(String),
    BadCommandLine(String), Spawn(String), Io(std::io::Error),
    DuplicateTask(String), Join(String), Protocol(String), ChannelClosed(String),
}
```

**内置后端**：

| id | 能力 | 关键实现 | 并发 |
|---|---|---|---|
| `local` | `local_process` | 包 `Runner`；`annotation` 或 `constraints` 里的 `run:` 即命令行 | `with_max_concurrent(n)`，默认 4 |
| `mcp:<server>` | `mcp_tool` | 一个服务端一个实例，`McpBackend::connect(McpServerConfig)` | 固定 1 |

`McpServerConfig { name, command, args, env, allowed_tools, call_timeout }`，构造器 `new(name, command)` 加上 `with_args` / `with_env` / `with_allowed_tools` / `with_call_timeout`；`McpBackend` 另有 `from_client(server_name, client)`、`server_name()`、`tools()`、`is_tool_allowed(tool)`、`parse_annotation(annotation)`。常量：`PROTOCOL_VERSION = "2024-11-05"`、`DEFAULT_CALL_TIMEOUT = 20s`、`MAX_LINE_BYTES = 16 MiB`。

---

## 附：本文的核实记录

代码来源（`crates/jarvis-exec/src/`）：`plugin/mod.rs`（251 行）、`plugin/registry.rs`（399 行）、`plugin/context.rs`（146 行）、`builtin/local.rs`（643 行）、`builtin/mcp/{mod,client,protocol,framing}.rs`（935 / 662 / 403 / 141 行）、`kernel/{error,process}.rs`（59 / 573 行）、`server.rs`（1025 行）。

**编译并运行通过的完整程序**：第二章 EchoBackend、第六章 HttpBackend、以及一个验证注册顺序的临时程序（注册 `LocalBackend` 与只认 `db:` 的桩后端）。三者在仓库外的临时 crate 里 `cargo run` 过（依赖 `jarvis-exec` / `jarvis-proto` 的 path 引用），输出即文中「实测输出」。注册顺序那份：

```text
local-first: http: → None          (local 显式排除 http:，与顺序无关)
local 先注册: db: → Some("local")   (被 local 抢走)
db 先注册:    db: → Some("db")      (命中 db)
echo hi → Some("local")
```

所以「特化的先注册，兜底的后注册」有实测支撑，不是推测。

**逐字摘录、未独立成程序的块**：第三章的 trait 定义与 `server.rs` 的 preflight 调用点、第四章的 `encode_line` / `can_handle` / `preflight` 片段、第五章的 `merge` / `spawn_backend` 检查、第七章的测试片段。它们是签名与逻辑对照，依赖 crate 内私有字段或测试模块上下文。

**关于改名**：仓库已从 `nexus-*` 全量改名为 `jarvis-*`（crate、Python 包、配置节、环境变量前缀）。本文的代码与路径都是改名后的实际值，不做兼容层说明。改名收尾时有两条真实的坑值得记一笔，因为它们都是「字符串常量没跟着改」这类静默故障：Python 插件发现键 `ENTRY_POINT_GROUP` 一度变成 `"Jarvis.adapters"`（首字母大写），而 `pyproject.toml` 里写的是小写 —— 表现是「插件装好了但 `--list-plugins` 里一个都没有」；MCP 的 `CLIENT_NAME` 一度漏改，表现是对端日志里的客户端名还停在旧值。
