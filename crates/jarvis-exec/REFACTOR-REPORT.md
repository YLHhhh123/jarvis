# jarvis-exec 重构交付报告：稳定内核 + 可替换插件 + MCP

## 一、每个阶段的测试结果

五个阶段全部完成（含 MCP，不是「锦上添花」而是完整交付）。每阶段结束都在 WSL 虚拟机跑过 `cargo test -p jarvis-exec`，全程绿。

| 阶段 | 内容 | 结果 |
|------|------|------|
| 阶段 1 | `plugin/`（trait + registry + context） | 绿 |
| 阶段 2 | `kernel/` 移动（`error.rs` / `process.rs`）+ 改 use | 绿 |
| 阶段 3 | `builtin/local` 包装 | 绿 |
| 阶段 4 | `builtin/mcp`（protocol + framing + client + backend） | 绿 |
| 阶段 5 | `server.rs` 改造（注册表路由 + preflight） | 绿 |

**最终测试总数：**

```
unittests src/lib.rs     168 passed; 0 failed
tests/mcp_e2e.rs           9 passed; 0 failed
Doc-tests jarvis_exec       1 passed; 0 failed
────────────────────────────────────────────
合计                     178 passed; 0 failed
```

**基线保住了**：原有 55 个测试的**全部名字**逐一对上（`sandbox::tests::*` 13 个、`runner::tests::*` 12 个、`kernel::process::tests::*` 8 个、`server::tests::*` 8 个、`tests::*` 4 个，加 7 个 `parse_target_*` 迁到 `builtin::local::tests::parse_*`、以及 `serve_roundtrip_over_pipes` 等）。`cargo test -p jarvis --bins` 也是 **203 passed / 0 failed**，主 crate 行为未变。

**引擎零改动**：`runner.rs`（49793 字节）、`sandbox.rs`（15312 字节）字节数与重构前完全一致；`error.rs` 内容 2600 字节一致，只改了 `use` 路径。文件用 `Move-Item` 移动，历史上可追溯。

## 二、文件清单

```
crates/jarvis-exec/
├── Cargo.toml                    ← 只加了一行 async-trait
├── src/
│   ├── lib.rs            243     ← 三层结构文档 + 兼容层 re-export
│   ├── runner.rs        1337     ← 零改动（字节级一致）
│   ├── sandbox.rs        423     ← 零改动（字节级一致）
│   ├── server.rs        1110     ← 改造：注册表路由 + preflight
│   │
│   ├── kernel/                   ← 稳定内核（新增目录）
│   │   ├── mod.rs         39     语义归属 + 协议再导出
│   │   ├── error.rs       71     移动而来，内容零改动
│   │   └── process.rs    647     移动而来 + 新增 spawn_backend
│   │
│   ├── plugin/                   ← 插件框架（新增）
│   │   ├── mod.rs        276     ExecCapability / ExecBackend / BackendCapabilities
│   │   ├── registry.rs   435     BackendRegistry（注册/路由/汇总）
│   │   └── context.rs    164     BackendContext（超时预算/pid 槽/输出上限）
│   │
│   └── builtin/                  ← 内置后端（新增）
│       ├── mod.rs         11
│       ├── local.rs      707     LocalBackend + 命令解析（parse_target 从 server 迁入）
│       └── mcp/
│           ├── mod.rs   1019     McpBackend + McpServerConfig + annotation 解析
│           ├── client.rs 733     McpClient + Transport 抽象 + 进程管理
│           ├── protocol.rs 449   JSON-RPC 2.0 强类型 + MCP 业务类型
│           └── framing.rs 158    换行分隔分帧（不是 Content-Length）
│
└── tests/
    ├── mcp_e2e.rs        421     真进程端到端（9 个测试）
    └── fixtures/
        └── mock_mcp_server.py 158  零依赖 mock 服务端（逐帧记日志）
```

`plugin/` + `kernel/` + `builtin/local.rs` 约 **1500 行**（含测试），超出要求的 700 行；`builtin/mcp/` 约 **2350 行**（含测试），超过要求的 900 行。全中文注释，**零 TODO / zero `unimplemented!`**（已用 grep 全量核验）。

## 三、MCP 握手帧序列（真实抓取，非构造）

来自 `tests/mcp_e2e.rs::handshake_frame_sequence_from_real_process` 跑完后 mock 服务端日志文件 `/tmp/jarvis-mcp-frames-handshake-*.log` 的**原文**：

```json
{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}, "clientInfo": {"name": "jarvis-exec", "version": "0.1.0"}, "protocolVersion": "2024-11-05"}}
{"jsonrpc": "2.0", "method": "notifications/initialized"}
{"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
```

**关键点逐条坐实：**
- 第 1 帧 `id: 1`，`method: initialize`，`protocolVersion: "2024-11-05"`，`clientInfo.name: "jarvis-exec"`。
- 第 2 帧 `notifications/initialized` **完全没有 `id` 字段** —— 这是最容易写错的地方。带上 id 服务端会多回一条响应，之后所有 id 配对全错位。
- 第 3 帧 `id: 2`，`method: tools/list`。id 严格递增 `1 → 2`。

`tools/call` 的真实帧（`/tmp/jarvis-mcp-frames-call-*.log` 第 4 行）：

```json
{"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"arguments": {"path": "/tmp/a.txt"}, "name": "read_file"}}
```

完整调用链的 id 序列是 `1 → 2 → 3`，单测 `ids_increase_monotonically` 断言了 `vec![1, 2, 3, 4]`（连调两次 call_tool）。

## 四、`mcp:` annotation 的完整格式与示例

### 语法

```
mcp:<server>.<tool> <JSON 参数对象>
```

- `<server>` 是配置里的 `name`（如 `filesystem`）。
- `<tool>` 是服务端 `tools/list` 声明的工具名（通常 `snake_case`，**不含点**）。
- 服务端名与工具名按**第一个点**切分 —— 因为工具名不含点，这个假设是安全的。
- `<JSON 参数对象>` **可以整体省略**，等价于 `{}`。
- 参数**必须是 JSON 对象**（`{}`）。传数组 / 字符串 / 数字会在解析阶段被拒，错误信息会指出实际类型。

### 示例

```text
mcp:filesystem.read_file {"path": "/tmp/a.txt"}
mcp:github.create_issue {"repo": "x/y", "title": "修好了", "labels": ["bug"]}
mcp:filesystem.list_directory
mcp:filesystem.list_directory {}
mcp:slack.post_message {"channel": "#dev", "text": "部署完成"}
```

### 与 `run:` 约束的优先级

`constraints` 里出现 `run: ...` 时，**一定**路由到 local 后端（决策部显式指定了本地命令），不管 annotation 长什么样。这是 `LocalBackend::can_handle` 里的第一优先判断。

### 越权保护

`allowed_tools` 非空时只放行列表内的工具。**空列表 = 全部放行**（不写 `allowed_tools` 的人期望「全都能用」，而不是「一个都不能用」）。越权在 `preflight` 阶段就被拦下，决策部收到的是 `Ack(false) + Done`，不会出现「已接受然后失败」。

## 五、路由策略

一次任务的路由流程（`ExecServer::on_task`）：

```
1. 握手检查       未握手 → Ack(false)，结束
2. registry.route(&task)   按注册顺序，第一个 can_handle()==true 的后端胜出
   └ 无匹配 → Ack(false) + Done，reason 明确写「没有能处理该任务的后端（已注册 N 个）」+ 提示三种合法写法
3. backend.preflight(&task)   接单前自查
   └ 失败 → Ack(false) + Done，状态机闭环不变
4. table.spawn_backend(...)   进全局任务表（并发上限/取消/pid 槽统一）
5. Ack(true)，reason 标明「后端 id / 能力分类」
```

**各后端的认领规则：**

| 后端 | `can_handle` 条件 |
|------|------------------|
| `local` | constraints 有 `run:` → 是；否则 annotation **不以** `mcp:` / `http:` 开头 → 是 |
| `mcp:<server>` | annotation 以 `mcp:<本服务端名>.` 开头（精确到点，避免 `fs` 误吃 `fs2` 的任务） |

**为什么「多个匹配取第一个（注册顺序）」而不是「最特化的」**：特化程度跨后端无法比较（local 的「不是 mcp:」和 mcp 的「是 mcp:」谁更特化？）。确定性的注册顺序是唯一不引入隐式规则的答案。需要更高优先级时，把后端**更早注册**即可。

**`aggregate_capabilities` 的 `max_concurrent` 取最小值**（代码里写了大段注释说明）：
1. 任务表是全局的，握手帧报的是「你最多能同时下发几个」，被最窄的通道卡住。
2. 取最大会撒谎 —— local 16 + MCP 串行 1 时报 16，决策部一次发 16 个 MCP 任务，15 个排队，用户看到「下发了却不动」。
3. 取最小是保守可解释的：无论落到哪个后端，这个并发数都不会造成排队。

握手帧里的最终值再与 `table.max_concurrent()` 取小，保证运维设的硬顶优先。布尔项（cancellable / interactive / streaming）一律取「与」：有一个后端做不到，整体就不能承诺。

## 六、已知限制

1. **`ExecServer::new` 已弃用，但 `crates/jarvis/src/main.rs` 仍在用**（第 554、635 行）。这是**有意留下的**：`assemble.rs` / `config_file.rs` 由另一个 agent 在动，spawn 参数调整留给 lead。行为完全一致（内部自动包一个仅含 local 的注册表），只是编译时会有两条 deprecated 提示。

2. **MCP 超时后整个客户端作废，不做单请求重试**。原因是 JSON-RPC 靠 id 严格顺序配对：一旦超时，那条响应的 id 未知，之后到达的任何响应都可能属于它。继续配对会把 A 的结果当成 B —— 数据错位比报错危险。作废后下次调用自动重连（`ensure_client`）。

3. **`max_concurrent` 是所有权重的保守下界**。MCP 后端报 1（不承诺未验证的并发），所以**只要挂了任何一个 MCP 服务端，整个执行部的握手并发就会降到 1**。这是刻意的保守选择；如果将来要放开，需要给 `BackendCapabilities` 加「按能力分类分别计数」的维度，而不是简单把 MCP 的 1 改成 N。

4. **MCP 只提取文本内容块**。`image` / `resource` 等非文本块被丢弃，但会在阶段 detail 里报「非文本 N 个」并在 `non_text_count()` 里可查。执行部的出口是「一段可读的 stdout」，base64 塞给决策部没有用。

5. **未实现 HTTP / Docker / RemoteNode 后端**。`ExecCapability` 五个变体全部定义好了，`plugin/` 框架完全支持，但只实现了 `local` 和 `mcp`（任务书里 http / docker 标的是可选）。加一个后端 = 加一个文件 + 注册一行，内核不用改 —— 这是本次重构要达成的性质，`server.rs::tests::routes_to_registered_backend_by_prefix` 用一个假的 `FakeHttp` 后端证明了路由机制对任意后端都成立。

6. **MCP 端到端测试在没有 python3 的环境里会 skip 而不是 fail**（打印 `skip: 没有 python3`）。CI 里可能没 python，测试的价值是「有环境时验证」而不是「没环境时卡发布」。WSL Ubuntu 有 python3 3.14.4，实测 9/9 全跑。

7. **没有改动** `jarvis-core` / `jarvis-brain` / `crates/jarvis/src/config_file.rs` / `crates/jarvis/src/assemble.rs`。配置文件里的 `[[exec.mcp_servers]]` 节**还没接**（那是 lead 的合并步骤），但 `McpServerConfig` 结构体已经把 TOML 需要的字段（name / command / args / enabled 语义 / env / allowed_tools）全部备好，接线只需逐字段搬运。

## 七、配置节（留给 lead 合并的部分）

`McpServerConfig` 已按 TOML 形状设计好，接线时直接映射：

```toml
[exec]
timeout_seconds = 1800
max_concurrent = 4
allowed_commands = []

[[exec.mcp_servers]]
name = "filesystem"
command = "npx"
args = ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
enabled = true
allowed_tools = []

[[exec.mcp_servers]]
name = "github"
command = "npx"
args = ["-y", "@modelcontextprotocol/server-github"]
enabled = false
env = { GITHUB_TOKEN = "..." }
```

对应装配代码（lead 可直接抄）：

```rust
let registry = Arc::new(BackendRegistry::new());
registry.register(Arc::new(
    LocalBackend::new(Arc::new(runner)).with_max_concurrent(cfg.exec.max_concurrent as usize),
));
for s in &cfg.exec.mcp_servers {
    if !s.enabled { continue; }            // 独立启停
    let c = McpServerConfig::new(&s.name, &s.command)
        .with_args(s.args.clone())
        .with_env(s.env.iter().map(|(k,v)| (k.clone(), v.clone())).collect())
        .with_allowed_tools(s.allowed_tools.clone());
    // 单个服务端起不来不阻塞其它：失败只记日志
    match McpBackend::connect(c).await {
        Ok(b) => registry.register(Arc::new(b)),
        Err(e) => tracing::warn!(server = %s.name, error = %e, "MCP 服务端起不来，跳过"),
    }
}
let mut server = ExecServer::from_registry(registry, table);
```

**不配 `[[exec.mcp_servers]]` = 只有 local 后端 = 行为完全不变**（`second_servers_are_independent` 与全部 55 个基线测试共同证明）。

## 八、验证命令

```bash
rsync -a --delete --exclude "target*" --exclude "dist" --exclude ".git" \
  /mnt/a/DSH/jarvis/ ~/jarvis-exec-test/

cd ~/jarvis-exec-test && export PATH="$HOME/.cargo/bin:$PATH"
env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy -u ALL_PROXY -u all_proxy \
    NO_PROXY="localhost,127.0.0.1,::1" no_proxy="localhost,127.0.0.1,::1" \
    cargo test -p jarvis-exec -- --test-threads=1 2>&1 | grep -E "test result:|FAILED"

# 输出：
# test result: ok. 168 passed; 0 failed; 0 ignored
# test result: ok. 9 passed; 0 failed; 0 ignored
# test result: ok. 1 passed; 0 failed; 0 ignored
```
