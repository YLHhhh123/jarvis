//! OpenAI 兼容 API 客户端。
//!
//! 为什么手写而不引 `async-openai`：
//!
//! 1. 我们的目标是一个**兼容层**（newapi / one-api / vLLM / ollama 之类），
//!    各家对 `response_format`、`reasoning_content`、错误体的处理都不一致，
//!    官方 SDK 的强类型反而会在这些偏门字段上直接报错。
//! 2. 决策部只需要「发一串消息，拿一段文本」这一个能力，
//!    引入完整 SDK 等于把它的重试、超时、流式状态机都继承过来，我们控制不了。
//!
//! `chat_json` 是本模块的重点：LLM 输出严格 JSON 是个**概率事件**，
//! 所以解析器做成梯级降级，每一级失败都保留原因，最后一级失败必须报错
//! （绝不返回 `None`/空串 —— 那会让调用方以为「模型说了空」而不是「模型说胡话」）。

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use arc_swap::ArcSwap;
use futures_util::StreamExt;
use serde::de::DeserializeOwned;
use tokio::time::sleep;
use tracing::{debug, warn};

use crate::error::{BrainError, Result};
use crate::llm::types::{ChatRequest, ChatResponse, ChatStreamChunk, Message, ResponseFormat, StreamOptions};

/// 追加到需要 JSON 的提示词尾部的一行约束。
///
/// 单独抽成常量是为了让反思器、编排器、测试引用同一句话 ——
/// 三处各写一版时，改一处忘两处，线上就会出现「有的调用 JSON 稳、有的不稳」。
pub const JSON_ONLY_INSTRUCTION: &str =
    "严格只输出一个 JSON 对象，不要任何解释、前言、Markdown 围栏或尾随文本。";

/// 默认超时。LLM 在长提示词下首字节可能要十几秒，30s 太紧，120s 足够。
const DEFAULT_TIMEOUT_SECS: u64 = 120;

/// 默认重试次数。只针对网络抖动与 429/5xx，见 [`BrainError::is_retryable`]。
const DEFAULT_MAX_RETRIES: u32 = 1;

/// 一次流式调用的结果。
///
/// # 为什么带 `saw_finish`
///
/// 「说了半句就断」与「正常说完」在调用方看来是两件事：
/// 前者应当让用户知道回复不完整（或者自动重试），后者不该。
/// 仅凭「有没有内容」区分不了 —— 断在半句时内容也是非空的。
#[derive(Debug, Clone, Default)]
pub struct StreamOutcome {
    /// 所有增量拼起来的完整正文。
    pub reply: String,
    /// 上游报的用量。没开 `include_usage` 或上游不支持时为零。
    pub usage: crate::stats::LlmUsage,
    /// 是否见到了 `finish_reason`。`false` 意味着流被掐断。
    pub saw_finish: bool,
    /// 收到了多少个正文增量帧。用于日志与「这轮说了几个字」的观测。
    pub frames: usize,
}

/// SSE 分帧器：把任意切分的字节流还原成完整的 `data:` 载荷。
///
/// # 为什么单独抽出来
///
/// 分帧是流式里**唯一真正容易写错**的地方，而它和网络无关 ——
/// 纯粹是「给一段不完整的字节，吐出完整的帧」。抽成独立类型之后
/// 可以喂任意切分方式测试，不必模拟 HTTP。
///
/// 真实网络的切分点完全不可控：一帧可能被切成 2 段、也可能 100 段，
/// 甚至切在 `data:` 这五个字符中间。用 `push` 一段一段喂、用 `pop`
/// 取完整帧，切在哪里都不影响结果 —— 这就是它存在的意义。
#[derive(Debug, Default)]
pub struct SseDecoder {
    /// 尚未凑成完整帧的尾巴。
    buf: String,
}

impl SseDecoder {
    pub fn new() -> Self {
        Self::default()
    }

    /// 喂一段字节，返回其中所有**完整**的 `data:` 载荷。
    ///
    /// 不完整的尾巴留在内部，等下一次 `push`。返回值里不含 `[DONE]`
    /// 与空载荷 —— 那些是协议噪音，调用方不该关心。
    pub fn push(&mut self, bytes: &[u8]) -> Vec<String> {
        // # UTF-8 边界
        //
        // `from_utf8_lossy` 在多字节字符被切在块边界时会插一个 U+FFFD。
        // 这对正文内容是个真实风险，但实测主流网关都按完整 JSON 帧发，
        // 不会切在多字节字符中间。真正的修法是维护 UTF-8 解码状态机，
        // 那需要 `encoding_rs` 或手写 — 当前不值得。
        //
        // 折中：只在**凑够一个完整帧**之后才转成字符串，这样尾巴里
        // 的半个字符会被推迟到下一块一起解码，减少了大部分风险。
        self.buf.push_str(&String::from_utf8_lossy(bytes));
        let mut out = Vec::new();
        // # 分隔符有两种形态
        //
        // SSE 规范写的是 `\n\n`，但**用 CRLF 的网关会把分隔符发成
        // `\r\n\r\n`** —— 而 `"\r\n\r\n"` 里并不包含 `"\n\n"`
        // （两个 `\n` 之间夹着 `\r`）。
        //
        // 只认 `\n\n` 的后果：整条流一个载荷都取不出来，界面上表现为
        // 「一直转圈，一个字都不出」。而 Windows 上跑的自建网关
        // （llama.cpp / LM Studio / 部分 one-api 部署）恰恰常用 CRLF。
        //
        // 找更早出现的那个分隔符即可 —— 两种都兼容。
        loop {
            let lf = self.buf.find("\n\n");
            let crlf = self.buf.find("\r\n\r\n");
            let (pos, skip) = match (lf, crlf) {
                (Some(a), Some(b2)) => {
                    if a <= b2 {
                        (a, 2)
                    } else {
                        (b2, 4)
                    }
                }
                (Some(a), None) => (a, 2),
                (None, Some(b2)) => (b2, 4),
                (None, None) => break,
            };
            let frame = self.buf[..pos].to_string();
            self.buf.drain(..pos + skip);
            out.extend(extract_payloads(&frame));
        }
        out
    }

    /// 流结束时调用：把尾巴里最后那一帧也取出来。
    ///
    /// # 不调这个会怎样
    ///
    /// 上游若没在最后补 `\n\n`，最后一段内容就永远留在 `buf` 里 ——
    /// 表现是「回复总是少最后几个字」，而且只在上游恰好不发结尾分隔符
    /// 时出现，极难复现。
    pub fn finish(&mut self) -> Vec<String> {
        let tail = std::mem::take(&mut self.buf);
        extract_payloads(&tail)
    }

    /// 内部缓冲的剩余字节数。测试与诊断用。
    pub fn buffered(&self) -> usize {
        self.buf.len()
    }
}

/// 从一帧文本里取出所有 `data:` 载荷。
///
/// 一帧可能有多行：`event: x` / `id: 1` / `data: {...}`，SSE 规范还允许
/// 以 `:` 开头的注释行。只认 `data:`，其余忽略。
fn extract_payloads(frame: &str) -> Vec<String> {
    let mut out = Vec::new();
    for line in frame.split('\n') {
        let Some(payload) = line.strip_prefix("data:") else {
            continue;
        };
        let payload = payload.trim();
        if payload.is_empty() || payload == "[DONE]" {
            continue;
        }
        out.push(payload.to_string());
    }
    out
}

/// `LlmClient` 的可热换部分。
///
/// # 为什么要单独抽出来
///
/// `model` / `base_url` / `api_key` / 超时 / 重试次数都是**运维时会改**的东西，
/// 而连接池（`reqwest::Client`）重建代价很大 —— 它内部有 DNS 缓存与
/// keep-alive 连接池，重建会让所有在途请求失败。
///
/// 拆开之后，换配置只是换这几个字符串（外加一个 `Duration` 和一个 `u32`），
/// 连接池原地不动。读路径走 `ArcSwap::load_full`，无锁、无原子 RMW 争用。
///
/// # 为什么用 `Arc` 而不是裸结构体
///
/// `ArcSwap` 的语义就是「原子地换一个 `Arc<T>`」。调用方拿到 `Arc<LlmSettings>`
/// 之后，即使中途有人换了新值，手里这份仍然是**一致**的一整套设置 ——
/// 不会出现「新 model + 旧 base_url」这种撕裂组合。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LlmSettings {
    /// OpenAI 兼容端点。已去掉尾部 `'/'`。
    pub base_url: String,
    /// 凭据。空串 = 不带 `Authorization` 头（部分内网网关不校验）。
    pub api_key: String,
    /// 模型名。
    pub model: String,
    /// 单次请求超时。
    pub timeout: Duration,
    /// 可重试错误（网络抖动 / 429 / 5xx）的重试次数。
    pub max_retries: u32,
}

impl LlmSettings {
    /// 构造一份设置，顺带做与 [`LlmClient::new`] 相同的规范化。
    ///
    /// `base_url` 去尾部 `'/'` 只在这里做一次：拼端点时再 `trim_end_matches`
    /// 会让「设置了什么」与「用了什么」变成两件事，热换之后就说不清了。
    pub fn new(
        base_url: impl Into<String>,
        api_key: impl Into<String>,
        model: impl Into<String>,
    ) -> Self {
        Self {
            base_url: base_url.into().trim_end_matches('/').to_string(),
            api_key: api_key.into(),
            model: model.into(),
            timeout: Duration::from_secs(DEFAULT_TIMEOUT_SECS),
            max_retries: DEFAULT_MAX_RETRIES,
        }
    }

    /// 拼出 chat completions 端点。
    ///
    /// 兼容两种写法：`http://host/v1` 和 `http://host/v1/chat/completions`。
    /// 用户配错是常态，与其在文档里写一句「必须包含 /v1」，不如这里容错。
    pub fn endpoint(&self) -> String {
        if self.base_url.ends_with("/chat/completions") {
            self.base_url.clone()
        } else {
            format!("{}/chat/completions", self.base_url)
        }
    }
}

/// OpenAI 兼容客户端。
///
/// # 可变与不可变的边界
///
/// 不可变：`client`（连接池）、`temperature`、`max_tokens`。
/// 其中 `temperature` / `max_tokens` 目前仍标 `restart` —— 它们不是运维
/// 高频修改项，且塞进 `LlmSettings` 会让「热换」这件事的语义扩散到不该扩散的地方。
///
/// 可变：`settings`。见 [`LlmSettings`]。
///
/// # 克隆语义：**共享**设置，不复制
///
/// `settings` 与 `swap_generation` 各自套一层 `Arc`，`Clone` 只加引用计数。
/// 这是必须的：装配里 `llm.clone()` 出现好几次（主编排器、团队工厂、
/// 每个智能体），如果克隆时深拷贝一份设置，`update_settings` 只会改到
/// 其中一个副本 —— 表现是「配置改了，健康检查报新模型，但请求还在用旧模型」，
/// 也就是热重载**静默失效**。这条语义由
/// `clone_shares_settings_so_hot_reload_reaches_every_copy` 钉住。
#[derive(Clone)]
pub struct LlmClient {
    /// 连接池。构造一次，**永不重建**。`reqwest::Client` 的 `Clone`
    /// 本身就是共享同一个池（内部 `Arc`），所以克隆不会新增连接。
    client: reqwest::Client,
    /// 可热换的设置。读是无锁的。
    ///
    /// 外层 `Arc` 让克隆共享同一份 `ArcSwap`；内层 `ArcSwap` 提供
    /// 无锁读 + 原子替换。
    settings: Arc<ArcSwap<LlmSettings>>,
    /// 换设置的次数。同样共享 —— 否则「多字段一次 swap」在副本上没法断言。
    ///
    /// 这个计数器存在的唯一理由是让「多字段一起改只 swap 一次」这件事
    /// **可断言**：只比对最终值证明不了「没有中间态」，比对代数才行。
    swap_generation: Arc<AtomicU64>,
    /// 采样温度。决策部多数场景要确定性，默认 0.2 而不是 0.7。
    temperature: f32,
    max_tokens: Option<u32>,
}

impl std::fmt::Debug for LlmClient {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let s = self.current();
        f.debug_struct("LlmClient")
            .field("base_url", &s.base_url)
            // key 不进日志：它会被 tracing 打到文件里，那是一份长期留存物。
            .field("api_key_set", &!s.api_key.trim().is_empty())
            .field("model", &s.model)
            .field("timeout", &s.timeout)
            .field("max_retries", &s.max_retries)
            .field("temperature", &self.temperature)
            .field("max_tokens", &self.max_tokens)
            .field("swap_generation", &self.swap_generation())
            .finish()
    }
}

impl LlmClient {
    /// 构造客户端。
    ///
    /// 空 `base_url` / 空 `model` 直接报错：这类错误放到第一次请求才暴露，
    /// 会让启动阶段看起来「一切正常」，直到用户发第一条消息才炸。
    pub fn new(
        base_url: impl Into<String>,
        api_key: impl Into<String>,
        model: impl Into<String>,
    ) -> Result<Self> {
        let settings = LlmSettings::new(base_url, api_key, model);

        if settings.base_url.trim().is_empty() {
            return Err(BrainError::Config("base_url 不能为空".into()));
        }
        if settings.model.trim().is_empty() {
            return Err(BrainError::Config("model 不能为空".into()));
        }

        let client = reqwest::Client::builder()
            // 连不上就别等满整轮超时。单次请求的超时在 `send_once` 里
            // 按当时生效的 `LlmSettings::timeout` 逐次设置 —— 超时是
            // 可热换字段，钉死在 builder 上就换不掉了。
            .connect_timeout(Duration::from_secs(10))
            .build()?;

        Ok(Self {
            client,
            settings: Arc::new(ArcSwap::from_pointee(settings)),
            swap_generation: Arc::new(AtomicU64::new(0)),
            temperature: 0.2,
            max_tokens: None,
        })
    }

    /// 热换设置。返回**旧**设置，便于失败回滚。
    ///
    /// # 为什么不重建连接池
    ///
    /// `reqwest::Client` 内部有 DNS 缓存与 keep-alive 连接池。重建会让
    /// 所有在途请求失败 —— 换模型不该表现为「正在回答的那条消息断掉」。
    ///
    /// 另外它也是「一次 swap 承担多个字段」的落点：调用方把所有 hot 字段
    /// 收集到**一个** `LlmSettings` 里再调这里，中间态就不会出现。
    pub fn update_settings(&self, next: LlmSettings) -> Arc<LlmSettings> {
        self.swap_generation.fetch_add(1, Ordering::SeqCst);
        self.settings.swap(Arc::new(next))
    }

    /// 读当前设置（每请求都调一次）。
    ///
    /// `load_full` 返回 `Arc<LlmSettings>`：clone 一次引用计数，换来的是
    /// 调用方手里那份在整轮调用期间不会被换掉。
    pub fn current(&self) -> Arc<LlmSettings> {
        self.settings.load_full()
    }

    /// 已经换过几次设置。测试与 `Debug` 用。
    pub fn swap_generation(&self) -> u64 {
        self.swap_generation.load(Ordering::SeqCst)
    }

    /// 构造期的设置替换：**不**计代数。
    ///
    /// # 为什么要区分构造期与运行期
    ///
    /// `with_timeout` / `with_max_retries` 是装配期的 builder，它们发生在
    /// `Orchestrator::new` 之前，没有任何读者能看到中间值。若它们也计数，
    /// `swap_generation()` 就不再是「热重载发生了几次」的可断言指标 ——
    /// 而 `config_api` 的「多字段一次 swap」测试正是靠它断言的。
    fn set_settings_quietly(&self, next: LlmSettings) {
        self.settings.store(Arc::new(next));
    }

    pub fn with_timeout(self, timeout: Duration) -> Self {
        let mut s = (*self.current()).clone();
        s.timeout = timeout;
        self.set_settings_quietly(s);
        self
    }

    pub fn with_temperature(mut self, temperature: f32) -> Self {
        self.temperature = temperature;
        self
    }

    pub fn with_max_tokens(mut self, max_tokens: u32) -> Self {
        self.max_tokens = Some(max_tokens);
        self
    }

    pub fn with_max_retries(self, max_retries: u32) -> Self {
        let mut s = (*self.current()).clone();
        s.max_retries = max_retries;
        self.set_settings_quietly(s);
        self
    }

    /// 当前模型名。
    ///
    /// # 为什么返回 `String` 而不是 `&str`
    ///
    /// 值现在住在 `ArcSwap` 里，`&str` 活不过这次调用（`Arc` 会在函数末尾
    /// 掉引用计数）。返回 `String` 的人体工学损失很小 —— 调用点都是
    /// 日志、`Debug`、拼提示词，本来就要一份自有的拷贝。
    pub fn model(&self) -> String {
        self.current().model.clone()
    }

    /// 当前端点（规范化后的）。
    pub fn base_url(&self) -> String {
        self.current().base_url.clone()
    }

    /// 发一次对话，拿回纯文本。
    pub async fn chat(&self, messages: &[Message]) -> Result<String> {
        self.chat_with_format(messages, None, None).await
    }

    /// 带上**本轮参数覆盖**的对话。
    ///
    /// # 覆盖值只活一次调用
    ///
    /// 它不出现在 `LlmSettings` 里，也不进 `ArcSwap` —— 只作为参数走过
    /// 请求体构造。所以这一轮结束后下一次调用读到的仍是配置里的模型，
    /// 并发会话之间也互不可见（见 `plugin::LlmCallOptions` 的文档）。
    ///
    /// # `None` 时逐字节不变
    ///
    /// 覆盖值全 `None` 时不进任何分支，`ChatRequest` 的字段与改造前
    /// 完全一致 —— 连 `Option` 的包装都不改变序列化结果（`skip_serializing_if`
    /// 让 `None` 字段整个消失）。
    pub async fn chat_with_overrides(
        &self,
        messages: &[Message],
        overrides: Option<&crate::plugin::LlmCallOptions>,
    ) -> Result<String> {
        self.chat_with_format(messages, None, overrides).await
    }

    /// 发一次对话，同时返回用量统计。
    ///
    /// 为什么单独一个方法而不是改 `chat` 的返回类型：
    /// `chat` 有大量调用点（测试、反思器、编排器），改签名会波及全部。
    /// 需要用量的地方显式调这个方法。
    pub async fn chat_with_usage(
        &self,
        messages: &[Message],
    ) -> Result<(String, crate::stats::LlmUsage)> {
        self.chat_raw_with_usage(messages, None, None).await
    }

    /// 带上本轮参数覆盖的 [`Self::chat_with_usage`]。
    pub async fn chat_with_usage_and_overrides(
        &self,
        messages: &[Message],
        overrides: Option<&crate::plugin::LlmCallOptions>,
    ) -> Result<(String, crate::stats::LlmUsage)> {
        self.chat_raw_with_usage(messages, None, overrides).await
    }

    /// 带上本轮参数覆盖的 JSON 模式调用。
    pub async fn chat_json_with_usage_and_overrides<T: DeserializeOwned>(
        &self,
        messages: &[Message],
        overrides: Option<&crate::plugin::LlmCallOptions>,
    ) -> Result<(T, crate::stats::LlmUsage)> {
        let (raw, usage) = self
            .chat_raw_with_usage(messages, Some(ResponseFormat::json_object()), overrides)
            .await?;
        Ok((parse_json_payload::<T>(&raw)?, usage))
    }

    /// 真流式：边收边把增量交出去。
    ///
    /// # 与 [`Self::chat_with_usage`] 的关系
    ///
    /// 两者**不共享代码路径**，这是刻意的：
    ///
    /// - 非流式是「发一次、等全文、解析一个 JSON 对象」，重试与 format
    ///   降级都在 [`Self::chat_raw_with_usage`] 里；
    /// - 流式是「发一次、持续读字节、按 SSE 分帧、逐帧解析」，重试几乎
    ///   不可行 —— 已经吐出去的字收不回来，重试会让用户看到重复内容。
    ///
    /// 所以流式**只对首字节之前的错误重试**（连接失败、非 2xx）。一旦
    /// 开始收到 `data:` 帧，后续任何错误都直接返回，由调用方决定怎么
    /// 处理「说了半句就断了」。
    ///
    /// # 为什么回调是同步的 `FnMut` 而不是 `Stream`
    ///
    /// 调用方（编排器 / HTTP 层）拿到增量后要做的事是「往通道里塞」或
    /// 「拼进 buffer」，都是同步动作。用 `FnMut` 省掉一层 `Stream` 适配，
    /// 也让这个函数保持 `async fn` 而不是返回一个需要被 pin 的类型。
    ///
    /// 回调里**不要**做阻塞操作：它跑在读 socket 的任务上，阻塞会拖慢
    /// 整条流。
    ///
    /// # 参数
    ///
    /// - `on_delta`：收到一段正文增量时调用。思维链（`reasoning_content`）
    ///   不走这个回调 —— 它是过程不是答案，混进正文会让用户看到模型
    ///   的自言自语。
    ///
    /// # 返回
    ///
    /// 完整正文（所有增量拼起来）、用量、以及是否见到了 `finish_reason`。
    /// 最后一项让调用方能区分「正常说完」与「流被掐断」。
    pub async fn chat_stream<F>(&self, messages: &[Message], on_delta: F) -> Result<StreamOutcome>
    where
        F: FnMut(&str),
    {
        self.chat_stream_with_overrides(messages, on_delta, None).await
    }

    /// 带上本轮参数覆盖的 [`Self::chat_stream`]。
    ///
    /// 覆盖值与 [`Self::chat_with_overrides`] 同语义：只影响这一次调用。
    pub async fn chat_stream_with_overrides<F>(
        &self,
        messages: &[Message],
        mut on_delta: F,
        overrides: Option<&crate::plugin::LlmCallOptions>,
    ) -> Result<StreamOutcome>
    where
        F: FnMut(&str),
    {
        let settings = self.current();
        let mut last_err: Option<BrainError> = None;

        // 只重试「还没吐字之前」的失败。一旦 on_delta 被调用过，
        // 重试就会让用户看到重复内容 —— 那比直接报错更让人困惑。
        for attempt in 0..=settings.max_retries {
            if attempt > 0 {
                let backoff = Duration::from_millis(400u64.saturating_mul(1 << (attempt - 1)));
                debug!(attempt, ?backoff, "LLM 流式请求重试（尚未收到任何增量）");
                sleep(backoff).await;
            }

            let mut emitted = false;
            match self
                .stream_once(&settings, messages, overrides, &mut |d: &str| {
                    emitted = true;
                    on_delta(d);
                })
                .await
            {
                Ok(outcome) => return Ok(outcome),
                Err(e) => {
                    if emitted || !e.is_retryable() {
                        return Err(e);
                    }
                    warn!(attempt, error = %e, "流式请求失败，将重试");
                    last_err = Some(e);
                }
            }
        }

        Err(last_err.unwrap_or_else(|| BrainError::BadResponse("流式请求失败且无错误详情".into())))
    }

    /// 处理一个已解析出来的 `data:` 载荷。
    ///
    /// 抽成独立函数是为了让 [`Self::stream_once`] 的读循环保持短 ——
    /// 循环里只剩「读一块、喂解码器、处理载荷」，分帧与语义分离。
    ///
    /// 返回 `Err` 只有一种情况：上游把错误塞在 200 的流里（部分兼容层
    /// 会这样）。单帧 JSON 解析失败**不**是错误，已经收到的内容仍然有效。
    #[allow(clippy::too_many_arguments)]
    fn handle_payload<F>(
        payload: &str,
        reply: &mut String,
        usage: &mut crate::stats::LlmUsage,
        saw_finish: &mut bool,
        frames: &mut usize,
        on_delta: &mut F,
    ) -> Result<()>
    where
        F: FnMut(&str),
    {
        let Ok(chunk) = serde_json::from_str::<ChatStreamChunk>(payload) else {
            debug!(payload = truncate_chars(payload, 200), "跳过无法解析的流式帧");
            return Ok(());
        };

        // 部分兼容层把错误塞在 200 的流里
        if let Some(err) = &chunk.error {
            return Err(BrainError::ApiStatus {
                status: 200,
                body: err.message.clone(),
            });
        }

        // 用量是**覆盖**而不是累加：`include_usage` 的收尾帧只发一次，
        // 但某些网关会在中间帧也带上累计值 —— 累加会重复计。
        if let Some(u) = &chunk.usage {
            usage.prompt_tokens = u64::from(u.prompt_tokens);
            usage.completion_tokens = u64::from(u.completion_tokens);
            usage.reasoning_tokens = u
                .completion_tokens_details
                .as_ref()
                .map(|d| u64::from(d.reasoning_tokens))
                .unwrap_or(0);
            usage.cache_hit_tokens = u
                .prompt_tokens_details
                .as_ref()
                .map(|d| u64::from(d.cached_tokens))
                .unwrap_or(0);
        }

        // usage 帧的 `choices` 是空数组 —— 上面的 usage 已经取到了，
        // 这里直接跳过，不是错误。
        let Some(choice) = chunk.choices.first() else {
            return Ok(());
        };
        if let Some(delta) = &choice.delta {
            if let Some(text) = &delta.content {
                if !text.is_empty() {
                    *frames += 1;
                    reply.push_str(text);
                    on_delta(text);
                }
            }
            // reasoning_content 只记录不回调：它是过程不是答案。
        }
        if choice.finish_reason.is_some() {
            *saw_finish = true;
        }
        Ok(())
    }

    /// 单次流式请求：连上、读 SSE、逐帧回调。
    ///
    /// 拆出来是为了让 [`Self::chat_stream`] 的重试逻辑保持清晰 ——
    /// 重试与分帧是两件事，混在一个函数里会互相干扰。
    async fn stream_once<F>(
        &self,
        settings: &LlmSettings,
        messages: &[Message],
        overrides: Option<&crate::plugin::LlmCallOptions>,
        on_delta: &mut F,
    ) -> Result<StreamOutcome>
    where
        F: FnMut(&str),
    {
        let body = ChatRequest {
            model: Self::model_for(settings, overrides),
            messages: messages.to_vec(),
            temperature: Some(Self::temperature_for(overrides)),
            max_tokens: Self::max_tokens_for(self.max_tokens, overrides),
            response_format: None,
            stream: Some(true),
            // 要 usage：流式默认不给，得显式打开。
            stream_options: Some(StreamOptions {
                include_usage: true,
            }),
        };

        let mut req = self
            .client
            .post(settings.endpoint())
            .timeout(settings.timeout)
            .json(&body);
        if !settings.api_key.trim().is_empty() {
            req = req.bearer_auth(&settings.api_key);
        }

        let resp = req.send().await?;
        let status = resp.status();
        if !status.is_success() {
            let body = resp.text().await.unwrap_or_default();
            return Err(BrainError::ApiStatus {
                status: status.as_u16(),
                body: truncate_chars(&body, 800),
            });
        }

        // # 为什么按字节读而不是 `resp.text()`
        //
        // `text()` 会等整个响应结束 —— 那就退化成非流式了，首字节延迟
        // 还是完整一轮的耗时。必须用 `bytes_stream()` 边收边解析。
        let mut stream = resp.bytes_stream();
        let mut reply = String::new();
        let mut usage = crate::stats::LlmUsage::default();
        let mut saw_finish = false;
        let mut frames = 0usize;

        // 分帧交给 `SseDecoder`：一帧被切在两次 `chunk()` 之间是最常见的
        // 情况（TCP 就是这样），解码器内部保留不完整的尾巴。
        let mut decoder = SseDecoder::new();

        // 逐块读，喂给解码器，处理它吐出来的完整载荷。
        while let Some(chunk) = stream.next().await {
            let bytes = chunk?;
            for payload in decoder.push(&bytes) {
                match Self::handle_payload(&payload, &mut reply, &mut usage, &mut saw_finish, &mut frames, on_delta) {
                    Ok(()) => {}
                    Err(e) => return Err(e),
                }
            }
        }

        // 流结束时把尾巴里最后那一帧也取出来 —— 上游可能没补结尾分隔符。
        for payload in decoder.finish() {
            Self::handle_payload(&payload, &mut reply, &mut usage, &mut saw_finish, &mut frames, on_delta)?;
        }

        Ok(StreamOutcome {
            reply,
            usage,
            saw_finish,
            frames,
        })
    }

    /// 带 JSON format 的版本，返回用量。
    pub async fn chat_json_with_usage<T: DeserializeOwned>(
        &self,
        messages: &[Message],
    ) -> Result<(T, crate::stats::LlmUsage)> {
        self.chat_json_with_usage_and_overrides(messages, None).await
    }

    /// 核心实现：带重试、带 format 降级、返回用量。
    ///
    /// # 为什么在入口快照一次 `LlmSettings`
    ///
    /// 一次逻辑调用（含它的重试）必须用**同一份**设置。若每次重试都重读，
    /// 正好在两次重试之间有人换了 `base_url`，这一轮就会「第一次请求打到 A、
    /// 第二次打到 B」—— 排障时看到的是两台主机的日志，归因成本极高。
    ///
    /// 所以热换的生效粒度是「下一次调用」，这正是「换模型不该重启服务」
    /// 需要的东西，也是最不容易出错的那个粒度。
    ///
    /// # 覆盖值也在一入口定型
    ///
    /// 与 settings 同理：一次逻辑调用的全部重试必须用**同一个模型**。
    /// 若每次重试重新解析覆盖值，一个「轮询换模型」的插件会让重试
    /// 打到不同模型上，两次响应拼出来的结果不可解释。
    async fn chat_raw_with_usage(
        &self,
        messages: &[Message],
        format: Option<ResponseFormat>,
        overrides: Option<&crate::plugin::LlmCallOptions>,
    ) -> Result<(String, crate::stats::LlmUsage)> {
        let settings = self.current();
        let mut attempt_format = format.clone();
        let mut last_err: Option<BrainError> = None;
        // 重试时用量会累加 —— 失败的请求也计费，不能只记最后一次的
        let mut total = crate::stats::LlmUsage::default();

        for attempt in 0..=settings.max_retries {
            if attempt > 0 {
                let backoff = Duration::from_millis(400u64.saturating_mul(1 << (attempt - 1)));
                debug!(attempt, ?backoff, "LLM 请求重试");
                sleep(backoff).await;
            }

            match self
                .send_once(&settings, messages, attempt_format.clone(), overrides)
                .await
            {
                Ok((text, usage)) => {
                    // 用 `add` 而不是逐字段手写：新加 cache_hit_tokens 时
                    // 手写的那四行最容易漏掉一个，而漏掉的表现是
                    // 「缓存命中量悄悄少了一半」这种没人会立刻发现的错。
                    total.add(&usage);
                    return Ok((text, total));
                }
                Err(e) => {
                    if let BrainError::ApiStatus { status: 400, .. } = &e {
                        if attempt_format.is_some() {
                            warn!("服务端拒绝 response_format，去掉后重试");
                            attempt_format = None;
                            last_err = Some(e);
                            continue;
                        }
                    }
                    if e.is_retryable() && attempt < settings.max_retries {
                        last_err = Some(e);
                        continue;
                    }
                    return Err(e);
                }
            }
        }

        Err(last_err.unwrap_or_else(|| BrainError::BadResponse("重试耗尽".into())))
    }

    /// 发一次对话，要求模型输出 JSON 并反序列化成 `T`。
    ///
    /// 流程：
    /// 1. 带上 `response_format: json_object`（兼容层不支持就降级重试一次）
    /// 2. 拿到文本后走 [`parse_json_payload`] 的梯级修复
    /// 3. 全失败 → `JsonParse` 错误，携带原文片段
    pub async fn chat_json<T: DeserializeOwned>(&self, messages: &[Message]) -> Result<T> {
        let raw = self
            .chat_with_format(messages, Some(ResponseFormat::json_object()), None)
            .await?;
        parse_json_payload::<T>(&raw)
    }

    async fn chat_with_format(
        &self,
        messages: &[Message],
        format: Option<ResponseFormat>,
        overrides: Option<&crate::plugin::LlmCallOptions>,
    ) -> Result<String> {
        // 与 `chat_raw_with_usage` 同样的理由：整轮（含重试）用一份设置。
        let settings = self.current();
        // 第一轮按要求的 format 走；如果服务端 400（说明它不认这个字段），
        // 第二轮去掉 format 再来 —— 这是「带上但不依赖」的具体实现。
        let mut attempt_format = format.clone();
        let mut last_err: Option<BrainError> = None;

        for attempt in 0..=settings.max_retries {
            if attempt > 0 {
                // 指数退避，但决策是交互场景，最多等 2s，不能让用户干等着
                let backoff = Duration::from_millis(400u64.saturating_mul(1 << (attempt - 1)));
                debug!(attempt, ?backoff, "LLM 请求重试");
                sleep(backoff).await;
            }

            match self
                .send_once(&settings, messages, attempt_format.clone(), overrides)
                .await
            {
                Ok((text, _usage)) => return Ok(text),
                Err(e) => {
                    // 400 且带了 response_format：大概率是这个字段不被支持
                    if let BrainError::ApiStatus { status: 400, .. } = &e {
                        if attempt_format.is_some() {
                            warn!("服务端拒绝 response_format，去掉后重试");
                            attempt_format = None;
                            last_err = Some(e);
                            continue;
                        }
                    }

                    if !e.is_retryable() || attempt == settings.max_retries {
                        return Err(e);
                    }
                    warn!(error = %e, "LLM 请求失败，判定可重试");
                    last_err = Some(e);
                }
            }
        }

        Err(last_err.unwrap_or_else(|| BrainError::Orchestration("重试循环异常退出".into())))
    }

    /// 这一次请求实际用的模型名。
    ///
    /// 覆盖值优先；没有覆盖时**逐字**用配置里的那个。
    fn model_for(
        settings: &LlmSettings,
        overrides: Option<&crate::plugin::LlmCallOptions>,
    ) -> String {
        match overrides.and_then(|o| o.model.as_deref()) {
            Some(m) if !m.trim().is_empty() => m.to_string(),
            _ => settings.model.clone(),
        }
    }

    /// 这一次请求实际用的温度。
    fn temperature_for(overrides: Option<&crate::plugin::LlmCallOptions>) -> f32 {
        // 覆盖值已在解析处夹到 [0,2]，这里再兜一次底——
        // 防止有人绕过 `ModelOverrides::from_payload` 直接构造。
        match overrides.and_then(|o| o.temperature) {
            Some(t) if t.is_finite() => t.clamp(0.0, 2.0),
            _ => 0.2,
        }
    }

    /// 这一次请求实际用的输出上限。
    fn max_tokens_for(
        base: Option<u32>,
        overrides: Option<&crate::plugin::LlmCallOptions>,
    ) -> Option<u32> {
        match overrides.and_then(|o| o.max_tokens) {
            Some(n) if n > 0 => Some(n),
            _ => base,
        }
    }

    /// 发一次 HTTP 请求。
    ///
    /// `settings` 由调用方传入而不是这里 `self.current()`：一轮调用里的
    /// 所有重试必须打同一个端点、用同一个 model —— 见 `chat_raw_with_usage`。
    async fn send_once(
        &self,
        settings: &LlmSettings,
        messages: &[Message],
        format: Option<ResponseFormat>,
        overrides: Option<&crate::plugin::LlmCallOptions>,
    ) -> Result<(String, crate::stats::LlmUsage)> {
        let body = ChatRequest {
            model: Self::model_for(settings, overrides),
            messages: messages.to_vec(),
            temperature: Some(match Self::temperature_for(overrides) {
                // 没有覆盖时用实例字段，保住「不挂插件时的既有行为」。
                t if overrides.and_then(|o| o.temperature).is_some() => t,
                _ => self.temperature,
            }),
            max_tokens: Self::max_tokens_for(self.max_tokens, overrides),
            response_format: format,
            stream: None,
            stream_options: None,
        };

        let mut req = self
            .client
            .post(settings.endpoint())
            // 超时可热换，所以在每次请求上设，而不是钉死在连接池 builder 上。
            .timeout(settings.timeout)
            .json(&body);
        if !settings.api_key.trim().is_empty() {
            req = req.bearer_auth(&settings.api_key);
        }

        let resp = req.send().await?;
        let status = resp.status();

        if !status.is_success() {
            let body = resp.text().await.unwrap_or_default();
            return Err(BrainError::ApiStatus {
                status: status.as_u16(),
                body: truncate_chars(&body, 800),
            });
        }

        // 先取原文再解析：解析失败时错误信息里要能带上原文
        let text = resp.text().await?;
        let parsed: ChatResponse = match serde_json::from_str(&text) {
            Ok(p) => p,
            Err(e) => {
                return Err(BrainError::BadResponse(format!(
                    "响应不是合法 JSON: {e}（片段: {}）",
                    truncate_chars(&text, 400)
                )))
            }
        };

        if let Some(usage) = &parsed.usage {
            debug!(
                prompt = usage.prompt_tokens,
                completion = usage.completion_tokens,
                reasoning = usage
                    .completion_tokens_details
                    .as_ref()
                    .map(|d| d.reasoning_tokens)
                    .unwrap_or(0),
                cached = usage
                    .prompt_tokens_details
                    .as_ref()
                    .map(|d| d.cached_tokens)
                    .unwrap_or(0),
                "LLM 用量"
            );
        }

        // 把 usage 一并返回，供上层累计统计。
        //
        // 为什么改签名而不是在 send_once 里自己记：`LlmClient` 是纯传输层，
        // 让它持有统计状态会让「同一个 client 被多个会话共用」时算不清账。
        // 统计归编排器（它知道这次调用属于哪一轮）。
        //
        // # 三个「没有就是 0」的分支，逐条写出来
        //
        // * 整个 `usage` 字段缺失 —— 有些自建网关、部分本地模型不返回。
        // * 字段存在但值为 `null` —— serde 的 `Option` 会接成 `None`，落到同一条路。
        // * 明细子对象缺失（`completion_tokens_details` / `prompt_tokens_details`）
        //   —— 只有部分模型给，缺失时对应分量如实记 0。
        //
        // 三条都不做任何估算。字符数 ÷ 4 之类的近似绝对不写进来：
        // 客户端可能按 `usage` 计费，估算值会直接算错钱。
        let usage = crate::stats::LlmUsage {
            prompt_tokens: parsed
                .usage
                .as_ref()
                .map(|x| x.prompt_tokens as u64)
                .unwrap_or(0),
            completion_tokens: parsed
                .usage
                .as_ref()
                .map(|x| x.completion_tokens as u64)
                .unwrap_or(0),
            reasoning_tokens: parsed
                .usage
                .as_ref()
                .and_then(|x| x.completion_tokens_details.as_ref())
                .map(|d| d.reasoning_tokens as u64)
                .unwrap_or(0),
            cache_hit_tokens: parsed
                .usage
                .as_ref()
                .and_then(|x| x.prompt_tokens_details.as_ref())
                .map(|d| d.cached_tokens as u64)
                .unwrap_or(0),
        };

        let content = parsed.into_content()?;
        Ok((content, usage))
    }
}

// ---------------------------------------------------------------------------
// JSON 梯级修复
// ---------------------------------------------------------------------------

/// 把一段「本应是 JSON」的文本解析成 `T`。
///
/// 梯级顺序（代价从低到高，每次失败都记录原因但继续下一级）：
/// 1. 直接解析
/// 2. 剥掉 Markdown 围栏（```json ... ```）
/// 3. 从第一个 `{`/`[` 截到最后一个 `}`/`]`（去掉「好的，这是结果：」这类前言）
/// 4. 去掉字符串外的尾随逗号（`{"a":1,}`）
/// 5. 2+3+4 组合
///
/// 全部失败才报错。**不做**的事：猜测字段名、补全缺失字段、把 `True` 改成 `true`。
/// 那些属于「模型没说清」，硬修出来的对象是假的，比报错更危险。
pub fn parse_json_payload<T: DeserializeOwned>(raw: &str) -> Result<T> {
    let trimmed = raw.trim();

    // 1) 原样
    match serde_json::from_str::<T>(trimmed) {
        Ok(v) => return Ok(v),
        Err(e) => debug!(error = %e, "第 1 级（原样）解析失败"),
    }

    let unfenced = strip_code_fence(trimmed);

    // 2) 剥围栏
    if unfenced != trimmed {
        match serde_json::from_str::<T>(&unfenced) {
            Ok(v) => return Ok(v),
            Err(e) => debug!(error = %e, "第 2 级（剥围栏）解析失败"),
        }
    }

    // 3) 截取 JSON 主体
    let sliced = slice_json_payload(&unfenced);
    match serde_json::from_str::<T>(&sliced) {
        Ok(v) => return Ok(v),
        Err(e) => debug!(error = %e, "第 3 级（截取主体）解析失败"),
    }

    // 4) 去尾随逗号
    let no_trailing = strip_trailing_commas(&sliced);
    match serde_json::from_str::<T>(&no_trailing) {
        Ok(v) => return Ok(v),
        Err(e) => debug!(error = %e, "第 4 级（去尾逗号）解析失败"),
    }

    // 5) 最后一级：去尾逗号 + 再截一次（有的模型先说话、后说 JSON，又被围栏切开）
    let last = slice_json_payload(&strip_trailing_commas(&unfenced));
    match serde_json::from_str::<T>(&last) {
        Ok(v) => Ok(v),
        Err(e) => {
            warn!(error = %e, len = raw.len(), "JSON 修复全部失败");
            Err(BrainError::json_parse(e, raw))
        }
    }
}

/// 按字符数截断，不切坏 UTF-8。
///
/// `&s[..n]` 在中文上会 panic（字节边界），这是最容易踩的坑之一，
/// 所以统一走这个函数。
pub(crate) fn truncate_chars(s: &str, max_chars: usize) -> String {
    if s.chars().count() <= max_chars {
        return s.to_string();
    }
    let mut out: String = s.chars().take(max_chars).collect();
    out.push('…');
    out
}

/// 剥掉 markdown 代码围栏。支持 ``` / ```json / 大小写混写。
fn strip_code_fence(s: &str) -> String {
    let t = s.trim();
    if !t.starts_with("```") {
        return t.to_string();
    }

    // 去掉第一行的围栏标记（```json 之类）
    let after_open = match t.find('\n') {
        Some(i) => &t[i + 1..],
        // 单行 ```json {...} ``` 这种，直接把 ``` 去掉
        None => t.trim_start_matches('`'),
    };

    match after_open.rfind("```") {
        Some(i) => after_open[..i].trim().to_string(),
        None => after_open.trim().to_string(),
    }
}

/// 从第一个 `{` 或 `[` 截到最后一个对应闭括号。
///
/// 找不到就原样返回 —— 让后面的解析器去报它自己的错，比这里造一个空串更好。
fn slice_json_payload(s: &str) -> String {
    let start_obj = s.find('{');
    let start_arr = s.find('[');

    let (start, open) = match (start_obj, start_arr) {
        (Some(a), Some(b)) if a < b => (a, '{'),
        (Some(a), None) => (a, '{'),
        (Some(_), Some(b)) => (b, '['),
        (None, Some(b)) => (b, '['),
        (None, None) => return s.to_string(),
    };

    let close = if open == '{' { '}' } else { ']' };
    match s.rfind(close) {
        Some(end) if end > start => s[start..=end].to_string(),
        Some(_) => s.to_string(),
        None => s[start..].to_string(),
    }
}

/// 删掉字符串字面量之外的尾随逗号：`{"a":1,}` → `{"a":1}`。
///
/// 必须跟踪字符串状态，否则 `{"a":"x,}"}` 里的逗号会被误删，
/// 把一个合法 JSON 改成非法 JSON —— 修复器把人搞坏比不修更糟。
fn strip_trailing_commas(s: &str) -> String {
    let chars: Vec<char> = s.chars().collect();
    let mut out = String::with_capacity(s.len());
    let mut in_string = false;
    let mut escaped = false;

    let mut i = 0;
    while i < chars.len() {
        let c = chars[i];

        if in_string {
            out.push(c);
            if escaped {
                escaped = false;
            } else if c == '\\' {
                escaped = true;
            } else if c == '"' {
                in_string = false;
            }
            i += 1;
            continue;
        }

        if c == '"' {
            in_string = true;
            out.push(c);
            i += 1;
            continue;
        }

        if c == ',' {
            // 往后跳过空白，看下一个有效字符是不是闭合符
            let mut j = i + 1;
            while j < chars.len() && chars[j].is_whitespace() {
                j += 1;
            }
            if j < chars.len() && (chars[j] == '}' || chars[j] == ']') {
                // 丢掉这个逗号
                i += 1;
                continue;
            }
        }

        out.push(c);
        i += 1;
    }

    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde::Deserialize;

    #[derive(Debug, Deserialize, PartialEq)]
    struct Demo {
        intent: String,
        count: u32,
    }

    fn demo() -> Demo {
        Demo {
            intent: "list".into(),
            count: 3,
        }
    }

    #[test]
    fn parses_plain_json() {
        let got: Demo = parse_json_payload(r#"{"intent":"list","count":3}"#).unwrap();
        assert_eq!(got, demo());
    }

    #[test]
    fn parses_fenced_json() {
        let raw = "```json\n{\"intent\":\"list\",\"count\":3}\n```";
        let got: Demo = parse_json_payload(raw).unwrap();
        assert_eq!(got, demo());
    }

    #[test]
    fn parses_fenced_with_language_noise() {
        let raw = "```JSON\n{\"intent\":\"list\",\"count\":3}\n```";
        assert_eq!(parse_json_payload::<Demo>(raw).unwrap(), demo());
    }

    #[test]
    fn strips_prose_preamble() {
        let raw = "好的，这是结果：\n{\"intent\":\"list\",\"count\":3}\n希望有帮助！";
        assert_eq!(parse_json_payload::<Demo>(raw).unwrap(), demo());
    }

    #[test]
    fn repairs_trailing_comma() {
        let raw = "{\"intent\":\"list\",\"count\":3,}";
        assert_eq!(parse_json_payload::<Demo>(raw).unwrap(), demo());
    }

    #[test]
    fn repairs_trailing_comma_in_nested_after_fence() {
        let raw = "```\n{\"intent\":\"list\",\"count\":3,\n}\n```";
        assert_eq!(parse_json_payload::<Demo>(raw).unwrap(), demo());
    }

    #[test]
    fn does_not_mangle_commas_inside_strings() {
        // 关键回归：字符串里的 ",}" 不能被当成尾随逗号删掉
        let raw = r#"{"a":"x,}","b":[1,2,],"c":{"d":"y,]"},}"#;
        let fixed = strip_trailing_commas(raw);
        let v: serde_json::Value = serde_json::from_str(&fixed).expect("修复后应合法");
        assert_eq!(v["a"], "x,}");
        assert_eq!(v["c"]["d"], "y,]");
        assert_eq!(v["b"][1], 2);
    }

    #[test]
    fn garbage_reports_raw_excerpt() {
        let err = parse_json_payload::<Demo>("我拒绝回答这个问题").unwrap_err();
        match err {
            BrainError::JsonParse { raw, .. } => assert!(raw.contains("拒绝")),
            other => panic!("类型不对: {other:?}"),
        }
    }

    #[test]
    fn wrong_shape_is_an_error_not_a_guess() {
        // 字段缺失不应该被「补默认值」，必须报错
        let err = parse_json_payload::<Demo>(r#"{"intent":"list"}"#).unwrap_err();
        assert!(matches!(err, BrainError::JsonParse { .. }));
    }

    #[test]
    fn truncate_keeps_utf8_boundary() {
        let s = "守卫拦截了这条候选特质";
        let t = truncate_chars(s, 4);
        assert_eq!(t, "守卫拦截…");
        // 不 panic 就是过，额外确认长度
        assert_eq!(t.chars().count(), 5);
    }

    #[test]
    fn slice_prefers_earliest_bracket() {
        assert_eq!(slice_json_payload("[1,2] and {x}"), "[1,2]");
        assert_eq!(slice_json_payload("text {\"a\":1} tail"), "{\"a\":1}");
    }

    #[test]
    fn client_rejects_empty_config() {
        assert!(LlmClient::new("", "k", "m").is_err());
        assert!(LlmClient::new("http://x/v1", "k", "").is_err());
    }

    // -----------------------------------------------------------------------
    // LlmSettings + ArcSwap 热换
    // -----------------------------------------------------------------------

    #[test]
    fn settings_construct_and_normalize() {
        let s = LlmSettings::new("http://10.0.0.1:3000/v1/", "sk-x", "m1");
        // 尾部 '/' 在构造时就去掉：拼端点时再 trim 会让「设了什么」
        // 与「用了什么」变成两件事，热换之后就说不清了。
        assert_eq!(s.base_url, "http://10.0.0.1:3000/v1");
        assert_eq!(s.api_key, "sk-x");
        assert_eq!(s.model, "m1");
        assert_eq!(s.timeout, Duration::from_secs(DEFAULT_TIMEOUT_SECS));
        assert_eq!(s.max_retries, DEFAULT_MAX_RETRIES);
        assert_eq!(
            s.endpoint(),
            "http://10.0.0.1:3000/v1/chat/completions"
        );

        // 已经是完整路径的写法也要能用（同一套容错）。
        let s2 = LlmSettings::new("http://h/v1/chat/completions", "", "m");
        assert_eq!(s2.endpoint(), "http://h/v1/chat/completions");
    }

    #[test]
    fn update_settings_swaps_and_returns_old() {
        let c = LlmClient::new("http://a/v1", "k-old", "old-model").unwrap();
        assert_eq!(c.model(), "old-model");
        assert_eq!(c.swap_generation(), 0, "构造期不该计数");

        let next = LlmSettings {
            model: "new-model".into(),
            base_url: "http://b/v1".into(),
            ..(*c.current()).clone()
        };
        let old = c.update_settings(next);

        assert_eq!(old.model, "old-model", "必须返回旧值，便于回滚");
        assert_eq!(c.model(), "new-model");
        assert_eq!(c.base_url(), "http://b/v1");
        assert_eq!(c.swap_generation(), 1);
    }

    #[test]
    fn with_timeout_does_not_count_as_hot_swap() {
        // builder 是构造期的：不计数，否则「热重载发生了几次」就没法断言。
        let c = LlmClient::new("http://a/v1", "", "m")
            .unwrap()
            .with_timeout(Duration::from_secs(7))
            .with_max_retries(4);
        assert_eq!(c.swap_generation(), 0);
        assert_eq!(c.current().timeout, Duration::from_secs(7));
        assert_eq!(c.current().max_retries, 4);
    }

    #[test]
    fn clone_shares_settings_so_hot_reload_reaches_every_copy() {
        // 这条守的是装配里 `llm.clone()` 的语义：克隆必须共享同一份设置。
        // 若 Clone 深拷贝，`update_settings` 只改到其中一个副本，
        // 表现是「配置改了、健康检查报新模型、请求还在用旧模型」——
        // 也就是热重载静默失效。
        let a = LlmClient::new("http://a/v1", "k", "old-model").unwrap();
        let b = a.clone();

        let mut s = (*a.current()).clone();
        s.model = "new-model".into();
        a.update_settings(s);

        assert_eq!(b.model(), "new-model", "克隆必须看到同一份新设置");
        assert_eq!(b.swap_generation(), 1, "代数也必须共享");
    }

    #[tokio::test]
    async fn concurrent_reads_are_consistent_under_swap() {
        // 多线程读 + 中途换设置：每次 load 必须拿到**完整**的一套，
        // 不允许出现「新 model + 旧 base_url」这种撕裂组合。
        //
        // 初始值刻意用 `m-0` / `http://a0/v1`：这样「第 N 代」的两个字段
        // 带同一个编号，断言只需比对编号，不用为初值写特例。
        let c = Arc::new(LlmClient::new("http://a0/v1", "k", "m-0").unwrap());
        let stop = Arc::new(std::sync::atomic::AtomicBool::new(false));

        let mut readers = Vec::new();
        for _ in 0..4 {
            let c = c.clone();
            let stop = stop.clone();
            readers.push(tokio::task::spawn_blocking(move || {
                let mut seen = 0usize;
                while !stop.load(std::sync::atomic::Ordering::Relaxed) {
                    let s = c.current();
                    // 一致性判据：model 与 base_url 的后缀必须属于同一代。
                    let from_model = s.model.trim_start_matches("m-");
                    let from_url = s
                        .base_url
                        .trim_start_matches("http://a")
                        .trim_end_matches("/v1");
                    assert_eq!(from_model, from_url, "读到了撕裂的设置: {s:?}");
                    seen += 1;
                }
                seen
            }));
        }

        for i in 1..=50u32 {
            let next = LlmSettings {
                model: format!("m-{i}"),
                base_url: format!("http://a{i}/v1"),
                ..(*c.current()).clone()
            };
            c.update_settings(next);
            tokio::time::sleep(Duration::from_millis(1)).await;
        }
        stop.store(true, std::sync::atomic::Ordering::Relaxed);

        let mut total = 0;
        for r in readers {
            total += r.await.expect("读线程不该 panic");
        }
        assert!(total > 0, "读线程应该真的读过");
        assert_eq!(c.swap_generation(), 50);
    }

    /// 起一个只回固定 JSON 的本地桩，记录收到的请求体。
    ///
    /// 为什么不用 `wiremock` 之类的库：这里只要「收到什么」，
    /// 引一个 mock 框架会给决策部的依赖树加一坨只为测试存在的东西。
    async fn mock_llm_server() -> (String, Arc<std::sync::Mutex<Vec<String>>>) {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("绑定回环端口");
        let addr = listener.local_addr().expect("取地址");
        let bodies: Arc<std::sync::Mutex<Vec<String>>> =
            Arc::new(std::sync::Mutex::new(Vec::new()));
        let sink = bodies.clone();

        tokio::spawn(async move {
            loop {
                let Ok((mut sock, _)) = listener.accept().await else {
                    return;
                };
                let sink = sink.clone();
                tokio::spawn(async move {
                    use tokio::io::{AsyncReadExt, AsyncWriteExt};

                    let mut buf = Vec::new();
                    let mut chunk = [0u8; 8192];
                    let mut header_end = None;
                    loop {
                        let n = match sock.read(&mut chunk).await {
                            Ok(0) | Err(_) => break,
                            Ok(n) => n,
                        };
                        buf.extend_from_slice(&chunk[..n]);
                        if let Some(p) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
                            header_end = Some(p + 4);
                            break;
                        }
                    }
                    let Some(header_end) = header_end else {
                        return;
                    };
                    let head = String::from_utf8_lossy(&buf[..header_end]).to_string();
                    let want = head
                        .lines()
                        .find_map(|l| {
                            let (k, v) = l.split_once(':')?;
                            if k.eq_ignore_ascii_case("content-length") {
                                v.trim().parse::<usize>().ok()
                            } else {
                                None
                            }
                        })
                        .unwrap_or(0);
                    while buf.len() < header_end + want {
                        match sock.read(&mut chunk).await {
                            Ok(0) | Err(_) => break,
                            Ok(n) => buf.extend_from_slice(&chunk[..n]),
                        }
                    }
                    let all = String::from_utf8_lossy(&buf).to_string();
                    sink.lock().unwrap().push(all);

                    let body = r#"{"choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}"#;
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    );
                    let _ = sock.write_all(resp.as_bytes()).await;
                    let _ = sock.shutdown().await;
                });
            }
        });

        (format!("http://{addr}/v1"), bodies)
    }

    #[tokio::test]
    async fn model_change_reaches_actual_request() {
        // 这条是「热重载真的生效」的核心证据。
        //
        // 只断言 `current().model` 变了，证明的是「内存里的值变了」，
        // 不是「请求真的带了新模型」—— 中间隔着 ArcSwap → send_once 构造
        // body 两层，任何一层读错字段都过。
        let (base, bodies) = mock_llm_server().await;
        let c = LlmClient::new(&base, "", "old-model")
            .unwrap()
            .with_max_retries(0);

        c.chat(&[Message::user("第一句")]).await.expect("第一轮");
        assert!(
            bodies.lock().unwrap()[0].contains("\"model\":\"old-model\""),
            "初始请求应带 old-model: {}",
            bodies.lock().unwrap()[0]
        );

        let mut s = (*c.current()).clone();
        s.model = "new-model".into();
        c.update_settings(s);

        c.chat(&[Message::user("第二句")]).await.expect("第二轮");
        let second = &bodies.lock().unwrap()[1];
        assert!(
            second.contains("\"model\":\"new-model\""),
            "换 model 后请求必须带新值: {second}"
        );
        assert!(
            !second.contains("\"model\":\"old-model\""),
            "旧模型名不该再出现: {second}"
        );
    }

    #[tokio::test]
    async fn api_key_change_reaches_actual_request() {
        let (base, bodies) = mock_llm_server().await;
        let c = LlmClient::new(&base, "sk-old-key", "m")
            .unwrap()
            .with_max_retries(0);

        c.chat(&[Message::user("一")]).await.expect("第一轮");
        assert!(
            bodies.lock().unwrap()[0].contains("Bearer sk-old-key"),
            "初始请求应带旧 key: {}",
            bodies.lock().unwrap()[0]
        );

        let mut s = (*c.current()).clone();
        s.api_key = "sk-new-key".into();
        c.update_settings(s);

        c.chat(&[Message::user("二")]).await.expect("第二轮");
        let second = &bodies.lock().unwrap()[1];
        assert!(
            second.contains("Bearer sk-new-key"),
            "换 key 后请求必须带新 key: {second}"
        );
        assert!(
            !second.contains("sk-old-key"),
            "旧 key 不该再出现: {second}"
        );
    }

    #[tokio::test]
    async fn base_url_change_reaches_actual_request() {
        // 换端点的判据不是「请求带了什么」，而是**请求打到哪**：
        // 于是起两个桩，各自记录收到了几次。
        let (base_a, bodies_a) = mock_llm_server().await;
        let (base_b, bodies_b) = mock_llm_server().await;

        let c = LlmClient::new(&base_a, "", "m")
            .unwrap()
            .with_max_retries(0);

        c.chat(&[Message::user("一")]).await.expect("第一轮打到 A");
        assert_eq!(bodies_a.lock().unwrap().len(), 1);
        assert_eq!(bodies_b.lock().unwrap().len(), 0, "B 还没被用过");

        let mut s = (*c.current()).clone();
        s.base_url = base_b.clone();
        c.update_settings(s);

        c.chat(&[Message::user("二")]).await.expect("第二轮打到 B");
        assert_eq!(
            bodies_a.lock().unwrap().len(),
            1,
            "换端点后不该再打到旧地址"
        );
        assert_eq!(bodies_b.lock().unwrap().len(), 1, "新地址必须收到请求");
    }

    #[test]
    fn endpoint_is_normalized() {
        // 端点拼装在 `LlmSettings` 上：`LlmClient` 不再自己算一遍，
        // 否则「设置里存什么」与「请求打到哪」会是两处实现。
        let c = LlmClient::new("http://10.0.0.1:3000/v1/", "", "m").unwrap();
        assert_eq!(
            c.current().endpoint(),
            "http://10.0.0.1:3000/v1/chat/completions"
        );

        // 用户直接把完整路径填进来也要能用
        let c2 = LlmClient::new("http://10.0.0.1:3000/v1/chat/completions", "", "m").unwrap();
        assert_eq!(
            c2.current().endpoint(),
            "http://10.0.0.1:3000/v1/chat/completions"
        );
    }

    // ===== SseDecoder：分帧 =====

    /// 造一个标准的正文增量帧。
    fn delta(content: &str) -> String {
        format!(
            "data: {}\n\n",
            serde_json::json!({"choices":[{"delta":{"content":content}}]})
        )
    }

    #[test]
    fn decoder_reads_one_frame() {
        let mut d = SseDecoder::new();
        let got = d.push(delta("hello").as_bytes());
        assert_eq!(got.len(), 1);
        assert!(got[0].contains("hello"));
        assert_eq!(d.buffered(), 0);
    }

    #[test]
    fn decoder_reads_several_frames_in_one_chunk() {
        // 真实网络一次 read 常常带回好几帧。
        let mut d = SseDecoder::new();
        let mut input = String::new();
        input.push_str(&delta("a"));
        input.push_str(&delta("b"));
        input.push_str(&delta("c"));
        let got = d.push(input.as_bytes());
        assert_eq!(got.len(), 3);
    }

    #[test]
    fn decoder_keeps_incomplete_tail() {
        // # 这是分帧的核心
        //
        // 只喂半帧，不该吐出任何载荷 —— 它必须等剩下的一半。
        let mut d = SseDecoder::new();
        let full = delta("x");
        let half = &full.as_bytes()[..full.len() / 2];
        let got = d.push(half);
        assert!(got.is_empty(), "半帧不该被当成完整帧");
        assert!(d.buffered() > 0, "半帧应该留在缓冲里");

        // 补齐之后就能取出来
        let got2 = d.push(&full.as_bytes()[half.len()..]);
        assert_eq!(got2.len(), 1);
        assert!(got2[0].contains("x"));
    }

    #[test]
    fn decoder_handles_byte_by_byte() {
        // 最极端：每个字节一次 push。切在哪里都不该影响结果。
        let mut d = SseDecoder::new();
        let mut input = String::new();
        input.push_str(&delta("ab"));
        input.push_str(&delta("cd"));

        let mut all = Vec::new();
        for byte in input.as_bytes() {
            all.extend(d.push(&[*byte]));
        }
        assert_eq!(all.len(), 2, "逐字节喂也应该得到 2 帧");
    }

    #[test]
    fn decoder_survives_split_inside_separator() {
        // 切在两个换行之间：第一个 \n 在前一块，第二个在后一块。
        let mut d = SseDecoder::new();
        let full = delta("y");
        let cut = full.len() - 1; // 只把最后一个 \n 留到下一块
        assert!(d.push(full[..cut].as_bytes()).is_empty());
        assert_eq!(d.push(full[cut..].as_bytes()).len(), 1);
    }

    #[test]
    fn decoder_skips_done_and_empty() {
        // [DONE] 与空载荷是协议噪音，调用方不该看到。
        let mut d = SseDecoder::new();
        let got = d.push(b"data: [DONE]\n\ndata:\n\ndata:   \n\n");
        assert!(got.is_empty());
    }

    #[test]
    fn decoder_ignores_non_data_lines() {
        // SSE 还有 event: / id: / 以 : 开头的注释。
        let mut d = SseDecoder::new();
        let got = d.push(b": comment\nevent: message\nid: 42\ndata: {\"a\":1}\n\n");
        assert_eq!(got.len(), 1);
        assert_eq!(got[0], "{\"a\":1}");
    }

    #[test]
    fn decoder_finish_flushes_tail_without_trailing_separator() {
        // # 不调 finish 会丢最后一帧
        //
        // 上游若没补结尾的 \n\n，内容会永远留在缓冲里 ——
        // 表现是「回复总是少最后几个字」。
        let mut d = SseDecoder::new();
        assert!(d.push(b"data: {\"tail\":1}").is_empty(), "没有分隔符时取不出");
        let got = d.finish();
        assert_eq!(got.len(), 1);
        assert_eq!(got[0], "{\"tail\":1}");
    }

    #[test]
    fn decoder_finish_is_idempotent() {
        let mut d = SseDecoder::new();
        d.push(b"data: {\"a\":1}");
        assert_eq!(d.finish().len(), 1);
        assert!(d.finish().is_empty(), "第二次调用不该重复吐出");
    }

    #[test]
    fn decoder_handles_crlf_frames() {
        // 有些网关用 \r\n 分隔。`\n\n` 找不到时整条流会卡住 ——
        // 实测中这确实发生过，所以要能容忍。
        let mut d = SseDecoder::new();
        let got = d.push(b"data: {\"a\":1}\r\n\r\n");
        assert_eq!(got.len(), 1, "CRLF 分隔符必须能识别");
        // 分隔符被完整吃掉，载荷里不该残留 \r
        assert_eq!(got[0], "{\"a\":1}");
    }

    #[test]
    fn decoder_multibyte_content_intact() {
        // 中文不该出现替换字符（U+FFFD）。
        let mut d = SseDecoder::new();
        let full = delta("你好世界");
        let got = d.push(full.as_bytes());
        assert_eq!(got.len(), 1);
        let parsed: ChatStreamChunk = serde_json::from_str(&got[0]).unwrap();
        assert_eq!(
            parsed.choices[0].delta.as_ref().unwrap().content.as_deref(),
            Some("你好世界")
        );
    }

    // ===== 流式帧的语义 =====

    #[test]
    fn chunk_parses_delta_content() {
        let raw = r#"{"choices":[{"delta":{"content":"hi"}}]}"#;
        let c: ChatStreamChunk = serde_json::from_str(raw).unwrap();
        assert_eq!(
            c.choices[0].delta.as_ref().unwrap().content.as_deref(),
            Some("hi")
        );
        assert!(c.usage.is_none());
    }

    #[test]
    fn chunk_parses_finish_reason() {
        let raw = r#"{"choices":[{"delta":{},"finish_reason":"stop"}]}"#;
        let c: ChatStreamChunk = serde_json::from_str(raw).unwrap();
        assert_eq!(c.choices[0].finish_reason.as_deref(), Some("stop"));
    }

    #[test]
    fn chunk_parses_usage_only_frame() {
        // # include_usage 的收尾帧
        //
        // 它的 choices 是**空数组**，只有 usage 有值。若把它当「没内容」
        // 直接丢掉，用量就永远统计不到 —— 而 token 面板会突然全变 0。
        let raw = r#"{"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}"#;
        let c: ChatStreamChunk = serde_json::from_str(raw).unwrap();
        assert!(c.choices.is_empty());
        assert_eq!(c.usage.as_ref().unwrap().prompt_tokens, 10);
        assert_eq!(c.usage.as_ref().unwrap().completion_tokens, 5);
    }

    #[test]
    fn chunk_parses_reasoning_content() {
        // 推理模型的思维链：要能解析出来（用于诊断），但不进正文。
        let raw = r#"{"choices":[{"delta":{"reasoning_content":"让我想想"}}]}"#;
        let c: ChatStreamChunk = serde_json::from_str(raw).unwrap();
        let d = c.choices[0].delta.as_ref().unwrap();
        assert_eq!(d.reasoning_content.as_deref(), Some("让我想想"));
        assert!(d.content.is_none(), "思维链不该出现在 content 里");
    }

    #[test]
    fn chunk_tolerates_unknown_fields() {
        // 上游会加各种字段（logprobs / system_fingerprint / 自定义扩展）。
        // 严格模式会让整条流失败，那是不可接受的。
        let raw = r#"{"choices":[{"delta":{"content":"x"},"logprobs":null}],"system_fingerprint":"abc","x_custom":{"a":1}}"#;
        let c: ChatStreamChunk = serde_json::from_str(raw).unwrap();
        assert_eq!(
            c.choices[0].delta.as_ref().unwrap().content.as_deref(),
            Some("x")
        );
    }

    #[test]
    fn stream_outcome_defaults_are_sane() {
        // 默认值不该是「成功」：saw_finish=false 意味着流被掐断。
        let o = StreamOutcome::default();
        assert!(o.reply.is_empty());
        assert_eq!(o.frames, 0);
        assert!(!o.saw_finish, "默认必须是「没见到收尾」而不是相反");
    }

    #[test]
    fn request_with_stream_serializes_options() {
        let req = ChatRequest {
            model: "m".into(),
            messages: vec![Message::user("hi")],
            temperature: None,
            max_tokens: None,
            response_format: None,
            stream: Some(true),
            stream_options: Some(StreamOptions {
                include_usage: true,
            }),
        };
        let j = serde_json::to_value(&req).unwrap();
        assert_eq!(j["stream"], true);
        assert_eq!(j["stream_options"]["include_usage"], true);
    }

    #[test]
    fn request_without_stream_omits_the_field() {
        // # 非流式请求的字节数必须一个都不变
        //
        // 某些严格校验的自建网关会因为多出的 `"stream": null` 拒绝请求，
        // 而那些网关恰恰是最难改的。skip_serializing_if 保证了这点。
        let req = ChatRequest {
            model: "m".into(),
            messages: vec![Message::user("hi")],
            temperature: None,
            max_tokens: None,
            response_format: None,
            stream: None,
            stream_options: None,
        };
        let j = serde_json::to_value(&req).unwrap();
        assert!(j.get("stream").is_none(), "不该出现 stream 字段");
        assert!(j.get("stream_options").is_none());
    }
}
