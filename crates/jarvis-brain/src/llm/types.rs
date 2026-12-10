//! OpenAI 兼容接口的请求 / 响应类型。
//!
//! 设计取舍：
//!
//! 1. **只建模决策部真正用到的字段**。
//!    OpenAI 的响应有几十个字段（logprobs、system_fingerprint、service_tier……），
//!    全部建模等于把别人的 schema 抄进自己的类型里，上游加字段我们就要跟着改。
//!    这里只保留 `choices[].message.content` 和 `usage`，其余一律忽略 ——
//!    `serde` 默认就忽略未知字段，所以上游怎么加都不会炸。
//!
//! 2. **`Message` 用一个 `role` 字符串而不是枚举**。
//!    理由：不同兼容层对 role 的扩展五花八门（有的支持 `developer`、`tool`、
//!    甚至自定义 `commentary`）。用 String 是「不猜」，校验放在决策部自己的提示词
//!    构造函数里（`Message::system` / `Message::user` / `Message::assistant`）。
//!
//! 3. **`response_format` 显式建模**。
//!    要求严格 JSON 时能带上 `{"type":"json_object"}`。注意：不是所有兼容层都认这个
//!    字段，所以客户端策略是「带上，但不依赖」—— 真正的保障是提示词约束 + 解析修复器。

use serde::{Deserialize, Serialize};

/// 对话中的一条消息。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Message {
    pub role: String,
    pub content: String,
}

impl Message {
    pub fn system(content: impl Into<String>) -> Self {
        Self {
            role: "system".into(),
            content: content.into(),
        }
    }

    pub fn user(content: impl Into<String>) -> Self {
        Self {
            role: "user".into(),
            content: content.into(),
        }
    }

    pub fn assistant(content: impl Into<String>) -> Self {
        Self {
            role: "assistant".into(),
            content: content.into(),
        }
    }
}

/// 请求体。
#[derive(Debug, Clone, Serialize)]
pub struct ChatRequest {
    pub model: String,
    pub messages: Vec<Message>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub temperature: Option<f32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub max_tokens: Option<u32>,
    /// 严格 JSON 模式。兼容层不支持时会忽略或报错，客户端对 400 有降级重试。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub response_format: Option<ResponseFormat>,
    /// 要上游按 SSE 逐帧返回增量。
    ///
    /// `skip_serializing_if` 是为了**非流式请求的字节数一个都不变**：
    /// 老路径的请求体里不该多出 `"stream": false` 这种字段 —— 某些
    /// 严格校验的自建网关会因此拒绝请求，而那些网关恰恰是最难改的。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub stream: Option<bool>,
    /// 流式时顺带要用量。
    ///
    /// 上游规范：`stream: true` 时**默认不发 usage**（因为它要等整轮结束
    /// 才知道总数）。OpenAI 用 `stream_options.include_usage` 打开，
    /// 打开后会多出一个 `choices: []` 而 `usage` 有值的收尾帧。
    ///
    /// 只在流式时发送：非流式请求本来就带 usage，多发这个字段没有意义，
    /// 还可能被严格网关拒掉。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub stream_options: Option<StreamOptions>,
}

/// 流式请求的附加选项。
#[derive(Debug, Clone, Serialize)]
pub struct StreamOptions {
    /// 让上游在最后一帧里带上 `usage`。
    pub include_usage: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ResponseFormat {
    /// 目前只有 `"json_object"` 一种通用取值。
    #[serde(rename = "type")]
    pub kind: String,
}

impl ResponseFormat {
    pub fn json_object() -> Self {
        Self {
            kind: "json_object".into(),
        }
    }
}

/// 响应体。只取需要的部分。
#[derive(Debug, Clone, Deserialize)]
pub struct ChatResponse {
    #[serde(default)]
    pub choices: Vec<Choice>,
    #[serde(default)]
    pub usage: Option<Usage>,
    /// 部分兼容层把错误塞在 200 响应体里，这里接一下便于报错。
    #[serde(default)]
    pub error: Option<ApiErrorBody>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct Choice {
    #[serde(default)]
    pub message: Option<ResponseMessage>,
    #[serde(default)]
    pub finish_reason: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct ResponseMessage {
    #[serde(default)]
    pub role: String,
    #[serde(default)]
    pub content: Option<String>,
    /// 部分推理模型把正文放在 reasoning_content，content 为空。
    /// 决策部不用推理内容做判断（它不是答案），但要在报错时区分「真的空」和
    /// 「模型只产出了思考」。
    #[serde(default)]
    pub reasoning_content: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct Usage {
    #[serde(default)]
    pub prompt_tokens: u32,
    #[serde(default)]
    pub completion_tokens: u32,
    #[serde(default)]
    pub total_tokens: u32,
    /// 推理 token 明细。sensenova / o 系列这类带思维链的模型会给。
    ///
    /// 上游结构是 `"completion_tokens_details": {"reasoning_tokens": N}`。
    /// 它是 `completion_tokens` 的**子集**，不能重复相加。
    #[serde(default)]
    pub completion_tokens_details: Option<CompletionTokensDetails>,
    /// 输入侧的缓存命中明细。
    ///
    /// 上游结构是 `"prompt_tokens_details": {"cached_tokens": N}`。
    /// 它是 `prompt_tokens` 的子集：命中缓存的那部分通常按更低单价计费，
    /// 所以要原样透传给客户端，让它自己能算对钱。
    #[serde(default)]
    pub prompt_tokens_details: Option<PromptTokensDetails>,
}

/// 流式的一帧（`choices[0].delta` 形态）。
///
/// # 与 [`ChatResponse`] 的三处结构差异
///
/// 1. 内容是 `delta` 而不是 `message`：增量只有「这一帧新增的那几个字」，
///    没有 `role`（首帧才有，且可能缺失）。
/// 2. `finish_reason` 与 `delta` **在最后一帧里同时出现**（delta 为空）。
/// 3. usage 帧的 `choices` 是**空数组**，只有 `usage` 有值 —— 这是
///    `stream_options.include_usage` 的产物，必须单独处理，否则会被
///    当成「没有内容」而丢掉用量。
#[derive(Debug, Clone, Deserialize)]
pub struct ChatStreamChunk {
    #[serde(default)]
    pub choices: Vec<StreamChoice>,
    /// 只在 `include_usage` 的收尾帧里出现。
    #[serde(default)]
    pub usage: Option<Usage>,
    /// 部分兼容层把错误塞在 200 的流里。
    #[serde(default)]
    pub error: Option<ApiErrorBody>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct StreamChoice {
    #[serde(default)]
    pub delta: Option<StreamDelta>,
    #[serde(default)]
    pub finish_reason: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct StreamDelta {
    /// 增量正文。首帧常常是空串，收尾帧是 `None`。
    #[serde(default)]
    pub content: Option<String>,
    /// 推理模型的思维链增量。**不进正文** —— 它是过程不是答案。
    #[serde(default)]
    pub reasoning_content: Option<String>,
}

/// `completion_tokens_details`：目前只取推理量，其余字段忽略。
#[derive(Debug, Clone, Deserialize)]
pub struct CompletionTokensDetails {
    #[serde(default)]
    pub reasoning_tokens: u32,
}

/// `prompt_tokens_details`：目前只取缓存命中量，其余字段忽略。
#[derive(Debug, Clone, Deserialize)]
pub struct PromptTokensDetails {
    #[serde(default)]
    pub cached_tokens: u32,
}

#[derive(Debug, Clone, Deserialize)]
pub struct ApiErrorBody {
    #[serde(default)]
    pub message: String,
    #[serde(default)]
    pub code: Option<serde_json::Value>,
}

impl ChatResponse {
    /// 取出第一个 choice 的正文。
    ///
    /// 失败情形分三种，各自给不同的话：
    /// - 没有 choices：上游拒答或协议不对
    /// - content 为 null/空：模型只产出了思考，或者被截断
    /// - 正常：直接返回
    pub fn into_content(self) -> crate::error::Result<String> {
        use crate::error::BrainError;

        if let Some(err) = self.error {
            return Err(BrainError::BadResponse(format!(
                "响应体内含错误: {}",
                err.message
            )));
        }

        let choice = self
            .choices
            .into_iter()
            .next()
            .ok_or_else(|| BrainError::BadResponse("choices 为空".into()))?;

        let msg = choice
            .message
            .ok_or_else(|| BrainError::BadResponse("choice.message 缺失".into()))?;

        match msg.content {
            Some(c) if !c.trim().is_empty() => Ok(c),
            _ => {
                let hint = if msg
                    .reasoning_content
                    .as_deref()
                    .map(|r| !r.trim().is_empty())
                    .unwrap_or(false)
                {
                    "只返回了 reasoning_content，正文为空（可能被 max_tokens 截断）"
                } else {
                    "content 为空"
                };
                let finish = choice.finish_reason.unwrap_or_else(|| "unknown".into());
                Err(BrainError::BadResponse(format!(
                    "{hint}，finish_reason={finish}"
                )))
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(json: &str) -> ChatResponse {
        serde_json::from_str(json).expect("测试用的 JSON 应该能解析")
    }

    #[test]
    fn extracts_content() {
        let r = parse(
            r#"{"choices":[{"message":{"role":"assistant","content":"你好"},"finish_reason":"stop"}]}"#,
        );
        assert_eq!(r.into_content().unwrap(), "你好");
    }

    #[test]
    fn ignores_unknown_upstream_fields() {
        // 上游多塞一堆字段也不该影响解析 —— 这正是只建模子集的价值
        let r = parse(
            r#"{
                "id":"chatcmpl-1",
                "object":"chat.completion",
                "created":1700000000,
                "system_fingerprint":"fp_x",
                "service_tier":"default",
                "choices":[{"index":0,"logprobs":null,
                  "message":{"role":"assistant","content":"ok","refusal":null},
                  "finish_reason":"stop"}],
                "usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4}
            }"#,
        );
        assert_eq!(r.into_content().unwrap(), "ok");
    }

    #[test]
    fn empty_choices_is_error() {
        let r = parse(r#"{"choices":[]}"#);
        assert!(matches!(
            r.into_content(),
            Err(crate::error::BrainError::BadResponse(_))
        ));
    }

    #[test]
    fn reasoning_only_is_explained() {
        let r = parse(
            r#"{"choices":[{"message":{"role":"assistant","content":null,
                "reasoning_content":"想了半天"},"finish_reason":"length"}]}"#,
        );
        let err = r.into_content().unwrap_err().to_string();
        assert!(err.contains("reasoning_content"), "实际: {err}");
        assert!(err.contains("length"), "实际: {err}");
    }

    #[test]
    fn error_body_in_200_is_surfaced() {
        let r = parse(r#"{"error":{"message":"invalid api key","code":401}}"#);
        let err = r.into_content().unwrap_err().to_string();
        assert!(err.contains("invalid api key"), "实际: {err}");
    }

    #[test]
    fn message_constructors() {
        assert_eq!(Message::system("a").role, "system");
        assert_eq!(Message::user("b").role, "user");
        assert_eq!(Message::assistant("c").role, "assistant");
    }

    // -----------------------------------------------------------------------
    // usage 解析（用例 3 / 4 / 5）
    //
    // 这三条钉的是「上游给了就如实解析、没给就 None」的边界。
    // 为什么值得单独测：`usage` 会进 OpenAI 响应的计费字段，
    // 解析错一个字段就是算错钱；而「缺字段」与「字段为 null」
    // 在 serde 里是两条不同的路径（前者走 `default`，后者走 `Option`）。
    // -----------------------------------------------------------------------

    /// 用例 3：上游返回完整 usage → 三个必备字段与两个明细都解析正确。
    #[test]
    fn usage_full_payload_is_parsed() {
        let r = parse(
            r#"{
                "choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],
                "usage":{
                    "prompt_tokens":1234,
                    "completion_tokens":567,
                    "total_tokens":1801,
                    "completion_tokens_details":{"reasoning_tokens":89},
                    "prompt_tokens_details":{"cached_tokens":1000}
                }
            }"#,
        );
        let u = r.usage.expect("上游给了 usage 就必须解析出来");
        assert_eq!(u.prompt_tokens, 1234);
        assert_eq!(u.completion_tokens, 567);
        assert_eq!(u.total_tokens, 1801);
        assert_eq!(
            u.completion_tokens_details.map(|d| d.reasoning_tokens),
            Some(89),
            "reasoning 明细要解析出来"
        );
        assert_eq!(
            u.prompt_tokens_details.map(|d| d.cached_tokens),
            Some(1000),
            "缓存命中明细要解析出来"
        );
    }

    /// 用例 4：上游完全不返回 `usage` → `None`，不 panic。
    ///
    /// 现实场景：自建网关、部分本地模型、以及一些把 usage 放在别的键下的兼容层。
    #[test]
    fn usage_absent_is_none() {
        let r = parse(
            r#"{"choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}"#,
        );
        assert!(r.usage.is_none(), "没给 usage 就是 None，不许补默认值");
        // 正文照常可用 —— usage 缺失不该影响对话本身。
        assert_eq!(r.into_content().unwrap(), "ok");
    }

    /// 用例 5：上游返回 `"usage": null` → 同样落到 `None`。
    ///
    /// 这条与上一条是**不同的解析路径**：`null` 会命中 `Option` 的
    /// `Deserialize` 而不是字段缺失的 `default`。两条都得覆盖。
    #[test]
    fn usage_null_is_none() {
        let r = parse(
            r#"{"choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],
                "usage":null}"#,
        );
        assert!(r.usage.is_none(), "显式 null 也要当成「没有」");
        assert_eq!(r.into_content().unwrap(), "ok");
    }

    /// 上游只给部分字段（缺 total、缺明细）也要能解析。
    ///
    /// 有些网关只报 `prompt_tokens` / `completion_tokens`，
    /// 不报 `total_tokens` 也不报明细 —— 缺的部分按 0 处理，
    /// 由我们自己用分项算 `total()`。
    #[test]
    fn usage_partial_fields_default_to_zero() {
        let r = parse(
            r#"{"choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],
                "usage":{"prompt_tokens":10,"completion_tokens":5}}"#,
        );
        let u = r.usage.expect("给了部分字段就算有 usage");
        assert_eq!(u.prompt_tokens, 10);
        assert_eq!(u.completion_tokens, 5);
        assert_eq!(u.total_tokens, 0, "上游没报 total，如实是 0");
        assert!(
            u.completion_tokens_details.is_none(),
            "没有明细子对象就是 None，不是 Some(0)"
        );
        assert!(u.prompt_tokens_details.is_none());
    }

    /// `usage` 里出现未知字段必须被忽略（前向兼容）。
    ///
    /// 上游会不断加字段（比如 `audio_tokens`、`accepted_prediction_tokens`）。
    /// 一个 `deny_unknown_fields` 就够让整轮对话失败，而失败的原因
    /// 只是「上游多了个我们不认识的键」。
    #[test]
    fn usage_unknown_fields_are_ignored() {
        let r = parse(
            r#"{"choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],
                "usage":{"prompt_tokens":1,"completion_tokens":2,"total_tokens":3,
                         "audio_tokens":99,
                         "prompt_tokens_details":{"cached_tokens":1,"audio_tokens":7}}}"#,
        );
        let u = r.usage.expect("未知字段不该让解析失败");
        assert_eq!(u.prompt_tokens, 1);
        assert_eq!(u.prompt_tokens_details.map(|d| d.cached_tokens), Some(1));
    }
}
