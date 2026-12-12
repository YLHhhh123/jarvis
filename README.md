# Jarvis

> 一个把「想」和「做」拆成两个进程的智能体内核：LLM 负责判断，执行部负责落地，两者之间有一条会拒绝的边界。

## 这是什么

**Jarvis（贾维斯）是一个自托管的常驻 AI 助手内核。** 它接消息平台（QQ / Telegram /
Discord / 企业微信 / 微信 iLink / 飞书 / Slack / 钉钉 / Matrix），带长期记忆和
可演化但不可篡改的人格，能真的在服务器上执行命令 —— 而不是只会说「我建议你运行
`rm -rf`」。

它解决的核心问题是：**LLM 会瞎编，而执行命令的后果不可撤销。**

大部分 Agent 框架把「模型输出」直接当成「要执行的动作」。这在只读场景下没问题，
一旦模型能删文件、重启服务、改配置，一次幻觉就是一次事故。Jarvis 的做法是把这条
链路切断成两段：

```
用户原话 ──→ 决策部（LLM）──→ TaskRequest ──→ 执行部（沙箱）──→ 结果
                  │                                │
             只能写「批注」                    只认「命令行」
             不能改「目标」                    可以拒绝接单
```

决策部拿到的是一段**已经进来的**文本，产出的是一段**待发出去的**文本，中间的
「做」全部交给执行部。而 `objective` 字段（要做什么）永远是用户原话的逐字拷贝，
模型只能往 `annotation`（批注）里写它自己的理解。这条约束不是靠约定，是
`build_task(user_text, decision)` 的签名强制的 —— 函数里没有把模型输出塞进
`objective` 的代码路径。

**第二个设计是三层插件化。** 决策部、执行部、消息适配器各自都是「稳定内核 +
可替换插件」。加一个 LLM 后端、加一种执行方式、接一个新平台，都不改内核一行：

| 层 | 扩展点 | 现有实现 |
|---|---|---|
| 决策部 `jarvis-brain` | 6 种能力 trait | 8 个内置插件 |
| 执行部 `jarvis-exec` | `ExecBackend` | local + MCP |
| 消息适配器 `adapters/` | `AdapterPlugin` | 9 个平台 |

**和别的方案差别在哪。** 它不是又一个「Python 里拼几个 LLM 调用」的项目，也不是
某个现成框架的插件。它是一个 Rust workspace：决策部和执行部是两个 crate，通过
stdio 上的 JSON Lines 协议通信，可以跑在同一个进程树里，也可以拆成两台机器。
内核稳定到「插件配错一个不会拖垮其他」（`load_all` 的返回类型是报告而不是
`Result`，它永远成功）；执行部保守到「能力默认不可取消、并发默认 1，想放宽必须
显式声明」（默认值刻意悲观，反过来会让握手帧撒谎）。

代价是它不轻：单二进制 9 MB 级，配置有九个节，没有热重载，改配置要重启。换来的
是「启动 6 ms、doctor 9 ms」这种确定性 —— 没有 Python 解释器冷启动，没有依赖
解析，`systemd` 拉起就能用。

## 核心特性

| 特性 | 一句话 | 详细 |
|---|---|---|
| 决策/执行分离 | LLM 只能批注，目标逐字保真，执行部可拒绝 | [ARCHITECTURE.md](ARCHITECTURE.md#一整体设计) |
| 三层插件化 | 大脑 6 种能力 / 执行 5 种能力 / 适配器 3 种来源 | [ARCHITECTURE.md](ARCHITECTURE.md#12-三层插件化) |
| 人格三重锁 | 类型不可变 + SQLite 触发器 + sha256 校验 | [ARCHITECTURE.md](ARCHITECTURE.md#23-关键不变量) |
| 置信度阶梯 | 单条特质 ≤0.2、总量 ≤0.8、永远低于核心 1.0 | [ARCHITECTURE.md](ARCHITECTURE.md#23-关键不变量) |
| 长期记忆 | SQLite 存储 + 向量语义检索 / 关键词召回可切 | [ARCHITECTURE.md](ARCHITECTURE.md#二决策部jarvis-brain) |
| 双实现向量内核 | Rust 与 C 逐位一致，C 是可选的加速 | [ARCHITECTURE.md](ARCHITECTURE.md#七设计取舍记录) |
| MCP 支持 | JSON-RPC 2.0 over stdio，`mcp:server.tool {...}` 路由 | [ARCHITECTURE.md](ARCHITECTURE.md#33-mcp-集成) |
| OpenAI 兼容 | `/v1/models`、`/v1/chat/completions`、`/v1/audio/*` | [ARCHITECTURE.md](ARCHITECTURE.md#五接口) |
| 九平台适配器 | qq / telegram / discord / wecom / ilink / lark / slack / dingtalk / matrix | [docs/PLUGIN-ADAPTER.md](docs/PLUGIN-ADAPTER.md) |
| 语音一等能力 | STT 多后端降级链 + TTS，失败降级成文字不丢消息 | [docs/internal/VOICE-ASSISTANT.md](docs/internal/VOICE-ASSISTANT.md) |
| 多智能体团队 | 主代理分诊，委派给 coder / researcher / ops | [ARCHITECTURE.md](ARCHITECTURE.md#二决策部jarvis-brain) |

## 快速开始

前提：Rust 1.75+；跑适配器要 Python 3.11+；要模型端点（任何 OpenAI 兼容服务）。

```bash
# 1. 构建（Linux / macOS）
cargo build --release -p jarvis
./target/release/jarvis --version

#    Windows 需要 MSVC 工具链，先开好环境再构建：
#    cmd /c "vcvars64.bat && cargo build --release --target x86_64-pc-windows-msvc"
```

> **Windows 上请用带外 target 目录。** 本仓库的 Windows 开发与全部脚本统一把
> `CARGO_TARGET_DIR` 指到 `target-msvc`，产物是
> `target-msvc\debug\jarvis.exe`。`target\` 里可能残留旧平台的二进制
> （曾经留下过一个 Linux ELF，导致 `test_brain_stdin_e2e` 的 9 条用例报
> `WinError 193`）。跑测试前先对齐环境：
>
> ```powershell
> $env:CARGO_TARGET_DIR = "A:\DSH\nexus\target-msvc"
> # 需要 MSVC 时（否则 ring / libsqlite3-sys 的 C 依赖找不到 cl.exe）：
> cmd /c '"C:\Program Files\Microsoft Visual Studio\18\Community\VC\Auxiliary\Build\vcvars64.bat" && cargo test --workspace'
> ```

```bash
# 2. 写一个最小配置。只要两个必填项就能起来。
#    复制示例配置，改成自己的路径与模型。
cp jarvis.toml.example jarvis.toml
$EDITOR jarvis.toml
```

最小可用的 `jarvis.toml`：

```toml
[llm]
base_url = "http://127.0.0.1:3000/v1"   # 带不带 /v1 都可以
model    = "your-model-name"
# api_key 留空则读环境变量 JARVIS_LLM_KEY（推荐，别把 key 写进文件）

[embedding]
base_url = "http://127.0.0.1:3000/v1"
model    = "your-embedding-model"
# api_key 留空则读 JARVIS_EMBED_KEY
```

```bash
# 3. 凭据走环境变量，不落盘
export JARVIS_LLM_KEY=sk-...
export JARVIS_EMBED_KEY=sk-...
#   PowerShell: $env:JARVIS_LLM_KEY = "sk-..."
```

```bash
# 4. 自检。不碰外部状态也能告诉你配置对不对。
./target/release/jarvis doctor
```

`doctor` 会逐项报 `[OK]` / `[WARN]`，并在末尾打三张表：配置生效性、多智能体团队、
大脑插件。看到 `插件 8 个：成功 N / 失败 0 / 跳过 M` 就算接线正常。

「配置生效性」那张表也会报 `[brain.fallback]` 两行的**生效值**。LLM 判断/汇总失败
时怎么办由这一节决定，缺省 `rule_based`（与旧版本行为一致）：

```toml
[brain.fallback]
on_decide    = "rule_based"   # fail | rule_based | degrade
on_summarize = "rule_based"
```

对外服务建议把 `on_decide` 设成 `fail` 或 `degrade` —— 「猜用户要执行什么」比「请他
重试」危险得多。详见 [docs/GETTING-STARTED.md](docs/GETTING-STARTED.md)。

```bash
# 5. 验证决策部和执行部真的能配合（会起子进程跑一条 echo）
./target/release/jarvis wired
# → 接线自检通过：5 个阶段，输出 "jarvis-wired-ok"
```

`wired` 会 spawn 一个 `jarvis exec` 子进程、下发一条 `echo`、收完阶段回报。共 5 次阶段
汇报覆盖 4 个阶段 —— `Run` 发两次（「正在启动子进程」+ 完成），因为启动和跑完是两个可
观测事件。

```bash
# 6. 开始对话
./target/release/jarvis chat
```

`chat` 是 REPL：读一行发一行。它和 `serve` 走**完全相同**的装配路径
（`assemble::assemble`），所以命令行里能跑通的配置，HTTP 模式一定能跑通。

```bash
# 7. 起 HTTP 服务，给适配器用
./target/release/jarvis serve --bind 127.0.0.1:8787
```

```bash
# 8. 验证服务
curl -s http://127.0.0.1:8787/v1/health
# {"ok":true,"version":"0.1.0","model":"...","persona":"none", ...}

curl -s -X POST http://127.0.0.1:8787/v1/chat \
  -H 'content-type: application/json' \
  -d '{"session_id":"test:private:1","text":"你好"}'
# {"reply":"...","executed":false,"task_id":null,"elapsed_ms":123}
```

接一个消息平台（以 Telegram 为例，最省事）：

```bash
cd adapters/core
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp config.toml.example config.toml
```

```toml
# config.toml
[core.jarvis]
base_url = "http://127.0.0.1:8787"

[adapters.telegram]
enabled   = true
bot_token = "123456:ABC-DEF..."   # 必须是 BotFather 给的 token
```

```bash
.venv/bin/python -m jarvis_adapter.main --config config.toml --check-config
.venv/bin/python -m jarvis_adapter.main --config config.toml
```

`--check-config` 会校验每个 `enabled = true` 的插件是否满足它的 `config_schema`，
错误信息带插件名和键名。别跳过这一步 —— 直接启动只会看到一条含义模糊的启动失败。

## 架构一览

```
┌──────────────────────────────────────────────────────────────────┐
│ 消息平台   QQ·OneBot v11 │ Telegram·Bot API │ Discord·Gateway     │
│          企业微信·回调   │ 微信 iLink·长轮询                     │
└────────────────────────────┬─────────────────────────────────────┘
                             │ IncomingMessage / OutgoingMessage
┌────────────────────────────▼─────────────────────────────────────┐
│ adapters/  适配器进程（Python）                                   │
│  插件层 qq/telegram/discord/wecom/ilink/lark/slack/dingtalk/matrix │
│  框架层 Router（要不要回）→ Session（会话 id）→ Media（语音转写）   │
└────────────────────────────┬─────────────────────────────────────┘
                             │ HTTP  POST /v1/chat
┌────────────────────────────▼─────────────────────────────────────┐
│ jarvis  （决策部 + 执行部，同一 workspace）                        │
│                                                                   │
│  ┌─ jarvis-brain ──────────┐   ┌─ jarvis-exec ──────────────┐    │
│  │ kernel/  稳定内核        │   │ kernel/  进程表·取消·错误  │    │
│  │ plugin/  6 种能力 trait  │   │ plugin/  ExecBackend       │    │
│  │ builtin/ 8 个插件壳      │   │ builtin/ local · mcp       │    │
│  └───────────┬─────────────┘   └──────────────┬─────────────┘    │
│              │  stdio · JSON Lines · Frame     │                  │
│              └─────────────────────────────────┘                  │
│  jarvis-core（记忆·人格·向量）  jarvis-cvec（余弦·top-k）          │
└──────────────────────────────────────────────────────────────────┘
```

五件事值得先知道：

1. **两个 crate 之间是 stdio 上的 JSON Lines**，每帧一行。坏一行只影响那一行，`tail`
   就能调试，不需要额外分帧库。
2. **决策部不执行任何命令**。它只认 `TaskExecutor` 这个 trait，具体是子进程、远端
   worker 还是别的，它不知道也不关心。
3. **执行部先路由再执行**。`can_handle` 决定谁来跑，`preflight` 在接单前自查 ——
   所以「已接受但永远等不到 Done」这种情况在协议层就不可能发生。
4. **装配只写一遍**。`chat` 和 `serve` 都调 `assemble::assemble`，不存在「命令行能跑、
   HTTP 跑不了」这种分叉。
5. **会话不持久化**。进程内状态，重启即丢；跨会话的东西归记忆库。

完整的分层理由、数据流和不变量见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 目录结构

```
crates/
  jarvis-proto/     594 行   协议帧定义（两侧共享，一处定义不会漂）
  jarvis-core/    6,232 行   存储层：记忆库、人格库、向量索引
  jarvis-cvec/    1,519 行   向量运算：纯 Rust（默认）+ 可选 C 加速；另含 C 源码 451 行
  jarvis-brain/  24,537 行   决策部：LLM、人格、召回、编排、团队
    kernel/       5,781 行     稳定内核（orchestrator / session / stats / error）
    plugin/       2,140 行     抽象层（6 种能力 trait + 注册表）
    builtin/      2,092 行     8 个插件壳
  jarvis-exec/    7,822 行   执行部：沙箱、子进程、MCP
    kernel/         757 行     进程表、取消令牌、错误类型
    plugin/         875 行     ExecBackend + BackendRegistry
    builtin/      3,077 行     local（子进程）+ mcp（JSON-RPC）
  jarvis/        12,871 行   CLI + HTTP + 装配
adapters/
  core/                       Python 适配器框架（插件契约 + 管线 + 5 平台）
  qq/                         v1 单体实现，保留作参考，新部署用插件版
deploy/
  jarvis.service              systemd 单元（含安全加固）
  personas/                   assistant / companion / engineer 三份模板
scripts/
  build-linux.sh              glibc + musl 双产物
  verify-linux.sh             全量验证（含 C/Rust 逐位一致的 FQE 对照）
  bench-linux.sh              启动 / doctor / 向量 / 吞吐四项基准
```

## 三个扩展点

### 1. 大脑插件 —— 换 LLM、加语音后端、换召回策略

实现 `BrainPlugin`（元数据 + 工厂），交回 `PluginInstance`，注册进 `PluginRegistry`。
内核只认 `Arc<dyn ChatProvider>` 这样的能力，不认识具体实现。

```rust
// 契约：id / version / description / capability / config_schema / build
impl BrainPlugin for MyPlugin {
    fn id(&self) -> &str { "llm-mine" }
    fn capability(&self) -> PluginCapability { PluginCapability::ChatProvider }
    fn build(&self, cfg: &PluginConfig) -> Result<PluginInstance> {
        Ok(PluginInstance::Chat(Arc::new(MyChat::new(cfg)?)))
    }
}
```

六种能力：`ChatProvider` / `Audio` / `Recall` / `Tools` / `Persona` / `Team`。
一个插件加载失败只记一条 `Failed`，其他照常加载 —— 这是 `load_all` 返回报告而不是
`Result` 的原因。

→ 开发文档：[docs/PLUGIN-BRAIN.md](docs/PLUGIN-BRAIN.md)（契约细节见
[ARCHITECTURE.md §2.1](ARCHITECTURE.md#21-分层kernel--plugin--builtin)）

### 2. 执行后端 —— 加 HTTP、容器、远端节点

实现 `ExecBackend`（7 个方法：4 个必须实现，`capabilities` / `preflight` /
`execute_with_ctx` 有默认实现），注册进 `BackendRegistry`。

```rust
#[async_trait]
impl ExecBackend for HttpBackend {
    fn id(&self) -> &str { "http" }
    fn capability(&self) -> ExecCapability { ExecCapability::HttpRequest }
    fn can_handle(&self, task: &TaskRequest) -> bool {
        task.annotation.trim().starts_with("http:")   // 纯判定，不做 I/O
    }
    fn preflight(&self, task: &TaskRequest) -> Result<()> { /* 接单前自查 */ }
    async fn execute(&self, task: &TaskRequest, sink: Arc<dyn StageSink>,
                     cancel: CancelToken) -> Result<ExecResult> { /* ... */ }
}
```

三条硬规矩：`can_handle` 和 `preflight` 必须是纯判定（在路由热路径上，每个任务对
每个后端调一次）；`execute` 至少发出 `Accept` 与 `Done`；返回 `Ok` 表示「跑完了」
（哪怕业务失败），`Err` 只表示执行部自身故障。

→ 开发文档：[docs/PLUGIN-EXEC.md](docs/PLUGIN-EXEC.md)（路由与 preflight 的理由见
[ARCHITECTURE.md §3](ARCHITECTURE.md#三执行部jarvis-exec)）

### 3. 消息适配器 —— 接一个新平台

继承 `AdapterPlugin`，实现三个方法，其余（路由、会话、分段、重试、生命周期）都是
框架的事。

```python
from jarvis_adapter import AdapterPlugin, OutgoingMessage

class MyAdapter(AdapterPlugin):
    name = "myproto"          # 必须匹配 ^[a-z][a-z0-9_]*$
    version = "1.0.0"

    async def start(self) -> None: ...   # 起连接，不允许阻塞
    async def stop(self) -> None: ...    # 必须幂等，框架给 5 秒预算
    async def send(self, msg: OutgoingMessage) -> None: ...
```

插件名会进 `session_id`（`myproto:group:123`）、进日志前缀、进配置节
（`[adapters.myproto]`），所以在类定义那一刻就校验 —— 名字写错时错误落在 import
期，而不是部署到服务器之后。

三种发现来源，按此顺序去重：`builtin/` → `entry_point`（group = `Jarvis.adapters`）
→ `core.plugin_dirs` 目录扫描。

→ 开发文档：[docs/PLUGIN-ADAPTER.md](docs/PLUGIN-ADAPTER.md)

## 文档索引

| 文档 | 一句话 | 适合谁 |
|---|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | 分层、数据流、关键不变量、11 条设计取舍 | 要改内核或评审设计的人 |
| [docs/GETTING-STARTED.md](docs/GETTING-STARTED.md) | 从零到能对话，含 10 条 FAQ | 第一次部署的人 |
| [docs/PLUGIN-BRAIN.md](docs/PLUGIN-BRAIN.md) | 写一个大脑插件：6 种能力 trait 与注册表 | 要换 LLM / 加语音后端的人 |
| [docs/PLUGIN-EXEC.md](docs/PLUGIN-EXEC.md) | 写一个执行后端：路由、preflight、阶段契约 | 要加 HTTP / 容器 / 远端后端的人 |
| [docs/PLUGIN-ADAPTER.md](docs/PLUGIN-ADAPTER.md) | 写一个平台适配器：契约、发现、会话 id | 要接新平台的人 |
| [docs/PLUGIN-STORAGE.md](docs/PLUGIN-STORAGE.md) | 换存储后端：契约、两个实现、能力自报 | 要上 Postgres / 共享存储的人 |
| [docs/WEB-UI.md](docs/WEB-UI.md) | 前端：三个部分、连线图实现、如何接后端 | 要看或改 UI 的人 |
| [CONTRIBUTING.md](CONTRIBUTING.md) | 开发环境、测试、提交约定 | 贡献者 |
| [CHANGELOG.md](CHANGELOG.md) | 本轮插件化重构的完整变更 | 想知道改了什么的人 |

`docs/internal/` 下是研究阶段的调研记录（各平台协议差异、iLink 逆向、Linux 验证、
跨平台坑位、语音方案）。它们解释了「为什么要这么绕」，但不是入门材料，会随实现变动而
过时 —— 遇到冲突时以代码为准。

## 开发

```bash
# 全量构建
cargo build --workspace

# 全量测试：2,206 个 Rust 测试（Windows 上先设 CARGO_TARGET_DIR 与 MSVC 环境）
cargo test --workspace

# 只测决策部的纯逻辑（不拉 rusqlite，不起子进程）
cargo test -p jarvis-brain

# 向量内核的 C 后端一致性（需要 cc 工具链；会跑 9 组逐位对照）
cargo test -p jarvis-cvec --features c-native

# 适配器：1,612 个测试（pytest）
cd adapters/core && python -m pytest -q

# 插件宿主：两套 unittest
python -m unittest discover -s adapters/plugin-host-py/tests
python -m unittest discover -s adapters/plugin-host-py/plugins -p "test_*.py"
```

**当前状态（实测）**：

| 层 | 测试数 | 结果 |
|---|---:|---|
| Rust（6 crate） | 2,206 | 全部通过 |
| adapters/core（pytest） | 1,612 | 全部通过 |
| plugin-host-py 宿主 | 188 | 全部通过 |
| plugin-host-py 插件 | 5,015 | 全部通过 |

Linux / WSL 上跑测试前必须清代理，否则会出现「每次失败用例都不一样」的假故障：

```bash
env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy \
    NO_PROXY="localhost,127.0.0.1,::1" no_proxy="localhost,127.0.0.1,::1" \
    cargo test --workspace
```

原因见 [CONTRIBUTING.md](CONTRIBUTING.md#linux--wsl-上必须清代理)。

Linux 上还有两个脚本：

```bash
./scripts/build-linux.sh --both    # glibc 动态 + musl 全静态
./scripts/verify-linux.sh          # 构建 → 测试 → C 一致性 → FMA 反向对照 → 冒烟
./scripts/bench-linux.sh           # 启动 / doctor / 向量 / 吞吐
```

**Windows 原生（不用 WSL）用 `scripts/verify.ps1`** —— 它把带外 target 目录和
MSVC 环境都钉死，一条命令跑完三套测试并给汇总表：

```powershell
pwsh -File scripts/verify.ps1

# 只跑 Python（不碰 Rust）
pwsh -File scripts/verify.ps1 -SkipRust
```

三个套件是分开的，不能混在一个 `discover` 里：

| 套件 | 命令 | 基线 |
|---|---|---:|
| Rust（6 crate） | `cargo test --workspace` | 2,206 |
| plugin-host-py 宿主 | `python -m unittest discover -s adapters/plugin-host-py/tests` | 188 |
| plugin-host-py 插件 | `python -m unittest discover -s adapters/plugin-host-py/plugins -p "test_*.py"` | 5,015 |
| adapters/core | `python -m pytest adapters/core/tests` | 1,612 |

后两个是不同框架（unittest vs pytest），`adapters/core` 还有自己的
`asyncio_mode = auto` 配置，所以必须分别跑。

`verify-linux.sh` 里那步「FMA 反向对照」不是多余的：用 `-march=x86-64-v3` 放开 FMA
后，如果测试**仍然全绿**，说明「逐位一致」这个断言根本没生效。必须看到它变红，
才能确认前面那次绿是有意义的。

实测数据（Windows 11 / WSL2 Ubuntu 26.04，Ryzen 5 5600X，23 GB）：

```
启动            6 ms
doctor          9 ms
向量 1k×768     0.51 ms
向量 10k×768    5.19 ms
执行部吞吐      5.6 ms/任务
产物            musl 9.4 MB 静态 / gnu 9.3 MB
```

## 许可

AGPL-3.0-or-later。见 [LICENSE](LICENSE)。

选 AGPL 而不是 MIT 是刻意的：这个项目会执行任意命令、持有长期记忆，如果有人把它
改成 SaaS 而不回馈改动，用户无从知道自己的记忆被谁托管。AGPL 的传染性正好覆盖
「通过网络提供服务」这种形态。

## 特别提醒

感谢ai的支持，帮助我写前端（我不会写前端）
