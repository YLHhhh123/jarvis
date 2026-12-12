//! 数据模型层：纯数据结构，不含任何 I/O。
//!
//! 为什么要把模型和存储分开：
//! 模型是**跨进程可序列化的契约**（决策部、执行部、未来的 Web 面板都读它），
//! 存储是**本地实现细节**（今天 SQLite，明天可能换别的）。
//! 混在一起时，一次 schema 调整就会把序列化格式带歪。

pub mod memory;
pub mod persona;

pub use memory::{
    normalize_owner, Memory, MemoryKind, MemoryOrigin, MemoryOwner, MemoryState, RecallDecision,
    Resolution,
};
// `OwnerScope` 已废弃，但继续导出：迁移路径里的 `to_owner`
// 与回滚工具需要它。
#[allow(deprecated)]
pub use memory::OwnerScope;
pub use persona::{
    CorePersona, EvolvedTrait, CORE_CONFIDENCE, CORE_PERSONA_ID, MAX_TOTAL_TRAIT_CONFIDENCE,
    MAX_TRAITS, MAX_TRAIT_CONFIDENCE, MIN_CONFIDENCE,
};

/// 当前 unix 毫秒时间戳。
///
/// 为什么统一走这里而不是各处 `Utc::now().timestamp_millis()`：
/// 1. 单位只在一处定义，不会有人误塞秒级时间戳导致记忆排序全乱；
/// 2. 测试时可以整库用同一个时间基准比对，避免「差 1ms 就失败」的抖动。
pub fn now_ms() -> i64 {
    chrono::Utc::now().timestamp_millis()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn now_ms_is_plausible_millis() {
        // 2020-01-01 之后、2100 之前。用来抓「误用秒级时间戳」。
        let t = now_ms();
        assert!(t > 1_577_836_800_000, "时间戳疑似不是毫秒: {t}");
        assert!(t < 4_102_444_800_000, "时间戳疑似不是毫秒: {t}");
    }
}
