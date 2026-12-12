//! # jarvis-brain —— 决策部
//!
//! 架构前提：**决策部 + 执行部** 分离。
//!
//! | | 决策部（本 crate） | 执行部（`jarvis-exec`） |
//! |---|---|---|
//! | 想什么 | 该做什么、怎么表述 | —— |
//! | 做什么 | 调 LLM、守人格、召回记忆、编排任务 | 沙箱、子进程、文件、网络 |
//! | 不做什么 | 不执行任何命令 | 不做语义判断 |
//!
//! 这条边界由一个 `trait` 固定：决策部只认识
//! [`orchestrator::TaskExecutor`]，不认识任何具体实现。
//! 换执行部（本地进程 / 远端 worker / 容器集群）不需要改决策部一行代码。
//!
//! ## 模块
//!
//! - [`llm`]：OpenAI 兼容客户端。重点是 `chat_json` 的梯级解析修复。
//! - [`persona`]：人格守卫（规则）+ 反思器（提议）。守卫是纯函数，可穷举测试。
//! - [`memory`]：记忆召回策略（打分 / 衰减 / 去重 / 裁剪）。存储归 `jarvis-core`。
//! - [`orchestrator`]：任务编排。核心保证是 `objective` 逐字等于用户原话。
//!
//! ## 编译期约束
//!
//! `unsafe` 一律禁止：决策部没有任何理由碰裸指针，
//! 这条 lint 保证「未来也不会有人为了省一次拷贝加进来」。
//!
//! ## 与 `jarvis-core` 的关系
//!
//! `jarvis-core` 提供 `Memory` / `MemoryStore` / `CorePersona` 等存储与模型类型，
//! 以及（并行开发中的）`vector::MemoryIndex`。它们通过 feature 引入（默认全关）：
//! - **默认**：决策部只编自己，`cargo test -p jarvis-brain` 不依赖 core，
//!   也不依赖 core 拉进来的 `rusqlite(bundled)`（需要 C 工具链）。
//! - **`--features core`**：启用 [`memory::recall::core_adapter`]
//!   （`Memory` → `MemoryItem` 转换、`KeywordRecallBackend`）。
//! - **`--features vector`**：额外启用 [`memory::recall::vector_adapter`]
//!   （`MemoryIndex` → [`VectorSearch`] 的桥接）。
//!
//! 这样做的代价是「默认构建下没有真正接上 core」。这是有意的取舍 ——
//! 让决策部的四块逻辑（llm / guard / reflect / orchestrator）能独立验证，
//! 而不是等 core 交付后才能跑第一个测试。
//!
//! 召回后端的接线方式见 [`memory::recall::RecallBackend`]：
//! 决策部只认这个 trait，具体是向量检索还是关键词匹配由装配方决定。

#![deny(unsafe_op_in_unsafe_fn)]
// 决策部不需要任何 unsafe；顺带把「不小心写出来」也堵死
#![forbid(unsafe_code)]
#![warn(missing_debug_implementations)]
#![warn(rust_2018_idioms)]

pub mod audio;
pub mod builtin;
pub mod executor_stdio;
pub mod kernel;
// 知识库工具直接依赖 `jarvis_core::kb`，所以与其它 core 适配层同一道闸门：
// 不带 `core` feature 的构建里它不存在（`cargo test -p jarvis-brain` 仍可跑）。
#[cfg(feature = "core")]
pub mod kb_tools;
pub mod llm;
pub mod memory;
pub mod persona;
pub mod plugin;
pub mod team;
pub mod tools;
pub mod tools_exec;
pub mod tools_web;

// ---------------------------------------------------------------------------
// 兼容层：把 `kernel/` 下的模块挂回原来的顶层路径
// ---------------------------------------------------------------------------
//
// 为什么这么写而不是去改 61 处 `use crate::orchestrator::X`：
//
// 1. **改动面**。`orchestrator.rs` / `session.rs` / `stats.rs` / `error.rs`
//    里共有 61 处 `crate::<模块>::` 形式的相互引用，跨文件的还有 `jarvis` crate
//    里 7 处 `jarvis_brain::orchestrator::` 的引用。改路径本身是机械劳动，
//    但它制造 68 个 diff hunk —— 任何一个手滑都会让 403 个测试里的一部分变红，
//    而红的原因与「分层」毫无关系。
//
// 2. **这就是 Rust 的惯用做法**。`pub use` 建立的是一条**真实的**路径别名：
//    `crate::orchestrator` 与 `crate::kernel::orchestrator` 指向同一个模块，
//    不是两套代码。类型身份完全一致（`crate::orchestrator::Orchestrator`
//    与 `crate::kernel::orchestrator::Orchestrator` 是同一个类型），
//    所以 trait 实现、`Arc` 转换、错误类型匹配都不受影响。
//
// 3. **外部契约不变**。`jarvis` crate 里的
//    `use jarvis_brain::orchestrator::{Orchestrator, ...}` 照旧编译 ——
//    这条别名就是为它留的。要迁移到 `jarvis_brain::kernel::orchestrator`
//    可以以后慢慢做，不做也能一直跑。
//
// 代价：模块搜索时会在 `src/` 与 `src/kernel/` 之间多跳一次。
// 这个代价由 IDE 的 go-to-definition 承担，不影响运行期、不影响编译期。
pub use kernel::{error, orchestrator, session, stats};

pub use error::{BrainError, Result};

pub use audio::{
    AudioClient, AudioError, AudioOutput, LocalSttBackend, LocalSttConfig, MockSttBackend,
    ModelPresence, OpenAiSttBackend, SttBackend, SttConfig, SttRequest, SttResponse, SttRouter,
    TtsConfig, MAX_AUDIO_BYTES,
};
pub use llm::{LlmClient, LlmSettings, Message};
#[cfg(feature = "core")]
pub use kb_tools::{
    kb_tool_names, list_knowledge_spec, register_kb_tools, search_knowledge_spec, KbToolHandler,
    LIST_KNOWLEDGE, SEARCH_KNOWLEDGE,
};
pub use memory::{
    MemoryItem, NoopRecallBackend, RecallBackend, RecallConfig, Recaller, VectorRecallBackend,
    VectorSearch,
};
pub use executor_stdio::StdioExecutor;
pub use orchestrator::{
    looks_like_command, AudioInput, ExecutionTrace, FallbackPolicy, IntentDecision, Orchestrator,
    OrchestratorConfig, Progress, RecallOwnerResolver, TaskExecutor, TranscriptionInfo, TurnIdentity,
    TurnInput, TurnOutcome, DEGRADED_REPLY,
};
pub use session::{
    handle_team_turn_in_session, handle_team_turn_in_session_streaming,
    handle_turn_in_session, handle_turn_in_session_streaming, handle_turn_in_session_with_ident,
    handle_turn_in_session_with_media, Session, SessionConfig, Turn,
};
pub use stats::{LlmUsage, Stats, StatsSnapshot};
pub use team::{
    builtin_agent_specs, delegate::delegate_tool_spec, AgentFactory, AgentRegistry, AgentSpec,
    DelegateHandler, DelegationBudget, DelegationResult, Supervisor, SupervisorConfig,
    TeamOutcome, DELEGATE_TOOL,
};
pub use tools::{ParamSpec, ToolCall, ToolKind, ToolRegistry, ToolSpec};
pub use tools_exec::{
    InternalToolHandler, MemoryAccess, MemoryHit, MemoryToolHandler, ToolDispatcher, ToolOutcome,
};
pub use tools_web::{
    render_result, KeyLease, KeyRotator, ProviderConfig, RotatorError, SearchFailure, SearchHit,
    SearchProvider, SearchResult, WebSearchClient, WebSearchConfig, WebSearchToolHandler,
    DEFAULT_COUNT, MAX_COUNT,
};
pub use persona::{
    AppliedTrait, DialogTurn, EvolveConfig, EvolveState, Guard, GuardConfig, Persona,
    RecordSummary, ReflectConfig, ReflectOutcome, ReflectedTrait, Reflector, RejectedTrait,
    Trait, Verdict, Violation, MAX_APPLIED_PER_ROUND,
};

/// 决策部自报版本。握手时放进 `Hello.brain_version`。
pub const BRAIN_VERSION: &str = env!("CARGO_PKG_VERSION");

/// 构造一个待发送的握手帧。
///
/// 放在这里而不是 `jarvis-proto`：握手内容是**决策方**的策略
/// （报告粒度要多少），协议层只负责结构。
pub fn hello(report_level: jarvis_proto::ReportLevel) -> jarvis_proto::Frame {
    jarvis_proto::Frame::Hello(jarvis_proto::Hello {
        protocol_version: jarvis_proto::PROTOCOL_VERSION,
        brain_version: BRAIN_VERSION.to_string(),
        report_level,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn version_is_populated() {
        assert!(!BRAIN_VERSION.is_empty());
        // workspace 统一 0.1.0
        assert_eq!(BRAIN_VERSION, "0.1.0");
    }

    #[test]
    fn hello_frame_is_well_formed() {
        let f = hello(jarvis_proto::ReportLevel::Stages);
        assert_eq!(f.direction(), jarvis_proto::Direction::ToExec);
        match f {
            jarvis_proto::Frame::Hello(h) => {
                assert_eq!(h.protocol_version, jarvis_proto::PROTOCOL_VERSION);
                assert_eq!(h.brain_version, BRAIN_VERSION);
            }
            other => panic!("类型不对: {other:?}"),
        }
    }

    #[test]
    fn hello_roundtrips_through_protocol() {
        let f = hello(jarvis_proto::ReportLevel::Trace);
        let line = jarvis_proto::encode(&f).unwrap();
        let back = jarvis_proto::decode(&line).unwrap();
        match back {
            jarvis_proto::Frame::Hello(h) => {
                assert_eq!(h.report_level, jarvis_proto::ReportLevel::Trace)
            }
            other => panic!("类型不对: {other:?}"),
        }
    }
}




