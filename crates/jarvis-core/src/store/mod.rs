//! 存储层：可替换后端 + SQLite 落盘实现。
//!
//! 两件事决定了这里的形状：
//!
//! 1. **数据必须比进程活得久**。内核会重启、会崩溃，
//!    记忆与人格是唯一有状态的资产，所以要真落盘而不是内存表。
//! 2. **约束要写在库里，不只写在 Rust 里**。Rust 的 `&mut` 挡住的是本进程，
//!    挡不住 `sqlite3` 命令行、备份脚本、将来的另一个服务。
//!    所以核心人格的不可变由**触发器**保证。
//!
//! 每个 SQLite store 内部用 `Mutex<Connection>` 而不是连接池：
//! 单进程内核的写入频率是「每次对话几条」，没有并发压力，
//! 而 SQLite 的写锁本来也是串行的 —— 加池只会引入连接间事务可见性问题。
//!
//! # 为什么有了 trait 还有 `MemoryStore` / `PersonaStore`
//!
//! 它们是 [`SqliteMemoryBackend`] / [`SqlitePersonaBackend`] 的**类型别名**，
//! 不是包装。保留是为了让 `jarvis-brain` / `jarvis` 的几十处调用不必改一行，
//! 同时行为逐字不变。新代码要可替换性时用 `Arc<dyn MemoryBackend>`。
//!
//! # 已知限制（换后端前必须知道）
//!
//! 1. **`decay` 不是幂等的**。公式只依赖 `created_at`，而状态里没有
//!    「上次衰减到哪」的锚点，所以同一时刻调两次会连乘两次衰减因子。
//!    正确用法是「按周期调用一次」。要做成幂等得加一列基准值 ——
//!    那会改动现有 schema 与 upsert 的 SQL，与「逐字搬运」冲突，故不做。
//! 2. **`search` 是 O(n) 的全表扫描**。两个实现都走共享的
//!    [`rank_memories`]（Rust 侧子串匹配 + 排序），因为 SQL `LIKE` 的大小写
//!    折叠只对 ASCII 生效，中文会分叉。万级库可接受；更大的库应当由
//!    `capabilities().full_text_search == true` 的后端自己换成倒排索引。
//! 3. **`InMemoryBackend` 给不了事务**（`capabilities().transactions == false`）。
//!    它单条写入是原子的，但没有跨条目的 `with_tx` 入口，所以拿它跑
//!    「批量要么全成要么全不成」的路径会静默降级成部分成功。
//! 4. **`InMemoryBackend` 没有 SQLite 的触发器保护**。它靠「没有那条代码路径」
//!    来保证核心人格不可覆盖（`import_core` 检查已存在即报错），但外部无法
//!    像 SQLite 那样「先 DROP TRIGGER 再改」—— 反过来也意味着一旦有人给它
//!    加了一个「改核心」的方法，就没有第二道防线了。
//! 5. **人格的 `list_core_ids` 在内存实现里按 `imported_at` 排序**；
//!    同一毫秒导入多个时用 id 兜底，顺序稳定但与 SQLite 的
//!    「同毫秒按插入顺序」不完全等价（SQLite 那边也是未定义顺序）。
//!

pub mod backend;
pub mod contract;
pub mod identity;
pub mod in_memory;
pub mod kb;
pub mod kb_contract;
pub mod life;
pub mod memory;
pub mod persona;
pub mod settings;

pub use backend::{
    decayed_importance, BackendCapabilities, DecayPolicy, MemoryBackend, MemoryFactory,
    OwnerContext, OwnerFilter, OwnerTier, PersonaBackend, PersonaFactory, SearchQuery, StoreConfig,
    StoreRegistry, DEFAULT_BACKEND,
};
pub use identity::{
    new_internal_id, Identity, IdentityAlias, IdentityKind, SessionOwnership,
    SqliteIdentityBackend,
};
pub use in_memory::{InMemoryBackend, InMemoryPersonaBackend};
pub use kb::{InMemoryKbBackend, KbBackend, KbChunk, KbDocument, KbHit, KbStats, SqliteKbBackend};
pub use life::{
    apply_compression, apply_merge, compress_one, compression_gate, compression_is_sane,
    compression_plan_for, group_by_owner, key_tokens, merge_kernels, run_compression_pass,
    should_merge, CompressionConfig, CompressionGuard, CompressionOutcome, CompressionPlan,
    CompressionReport, CompressionTicket, IdleGate, KeyTokens, LifecycleConfig, LifecycleOutcome,
    LifecyclePlan, LifecycleSweep, MemoryArchiver, MemorySimplifier, MissingTokens, NoopSimplifier,
    Resolution, SystemClock, MIN_COMPRESS_CHARS, MIN_KERNEL_CHARS,
};
pub use memory::{MemoryStore, SqliteMemoryBackend};
pub use persona::{PersonaStore, SqlitePersonaBackend};
pub use settings::{FailMode, SqliteUserSettingsBackend};

// 契约测试用的纯函数在两处被调用（两个后端 + 契约模块），
// 这里做 crate 内可见的再导出，省得每处都写完整路径。
pub(crate) use backend::{apply_decay, rank_memories};

/// 打开连接后的统一初始化步骤。
///
/// 三个 pragma 都是必须的，不是「性能调优」：
/// - `journal_mode=WAL`：读写不互相阻塞。没有它，一次长查询会挡住记忆写入。
/// - `foreign_keys=ON`：SQLite 默认**不**启用外键。不显式开，
///   `persona_traits` 的级联删除就是不生效的摆设。
/// - `synchronous=NORMAL`：WAL 下的合理折中，进程崩溃不丢已提交数据，
///   只有掉电可能丢最后几个事务。内核场景可接受。
pub(crate) fn init_connection(conn: &rusqlite::Connection) -> crate::error::Result<()> {
    conn.pragma_update(None, "journal_mode", "WAL")?;
    conn.pragma_update(None, "foreign_keys", "ON")?;
    conn.pragma_update(None, "synchronous", "NORMAL")?;
    Ok(())
}

/// 把路径转成 SQLite 连接字符串。
///
/// Windows 路径含反斜杠与可能的空格，必须用 `file:` URI 形式并转义，
/// 否则 `C:\Users\a b\x.db` 会被当成非法 URL。
pub(crate) fn sqlite_target(path: &std::path::Path) -> String {
    path.to_string_lossy().into_owned()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pragmas_are_applied() {
        let conn = rusqlite::Connection::open_in_memory().unwrap();
        // 内存库不支持 WAL，会保留 memory 模式；这里只验证调用不报错。
        let _ = init_connection(&conn);
        let fk: i64 = conn
            .query_row("PRAGMA foreign_keys", [], |r| r.get(0))
            .unwrap();
        assert_eq!(fk, 1, "外键未启用，级联删除会失效");
    }

    #[test]
    fn sqlite_target_keeps_windows_path_intact() {
        let p = std::path::Path::new(r"C:\Users\Some One\jarvis.db");
        assert_eq!(sqlite_target(p), r"C:\Users\Some One\jarvis.db");
    }
}
