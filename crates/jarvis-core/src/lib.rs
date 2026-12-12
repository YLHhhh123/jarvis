//! # jarvis-core — 存储与数据模型层
//!
//! 智能体内核的最底层：**记忆**与**人格**。它不含任何 I/O 循环、
//! 不调用 LLM、不认识协议帧 —— 上层（jarvis-brain）把它们当纯数据结构与
//! 有状态的库来用。
//!
//! ## 为什么这层要这么「重」
//!
//! 内核重写过程中真正的难点不是功能，而是**不让状态腐化**：
//!
//! - 记忆会不断被写入、命中、取代。`created_at` 一旦可变，时效衰减就崩了，
//!   旧结论会靠改几个字永久霸占召回榜。
//! - 人格是用户唯一明确要求「不可被扭曲」的东西。它是所有判断的锚点，
//!   一旦能被演化层或外部 SQL 悄悄改掉，后面所有行为都失去依据。
//!
//! 所以本 crate 的约束分三层落地：类型系统（改不出来）、
//! SQL 触发器（改不进去）、哈希校验（改了进去也读不出来）。
//!
//! ## 模块
//!
//! - [`model`] — 纯数据结构，跨进程可序列化，无 I/O。
//! - [`store`] — 可替换后端（trait）+ SQLite / 内存两个实现，含不可变保护。
//! - [`vector`] — 向量索引 / 持久化 / 嵌入客户端（语义检索的地基）。
//! - [`error`] — 统一错误类型。
//! - [`config`] — 配置结构与校验。
//!
//! ## 快速上手
//!
//! ```no_run
//! use jarvis_core::model::{Memory, MemoryKind, CorePersona, EvolvedTrait};
//! use jarvis_core::store::{MemoryStore, PersonaStore};
//!
//! # fn main() -> jarvis_core::error::Result<()> {
//! // 记忆：写、召回打点、列举
//! let mem = MemoryStore::open("./data/memories.db")?;
//! let m = Memory::new("用户偏好简洁回答", MemoryKind::Pref)
//!     .with_title("语气")
//!     .with_importance(0.9);
//! mem.upsert(&m)?;
//! mem.touch_many(std::slice::from_ref(&m.id))?;
//! let top = mem.list(Some(MemoryKind::Pref), 10, 0)?;
//!
//! // 人格：核心只写一次，演化层受限演化
//! let per = PersonaStore::open("./data/persona.db")?;
//! per.import_core("default", "你是用户的助手，绝不撒谎。")?;
//! per.add_trait("default", "tone", "terse", vec!["她说别废话".into()], 0.9)?;
//! let text = per.compose("default")?;      // 以核心原文逐字开头
//! assert!(per.verify_integrity("default")?);
//! # Ok(())
//! # }
//! ```
//!
//! ## 不变量清单（改代码前请读）
//!
//! 1. `Memory.importance ∈ [0,1]`，构造与写入两处夹紧，NaN 归一到 0.5。
//! 2. `Memory.created_at` 永不进入 UPDATE。
//! 3. 核心人格：无覆盖路径、无 UPDATE、无 DELETE、读取强制校验哈希。
//! 4. 演化层：单条 ≤ 0.2、总量 ≤ 0.8、条数 ≤ 12、单条 ≥ 0.05。
//! 5. `compose` 输出必须以核心原文逐字开头。
//! 6. 任何 `MemoryBackend` / `PersonaBackend` 实现必须给出**相同**的
//!    检索顺序、`created_at` 只读语义与衰减结果（`store::contract` 守着）。
//!
//! 这些都有对应的 `#[cfg(test)]` 用例守着，改动请先跑
//! `cargo test -p jarvis-core`。
//!
//! ## 换存储后端
//!
//! ```no_run
//! use jarvis_core::store::{MemoryBackend, StoreConfig, StoreRegistry};
//! use jarvis_core::model::{Memory, MemoryKind};
//! use std::sync::Arc;
//!
//! # fn main() -> jarvis_core::error::Result<()> {
//! let reg = StoreRegistry::with_builtins();
//!
//! // 缺省（等价于老代码 MemoryStore::open）
//! let sqlite: Arc<dyn MemoryBackend> =
//!     reg.build_memory("sqlite", &StoreConfig::sqlite("jarvis-data/memory.db"))?;
//!
//! // 测试/临时会话：纯内存，不碰磁盘
//! let scratch: Arc<dyn MemoryBackend> =
//!     reg.build_memory("memory", &StoreConfig::in_memory())?;
//!
//! sqlite.add(&Memory::new("用户用 X570", MemoryKind::Fact))?;
//! # let _ = scratch;
//! # Ok(())
//! # }
//! ```

// 禁止 unsafe：本 crate 的收益不值得任何未定义行为的风险。
// 如果将来向量运算需要 SIMD，那是 jarvis-cvec 的职责，不是这里。
#![forbid(unsafe_code)]
// 公开项缺文档视为错误 —— 这层是其他 crate 的依赖面，文档不能靠自觉。
#![deny(missing_docs)]

pub mod config;
pub mod error;
pub mod kb;
pub mod model;
pub mod store;
pub mod vector;

pub use config::Config;
pub use error::{CoreError, Result};
pub use kb::{IngestOutcome, IngestRequest, KbService, SearchRequest};
pub use model::{
    normalize_owner, Memory, MemoryKind, MemoryOrigin, MemoryOwner, MemoryState, RecallDecision,
    Resolution,
};
// `OwnerScope` 已废弃，但**必须继续导出**：它是迁移路径要用到的类型
// （`OwnerScope::to_owner` 把 v1 的 owner_scope 列翻成混合维度），
// 而 `jarvis-core` 之外的回滚/运维工具会用到它。
#[allow(deprecated)]
pub use model::OwnerScope;
pub use store::{
    BackendCapabilities, FailMode, Identity, IdentityAlias, IdentityKind, InMemoryBackend,
    InMemoryKbBackend, InMemoryPersonaBackend, KbBackend, KbChunk, KbDocument, KbHit, KbStats,
    LifecycleConfig, LifecycleOutcome, LifecyclePlan, LifecycleSweep, MemoryBackend, MemoryStore,
    OwnerContext, OwnerFilter, OwnerTier, PersonaBackend, PersonaStore, SearchQuery,
    SessionOwnership, SqliteIdentityBackend, SqliteKbBackend, SqliteMemoryBackend,
    SqlitePersonaBackend, SqliteUserSettingsBackend, StoreConfig, StoreRegistry,
};
// `Resolution` 只从 `model` 导出一次（它是模型层的类型）。
// `store::life` 里那条 `pub use` 是**路径别名**，指向同一个类型 ——
// 两个模块都能写 `store::life::Resolution`，但 crate 根只有一个名字。
pub use vector::{EmbedConfig, Embedder, MemoryIndex, VectorIndex};

/// crate 版本，供启动日志与握手自报使用。
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn version_is_wired_to_cargo() {
        assert!(!VERSION.is_empty());
        assert!(VERSION.starts_with(char::is_numeric) || VERSION.contains('.'));
    }

    /// 端到端：两个 store 一起用，模拟内核启动时的最小路径。
    #[test]
    fn end_to_end_smoke() {
        let mem = MemoryStore::open_in_memory().unwrap();
        let per = PersonaStore::open_in_memory().unwrap();

        per.import_core("default", "核心：只说真话。").unwrap();
        per.add_trait("default", "verbosity", "low", vec!["证据".into()], 0.5)
            .unwrap();

        let m = Memory::new("用户在写 Rust 内核", MemoryKind::Fact);
        mem.upsert(&m).unwrap();
        mem.touch_many(std::slice::from_ref(&m.id)).unwrap();

        assert_eq!(mem.count().unwrap(), 1);
        assert_eq!(mem.get(&m.id).unwrap().unwrap().hit_count, 1);

        let persona_text = per.compose("default").unwrap();
        assert!(persona_text.starts_with("核心：只说真话。"));
        assert!(per.verify_integrity("default").unwrap());
    }
}
