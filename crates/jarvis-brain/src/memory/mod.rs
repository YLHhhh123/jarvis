//! 记忆层。
//!
//! 决策部只负责「取什么」，不负责「存哪」。存储归 `jarvis-core`。
//!
//! 默认构建下本模块不含任何 `jarvis-core` 依赖，只提供召回策略
//! （打分、衰减、去重、裁剪）与召回后端抽象 [`recall::RecallBackend`]。
//! 打开 `core` feature 后才编译 [`recall::core_adapter`]，
//! 打开 `vector` feature 后才编译 [`recall::vector_adapter`]。

pub mod recall;

pub use recall::{
    decay_factor, to_item, to_item_scored, MemoryItem, NoopRecallBackend, RecallBackend,
    RecallConfig, Recaller, VectorRecallBackend, VectorSearch, CANDIDATE_OVERFETCH, MAX_CANDIDATES,
};
