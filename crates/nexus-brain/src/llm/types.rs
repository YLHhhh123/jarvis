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
}
