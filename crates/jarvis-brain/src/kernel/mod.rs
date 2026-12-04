//! 稳定内核：一轮对话的主干。
//!
//! # 为什么单独成目录
//!
//! 改造前这些文件平铺在 `src/` 下，与 `audio/` `memory/` `persona/` `team/`
//! 混在一起。后果是「哪些是主干、哪些是可替换能力」只能靠读代码判断，
//! 而 `orchestrator.rs`（3,578 行）与 `tools.rs`（469 行）在目录里是平级的，
//! 看上去同等重要。
//!
//! 分成 `kernel/` 之后，边界变成一条**目录级**的约束：
//!
//! | 目录 | 何时会改 |
//! |---|---|
//! | `kernel/` | 编排流程本身变了（罕见） |
//! | `plugin/` | 插件契约变了（罕见） |
//! | `builtin/` | 某个后端换了（常见，且不影响上面两层） |
//!
//! # 内核依赖什么
//!
//! 只依赖 `plugin::` 里的 trait，不依赖 `builtin::` 的任何具体类型。
//! 这条约束的可验证形式是：`kernel/` 下**没有** `use crate::audio::OpenAiSttBackend`
//! 这类具体类型的引入。换一个语音后端，`kernel/` 一行不改。
//!
//! # 与 `llm/` `audio/` 等旧模块的关系
//!
//! 那些模块**继续存在**，它们是实现（`llm::LlmClient` 是 `ChatProvider` 的一个实现）。
//! 本层通过 trait 使用它们，`builtin/` 负责把实现注册成插件。
//! 这条分层是渐进的：先把主干收进 `kernel/`，实现留在原地，
//! 由 `builtin/` 做适配 —— 而不是一次性重写，那会让 403 个测试同时失效。

pub mod error;
pub mod orchestrator;
pub mod session;
pub mod stats;

// 注意：这里**不做** `pub use orchestrator::*` 之类的扁平重导出。
//
// 理由：`orchestrator` 与 `stats` 里都有 `Stats` 相关命名，
// 扁平导出会让 `kernel::Result` 指代不明（`error::Result` 还是别的）。
// 保持 `kernel::orchestrator::Orchestrator` 这样的全路径，
// 消歧成本为零，而 `lib.rs` 里已经提供了 `jarvis_brain::Orchestrator`
// 这样的短路径给外部使用。
