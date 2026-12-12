//! 记忆层。
//!
//! 决策部只负责「取什么」，不负责「存哪」。存储归 `jarvis-core`。
//!
//! 默认构建下本模块不含任何 `jarvis-core` 依赖，只提供召回策略
//! （打分、衰减、去重、裁剪）与召回后端抽象 [`recall::RecallBackend`]。
//! 打开 `core` feature 后才编译 [`recall::core_adapter`]，
//! 打开 `vector` feature 后才编译 [`recall::vector_adapter`]。
//!
//! # 群聊隐私决议（[`privacy`]）
//!
//! 一条带个人维度的记忆在**群聊**里被召回时，能不能说 —— 这个判定在
//! [`privacy::PrivacyDecider`]。它**必须在注入之前**跑完：被 omit 的
//! 记忆不会进提示词，而「进了提示词但被要求别提」不是硬保证。
//!
//! 该模块同样只依赖 `jarvis-core` 的**模型类型**（`Memory` /
//! `RecallDecision`），不依赖存储。所以它和 `recall` 一样
//! 在默认构建下就能编译。
//!
//! # 记忆压缩（[`compress`]）
//!
//! `Full → Summary → Kernel` 的 LLM 实现。契约
//! （[`jarvis_core::store::life::MemorySimplifier`]）在 core，
//! 实现在这里 —— 与 [`privacy`] 同一个模式：core 声明一个极小的 trait，
//! brain 用 `LlmClient` 实现它，测试用替身覆盖失败路径。
//!
//! 与 `privacy` 的差别在于**它不在请求热路径上**：压缩跑在空闲窗口里，
//! 一次几百毫秒的延迟可以接受（那是「维护」，不是「对话」）。

pub mod compress;
pub mod privacy;
pub mod recall;

pub use compress::{
    LlmMemorySimplifier, LlmSimplifyChat, SimplifyChat, KERNEL_SYSTEM_PROMPT,
    MERGE_SYSTEM_PROMPT, SUMMARY_SYSTEM_PROMPT,
};
pub use privacy::{
    anonymize_content, filter_candidates, filter_candidates_arc, parse_decision, DecideContext,
    DecisionChat, LlmDecisionChat, LlmPrivacyDecider, PrivacyDecider, PrivacyOutcome, PrivacyRules,
    RuleBasedDecider, SensitiveCategory, DECISION_SYSTEM_PROMPT,
};
pub use recall::{
    decay_factor, to_item, to_item_scored, MemoryItem, NoopRecallBackend, RecallBackend,
    RecallConfig, Recaller, VectorRecallBackend, VectorSearch, CANDIDATE_OVERFETCH, MAX_CANDIDATES,
};
