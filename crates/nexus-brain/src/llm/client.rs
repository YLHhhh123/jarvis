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

use std::time::Duration;

use serde::de::DeserializeOwned;
use tokio::time::sleep;
use tracing::{debug, warn};

use crate::error::{BrainError, Result};
use crate::llm::types::{ChatRequest, ChatResponse, Message, ResponseFormat};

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

/// OpenAI 兼容客户端。
#[derive(Debug, Clone)]
pub struct LlmClient {
    base_url: String,
    api_key: String,
    model: String,
    client: reqwest::Client,
    timeout: Duration,
    /// 采样温度。决策部多数场景要确定性，默认 0.2 而不是 0.7。
    temperature: f32,
    max_tokens: Option<u32>,
    max_retries: u32,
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
        let base_url = base_url.into();
        let model = model.into();

        if base_url.trim().is_empty() {
            return Err(BrainError::Config("base_url 不能为空".into()));
        }
        if model.trim().is_empty() {
            return Err(BrainError::Config("model 不能为空".into()));
        }

        let timeout = Duration::from_secs(DEFAULT_TIMEOUT_SECS);
        let client = reqwest::Client::builder()
            .timeout(timeout)
            // 连接超时单独设短一点：连不上就别等满 120s
            .connect_timeout(Duration::from_secs(10))
            .build()?;

        Ok(Self {
            // 去掉尾部的 '/'，避免拼出 `//chat/completions`
            base_url: base_url.trim_end_matches('/').to_string(),
            api_key: api_key.into(),
            model,
            client,
            timeout,
            temperature: 0.2,
            max_tokens: None,
            max_retries: DEFAULT_MAX_RETRIES,
        })
    }

    pub fn with_timeout(mut self, timeout: Duration) -> Self {
        self.timeout = timeout;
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

    pub fn with_max_retries(mut self, max_retries: u32) -> Self {
        self.max_retries = max_retries;
        self
    }

    pub fn model(&self) -> &str {
        &self.model
    }

    pub fn base_url(&self) -> &str {
        &self.base_url
    }

    /// 拼出 chat completions 端点。
    ///
    /// 兼容两种写法：`http://host/v1` 和 `http://host/v1/chat/completions`。
    /// 用户配错是常态，与其在文档里写一句「必须包含 /v1」，不如这里容错。
    fn endpoint(&self) -> String {
        if self.base_url.ends_with("/chat/completions") {
            self.base_url.clone()
        } else {
            format!("{}/chat/completions", self.base_url)
        }
    }

    /// 发一次对话，拿回纯文本。
    pub async fn chat(&self, messages: &[Message]) -> Result<String> {
        self.chat_with_format(messages, None).await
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
        self.chat_raw_with_usage(messages, None).await
    }

    /// 带 JSON format 的版本，返回用量。
    pub async fn chat_json_with_usage<T: DeserializeOwned>(
        &self,
        messages: &[Message],
    ) -> Result<(T, crate::stats::LlmUsage)> {
        let (raw, usage) = self
            .chat_raw_with_usage(messages, Some(ResponseFormat::json_object()))
            .await?;
        Ok((parse_json_payload::<T>(&raw)?, usage))
    }

    /// 核心实现：带重试、带 format 降级、返回用量。
    async fn chat_raw_with_usage(
        &self,
        messages: &[Message],
        format: Option<ResponseFormat>,
    ) -> Result<(String, crate::stats::LlmUsage)> {
        let mut attempt_format = format.clone();
        let mut last_err: Option<BrainError> = None;
        // 重试时用量会累加 —— 失败的请求也计费，不能只记最后一次的
        let mut total = crate::stats::LlmUsage::default();

        for attempt in 0..=self.max_retries {
            if attempt > 0 {
                let backoff = Duration::from_millis(400u64.saturating_mul(1 << (attempt - 1)));
                debug!(attempt, ?backoff, "LLM 请求重试");
                sleep(backoff).await;
            }

            match self.send_once(messages, attempt_format.clone()).await {
                Ok((text, usage)) => {
                    total.prompt_tokens += usage.prompt_tokens;
                    total.completion_tokens += usage.completion_tokens;
                    total.reasoning_tokens += usage.reasoning_tokens;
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
                    if e.is_retryable() && attempt < self.max_retries {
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
            .chat_with_format(messages, Some(ResponseFormat::json_object()))
            .await?;
        parse_json_payload::<T>(&raw)
    }

    async fn chat_with_format(
        &self,
        messages: &[Message],
        format: Option<ResponseFormat>,
    ) -> Result<String> {
        // 第一轮按要求的 format 走；如果服务端 400（说明它不认这个字段），
        // 第二轮去掉 format 再来 —— 这是「带上但不依赖」的具体实现。
        let mut attempt_format = format.clone();
        let mut last_err: Option<BrainError> = None;

        for attempt in 0..=self.max_retries {
            if attempt > 0 {
                // 指数退避，但决策是交互场景，最多等 2s，不能让用户干等着
                let backoff = Duration::from_millis(400u64.saturating_mul(1 << (attempt - 1)));
                debug!(attempt, ?backoff, "LLM 请求重试");
                sleep(backoff).await;
            }

            match self.send_once(messages, attempt_format.clone()).await {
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

                    if !e.is_retryable() || attempt == self.max_retries {
                        return Err(e);
                    }
                    warn!(error = %e, "LLM 请求失败，判定可重试");
                    last_err = Some(e);
                }
            }
        }

        Err(last_err.unwrap_or_else(|| BrainError::Orchestration("重试循环异常退出".into())))
    }

    async fn send_once(
        &self,
        messages: &[Message],
        format: Option<ResponseFormat>,
    ) -> Result<(String, crate::stats::LlmUsage)> {
        let body = ChatRequest {
            model: self.model.clone(),
            messages: messages.to_vec(),
            temperature: Some(self.temperature),
            max_tokens: self.max_tokens,
            response_format: format,
        };

        let mut req = self.client.post(self.endpoint()).json(&body);
        if !self.api_key.trim().is_empty() {
            req = req.bearer_auth(&self.api_key);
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
                "LLM 用量"
            );
        }

        // 把 usage 一并返回，供上层累计统计。
        //
        // 为什么改签名而不是在 send_once 里自己记：`LlmClient` 是纯传输层，
        // 让它持有统计状态会让「同一个 client 被多个会话共用」时算不清账。
        // 统计归编排器（它知道这次调用属于哪一轮）。
        //
        // reasoning_tokens 目前恒为 0：`Usage` 里没有这个字段。
        // sensenova 这类带思维链的模型会在响应里给 `completion_tokens_details`，
        // 但把它加进类型定义要改 `types.rs`，而那块是「只保留必要字段」的。
        // 需要统计推理 token 时再扩展，现在先如实记 0（不编数字）。
        let usage = crate::stats::LlmUsage {
            prompt_tokens: parsed.usage.as_ref().map(|x| x.prompt_tokens as u64).unwrap_or(0),
            completion_tokens: parsed
                .usage
                .as_ref()
                .map(|x| x.completion_tokens as u64)
                .unwrap_or(0),
            reasoning_tokens: 0,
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

    #[test]
    fn endpoint_is_normalized() {
        let c = LlmClient::new("http://10.0.0.1:3000/v1/", "", "m").unwrap();
        assert_eq!(c.endpoint(), "http://10.0.0.1:3000/v1/chat/completions");

        // 用户直接把完整路径填进来也要能用
        let c2 =
            LlmClient::new("http://10.0.0.1:3000/v1/chat/completions", "", "m").unwrap();
        assert_eq!(c2.endpoint(), "http://10.0.0.1:3000/v1/chat/completions");
    }
}

