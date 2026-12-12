//! 插件契约层：内核认识「能力」，不认识「实现」。
//!
//! # 为什么需要这一层
//!
//! 改造前，决策部的七个扩展点（[`crate::audio::SttBackend`]、
//! [`crate::memory::RecallBackend`]、[`crate::persona::ChatBackend`] 等）
//! 各自在自己的模块里定义，各自被 `Orchestrator` 用具体字段持有。
//! 结果是：想知道「这个部署装了什么能力」必须去读装配代码；
//! 想换一个实现必须改 `Orchestrator` 的字段类型。
//!
//! 这一层把「有什么能力」抽成 [`PluginCapability`]，
//! 把「怎么造出来」抽成 [`BrainPlugin`]，
//! 于是：**新增一个后端 = 新增一个文件 + 一次 register**，
//! 内核一行不改。
//!
//! # 分层理由（这是本模块存在的全部意义）
//!
//! | 层 | 知道什么 | 不知道什么 |
//! |---|---|---|
//! | 内核 `kernel/orchestrator` | 我要一个 `Arc<dyn ChatProvider>` | 它是 OpenAI 还是本地模型 |
//! | 本层 `plugin` | 有哪些插件、谁加载成功 | 每个插件内部怎么实现 |
//! | 适配层 `builtin` | 具体实现的构造参数 | 谁在调它 |
//!
//! # 元数据与实例为什么分开
//!
//! [`BrainPlugin`] 是**元数据 + 工厂**，[`PluginInstance`] 才是实例。
//! 分开的理由：注册表只需要知道「有什么、能不能加载」，
//! 而实例可能持有连接池、后台任务、独占的文件句柄。
//! 若把两者合一，注册表就得为「一个加载失败的插件」保留一个半死对象，
//! 那正是「一个插件配错 = 整个大脑起不来」的来源。
//!
//! # 一处对规格的偏离（有意为之）
//!
//! 规格给的签名是 `async fn chat_json<T: DeserializeOwned>(&self, ...)`。
//! 带泛型方法的 trait **不是对象安全的**，无法放进 `Arc<dyn ChatProvider>`。
//! 而内核必须持有 `Arc<dyn ChatProvider>`（否则换实现就得改泛型参数、
//! 传染整条调用链）。两条要求互斥，只能拆：
//!
//! - [`ChatProvider::chat_json_value`]：对象安全，返回 `serde_json::Value`
//! - [`ChatJsonExt::chat_json`]：泛型便利方法，对**所有** `ChatProvider`
//!   自动实现（含 `dyn ChatProvider`）
//!
//! 调用方写法不变：`self.chat.chat_json::<IntentDecision>(&msgs).await`。

pub mod config;
pub mod context;
pub mod registry;
/// 插件调用的崩溃防护（panic 隔离）。
///
/// 见模块文档：坏插件不该让整个决策部停摆。
pub mod guard;
pub mod remote;
/// 跨进程的钩子与工具能力位。
///
/// 见模块文档：钩子失败不拖垮一轮对话，是这一层最重要的不变量。
pub mod remote_hooks;
/// 宿主能力位（`host_api` 的内核侧实现点）。
///
/// 见模块文档：为什么是 trait 而不是把 `ToolRegistry` 塞进读循环。
pub mod host_abilities;
pub mod supervised;
/// 运行中任务对插件的引用登记（卸载保护的基础）。
pub mod active_turns;
/// 插件启停的热切换（任务边界同步）。
///
/// 见模块文档：改插件状态不影响正在跑的任务，下一个任务看到新值。
pub mod switches;
/// 把插件实例集合装配成 `Orchestrator` 的桥。
///
/// 见模块文档：它解决的是「插件系统存在但装配绕开它」这个问题。
pub mod wire;

use std::sync::Arc;

use async_trait::async_trait;
use serde::de::DeserializeOwned;

use crate::audio::{AudioError, AudioOutput, SttRequest, SttResponse};
use crate::error::{BrainError, Result};
use crate::llm::Message;
use crate::persona::{Guard, Reflector};
use crate::team::AgentRegistry;
use crate::tools::ToolRegistry;
use crate::tools_exec::ToolDispatcher;

pub use config::PluginConfig;
pub use context::PluginContext;
pub use registry::{LoadReport, PluginInfo, PluginRegistry, PluginStatus};

// ---------------------------------------------------------------------------
// 能力分类
// ---------------------------------------------------------------------------

/// 插件的能力分类。决定它能被谁调用、以及同能力之间是否互斥。
///
/// 为什么是「分类」而不是「自由标签」：调用方需要**确定**地问
/// 「给我一个 ChatProvider」，而不是「给我所有带 chat 标签的东西」。
/// 分类是封闭的，所以这个提问永远有唯一答案（见
/// [`PluginRegistry::first_of`]）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub enum PluginCapability {
    /// 提供 LLM 对话。**同能力多实例时只有第一个生效** ——
    /// 一轮对话只能有一个模型在说话，两个会互相覆盖输出。
    ChatProvider,
    /// 提供语音识别 / 合成。
    Audio,
    /// 提供记忆召回。
    Recall,
    /// 提供工具（注册表 + 内部执行器）。
    Tools,
    /// 提供人格检测 / 反思。
    Persona,
    /// 提供多智能体委派。
    Team,
}

impl PluginCapability {
    /// 稳定的短名。写进 doctor 表格与日志，**不要改** ——
    /// 改了会让历史日志里同一能力出现两个名字，排查时对不上。
    pub fn label(&self) -> &'static str {
        match self {
            PluginCapability::ChatProvider => "ChatProvider",
            PluginCapability::Audio => "Audio",
            PluginCapability::Recall => "Recall",
            PluginCapability::Tools => "Tools",
            PluginCapability::Persona => "Persona",
            PluginCapability::Team => "Team",
        }
    }

    /// 全部能力。doctor 用它遍历「每种能力有没有人认领」。
    pub fn all() -> &'static [PluginCapability] {
        &[
            PluginCapability::ChatProvider,
            PluginCapability::Audio,
            PluginCapability::Recall,
            PluginCapability::Tools,
            PluginCapability::Persona,
            PluginCapability::Team,
        ]
    }
}

impl std::fmt::Display for PluginCapability {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.label())
    }
}

// ---------------------------------------------------------------------------
// 配置字段声明
// ---------------------------------------------------------------------------

/// 插件声明的一项配置。
///
/// 注册表拿它做**加载前校验**：必填项缺失就地判 `Failed`，
/// 而不是等第一次请求时才炸在 `unwrap` 上。
///
/// 为什么 `secret` 单独标出来：`doctor` 要把配置回显给人看，
/// api_key 之类的值必须打码。如果靠「键名里有没有 key」去猜，
/// 换个命名就漏了 —— 所以由插件自己声明。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConfigField {
    /// 配置键（`base_url` / `api_key` / `model`）。
    pub key: String,
    /// 必填。缺失时加载失败。
    pub required: bool,
    /// 敏感值。doctor 回显时打码。
    pub secret: bool,
    /// 一句话说明。doctor 与错误信息里用。
    pub description: String,
}

impl ConfigField {
    /// 必填项。
    pub fn required(key: impl Into<String>, description: impl Into<String>) -> Self {
        Self {
            key: key.into(),
            required: true,
            secret: false,
            description: description.into(),
        }
    }

    /// 可选项。
    pub fn optional(key: impl Into<String>, description: impl Into<String>) -> Self {
        Self {
            key: key.into(),
            required: false,
            secret: false,
            description: description.into(),
        }
    }

    /// 标记为敏感（链式）。
    pub fn secret(mut self) -> Self {
        self.secret = true;
        self
    }
}

// ---------------------------------------------------------------------------
// 能力契约（内核只认这些）
// ---------------------------------------------------------------------------

/// 一次 LLM 调用的**本轮参数覆盖**。
///
/// # 为什么这层是接口而不是「改全局配置」
///
/// 需求是「这一轮换成小模型，下一轮换回来」。实现它有两种方式：
///
/// 1. 调 `LlmClient::update_settings` 改全局，再在回合结束时改回来；
/// 2. 把覆盖值作为**参数**逐层传到请求体里（本结构）。
///
/// 方式 1 有三个致命问题：
///
/// * **并发**：另一个会话正在跑时，它的请求会被这次覆盖带走；
/// * **失败泄漏**：中途 panic / 超时 / 进程被杀，改回来的那行永远不执行，
///   全局模型就永久停在被覆盖的状态；
/// * **观测失真**：`/v1/health` 报的是全局值，那段时间它会说谎。
///
/// 所以选方式 2：覆盖值不碰任何共享状态，天然只影响一次调用。多个会话
/// 并发时各带各的，互不干扰。
///
/// # 为什么所有字段都是 `Option`
///
/// `None` = 「用配置里的那个」，而不是「用默认值」。这条区别很重要：
/// 缺省构造出来的 `LlmCallOptions::default()` 必须让请求体**逐字节
/// 等于**改造前 —— 用一个 `Option::None` 表达「不改」，序列化时那些字段
/// 整个不出现（见 `llm::types::ChatRequest` 的 `skip_serializing_if`）。
#[derive(Debug, Clone, Default, PartialEq)]
pub struct LlmCallOptions {
    /// 本次调用用的模型名。`None` = 配置里的那个。
    pub model: Option<String>,
    /// 本次调用的采样温度。`None` = 客户端配置的那个。
    pub temperature: Option<f32>,
    /// 本次调用的输出上限。`None` = 客户端配置的那个。
    pub max_tokens: Option<u32>,
}

impl LlmCallOptions {
    /// 有没有任何一个覆盖值。
    ///
    /// 调用方（`LlmClient`）用它在热路径上跳过所有覆盖逻辑 ——
    /// 没有覆盖时一个分支都不进，请求体逐字节不变。
    pub fn is_empty(&self) -> bool {
        self.model.is_none() && self.temperature.is_none() && self.max_tokens.is_none()
    }

    /// 链式设模型。
    pub fn with_model(mut self, model: impl Into<String>) -> Self {
        self.model = Some(model.into());
        self
    }

    /// 链式设温度。
    pub fn with_temperature(mut self, t: f32) -> Self {
        self.temperature = Some(t);
        self
    }

    /// 链式设输出上限。
    pub fn with_max_tokens(mut self, n: u32) -> Self {
        self.max_tokens = Some(n);
        self
    }
}

/// LLM 对话提供者。`LlmClient` 是它的一个实现（见 `builtin::llm_openai`）。
///
/// 内核持有 `Arc<dyn ChatProvider>`，因此**换模型 / 换厂商不改内核一行**。
#[async_trait]
pub trait ChatProvider: Send + Sync {
    /// 发一组消息，拿回纯文本。
    async fn chat(&self, messages: &[Message]) -> Result<String>;

    /// 带上本轮参数覆盖的 [`Self::chat`]。
    ///
    /// # 为什么需要 `_with_options` 这一族方法
    ///
    /// 钩子 `on_llm_request` 可以要求「这一轮换成小模型 / 换个温度」。
    /// 那个决定必须**真的到达请求体**，而唯一的通路就是这里。
    ///
    /// 默认实现**忽略**覆盖值并退化成老方法 —— 这是刻意的降级：
    /// 只在 `chat` 上做的第三方/本地后端接到覆盖请求时，行为与改造前
    /// 完全相同（不换模型），而不是报错。比起「功能不可用」，
    /// 「悄悄用了配置里的模型」是可接受的；报错则会让整轮对话失败。
    ///
    /// 真正支持的实现（`LlmClient` / `OpenAiChatProvider`）覆盖它。
    async fn chat_with_options(
        &self,
        messages: &[Message],
        options: &LlmCallOptions,
    ) -> Result<String> {
        let _ = options;
        self.chat(messages).await
    }

    /// 要求模型输出 JSON，返回解析后的值（不做类型检查）。
    ///
    /// 单独存在的理由：JSON 模式的**请求方式**和**修复梯级**属于实现细节
    /// （有的厂商认 `response_format`、有的不认，见 `LlmClient` 的降级逻辑）。
    /// 内核只关心「拿到一个 JSON 值」。
    async fn chat_json_value(&self, messages: &[Message]) -> Result<serde_json::Value>;

    /// 发一组消息，同时返回 token 用量。
    ///
    /// # 为什么它必须有默认实现
    ///
    /// 统计口径不该成为「实现 trait 的门槛」。只知道文本、不知道 token
    /// 的后端（本地模型、回放、mock）照样该能接进来 —— 它们返回零用量，
    /// 统计面板上这一类调用显示 0 token，这是**诚实**的，比瞎猜好。
    ///
    /// 真正知道用量的实现（`OpenAiChatProvider`）覆盖它，
    /// 于是现有部署的统计口径一个字不变。
    async fn chat_with_usage(
        &self,
        messages: &[Message],
    ) -> Result<(String, crate::stats::LlmUsage)> {
        Ok((self.chat(messages).await?, crate::stats::LlmUsage::default()))
    }

    /// 要求 JSON，同时返回 token 用量。默认实现同 [`Self::chat_with_usage`]。
    async fn chat_json_value_with_usage(
        &self,
        messages: &[Message],
    ) -> Result<(serde_json::Value, crate::stats::LlmUsage)> {
        Ok((
            self.chat_json_value(messages).await?,
            crate::stats::LlmUsage::default(),
        ))
    }

    /// 带上本轮参数覆盖的 [`Self::chat_with_usage`]。
    ///
    /// 默认实现忽略覆盖值 —— 见 [`Self::chat_with_options`] 的说明。
    async fn chat_with_usage_and_options(
        &self,
        messages: &[Message],
        options: &LlmCallOptions,
    ) -> Result<(String, crate::stats::LlmUsage)> {
        let _ = options;
        self.chat_with_usage(messages).await
    }

    /// 带上本轮参数覆盖的 [`Self::chat_json_value_with_usage`]。
    ///
    /// 默认实现忽略覆盖值 —— 见 [`Self::chat_with_options`] 的说明。
    async fn chat_json_value_with_usage_and_options(
        &self,
        messages: &[Message],
        options: &LlmCallOptions,
    ) -> Result<(serde_json::Value, crate::stats::LlmUsage)> {
        let _ = options;
        self.chat_json_value_with_usage(messages).await
    }

    /// 带上本轮参数覆盖的 [`Self::chat_stream`]。
    ///
    /// 默认实现忽略覆盖值，走老路径 —— 见 [`Self::chat_with_options`]。
    async fn chat_stream_with_options(
        &self,
        messages: &[Message],
        on_delta: &mut (dyn for<'a> FnMut(&'a str) + Send),
        options: &LlmCallOptions,
    ) -> Result<crate::llm::StreamOutcome> {
        let _ = options;
        self.chat_stream(messages, on_delta).await
    }

    /// 当前模型名。日志 / doctor / `Debug` 用。
    ///
    /// # 为什么返回 `String` 而不是 `&str`
    ///
    /// 模型名现在是**可热换**的（住在 `ArcSwap<LlmSettings>` 里，见
    /// `llm::LlmSettings`）。`&str` 活不过这次调用 —— 它指向的 `Arc`
    /// 在函数返回时掉引用计数，之后可能被换掉甚至释放。
    ///
    /// 代价是每次读多一次字符串拷贝；调用点全是日志 / `Debug` / 拼提示词，
    /// 本来就需要一份自有数据，可测的开销接近零。
    fn model(&self) -> String;

    /// 实现标识（`openai` / `mock`）。
    fn name(&self) -> &str {
        "chat"
    }

    /// 上游端点。只有网络后端有，本地模型 / mock 返回 `None`。
    ///
    /// 放在 trait 上而不是让内核去 downcast 成 `LlmClient`：
    /// downcast 会让内核重新认识具体类型，等于前功尽弃。
    ///
    /// 返回 `String` 的理由同 [`Self::model`]：端点也是可热换字段。
    fn base_url(&self) -> Option<String> {
        None
    }

    /// 真流式：边收边把增量交出来。
    ///
    /// # 为什么必须有默认实现
    ///
    /// 不是每个后端都能流式：本地模型、回放、mock、以及「只实现了
    /// `chat` 的第三方适配器」都做不到。要求它们实现这个方法等于
    /// **把它们全挡在门外** —— 而它们中的大多数恰恰是最需要被接进来的
    /// （本地模型是隐私场景的唯一选择）。
    ///
    /// 默认实现退化成「先拿全文，再一次性交出去」：语义仍然正确
    /// （调用方拿到的是完整回复），只是没有逐字的效果。这是**诚实**的
    /// 降级 —— 比假装支持、实际一个字都不吐要好。
    ///
    /// # 调用方怎么知道是真流式
    ///
    /// 看 `StreamOutcome::frames`：默认实现永远只产生 1 帧（整段一次性
    /// 给出），真流式会产生多帧。需要区分时看这个数，不要靠
    /// `name()` 猜。
    ///
    /// # 回调约定
    ///
    /// `on_delta` 会被调用零次或多次。零次意味着模型什么都没说
    /// （不是错误 —— 空回复是合法结果）。回调里不要做阻塞操作：
    /// 它跑在读 socket 的任务上。
    async fn chat_stream(
        &self,
        messages: &[Message],
        on_delta: &mut (dyn for<'a> FnMut(&'a str) + Send),
    ) -> Result<crate::llm::StreamOutcome> {
        // 降级：拿全文，一次性给出。
        let (text, usage) = self.chat_with_usage(messages).await?;
        let frames = if text.is_empty() { 0 } else { 1 };
        if !text.is_empty() {
            on_delta(&text);
        }
        Ok(crate::llm::StreamOutcome {
            frames,
            reply: text,
            usage,
            // 降级路径拿到的是一份完整响应，它必然已经结束了。
            saw_finish: true,
        })
    }
}

/// [`ChatProvider`] 的泛型便利层。
///
/// 对所有 `ChatProvider` 自动实现，包括 `dyn ChatProvider`。
/// 这是「对象安全」与「类型化反序列化」两个需求的并存方案，
/// 详见本模块文档末尾的说明。
#[async_trait]
pub trait ChatJsonExt: ChatProvider {
    /// 要求模型输出 JSON 并反序列化成 `T`。
    async fn chat_json<T>(&self, messages: &[Message]) -> Result<T>
    where
        T: DeserializeOwned + Send;

    /// 要求模型输出 JSON、反序列化成 `T`，同时带回 token 用量。
    ///
    /// 与 [`Self::chat_json`] 分开而不是让它也返回元组：
    /// 绝大多数调用方不关心用量，多一个 `_usage` 变量是纯噪音。
    async fn chat_json_with_usage<T>(
        &self,
        messages: &[Message],
    ) -> Result<(T, crate::stats::LlmUsage)>
    where
        T: DeserializeOwned + Send;
}

#[async_trait]
impl<P> ChatJsonExt for P
where
    P: ChatProvider + ?Sized,
{
    async fn chat_json<T>(&self, messages: &[Message]) -> Result<T>
    where
        T: DeserializeOwned + Send,
    {
        let value = self.chat_json_value(messages).await?;
        serde_json::from_value(value).map_err(|e| BrainError::JsonParse {
            message: format!("JSON 结构与期望类型不符: {e}"),
            raw: String::new(),
        })
    }

    async fn chat_json_with_usage<T>(
        &self,
        messages: &[Message],
    ) -> Result<(T, crate::stats::LlmUsage)>
    where
        T: DeserializeOwned + Send,
    {
        let (value, usage) = self.chat_json_value_with_usage(messages).await?;
        let typed = serde_json::from_value(value).map_err(|e| BrainError::JsonParse {
            message: format!("JSON 结构与期望类型不符: {e}"),
            raw: String::new(),
        })?;
        Ok((typed, usage))
    }
}

// ---------------------------------------------------------------------------
// `LlmClient` 的 ChatProvider 实现
// ---------------------------------------------------------------------------

/// 直接让 [`crate::llm::LlmClient`] 实现 [`ChatProvider`]。
///
/// # 为什么放在这里而不是 `llm/client.rs`
///
/// 因为 `llm/` 是**实现层**，它不该知道 `plugin/` 里定义了什么契约 ——
/// 那会让「换个上层框架」变成「连 LLM 客户端都得改」。这条 impl 写在
/// 契约层这一侧，实现层保持零感知。
///
/// Rust 的孤儿规则允许这么做（trait 与类型都在本 crate 内）。
///
/// # 为什么需要它
///
/// `Orchestrator::new` 的兼容签名是 `Arc<LlmClient>`。要把它转成
/// `Arc<dyn ChatProvider>`，最干净的做法就是让 `LlmClient` 本身满足契约 ——
/// 转指针（unsize coercion）是免费的，不需要再造一层包装对象。
#[async_trait]
impl ChatProvider for crate::llm::LlmClient {
    async fn chat(&self, messages: &[Message]) -> Result<String> {
        crate::llm::LlmClient::chat(self, messages).await
    }

    async fn chat_json_value(&self, messages: &[Message]) -> Result<serde_json::Value> {
        // `Value` 能接受任意 JSON，于是这一步等于「拿到解析后的 JSON」，
        // 同时白拿了 `parse_json_payload` 的梯级修复。
        crate::llm::LlmClient::chat_json::<serde_json::Value>(self, messages).await
    }

    async fn chat_with_usage(
        &self,
        messages: &[Message],
    ) -> Result<(String, crate::stats::LlmUsage)> {
        crate::llm::LlmClient::chat_with_usage(self, messages).await
    }

    // ------------------------------------------------------------------
    // 带本轮覆盖的版本：**这就是钩子改模型真正生效的那一跳**
    // ------------------------------------------------------------------
    //
    // 少了这四个 override，`on_llm_request` 算出的 `model` 会在这一层
    // 被悄悄丢掉 —— 表现是「钩子被调了、日志里也有它，但请求还发原来的
    // 模型」，也就是本次改造要修的那个 bug。
    async fn chat_with_options(
        &self,
        messages: &[Message],
        options: &crate::plugin::LlmCallOptions,
    ) -> Result<String> {
        crate::llm::LlmClient::chat_with_overrides(self, messages, Some(options)).await
    }

    async fn chat_with_usage_and_options(
        &self,
        messages: &[Message],
        options: &crate::plugin::LlmCallOptions,
    ) -> Result<(String, crate::stats::LlmUsage)> {
        crate::llm::LlmClient::chat_with_usage_and_overrides(self, messages, Some(options)).await
    }

    async fn chat_json_value_with_usage_and_options(
        &self,
        messages: &[Message],
        options: &crate::plugin::LlmCallOptions,
    ) -> Result<(serde_json::Value, crate::stats::LlmUsage)> {
        crate::llm::LlmClient::chat_json_with_usage_and_overrides::<serde_json::Value>(
            self, messages, Some(options),
        )
        .await
    }

    async fn chat_stream_with_options(
        &self,
        messages: &[Message],
        on_delta: &mut (dyn for<'a> FnMut(&'a str) + Send),
        options: &crate::plugin::LlmCallOptions,
    ) -> Result<crate::llm::StreamOutcome> {
        let mut forward = |d: &str| on_delta(d);
        crate::llm::LlmClient::chat_stream_with_overrides(self, messages, &mut forward, Some(options))
            .await
    }

    async fn chat_json_value_with_usage(
        &self,
        messages: &[Message],
    ) -> Result<(serde_json::Value, crate::stats::LlmUsage)> {
        crate::llm::LlmClient::chat_json_with_usage::<serde_json::Value>(self, messages).await
    }

    fn model(&self) -> String {
        crate::llm::LlmClient::model(self)
    }

    fn name(&self) -> &str {
        "openai"
    }

    fn base_url(&self) -> Option<String> {
        Some(crate::llm::LlmClient::base_url(self))
    }
}

/// 语音后端：识别 + 合成。
///
/// 为什么合成和识别合成一个 trait：一个部署通常用同一个厂商的两端
/// （同一份 base_url / api_key），拆成两个 trait 会让配置重复两遍。
/// 只做识别的实现把 [`AudioBackend::speak`] 保持默认（返回未配置）即可。
#[async_trait]
pub trait AudioBackend: Send + Sync {
    /// 转写一段音频。
    ///
    /// 错误类型是 `AudioError` 而不是 `BrainError`：语音失败的处置方式
    /// （换下一个后端 / 告诉用户「我没听清」）与 LLM 失败完全不同，
    /// 硬塞进同一个 enum 只会逼调用方写一个永远不走的 match 分支。
    async fn transcribe(
        &self,
        req: SttRequest,
    ) -> std::result::Result<SttResponse, AudioError>;

    /// 合成语音。默认「未配置」—— 纯 STT 部署不该被迫实现它。
    async fn speak(
        &self,
        _text: &str,
        _voice: Option<&str>,
    ) -> std::result::Result<AudioOutput, AudioError> {
        Err(AudioError::NotConfigured(
            "该语音后端不提供合成能力".to_string(),
        ))
    }

    /// 后端名。日志与降级追踪用。
    fn name(&self) -> &str;

    /// 是否配了可用的识别。
    fn has_stt(&self) -> bool {
        true
    }

    /// 是否配了可用的合成。
    fn has_tts(&self) -> bool {
        false
    }

    /// 模型名（doctor 用）。本地 CLI 后端可返回 `None`。
    fn model(&self) -> Option<&str> {
        None
    }
}

/// 工具提供者：注册表（提示词里「有什么工具」）+ 内部执行器（真的去做）。
///
/// 两者放在同一个 trait 里但**分别可取**：可以只挂注册表观察模型的
/// 工具选择、不挂执行器不让它真动手（见 `Orchestrator::with_tools` 的注释）。
pub trait ToolProvider: Send + Sync {
    /// 工具注册表。返回克隆（内部是 `Arc`，克隆只加引用计数）。
    fn registry(&self) -> ToolRegistry;

    /// 内部工具执行器。
    fn dispatcher(&self) -> ToolDispatcher;

    /// 提供者名。
    fn name(&self) -> &str {
        "tools"
    }
}

/// 人格钩子：守卫（规则，纯函数）+ 反思器（提议，要 LLM）。
///
/// 两者都可选：有的部署只要守卫（不许人格演化），
/// 有的只要反思器（守卫交给外部的审批流程）。
pub trait PersonaHook: Send + Sync {
    /// 人格守卫。
    fn guard(&self) -> Option<Guard> {
        None
    }

    /// 反思器。
    fn reflector(&self) -> Option<Arc<Reflector>> {
        None
    }

    /// 钩子名。
    fn name(&self) -> &str {
        "persona"
    }
}

/// 多智能体协调者。
///
/// 这里刻意**不**直接返回 `Supervisor`：`Supervisor` 需要一个
/// `Arc<Orchestrator>`，而 `Orchestrator` 又要从注册表构建 ——
/// 直接返回会形成「注册表 → 插件 → 编排器 → 注册表」的循环。
/// 插件只交出**原料**（注册表 + 预算），由装配方在编排器建好之后组装。
pub trait TeamCoordinator: Send + Sync {
    /// 协调者名。
    fn name(&self) -> &str {
        "team"
    }

    /// 是否启用团队能力。
    fn enabled(&self) -> bool;

    /// 单轮委派上限。
    fn max_delegations(&self) -> usize;

    /// 智能体注册表。`None` = 未启用（与 [`Self::enabled`] 为假一致）。
    fn agents(&self) -> Option<AgentRegistry>;
}

// ---------------------------------------------------------------------------
// 插件元数据 + 工厂
// ---------------------------------------------------------------------------

/// 一个插件。
///
/// 注意：这是**元数据 + 工厂**，不是插件实例本身。
/// 为什么分开：插件实例可能持有连接 / 后台任务，而注册表只需要知道「有什么」。
/// 分开之后，一个插件构造失败不会污染注册表 —— 记一条 [`PluginStatus::Failed`]
/// 就够，其他插件照常加载。
pub trait BrainPlugin: Send + Sync {
    /// 插件 id，如 `llm-openai` / `recall-vector`。全局唯一，重复注册会覆盖。
    fn id(&self) -> &str;

    /// 语义版本。
    fn version(&self) -> &str;

    /// 一句话说明。
    fn description(&self) -> &str;

    /// 能力分类。
    fn capability(&self) -> PluginCapability;

    /// 配置 schema（键 → 是否必填）。默认空 = 不需要配置。
    fn config_schema(&self) -> Vec<ConfigField> {
        Vec::new()
    }

    /// 用给定配置构造实例。
    ///
    /// 失败时返回错误，注册表记录 [`PluginStatus::Failed`] 并跳过这个插件
    /// （不阻塞其他）。**不要**在这里做网络探测：启动阶段每个插件都探一次
    /// 会把启动时间变成上游延迟之和。
    fn build(&self, cfg: &PluginConfig) -> Result<PluginInstance>;

    /// 带运行时上下文的构造。默认忽略上下文、转调 [`Self::build`]。
    ///
    /// 需要数据目录 / 共享统计的插件覆盖它；
    /// 不需要的插件一个字都不用改 —— 这是「加能力不破契约」的做法。
    fn build_with_context(
        &self,
        cfg: &PluginConfig,
        _ctx: &PluginContext,
    ) -> Result<PluginInstance> {
        self.build(cfg)
    }
}

/// 构造出来的插件实例。按能力分类的实际对象。
#[derive(Clone)]
pub enum PluginInstance {
    /// LLM 对话。
    Chat(Arc<dyn ChatProvider>),
    /// 语音。
    Audio(Arc<dyn AudioBackend>),
    /// 记忆召回。
    Recall(Arc<dyn crate::memory::RecallBackend>),
    /// 工具。
    Tools(Arc<dyn ToolProvider>),
    /// 人格。
    Persona(Arc<dyn PersonaHook>),
    /// 团队。
    Team(Arc<dyn TeamCoordinator>),
}

impl std::fmt::Debug for PluginInstance {
    /// 手写 Debug：内部是 trait object，不能 derive。
    /// 只打印「这是哪一类 + 实现自报的名字」，那正是排查时要看的。
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            PluginInstance::Chat(p) => f
                .debug_struct("PluginInstance::Chat")
                .field("name", &p.name())
                .field("model", &p.model())
                .finish(),
            PluginInstance::Audio(p) => f
                .debug_struct("PluginInstance::Audio")
                .field("name", &p.name())
                .finish(),
            PluginInstance::Recall(p) => f
                .debug_struct("PluginInstance::Recall")
                .field("name", &p.name())
                .finish(),
            PluginInstance::Tools(p) => f
                .debug_struct("PluginInstance::Tools")
                .field("name", &p.name())
                .finish(),
            PluginInstance::Persona(p) => f
                .debug_struct("PluginInstance::Persona")
                .field("name", &p.name())
                .finish(),
            PluginInstance::Team(p) => f
                .debug_struct("PluginInstance::Team")
                .field("name", &p.name())
                .finish(),
        }
    }
}

impl PluginInstance {
    /// 这个实例实际对应的能力分类。
    ///
    /// 注册表用它做一致性校验：插件声明 `Audio` 却交回 `Chat` 实例
    /// 是插件自己的 bug，必须在加载阶段抓出来，而不是等调用方
    /// `first_of(ChatProvider)` 拿到一个说话的东西。
    pub fn capability(&self) -> PluginCapability {
        match self {
            PluginInstance::Chat(_) => PluginCapability::ChatProvider,
            PluginInstance::Audio(_) => PluginCapability::Audio,
            PluginInstance::Recall(_) => PluginCapability::Recall,
            PluginInstance::Tools(_) => PluginCapability::Tools,
            PluginInstance::Persona(_) => PluginCapability::Persona,
            PluginInstance::Team(_) => PluginCapability::Team,
        }
    }

    /// 取 Chat 实例。类型不符返回 `None`（不 panic —— 装配方的错不该炸进程）。
    pub fn as_chat(&self) -> Option<Arc<dyn ChatProvider>> {
        match self {
            PluginInstance::Chat(p) => Some(Arc::clone(p)),
            _ => None,
        }
    }

    /// 取 Audio 实例。
    pub fn as_audio(&self) -> Option<Arc<dyn AudioBackend>> {
        match self {
            PluginInstance::Audio(p) => Some(Arc::clone(p)),
            _ => None,
        }
    }

    /// 取 Recall 实例。
    pub fn as_recall(&self) -> Option<Arc<dyn crate::memory::RecallBackend>> {
        match self {
            PluginInstance::Recall(p) => Some(Arc::clone(p)),
            _ => None,
        }
    }

    /// 取 Tools 实例。
    pub fn as_tools(&self) -> Option<Arc<dyn ToolProvider>> {
        match self {
            PluginInstance::Tools(p) => Some(Arc::clone(p)),
            _ => None,
        }
    }

    /// 取 Persona 实例。
    pub fn as_persona(&self) -> Option<Arc<dyn PersonaHook>> {
        match self {
            PluginInstance::Persona(p) => Some(Arc::clone(p)),
            _ => None,
        }
    }

    /// 取 Team 实例。
    pub fn as_team(&self) -> Option<Arc<dyn TeamCoordinator>> {
        match self {
            PluginInstance::Team(p) => Some(Arc::clone(p)),
            _ => None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::memory::MemoryItem;

    /// 最小 Chat 实现：只为验证契约与分类，不发请求。
    #[derive(Debug)]
    struct EchoChat {
        model: String,
    }

    #[async_trait]
    impl ChatProvider for EchoChat {
        async fn chat(&self, messages: &[Message]) -> Result<String> {
            Ok(messages
                .last()
                .map(|m| m.content.clone())
                .unwrap_or_default())
        }

        async fn chat_json_value(&self, messages: &[Message]) -> Result<serde_json::Value> {
            let text = self.chat(messages).await?;
            Ok(serde_json::json!({ "text": text }))
        }

        fn model(&self) -> String {
            self.model.clone()
        }
    }

    // ===== chat_stream 的默认降级 =====

    #[tokio::test]
    async fn default_chat_stream_degrades_to_whole_reply() {
        // # 这是默认实现存在的意义
        //
        // `EchoChat` 只实现了 `chat`，没碰 `chat_stream`。它必须**能编译、
        // 能跑**，否则所有「只知道怎么一次性回复」的后端（本地模型、
        // 回放、mock、第三方适配器）全被挡在门外。
        let chat = EchoChat {
            model: "echo".into(),
        };
        let mut got = Vec::new();
        let out = chat
            .chat_stream(&[Message::user("你好")], &mut |d: &str| {
                got.push(d.to_string());
            })
            .await
            .unwrap();

        assert_eq!(out.reply, "你好");
        assert_eq!(got, vec!["你好".to_string()], "降级路径只回调一次");
    }

    #[tokio::test]
    async fn default_chat_stream_reports_one_frame() {
        // 调用方靠 frames 区分真流式与降级：降级永远只有 1 帧。
        let chat = EchoChat {
            model: "echo".into(),
        };
        let out = chat
            .chat_stream(&[Message::user("x")], &mut |_| {})
            .await
            .unwrap();
        assert_eq!(out.frames, 1, "整段一次性给出 = 1 帧");
    }

    #[tokio::test]
    async fn default_chat_stream_marks_finished() {
        // 降级路径拿到的是一份完整响应，它必然已经结束了。
        // 报 `false` 会让调用方以为「流被掐断」，从而做多余的重试。
        let chat = EchoChat {
            model: "echo".into(),
        };
        let out = chat
            .chat_stream(&[Message::user("x")], &mut |_| {})
            .await
            .unwrap();
        assert!(out.saw_finish, "降级路径必然是完整的");
    }

    #[tokio::test]
    async fn default_chat_stream_empty_reply_does_not_callback() {
        // 空回复是合法结果，但**不该**触发一次空字符串回调 ——
        // 消费方（界面）拿到空增量会插入一个空的 DOM 节点。
        let chat = EchoChat {
            model: "echo".into(),
        };
        let mut count = 0;
        // 空消息 → EchoChat 返回空串
        let out = chat
            .chat_stream(&[], &mut |_| count += 1)
            .await
            .unwrap();

        assert_eq!(count, 0, "空回复不该回调");
        assert_eq!(out.frames, 0);
        assert!(out.reply.is_empty());
        assert!(out.saw_finish, "即使空回复也是完整的");
    }

    #[tokio::test]
    async fn chat_stream_is_usable_through_dyn_trait_object() {
        // # 对象安全
        //
        // 内核持有的是 `Arc<dyn ChatProvider>`。若 `chat_stream` 破坏了
        // 对象安全，整个装配层都得改 —— 这条守住它。
        let chat: std::sync::Arc<dyn ChatProvider> = std::sync::Arc::new(EchoChat {
            model: "echo".into(),
        });
        let mut got = String::new();
        let out = chat
            .chat_stream(&[Message::user("hi")], &mut |d: &str| got.push_str(d))
            .await
            .unwrap();
        assert_eq!(out.reply, "hi");
        assert_eq!(got, "hi");
    }

    #[tokio::test]
    async fn default_chat_stream_carries_usage() {
        // `EchoChat` 不覆盖 `chat_with_usage`，走默认实现 → 零用量。
        // 这是诚实的：不知道就是 0，不是瞎猜。
        let chat = EchoChat {
            model: "echo".into(),
        };
        let out = chat
            .chat_stream(&[Message::user("x")], &mut |_| {})
            .await
            .unwrap();
        assert_eq!(out.usage.prompt_tokens, 0);
        assert_eq!(out.usage.completion_tokens, 0);
    }

    #[derive(Debug)]
    struct EmptyRecall;

    #[async_trait]
    impl crate::memory::RecallBackend for EmptyRecall {
        async fn recall(&self, _q: &str, _limit: usize) -> Result<Vec<MemoryItem>> {
            Ok(Vec::new())
        }
    }

    #[test]
    fn capability_labels_are_stable() {
        // 这些字符串会进 doctor 输出与历史日志，改动等于破坏可对比性
        assert_eq!(PluginCapability::ChatProvider.label(), "ChatProvider");
        assert_eq!(PluginCapability::Audio.label(), "Audio");
        assert_eq!(PluginCapability::Recall.label(), "Recall");
        assert_eq!(PluginCapability::Tools.label(), "Tools");
        assert_eq!(PluginCapability::Persona.label(), "Persona");
        assert_eq!(PluginCapability::Team.label(), "Team");
        assert_eq!(PluginCapability::all().len(), 6);
    }

    #[test]
    fn config_field_builders() {
        let req = ConfigField::required("base_url", "端点");
        assert!(req.required);
        assert!(!req.secret);

        let secret = ConfigField::optional("api_key", "凭据").secret();
        assert!(!secret.required);
        assert!(secret.secret);
    }

    #[test]
    fn instance_reports_its_own_capability() {
        let chat = PluginInstance::Chat(Arc::new(EchoChat {
            model: "m".into(),
        }));
        assert_eq!(chat.capability(), PluginCapability::ChatProvider);
        assert!(chat.as_chat().is_some());
        // 类型不符时必须返回 None 而不是 panic
        assert!(chat.as_audio().is_none());
        assert!(chat.as_recall().is_none());

        let recall = PluginInstance::Recall(Arc::new(EmptyRecall));
        assert_eq!(recall.capability(), PluginCapability::Recall);
        assert!(recall.as_chat().is_none());
        assert!(recall.as_recall().is_some());
    }

    #[tokio::test]
    async fn chat_json_ext_deserializes_through_dyn() {
        // 关键回归：`ChatJsonExt` 必须对 `dyn ChatProvider` 生效，
        // 否则内核里 `self.chat.chat_json::<T>()` 编译不过。
        let chat: Arc<dyn ChatProvider> = Arc::new(EchoChat {
            model: "m".into(),
        });
        let msgs = vec![Message::user("hi")];
        let value: serde_json::Value = chat.chat_json(&msgs).await.unwrap();
        assert_eq!(value["text"], "hi");
    }

    #[tokio::test]
    async fn chat_json_ext_reports_type_mismatch() {
        #[derive(serde::Deserialize, Debug)]
        struct NeedsNumber {
            #[allow(dead_code)]
            n: u64,
        }
        let chat: Arc<dyn ChatProvider> = Arc::new(EchoChat {
            model: "m".into(),
        });
        let err = chat
            .chat_json::<NeedsNumber>(&[Message::user("x")])
            .await
            .unwrap_err();
        assert!(matches!(err, BrainError::JsonParse { .. }));
    }

    #[tokio::test]
    async fn default_usage_is_zero_not_fabricated() {
        // 只实现 `chat` / `chat_json_value` 的 provider（`EchoChat` 就是），
        // 走默认的 `chat_with_usage` 必须**如实报 0**，不许估一个数。
        //
        // 为什么这条重要：`usage` 会进 `/v1/chat/completions` 的响应，
        // 客户端可能按它计费。编数字比报 0 危险得多 —— 报 0 只是
        // 「我不知道」，编数字是「我在骗你」。
        let chat: Arc<dyn ChatProvider> = Arc::new(EchoChat {
            model: "m".into(),
        });
        let (text, usage) = chat.chat_with_usage(&[Message::user("hi")]).await.unwrap();
        assert_eq!(text, "hi");
        assert_eq!(usage, crate::stats::LlmUsage::default());
        assert_eq!(usage.total(), 0, "默认实现不许编造 token 数");

        let (_v, usage) = chat
            .chat_json_value_with_usage(&[Message::user("hi")])
            .await
            .unwrap();
        assert_eq!(usage.total(), 0);
    }

    #[tokio::test]
    async fn llm_client_reports_real_usage_shape() {
        // `LlmClient` 的 impl 必须真的转调 `chat_with_usage`（而不是走默认实现）。
        // 这里无法发真实请求，但可以验证「它没有退化成默认实现」——
        // 判据：失败时返回的是网络错误而不是成功+零用量。
        let c = crate::llm::LlmClient::new("http://127.0.0.1:1/v1", "k", "m").unwrap();
        let chat: Arc<dyn ChatProvider> = Arc::new(c);
        // 端口 1 必然连不上，应当报错而不是返回 (text, 0)
        let r = chat.chat_with_usage(&[Message::user("x")]).await;
        assert!(r.is_err(), "连不上时应当是错误，而不是零用量成功");
    }

    #[test]
    fn llm_client_can_unsize_to_dyn_chat_provider() {
        // 兼容层的核心机制：`Arc<LlmClient>` → `Arc<dyn ChatProvider>` 必须成立。
        // `Orchestrator::new(llm: Arc<LlmClient>, ..)` 靠的就是这条转换。
        let as_dyn: Arc<dyn ChatProvider> =
            Arc::new(crate::llm::LlmClient::new("http://127.0.0.1:1/v1", "k", "m").unwrap());
        assert_eq!(as_dyn.model(), "m");
        assert_eq!(as_dyn.name(), "openai");
        // `base_url()` 现在回 `Option<String>`（端点可热换，`&str` 活不过
        // 这次调用）。比 `as_deref()` 而不是 `Some("..".to_string())`：
        // 前者在失败时打印的是字符串本身，后者会多一层 `Some("...")` 噪音。
        assert_eq!(as_dyn.base_url().as_deref(), Some("http://127.0.0.1:1/v1"));
    }

    #[test]
    fn instance_debug_shows_impl_name() {
        let chat = PluginInstance::Chat(Arc::new(EchoChat {
            model: "sensenova".into(),
        }));
        let s = format!("{chat:?}");
        assert!(s.contains("Chat"));
        assert!(s.contains("sensenova"));
    }
}
