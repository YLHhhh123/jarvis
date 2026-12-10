//! LLM 调用层。
//!
//! 只有一件事：把消息变成文本，或者变成结构体。
//! 刻意不在这里做：
//! - 不重试业务语义（那是编排器的判断）
//! - 不缓存（记忆召回已有自己的缓存层）
//! - 不做提示词拼装（人格、记忆、任务上下文各有自己的构造函数）

pub mod client;
pub mod types;

pub use client::{
    parse_json_payload, LlmClient, LlmSettings, SseDecoder, StreamOutcome, JSON_ONLY_INSTRUCTION,
};
pub use types::{
    ChatRequest, ChatResponse, ChatStreamChunk, Choice, Message, ResponseFormat, ResponseMessage,
    StreamChoice, StreamDelta, StreamOptions, Usage,
};
