//! 决策部错误类型。
//!
//! 设计取舍：
//!
//! 1. **一个 enum 而不是 `anyhow::Error` 贯穿边界**。
//!    决策部要在「LLM 返回格式垃圾」「守卫拦截」「执行部拒收」之间做出不同反应
//!    （重试 / 丢弃候选 / 换一条路），这些分支必须能被 `match` 出来。
//!    `anyhow` 只用于最外层组装，不进内部接口。
//!
//! 2. **解析失败必须带上原文片段**。
//!    LLM 返回坏 JSON 是常态，如果错误里只有「解析失败」四个字，
//!    线上排查等于盲猜。这里强制携带截断后的原文，日志里一眼能看出模型到底吐了什么。
//!
//! 3. **不吞错误**：任何一个 `Result` 的 `Err` 分支都对应着上层必须做的决策，
//!    因此不存在「返回默认值继续跑」的路径 —— 静默降级比报错更难查。

use std::fmt;

/// 决策部统一错误。
#[derive(Debug, thiserror::Error)]
pub enum BrainError {
    /// HTTP 层失败（连接、超时、TLS）。通常可重试。
    #[error("LLM 请求失败: {0}")]
    Http(#[from] reqwest::Error),

    /// 服务端返回了非 2xx。429/5xx 可重试，4xx（除 429）基本是配置问题。
    #[error("LLM 服务端返回 {status}: {body}")]
    ApiStatus { status: u16, body: String },

    /// 返回体结构不对：没有 choices、choices 里没有 content、或者 content 为空。
    /// 单独一类是因为它和「JSON 语法错」的处理方式不同 —— 前者换个模型/重问，
    /// 后者只要修一下文本就能救回来。
    #[error("LLM 返回体不可用: {0}")]
    BadResponse(String),

    /// 拿到的文本既不是合法 JSON，修复后也不是。
    /// `raw` 是截断后的原文，用于日志定位；`message` 是最后一次解析器的抱怨。
    #[error("LLM 输出无法解析为 JSON: {message}（原文片段: {raw}）")]
    JsonParse { message: String, raw: String },

    /// 配置问题（空 base_url、空 model 等）。不该重试。
    #[error("配置错误: {0}")]
    Config(String),

    /// 人格守卫 / 钩子拦截。携带人类可读的裁决理由。
    ///
    /// # 为什么 `silent` 与 `reason` 放在同一个变体里
    ///
    /// 「拦下」有两种用户可见结果，它们在**同一个位置**被决定（钩子说
    /// `blocked`），也必须在**同一个位置**被区分：
    ///
    /// * `silent: false` → `reason` 作为这一轮的回复交给用户（默认语义，
    ///   与改造前逐字一致）；
    /// * `silent: true` → 这一轮静默结束，`reason` 只进日志。
    ///
    /// 做成两个变体（`Guard` / `SilentGuard`）会让每个 `match` 都要写
    /// 两条几乎相同的分支，而漏写一条的表现是「静默被当成了有话说」——
    /// 那正是本次改造要消灭的 bug。放在一个变体里，编译器逼调用方
    /// 决定 `silent` 怎么处理。
    #[error("人格守卫拦截: {reason}")]
    Guard {
        /// 拦下的原因（给人看的话，不是堆栈）。
        reason: String,
        /// 是否要求完全静默（不产生任何回复）。
        silent: bool,
    },

    /// 执行部侧失败（提交被拒、通道断开、协议错误）。
    #[error("执行部错误: {0}")]
    Executor(String),

    /// 编排流程内部的不一致（例如拿不到 task_id 却要订阅）。
    #[error("编排失败: {0}")]
    Orchestration(String),
}

impl BrainError {
    /// 这个错误是否值得原样重试一次。
    ///
    /// 只把「网络抖动」和「服务端临时过载」算作可重试：
    /// 4xx 重试一万次也不会变成 2xx，JSON 坏了重试同一提示词大概率还是坏的
    /// （那种情况要靠修复器或者换提示词，不是重试）。
    pub fn is_retryable(&self) -> bool {
        match self {
            BrainError::Http(e) => e.is_timeout() || e.is_connect() || e.is_request(),
            BrainError::ApiStatus { status, .. } => *status == 429 || *status >= 500,
            _ => false,
        }
    }

    /// 便捷构造：解析失败。
    pub(crate) fn json_parse(message: impl fmt::Display, raw: &str) -> Self {
        BrainError::JsonParse {
            message: message.to_string(),
            raw: crate::llm::client::truncate_chars(raw, 600),
        }
    }
}

/// 决策部统一 Result。
pub type Result<T> = std::result::Result<T, BrainError>;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn retryable_classification() {
        assert!(BrainError::ApiStatus {
            status: 429,
            body: String::new()
        }
        .is_retryable());
        assert!(BrainError::ApiStatus {
            status: 503,
            body: String::new()
        }
        .is_retryable());
        // 400 是请求写错了，重试没有意义
        assert!(!BrainError::ApiStatus {
            status: 400,
            body: String::new()
        }
        .is_retryable());
        assert!(!BrainError::Config("x".into()).is_retryable());
    }

    #[test]
    fn json_parse_error_carries_raw_excerpt() {
        let e = BrainError::json_parse("expected value", "这不是 JSON");
        match e {
            BrainError::JsonParse { raw, .. } => assert!(raw.contains("不是")),
            other => panic!("类型不对: {other:?}"),
        }
    }
}
