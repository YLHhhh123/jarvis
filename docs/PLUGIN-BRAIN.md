# 大脑插件开发

读者：想给决策部（`jarvis-brain`）加一种能力、或换掉某一种现有实现的开发者。读完应该做到三件事：知道新需求落在六种能力里的哪一种；写出的插件能被 `PluginRegistry` 加载、被 `doctor` 看见；判断自己的插件该走 `load`（配置构造）还是 `install`（运行时注入）。

签名与语义逐字来自源码，排版有压缩（多行方法体收成一行、空行合并，内容不改）。标注「可编译」的代码块是从本文档**逐字抽出**、在本仓库跑过 `cargo run --example` 的（见文末核实记录）。

---

## 一、能扩展什么

`PluginCapability` 是 `enum`，不是自由标签。分类封闭的代价是「加第七种能力要改内核」，收益是调用方永远能确定地问「给我一个 ChatProvider」，且答案唯一。

| 能力 | 一句话 | 谁在调它 |
|---|---|---|
| `ChatProvider` | 发消息，拿文本 / JSON | 意图判断、汇总、反思、委派 |
| `Audio` | 语音转写 / 合成 | 用户发语音、要语音回复 |
| `Recall` | 记忆召回 | 每轮对话开头选记忆 |
| `Tools` | 工具注册表 + 内部执行器 | 提示词的工具段、`Internal` 调用 |
| `Persona` | 人格守卫 + 反思器 | 人格演化 |
| `Team` | 多智能体委派 | 分诊到子智能体 |

**ChatProvider**：一切「问模型一句话」的地方，唯一**必需**能力 —— 没有它编排器起不来。自己写的场合：换协议（Anthropic messages、本地 llama.cpp 私有 HTTP、内网网关）、加缓存/路由/审计、写不联网的假模型做测试。内置 `llm-openai` 是 `LlmClient` 的薄包装，它覆盖了 `chat_with_usage`，所以 token 统计不断。

**Audio**：`transcribe` 音频转文字，`speak` 文字转音频。自己写的场合：换厂商、接本地 CLI（`whisper-cli` / `funasr`）。内置 `audio-openai`（HTTP）与 `audio-local`（外部命令），**都只做识别**。识别与合成合在一个 trait，因为一个部署通常用同一家厂商的同一份凭据，拆开会让配置写两遍；只做一端的实现靠默认方法活着（`speak` 默认 `NotConfigured`）。

**Recall**：给定 query 返回若干条候选。**只返回候选**，不排序、不去重、不裁剪 —— 那是 `Recaller` 的事。自己写的场合：换检索方式（BM25、图检索、外部向量库）。内置 `recall-keyword` / `recall-vector` 的 `build` **永远返回错误**：需要 `MemoryStore` / `MemoryIndex`，那是运行时对象，TOML 写不出来，真实部署走 `install_recall_backend`。

**Tools**：`registry()` 决定「提示词里声明哪些工具」（影响模型**想什么**），`dispatcher()` 决定「`Internal` 调用真的执行还是交给执行部」（影响**做什么**）。自己写的场合：加一批领域工具、把调用转发到远端 worker。内置 `tools-builtin`（`run_command` / `search_memory` / `remember` / `fetch_url`，`delegate_task` 需显式开启）。

**Persona**：`guard()` 是纯函数规则，`reflector()` 是提议者（要 LLM），两者都可选。自己写的场合：换裁决规则、只挂守卫而把反思交给外部审批。内置 `persona-default` 的 `build` 只给守卫，要反思器得走 `install_persona_with_llm` —— 反思器需要**另一个插件**的实例。

**Team**：交出三样**原料** —— 是否启用、单轮委派上限、智能体注册表。刻意**不**返回 `Supervisor`：它需要 `Arc<Orchestrator>`，而 `Orchestrator` 又要从注册表构建，直接返回会把依赖环闭死（`注册表 → team 插件 → Supervisor → Orchestrator → 注册表`）。内置 `team-default`（`coder` / `researcher` / `ops`，缺省关闭）。

---

## 二、最小插件

可编译：注册 → 加载 → 取用 → 对话，全在 `main` 里跑通。

```rust
use std::sync::Arc;
use async_trait::async_trait;
use jarvis_brain::llm::Message;
use jarvis_brain::plugin::{
    BrainPlugin, ChatProvider, PluginCapability, PluginConfig, PluginInstance, PluginRegistry,
};
use jarvis_brain::Result;

struct Echo;

#[async_trait]
impl ChatProvider for Echo {
    async fn chat(&self, m: &[Message]) -> Result<String> {
        Ok(m.last().map(|x| x.content.clone()).unwrap_or_default())
    }
    async fn chat_json_value(&self, m: &[Message]) -> Result<serde_json::Value> {
        Ok(serde_json::json!({ "text": self.chat(m).await? }))
    }
    fn model(&self) -> &str {
        "echo"
    }
}

struct EchoPlugin;

impl BrainPlugin for EchoPlugin {
    fn id(&self) -> &str { "llm-echo" }
    fn version(&self) -> &str { "0.1.0" }
    fn description(&self) -> &str { "回显对话提供者" }
    fn capability(&self) -> PluginCapability { PluginCapability::ChatProvider }
    fn build(&self, _cfg: &PluginConfig) -> Result<PluginInstance> {
        Ok(PluginInstance::Chat(Arc::new(Echo)))
    }
}

#[tokio::main]
async fn main() -> Result<()> {
    let registry = PluginRegistry::new();
    registry.register(Arc::new(EchoPlugin));
    registry.load("llm-echo", &PluginConfig::new())?;

    let chat = registry
        .first_of(PluginCapability::ChatProvider)
        .and_then(|i| i.as_chat())
        .expect("刚注册并加载过");

    assert_eq!(chat.chat(&[Message::user("hi")]).await?, "hi");
    assert_eq!(chat.model(), "echo");
    assert_eq!(chat.name(), "chat", "name() 走 trait 默认值");
    assert_eq!(chat.base_url(), None, "本地实现没有上游端点");
    Ok(())
}
```

为什么这么写：

- **`Echo` 与 `EchoPlugin` 必须分开**。前者是能力实现，后者是元数据 + 工厂。实例可能持有连接池、后台任务、独占文件句柄；注册表只需要知道「有什么、能不能加载」。合一之后，一个加载失败的插件会让注册表留着半死对象 —— 那正是「一个插件配错 = 整个大脑起不来」的来源。
- **`#[async_trait]` 不能省**：`ChatProvider` 的方法返回装箱 future，不加宏会撞对象安全错误。
- **`chat_json_value` 必须自己实现**，没有默认值。JSON 模式的**请求方式**与**修复梯级**是实现细节（有的厂商认 `response_format`，有的不认），内核只关心「拿到一个 JSON 值」。
- **只有 `model()` 必填**。`name()` 默认 `"chat"`、`base_url()` 默认 `None` —— 「本地模型 / mock 没有上游端点」是合法形态，不该逼你返回空串。
- **`build` 里不做网络探测**：启动阶段每个插件都探一次，启动时间就变成上游延迟之和。要探就放到第一次真实调用，或放进 `is_available()` 这类按需方法。
- **`_cfg` 可以完全不读**：`config_schema()` 默认返回空 `Vec`，注册表的必填校验对它就什么都不查。

一个真会踩的坑：`chat.chat_json::<T>()` 来自 `ChatJsonExt`，**必须显式 `use jarvis_brain::plugin::ChatJsonExt`**，否则报「no method named `chat_json`」。原因见 3.2。

---

## 三、插件契约详解

### 3.1 BrainPlugin trait

```rust
pub trait BrainPlugin: Send + Sync {
    fn id(&self) -> &str;
    fn version(&self) -> &str;
    fn description(&self) -> &str;
    fn capability(&self) -> PluginCapability;
    fn config_schema(&self) -> Vec<ConfigField> { Vec::new() }
    fn build(&self, cfg: &PluginConfig) -> Result<PluginInstance>;
    fn build_with_context(&self, cfg: &PluginConfig, _ctx: &PluginContext)
        -> Result<PluginInstance> { self.build(cfg) }
}
```

| 方法 | 何时调 | 失败怎么办 |
|---|---|---|
| `id` | 注册表键、`get`、`first_of`、doctor | 不报错；同 id 会**覆盖** |
| `version` / `description` | `list()` / doctor 显示 | 同上 |
| `capability` | 注册表做**一致性校验** | 与实例不符 → `Failed` |
| `config_schema` | 加载前校验必填 | 默认空 = 不需配置 |
| `build` | `load` / `load_all` | `Err` → 该插件 `Failed`，**其他照常加载** |
| `build_with_context` | `load_with_context` | 默认转调 `build` |

`id` 三条纪律。**不许改**：它进 doctor、进 `[brain.plugins.<id>]`、进历史日志，改名等于让老配置静默失效（禁用是静默的，用户看不到报错）。**同 id 重注册 = 覆盖**：`register` 顺手摘掉旧实例、状态重置为 `NotLoaded`，因为旧实例是旧工厂造的，留着会让「我明明换了实现」变成查不出来的怪事。**`install` 的元数据壳也要有唯一 id**：同一个 `RecallBackend` 实现可以用不同 id 装两次（主库 + 归档库）。`build` 的错误要**点名缺什么、怎么补**，它是运维唯一能看到的东西（片段，只摘错误分支）：

```rust
fn build(&self, _cfg: &PluginConfig) -> Result<PluginInstance> {
    Err(jarvis_brain::BrainError::Config(
        "chat-summarizer 需要由装配方注入底层 chat，请用 install_chat_with_dependency".into(),
    ))
}
```

有测试盯着这句：`load_all` 之后错误文本里必须能搜到 `install_chat_with_dependency`。含糊的「初始化失败」等于没报。

### 3.2 六种能力的 trait

**ChatProvider**：

```rust
#[async_trait]
pub trait ChatProvider: Send + Sync {
    async fn chat(&self, messages: &[Message]) -> Result<String>;
    async fn chat_json_value(&self, messages: &[Message]) -> Result<serde_json::Value>;
    async fn chat_with_usage(&self, messages: &[Message])
        -> Result<(String, crate::stats::LlmUsage)> {
        Ok((self.chat(messages).await?, crate::stats::LlmUsage::default()))
    }
    async fn chat_json_value_with_usage(&self, messages: &[Message])
        -> Result<(serde_json::Value, crate::stats::LlmUsage)> {
        Ok((self.chat_json_value(messages).await?,
            crate::stats::LlmUsage::default()))
    }
    fn model(&self) -> &str;
    fn name(&self) -> &str { "chat" }
    fn base_url(&self) -> Option<&str> { None }
}
```

- **`chat_with_usage` 有默认实现，且必须如实报 0**。别把「字符数 / 4」当 token 估：`usage` 会进 `/v1/chat/completions` 的响应，客户端可能按它计费。报 0 是「我不知道」，编数字是「我在骗你」。
- **`base_url()` 在 trait 上，不让内核 downcast**：downcast 会让内核重新认识 `LlmClient`，插件化就白做了。
- **`chat_json_value` 不做类型检查**，只保证「这是个 JSON 值」；类型不符由上层报 `BrainError::JsonParse`。

**ChatJsonExt**（泛型便利层）：

```rust
#[async_trait]
pub trait ChatJsonExt: ChatProvider {
    async fn chat_json<T>(&self, messages: &[Message]) -> Result<T>
    where T: DeserializeOwned + Send;
    async fn chat_json_with_usage<T>(&self, messages: &[Message])
        -> Result<(T, crate::stats::LlmUsage)>
    where T: DeserializeOwned + Send;
}
```

带泛型方法的 trait **不是对象安全的**，放不进 `Arc<dyn ChatProvider>`；而内核必须持有 `Arc<dyn ChatProvider>`，否则换实现就得改泛型参数、传染整条调用链。两个要求互斥，只能拆成「对象安全的核心 + 对所有实现（含 `dyn`）自动生效的泛型便利层」。代价是你得 `use` 它 —— 这是一次真实发生过的编译失败。

**AudioBackend**：

```rust
#[async_trait]
pub trait AudioBackend: Send + Sync {
    async fn transcribe(&self, req: SttRequest)
        -> std::result::Result<SttResponse, AudioError>;
    async fn speak(&self, _text: &str, _voice: Option<&str>)
        -> std::result::Result<AudioOutput, AudioError> {
        Err(AudioError::NotConfigured("该语音后端不提供合成能力".to_string()))
    }
    fn name(&self) -> &str;
    fn has_stt(&self) -> bool { true }
    fn has_tts(&self) -> bool { false }
    fn model(&self) -> Option<&str> { None }
}
```

- **错误类型是 `AudioError` 不是 `BrainError`**：语音失败的处置（换后端 / 说「我没听清」）跟 LLM 完全不同，塞进一个 enum 只会逼调用方写一个永远不走的 `match` 分支。
- **`has_stt` / `has_tts` 必须诚实**。`audio-local` 命令不存在时 `has_stt()` 返回 `false`，而**构造仍然成功** —— 「装了容器但没装 whisper」应该能起来、doctor 显示不可用。反过来，声称能合成却在 `speak` 里报 `NotConfigured`，会让人先合成一首诗才发现没人唱。
- **`SttResponse` 四字段**：`text`、`language`、`duration_ms`、`backend`。`duration_ms` 用**本地实测墙钟**而不是上游回报，跨后端才可比；`backend` 用来在日志里追降级链。

**RecallBackend**（在 `memory/recall.rs`，早于插件层）：

```rust
#[async_trait]
pub trait RecallBackend: Send + Sync {
    async fn recall(&self, query: &str, limit: usize) -> Result<Vec<MemoryItem>>;
    fn name(&self) -> &'static str { "recall-backend" }
}
```

三条契约：只返回候选（排序/去重/裁剪归 `Recaller`）；`limit` 是最多给几条，可以少给、**不能多给**（否则提示词预算失控）；`query` 为空返回空 `Vec` 而不是 `Err`（「没问什么」不是故障）。**报错是允许的** —— 后端会临时不可用（索引重建、嵌入超时），决策部的应对是「本轮无记忆 + 告警」。注意 `name()` 返回 `&'static str` 而不是 `&str`：想把配置里的名字存进 struct 再返回，编译不过。

**ToolProvider**：

```rust
pub trait ToolProvider: Send + Sync {
    fn registry(&self) -> ToolRegistry;
    fn dispatcher(&self) -> ToolDispatcher;
    fn name(&self) -> &str { "tools" }
}
```

返回**克隆**不是引用（内部都是 `Arc`，克隆只加引用计数）。两者可以分开部署：只挂注册表、不挂执行器是合法的 —— 模型会看到工具名并试图选择，但 `Internal` 调用全部退回「交给执行部」的老语义。空执行器是默认的也是安全的：`ToolDispatcher::new()` 是空表，行为与「内部工具还没实现」完全一致，链式可选字段不该改变任何现有部署的语义。

**PersonaHook**：

```rust
pub trait PersonaHook: Send + Sync {
    fn guard(&self) -> Option<Guard> { None }
    fn reflector(&self) -> Option<Arc<Reflector>> { None }
    fn name(&self) -> &str { "persona" }
}
```

两个都可选：只挂守卫（不许演化）和只挂反思器（守卫交给外部审批）都是合法部署。**反思器内部必须持有同一个 `Guard`** —— `Reflector::new(llm, guard, cfg)` 的签名就要求这样；两者配置分叉会出现「反思器批准、守卫拒绝」。守卫是纯函数、必须能穷举测试：它不碰网络、不依赖模型版本，所以「拦没拦住」不该被模型随机性掩盖。

**TeamCoordinator**：

```rust
pub trait TeamCoordinator: Send + Sync {
    fn name(&self) -> &str { "team" }
    fn enabled(&self) -> bool;
    fn max_delegations(&self) -> usize;
    fn agents(&self) -> Option<AgentRegistry>;
}
```

`enabled()` 与 `agents().is_some()` 必须一致。`team-default` 的判据是「开着 **且** 上限 > 0」：`max_delegations = 0` 时团队永远无法委派，挂上它只会让提示词多一段噪音、浪费一次工具选择的注意力。

### 3.3 PluginConfig

```rust
pub struct PluginConfig {
    enabled: bool,
    values: BTreeMap<String, String>,
    scope: String,
}
```

字段全私有。值统一是**字符串**：配置来源有三个（TOML、环境变量、旧节转换），原生类型不同；统一字符串再按需解析，比维护「可能是整数也可能是字符串」的联合类型简单 —— 代价是每次多一次 `parse`，而那在启动时只发生一次。取值方法分三组：无转换（`get` / `optional_str` / `str_or` / `entries`）、带类型转换（`optional_u64` / `u64_or` / `optional_bool` / `bool_or` / `optional_f32` / `list_or`）、构造与校验（`new` / `set` / `insert` / `with_enabled` / `enabled` / `with_scope` / `missing_required`）；完整签名见第八章。`optional_*` 一律返回 `Result<Option<T>>`，因为「没配」和「配错」必须能分开。

**必填有两道关卡**。第一道：`config_schema()` 里声明 `ConfigField::required(...)`，注册表在**调用你的代码之前**校验，漏了就 `Failed`、你的 `build` 根本不会执行 —— 这道关卡的意义就是「插件壳里忘了检查也不会漏网」。第二道：`cfg.required_str("base_url")?` 在 `build` 里再查一次；直接调 `build`（单测、或装配方绕过注册表）时只有这一道。

**「配了但写错」必须报错，不能静默退回默认值**（可编译）：

```rust
use jarvis_brain::plugin::PluginConfig;

fn main() {
    let cfg = PluginConfig::new().set("max_retries", "很多");
    assert!(cfg.optional_u64("max_retries").is_err());
    assert!(cfg.u64_or("max_retries", 3).is_err(), "u64_or 也不许把它当没配");

    // 空白值视同缺失：TOML 里 `api_key = ""` 与「没写这一行」是一回事
    let blank = PluginConfig::new().set("api_key", "   ");
    assert!(blank.get("api_key").is_none());
}
```

`max_retries = "三"` 是配置错误，不是「用户没配」；混同会让运维盯着一份看起来正确的配置查半天。

**secret 由插件自己声明**，不靠「键名里有没有 key」去猜 —— 换个命名（`token` / `credential` / `pw`）就漏了：

```rust
ConfigField::optional("api_key", "凭据；内网网关可能不需要").secret()
```

`api_key` 标 `optional` 而不是 `required`，是因为部分内网网关不校验凭据、`LlmClient::new` 也允许空 key；标成必填会让这类部署加载失败，而它本来能跑。`enabled` 单独成字段、不放进 `values`：它是**注册表**的语义（要不要加载），不是插件的语义（怎么构造）。混在一起会让插件被迫知道「我被禁用了」，而它那时压根不该被构造。

### 3.4 PluginContext

```rust
pub struct PluginContext {
    data_dir: Option<PathBuf>,
    stats: Stats,
}

impl PluginContext {
    pub fn new() -> Self;
    pub fn with_data_dir(mut self, dir: impl Into<PathBuf>) -> Self;
    pub fn with_stats(mut self, stats: Stats) -> Self;
    pub fn data_dir(&self) -> Option<&Path>;
    pub fn stats(&self) -> Stats;
    pub fn data_path(&self, name: impl AsRef<Path>) -> Option<PathBuf>;
}

pub type SharedContext = Arc<PluginContext>;
```

配置与上下文的性质不同：前者是人写的文件（改了就重启、可能含凭据），后者是装配方运行时决定（同进程共享、不含凭据）。混在一起有两个后果：上下文里的 `Arc` 无法序列化；「凭据」与「路径」在日志里难以区分对待。三条纪律：**`data_dir` 为 `None` 时不许 panic**（只读部署里没有数据目录是合法形态，要么降级成内存态、要么明确报错）；**`data_path` 只拼路径、不建目录**（创建目录是副作用，该由真正要写入的插件在自己的 `build` 里做，这条有测试盯着）；**`stats()` 返回共享句柄**（多个插件共享同一份，面板才能看到全貌）。

需要上下文的插件这样写（可编译）：

```rust
use jarvis_brain::plugin::{
    BrainPlugin, PluginCapability, PluginConfig, PluginContext, PluginInstance,
};
use jarvis_brain::{BrainError, Result};

struct CachedPlugin;

impl BrainPlugin for CachedPlugin {
    fn id(&self) -> &str { "cached" }
    fn version(&self) -> &str { "0.1.0" }
    fn description(&self) -> &str { "需要数据目录的插件" }
    fn capability(&self) -> PluginCapability { PluginCapability::ChatProvider }

    // trait 没给 build 默认值，所以必须实现；这里明确指向正确加载方式
    fn build(&self, _cfg: &PluginConfig) -> Result<PluginInstance> {
        Err(BrainError::Config(
            "本插件需要 PluginContext，请用 load_with_context".into(),
        ))
    }

    fn build_with_context(&self, cfg: &PluginConfig, ctx: &PluginContext)
        -> Result<PluginInstance> {
        // 没有数据目录就降级成内存态，而不是 panic
        let _cache_path = ctx.data_path("cached.bin");
        let _stats = ctx.stats();
        self.build(cfg)
    }
}

fn main() {
    // data_path 只拼路径，不创建目录
    let ctx = PluginContext::new().with_data_dir("some-data-dir");
    let p = ctx.data_path("sub/x.bin").unwrap();
    assert_eq!(p, std::path::PathBuf::from("some-data-dir").join("sub/x.bin"));
    assert!(!std::path::Path::new("some-data-dir").exists());
}
```

`build` 在这里仍然返回错误，和 `install` 型插件一个写法：**明确告诉调用方正确的加载方式**，比给含糊的失败强。

---

## 四、两条加载路径：load vs install

九成的「为什么我的插件加载不上」都能在这节找到答案。

### 4.1 `load`：从配置构造

```rust
pub fn load(&self, id: &str, cfg: &PluginConfig) -> Result<()>
pub fn load_with_context(&self, id: &str, cfg: &PluginConfig, ctx: &PluginContext) -> Result<()>
pub fn load_all(&self, configs: &HashMap<String, PluginConfig>) -> LoadReport
pub fn load_all_with_context(&self, configs: &HashMap<String, PluginConfig>,
    ctx: &PluginContext) -> LoadReport
```

六步，顺序不能换：取工厂（锁在此释放，`Arc` 已复制出来）→ **禁用检查**（禁用是意图不是失败，不该先跑一遍配置校验再告诉用户「其实你禁用了」）→ **必填校验**（在调用插件代码之前）→ 构造（`build_with_context`）→ **能力一致性校验** → 落库 + 状态置 `Loaded`。

`load_all` 返回 `LoadReport` 而不是 `Result`：它**永远成功**，失败装进报告。理由：启动时最糟的情形不是「某个插件配错了」，而是「一个插件配错，整个大脑起不来」。

| 桶 | 含义 | 落到的状态 |
|---|---|---|
| `loaded` | 真拿到了可用实例 | `Loaded` |
| `failed` | 尝试过但失败（缺必填、构造报错、能力不符） | `Failed(reason)` |
| `skipped` | **没尝试**（`enabled = false`，或压根没给配置） | `Disabled` / `NotLoaded` |

`skipped` 必须和 `failed` 分开：前者是用户的意图，后者是事故。只配了 LLM 的部署，其它插件全是 `skipped`，那是**正常形态**，`is_ok()` 仍返回 `true`。

### 4.2 `install`：装配方注入实例

```rust
pub fn install(&self, plugin: Arc<dyn BrainPlugin>, instance: PluginInstance) -> Result<()>
```

做的事：校验声明与实例类别一致（与 `load` 同一套规矩）、塞 `instances`、塞 `plugins`、状态置 `Loaded`。同 id 重复 `install` = 覆盖。

内置插件各有一个具名入口，都是 `install` 的薄封装（「包元数据壳 → 交实例 → 让注册表校验能力」）。签名模式统一为 `(registry: &PluginRegistry, <运行时对象>) -> crate::error::Result<()>`：

| 入口 | 除 `registry` 外的参数 |
|---|---|
| `install_recall_backend` | `id: &str, backend: Arc<dyn RecallBackend>` |
| `install_tools` | `id: &str, tools: ToolRegistry, dispatcher: ToolDispatcher` |
| `install_stt_backend` | `id: &str, backend: Arc<dyn SttBackend>` |
| `install_team` | `id: &str, agents: AgentRegistry, max_delegations: usize` |
| `install_persona_with_llm` | `chat: Arc<dyn ChatBackend>, guard_cfg: GuardConfig, reflect_cfg: ReflectConfig` |

`install_persona_with_llm` 是个例外：它不接受 `id`，因为「带反思器的人格」只有一个（内置 `persona-default`），换 id 装两次没有语义。

### 4.3 对比

| | `load(id, cfg)` | `install_*(registry, instance)` |
|---|---|---|
| 谁构造实例 | 插件自己的 `build` | 调用方 |
| 依赖从哪来 | 只能读 `PluginConfig` | 任意运行时对象 |
| 谁能触发 | 配置文件 + `load_all` | 只有代码（装配方） |
| 必填校验 | 注册表做 | 不做（装配方负责） |
| 能力校验 | 做 | 做 |
| 状态 | `Loaded` / `Failed` / `Disabled` | `Loaded` / `Failed` |
| 典型场景 | HTTP 客户端、本地 CLI、开关类 | 记忆库、向量索引、执行器、跨插件依赖 |
| 配置里写了这个 id | 正常加载 | `Failed`，错误指向该调的 `install_*` |

### 4.4 为什么不能只有 `load`

因为有些依赖**不可能从 TOML 写出来**。`MemoryStore` 是一张已打开的 SQLite 连接；`MemoryIndex` 是启动时要重建/加载的 `Arc<Mutex<...>>`；真实 `ToolDispatcher` 里挂的 `MemoryToolHandler` 需要一个 `MemoryAccess` 实现。这些都没有任何字符串表示。只提供「配置 → 实例」一条路，`recall-keyword` / `recall-vector` / 真实部署的 `tools-builtin` 就只能永远 `Failed` —— 而它们恰恰最常用。

两条路最终落在**同一张 `instances` 表**，所以 `get` / `first_of` / `ids_of` 对它们完全无差别。这是设计能成立的关键：**加载路径的差异不外泄**。内置插件的做法值得抄：`recall-keyword` 的 `build` 返回可操作的错误（「需要运行时注入 MemoryStore，请用 build_with_context 加载」）；`InstalledRecall` 这类元数据壳更进一步，`build` 永远失败、错误直指 `install_recall_backend`，并有测试断言这句话必须能被搜到。

---

## 五、进阶

### 5.1 插件之间的依赖怎么办

**反面教材**：插件 A 在 `build` 里「查一下插件 B 有没有加载」。这条路在类型上就是死的 —— `build(&self, cfg: &PluginConfig)` 的参数只有配置，注册表不会把自己传进来。往插件 struct 里塞一个 `Arc<PluginRegistry>` 只是把失败从编译期推到运行期，并引入两个真问题：**加载顺序变成隐藏契约**（A 要拿到 B，B 就必须先加载；而 `load_all` 的遍历顺序来自 `BTreeMap` 的 key 顺序，那是实现细节 —— 今天 `llm-openai` 排在 `persona-default` 前面纯属字母序巧合，明天加一个 `aaa-chat` 就把顺序改掉，A 开始静默拿到 `None`）；**失败不可诊断**（拿到 `None` 之后只有报错或降级，而错误里看不到「是因为 B 没加载」）。

**正确做法：显式注入**。`persona-default` 是现成范例：反思器需要一个 `Arc<dyn ChatBackend>`，而那来自另一个插件。它的装配入口 `install_persona_with_llm`（见 4.2 的表）只做「把 chat 塞进 `Reflector::new`，再把成品 `install` 进注册表」—— 依赖作为参数出现，不在插件内部查找。装配方代码（可编译）—— 顺序在代码里看得见：

```rust
use std::sync::Arc;
use async_trait::async_trait;
use jarvis_brain::persona::{ChatBackend, GuardConfig, ReflectConfig};
use jarvis_brain::plugin::PluginRegistry;
use jarvis_brain::{Message, Result};

struct StubChat;

#[async_trait]
impl ChatBackend for StubChat {
    async fn complete(&self, _messages: &[Message]) -> Result<String> {
        Ok(r#"{"traits":[]}"#.to_string())
    }
}

#[tokio::main]
async fn main() -> Result<()> {
    let registry = PluginRegistry::new();

    // 1) 先拿到 chat（可能来自 load、也可能来自 install）
    let chat: Arc<dyn ChatBackend> = Arc::new(StubChat);

    // 2) 再把它交给 persona —— 依赖显式、顺序可见
    jarvis_brain::builtin::persona::install_persona_with_llm(
        &registry, chat, GuardConfig::default(), ReflectConfig::default(),
    )?;

    let hook = registry
        .first_of(jarvis_brain::plugin::PluginCapability::Persona)
        .unwrap()
        .as_persona()
        .unwrap();
    assert!(hook.guard().is_some());
    assert!(hook.reflector().is_some(), "注入了 LLM 就该有反思器");
    Ok(())
}
```

不变量：反思器内部的守卫配置必须与外部一致（`Reflector::new(llm, guard.clone(), cfg)` 拿的是同一份配置的拷贝）。两者分叉就会出现「反思器批准、守卫拒绝」—— `builtin/persona.rs` 有一条测试专门盯它。

**降级也是一种回答，但要显式**。`persona-default` 的 `build` 在拿不到 LLM 时**不报错**，而是返回「只有守卫」的钩子。判据是：**这个缺失是「用户的选择」还是「配置的错误」** —— 前者可以降级，后者必须报错。`persona-default` 拿不到 LLM 属于前者（用户没配反思 = 合法形态），`recall-keyword` 拿不到 `MemoryStore` 属于后者（用户明明配了它），所以它报错。

### 5.2 能力一致性校验

插件声明一种能力、却交出另一种实例，是插件自己的 bug，必须在**加载阶段**抓出来 —— 否则 `first_of(ChatProvider)` 会拿到一个不会说话的东西，错误在第一次对话时才炸，而那时错误里已经看不到「是插件的问题」。校验点在 `load` 第 5 步与 `install`，逻辑相同：

```rust
let declared = plugin.capability();
let actual = instance.capability();
if declared != actual {
    let reason = format!("能力不符：声明 {declared}，实例是 {actual}");
    self.set_status(&id, PluginStatus::Failed(reason.clone()));
    return Err(BrainError::Config(format!("插件 `{id}` {reason}")));
}
```

`PluginInstance::capability()` 从 enum 变体直接 `match` 出来（`Chat(_) => ChatProvider`，其余同构），不依赖插件自报，所以这个校验绕不过去。有测试守着：声明 `ChatProvider`、交出 `Recall` 的插件，`load_all` 之后必须在 `failed` 里出现且原因含「能力不符」。

### 5.3 同能力多插件怎么选

`first_of` 的语义：**id 字典序最小的那个已加载实例**。实现只有三行关键逻辑 —— 过滤出该能力的实例、`sort_by_key(|(id, _)| id.as_str())`、取第一个：

```rust
let mut candidates: Vec<(&String, &PluginInstance)> = instances
    .iter()
    .filter(|(_, inst)| inst.capability() == cap)
    .collect();
candidates.sort_by_key(|(id, _)| id.as_str());
candidates.first().map(|(_, inst)| (*inst).clone())
```

不用注册顺序，因为注册顺序取决于 `register_all` 的调用次序，那是实现细节；字典序至少**可预测且可复现**，排查「为什么用了这个而不是那个」时不用读代码就能算出来。代价是**同能力之间没有优先级概念**：想要「优先用 A，A 挂了用 B」，别指望 `first_of`，那需要显式降级链（`SttRouter` 就是干这个的）；想固定用某一个就用 `get(id)`（片段）：

```rust
let chosen = registry.get("llm-openai").and_then(|i| i.as_chat());
```

实测确认：`chat-summarizer` 与 `llm-echo` 都加载后，`first_of` 取到 `chat-summarizer`（`"chat-summarizer" < "llm-echo"`）；逆序注册（先 `z-last` 再 `a-first`）结果不变，仍是 `a-first`。`ids_of(cap)` 返回该能力下所有已加载 id（字典序），用于多后端装配与 doctor；`has(cap)` 就是 `first_of(cap).is_some()`。

### 5.4 状态与禁用

```rust
pub enum PluginStatus {
    NotLoaded,
    Loaded,
    Failed(String),
    Disabled,
}
```

`marker()` 给出 doctor 用的标记 `OK` / `FAIL` / `OFF` / `WARN`；`is_usable()` 只在 `Loaded` 为真。`disable(id)` 只做两件事：摘实例、改状态 —— **`list()` 仍能看到它**，「曾经有、现在关了」必须保留，否则 doctor 显示成「没注册」，运维会以为配置压根没被读到。对不存在的 id 调 `disable` 不会凭空造记录（否则 `list()` 出现幽灵条目）。另一条隐含约束：`Failed` 的插件**不保留实例**，`register` 同 id 覆盖时也摘掉旧实例 —— 否则 `first_of` 会拿到旧工厂造的东西，而 `status` 显示 `NotLoaded`，两个事实互相矛盾。

---

## 六、完整范例：写一个 EchoChatProvider

目标：不联网、可注入前缀、如实上报 token 用量。用途是契约验证，以及本地调试时替掉真模型。

```rust
use std::sync::Arc;
use async_trait::async_trait;
use jarvis_brain::llm::Message;
use jarvis_brain::plugin::{
    BrainPlugin, ChatProvider, ConfigField, PluginCapability, PluginConfig, PluginInstance,
    PluginRegistry,
};
use jarvis_brain::stats::LlmUsage;
use jarvis_brain::Result;

struct EchoProvider {
    model: String,
    prefix: String,
}

#[async_trait]
impl ChatProvider for EchoProvider {
    async fn chat(&self, messages: &[Message]) -> Result<String> {
        let last = messages.last().map(|m| m.content.as_str()).unwrap_or("");
        Ok(format!("{}{}", self.prefix, last))
    }
    async fn chat_json_value(&self, messages: &[Message]) -> Result<serde_json::Value> {
        let text = self.chat(messages).await?;
        Ok(serde_json::json!({ "text": text }))
    }
    async fn chat_with_usage(&self, messages: &[Message]) -> Result<(String, LlmUsage)> {
        let text = self.chat(messages).await?;
        let usage = LlmUsage {
            prompt_tokens: messages.iter().map(|m| m.content.chars().count() as u64).sum(),
            completion_tokens: text.chars().count() as u64,
            reasoning_tokens: 0,
        };
        Ok((text, usage))
    }
    fn model(&self) -> &str { &self.model }
    fn name(&self) -> &str { "echo" }
}

#[derive(Debug, Default, Clone, Copy)]
struct EchoChatPlugin;

impl BrainPlugin for EchoChatPlugin {
    fn id(&self) -> &str { "llm-echo" }
    fn version(&self) -> &str { "0.1.0" }
    fn description(&self) -> &str { "回显对话提供者：不联网，用于契约验证与本地调试" }
    fn capability(&self) -> PluginCapability { PluginCapability::ChatProvider }

    fn config_schema(&self) -> Vec<ConfigField> {
        vec![
            ConfigField::required("model", "模型名，日志与 doctor 会显示它"),
            ConfigField::optional("prefix", "回显前缀，缺省为空"),
            ConfigField::optional("api_key", "占位凭据，仅用于演示 secret 打码").secret(),
        ]
    }

    fn build(&self, cfg: &PluginConfig) -> Result<PluginInstance> {
        let provider = EchoProvider {
            model: cfg.required_str("model")?,
            prefix: cfg.str_or("prefix", ""),
        };
        Ok(PluginInstance::Chat(Arc::new(provider)))
    }
}

#[tokio::main]
async fn main() -> Result<()> {
    let registry = PluginRegistry::new();
    registry.register(Arc::new(EchoChatPlugin));

    let mut configs = std::collections::HashMap::new();
    configs.insert("llm-echo".to_string(), PluginConfig::new().set("model", "echo-1"));

    let report = registry.load_all(&configs);
    assert_eq!(report.loaded, vec!["llm-echo".to_string()]);
    assert!(report.is_ok(), "{:?}", report.failed);

    let chat = registry
        .first_of(PluginCapability::ChatProvider)
        .and_then(|i| i.as_chat())
        .expect("刚加载过");
    assert_eq!(chat.chat(&[Message::user("你好")]).await?, "你好");

    // 缺必填项：只有 prefix，没有 model
    let err = EchoChatPlugin.build(&PluginConfig::new().set("prefix", ">")).unwrap_err();
    assert!(err.to_string().contains("model"), "{err}");

    // api_key 必须标 secret，否则 doctor 会明文回显
    let api = EchoChatPlugin.config_schema().into_iter()
        .find(|f| f.key == "api_key").unwrap();
    assert!(api.secret);

    // 泛型便利层：对 `dyn ChatProvider` 生效（务必 use ChatJsonExt）
    use jarvis_brain::plugin::ChatJsonExt;
    #[derive(serde::Deserialize, Debug)]
    struct Echo { text: String }
    let typed: Echo = chat.chat_json(&[Message::user("hi")]).await?;
    assert_eq!(typed.text, "hi");
    Ok(())
}
```

`chat_with_usage` 里的 token 数是**字符数**，不是真 token。本地调试够用，生产里是错的 —— 但比默认实现（永远 0）多给了信息。真实后端要么解析上游 `usage`，要么老实走默认的 0。

两条断言各自守门：**元数据完整性**（`api_key` 必须标 `secret`，否则 doctor 会明文回显；`#[warn(missing_debug_implementations)]` 是这个 crate 开的 lint，所以壳要 `derive(Debug)`，无状态插件用零大小的 `Copy` 类型最省事）、**必填校验**（`build` 的错误里必须点名缺的键）。集成层面还该补一条 `ids_of(ChatProvider)` 的返回形状断言 —— 它验证的是注册表的登记，不是插件本身的逻辑。

想让它进 `PluginRegistry::with_builtins()`，在 `builtin/mod.rs` 的 `builtin_plugins()` 里加一行 `Arc::new(my_crate::EchoChatPlugin)`。那里四条测试替你把关：`all_builtins_register`（数量）、`builtins_cover_every_capability`（六种能力都有人认领）、`ids_are_unique`（重复 id 会静默覆盖）、`every_plugin_declares_required_config_matching_its_needs`（敏感项必须标 `secret`）。这层的原则是**只注册、不加载**：加载需要配置，而配置是装配方的知识；分开之后 doctor 能在没有配置的情况下列出「有哪些插件可用」。

---

## 七、调试

### 7.1 doctor

`jarvis doctor` 的输出里有 `=== 大脑插件 ===` 一节：

```
[OK  ] llm-openai      0.1.0  ChatProvider    已加载
[OFF ] audio-local     0.1.0  Audio           已禁用
[FAIL] recall-keyword  0.1.0  Recall          加载失败: 缺少必填配置项: ...
[WARN] recall-vector   0.1.0  Recall          未加载
  插件 8 个：成功 5 / 失败 1 / 跳过 2
    [FAIL] recall-keyword: ...
```

- **doctor 不连执行部、不联网**：只做「读配置 → 造对象」，所以「执行部还没起来时也能看」—— 那正是诊断命令该有的行为。
- **`[WARN]` = 未加载**（`NotLoaded`，配置里没出现这个 id）。只配了 LLM 的部署，其它插件全是 `WARN`，正常。
- **`[OFF]` = 已禁用**（写了 `enabled = false`）。区别于 `WARN`：一个是用户关的，一个是压根没配。
- **`[FAIL]` 必须带原因**：含糊的「3 个插件失败」等于没报，所以 `failure_lines()` 逐条列 `id: reason`。

`render_doctor()` 固定宽度、按 id 字典序，所以**跨次对比可以直接 diff**。这也是 `PluginCapability::label()` 的字符串不许改的原因：改了会让历史日志里同一能力出现两个名字。

### 7.2 常见失败原因

| 现象 | 原因 | 怎么确认 |
|---|---|---|
| `[WARN]`，`get` 返回 `None` | 配置里没这个 id | 看 `[brain.plugins.<id>]` 或旧节是否生成了它 |
| `[FAIL] 插件 \`x\` 未注册` | `register` 没调或 id 拼错 | `registry.contains("x")` |
| `[FAIL] 缺少必填配置项: base_url` | 声明了 required 但配置没给 | 注意空白值视同缺失 |
| `[FAIL] 配置项 \`n\` 不是合法整数` | 配了但写错 | 报错文本带键名与原值 |
| `[FAIL] 能力不符：声明 Audio，实例是 Chat` | `build` 返回了错的变体 | 看 `build` 的最后一个 `Ok(...)` |
| `[FAIL] ... 是运行时注入的插件，不能通过配置加载` | 走错路径 | 改用对应 `install_*` |
| `[OFF]` 但你以为它会加载 | `enabled = false` | 注意 `PluginEntry` 手写 `Default` 让缺省为 `true` |
| `first_of` 取到的不是你想要的 | 字典序最小的赢 | `ids_of(cap)` 看全部候选；要确定就 `get(id)` |
| 编译报 `no method named chat_json` | `ChatJsonExt` 没引入 | `use jarvis_brain::plugin::ChatJsonExt;` |
| token 恒为 0 | 没覆盖 `chat_with_usage` | 覆盖它并解析上游 `usage` |

### 7.3 观测与锁纪律

`PluginStatus` 给人看、`instances` 给机器用，两张表分开 —— 所以 `disable` 之后 `get` 返回 `None`，而 `list()` 仍看得到它；`PluginRegistry::Debug` 只打印计数，要看实例用 `PluginInstance` 手写的 `Debug`（打印「哪一类 + 实现自报的名字」），状态写失败（锁中毒）时静默丢弃，因为为诊断信息 panic 会把「锁中毒」升级成「进程崩溃」。`plugins` / `instances` / `status` 三把锁：**禁止**在持有其中一把时去拿另一把，否则两个线程以相反顺序加锁就死锁。规则是每次只持一把、用完立刻放、句柄绝不过界；后果是加载流程成了「先查后写」的两段式（中间释放锁），代价是同一插件并发加载时后到的覆盖先到的 —— 那正好是幂等语义。若你的新代码在 `build` 里回调注册表就会踩死锁，这也是 `load_all` 先拷出 id 列表再遍历的原因。

---

## 八、API 速查

**能力枚举**：`PluginCapability::{ChatProvider, Audio, Recall, Tools, Persona, Team}`；`label() -> &'static str`、`all() -> &'static [PluginCapability]`。

**配置声明**：`ConfigField { key, required, secret, description }`；`ConfigField::required(key, desc)` / `::optional(key, desc)` / `.secret()`。

**实例**：`PluginInstance` 是六变体 enum（`Chat` / `Audio` / `Recall` / `Tools` / `Persona` / `Team`），每个变体包一个 `Arc<dyn ...>`；`capability()` 从变体直接读出能力，`as_chat()` / `as_audio()` / `as_recall()` / `as_tools()` / `as_persona()` / `as_team()` 各返回 `Option<Arc<dyn ...>>`，类型不符返回 `None`、**不 panic**。

**PluginConfig**：21 个方法，全是 `&self` 上的取值或链式构造，没有 async。分组与语义见 3.3，签名如下：

```rust
pub fn new() -> Self
pub fn with_enabled(mut self, enabled: bool) -> Self
pub fn set(mut self, key: impl Into<String>, value: impl Into<String>) -> Self
pub fn insert(&mut self, key: impl Into<String>, value: impl Into<String>)
pub fn enabled(&self) -> bool
pub fn get(&self, key: &str) -> Option<&str>
pub fn required_str(&self, key: &str) -> Result<String>
pub fn optional_str(&self, key: &str) -> Option<String>
pub fn str_or(&self, key: &str, default: impl Into<String>) -> String
pub fn optional_u64(&self, key: &str) -> Result<Option<u64>>
pub fn u64_or(&self, key: &str, default: u64) -> Result<u64>
pub fn optional_bool(&self, key: &str) -> Result<Option<bool>>
pub fn bool_or(&self, key: &str, default: bool) -> Result<bool>
pub fn optional_f32(&self, key: &str) -> Result<Option<f32>>
pub fn list_or(&self, key: &str, sep: char) -> Vec<String>
pub fn entries(&self) -> impl Iterator<Item = (&str, &str)>
pub fn len(&self) -> usize
pub fn is_empty(&self) -> bool
pub fn with_scope(mut self, id: impl Into<String>) -> Self
pub fn scope(&self) -> &str
pub fn missing_required(&self, schema: &[ConfigField]) -> Vec<String>
```

**注册表**（`Clone` 很便宜，内部全是 `Arc`；两个句柄看到同一份数据，所以「装配方拿一个、doctor 拿另一个」不会读到不一致状态）：

```rust
impl PluginRegistry {
    pub fn new() -> Self;
    pub fn register(&self, plugin: Arc<dyn BrainPlugin>);
    pub fn contains(&self, id: &str) -> bool;
    pub fn install(&self, plugin: Arc<dyn BrainPlugin>, instance: PluginInstance) -> Result<()>;
    pub fn len(&self) -> usize;
    pub fn is_empty(&self) -> bool;
    pub fn load(&self, id: &str, cfg: &PluginConfig) -> Result<()>;
    pub fn load_all(&self, configs: &HashMap<String, PluginConfig>) -> LoadReport;
    pub fn get(&self, id: &str) -> Option<PluginInstance>;
    pub fn first_of(&self, cap: PluginCapability) -> Option<PluginInstance>;
    pub fn ids_of(&self, cap: PluginCapability) -> Vec<String>;
    pub fn has(&self, cap: PluginCapability) -> bool;
    pub fn disable(&self, id: &str);
    pub fn status_of(&self, id: &str) -> Option<PluginStatus>;
    pub fn list(&self) -> Vec<PluginInfo>;
    pub fn render_doctor(&self) -> String;
}
```

**状态与报告**：

```rust
pub enum PluginStatus { NotLoaded, Loaded, Failed(String), Disabled }
impl PluginStatus {
    pub fn is_usable(&self) -> bool;
    pub fn marker(&self) -> &'static str;      // OK / FAIL / OFF / WARN
}
pub struct LoadReport {
    pub loaded: Vec<String>,
    pub failed: Vec<(String, String)>,
    pub skipped: Vec<String>,
}
impl LoadReport {
    pub fn is_ok(&self) -> bool;
    pub fn total(&self) -> usize;
    pub fn summary(&self) -> String;
    pub fn failure_lines(&self) -> Vec<String>;
}
pub struct PluginInfo {
    pub id: String, pub version: String, pub description: String,
    pub capability: PluginCapability, pub status: PluginStatus,
    pub config_fields: usize,
}
impl PluginInfo { pub fn status_line(&self) -> String; }
```

**内置插件一览**：

| id | 能力 | 路径 | 备注 |
|---|---|---|---|
| `llm-openai` | ChatProvider | `load` | 覆盖 `chat_with_usage`，token 统计不断 |
| `audio-openai` | Audio | `load` | 只 STT；配置半截直接拒 |
| `audio-local` | Audio | `load` | 外部命令；二进制不存在也能构造（`has_stt=false`） |
| `recall-keyword` | Recall | `install` | `build` 报错，指向 `install_recall_backend` |
| `recall-vector` | Recall | `install` | 同上，需要 `MemoryIndex` |
| `tools-builtin` | Tools | 两条都有 | 默认空执行器；`delegate_task` 需开启 |
| `persona-default` | Persona | 两条都有 | `build` 只给守卫；反思器走 `install_persona_with_llm` |
| `team-default` | Team | 两条都有 | 缺省关闭；上限 0 视同关闭 |

---

## 附：核实记录
代码来源（`crates/jarvis-brain/src/`）：`plugin/mod.rs`（792 行）、`plugin/registry.rs`（938 行）、`plugin/config.rs`（292 行）、`plugin/context.rs`（118 行）、`builtin/{llm_openai,recall,persona,tools,audio,team,mod}.rs`、`memory/recall.rs`、`kernel/orchestrator.rs`（`from_registry` 只取 chat（必需）、recall、tools；persona / audio / team 由上层按需装配）。

编译并运行通过的完整程序：第二章最小插件、3.3 的配置断言、3.4 的 `build_with_context`、5.1 的显式注入、第六章 EchoChatProvider（含缺必填、`secret` 标记、`chat_json` 三条断言）。这五块是从本文档里**逐字抽出**生成独立 example 后跑通 `cargo run --example` 的（只加了一行 `` 别名，因为仓库那几天正在并行改名）。六种能力的最小实现也各自 `install` 进注册表跑过 `has()`，覆盖了全部六个 `PluginInstance` 变体。

只作签名引用、未独立成程序的块：3.1 / 3.2 的 trait 定义、4.1 / 4.2 的函数声明、5.2 / 5.3 的源码引用 —— 逐字摘录，依赖 crate 内类型（`Message`、`SttRequest`、`AgentRegistry` 等），作为「签名对照表」使用。

一处无法给出可运行示例：`RecallBackend` 背后真正的 `MemoryStore` / `MemoryIndex` 需要 `--features core`（拉 `rusqlite(bundled)`，要本机 C 工具链）。本文用 `MemoryItem::new` 直接造候选证明了签名与契约；那部分行为以 `memory/recall.rs` 的自测为准。
