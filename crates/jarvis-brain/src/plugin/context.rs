//! 插件能拿到的运行时上下文。
//!
//! # 为什么不把数据目录、统计器之类直接塞进 `PluginConfig`
//!
//! 因为这两类东西的性质不同：
//!
//! | | 配置（`PluginConfig`） | 上下文（`PluginContext`） |
//! |---|---|---|
//! | 来源 | 人写的文件 | 装配方在运行时决定 |
//! | 变化 | 改了就重启 | 同一进程内共享 |
//! | 敏感 | 可能有凭据 | 不含凭据 |
//!
//! 混在一起会有两个后果：一是上下文里的 `Arc` 无法序列化，
//! 二是「凭据」与「路径」在日志里难以区分对待。
//!
//! # 为什么上下文是可选依赖
//!
//! 绝大多数内置插件（LLM 客户端、关键词召回）不需要任何运行时资源，
//! 只靠配置就能构造。强迫它们接收一个用不上的上下文，
//! 等于给每个插件壳加一行噪音。所以：默认 [`BrainPlugin::build_with_context`]
//! 直接转调 [`BrainPlugin::build`]，需要的插件才覆盖。

use std::path::{Path, PathBuf};
use std::sync::Arc;

use crate::stats::Stats;

/// 插件可用的运行时依赖。
///
/// 构造后不可变（`Arc` 共享），因此可以被多个插件同时持有。
#[derive(Debug, Clone, Default)]
pub struct PluginContext {
    /// 数据目录。需要落盘的插件（本地模型缓存、向量索引）用。
    ///
    /// 为 `None` 时插件必须能降级工作（内存态）或明确报错，
    /// 不能 panic —— 「没有数据目录」在只读部署里是合法形态。
    data_dir: Option<PathBuf>,
    /// 进程级统计器。多个插件共享同一份，面板才能看到全貌。
    ///
    /// 默认新建一个空的：单测和「不关心统计」的部署不必被迫构造。
    stats: Stats,
}

impl PluginContext {
    /// 空上下文：无数据目录 + 新建空统计。
    pub fn new() -> Self {
        Self {
            data_dir: None,
            stats: Stats::new(),
        }
    }

    /// 指定数据目录（链式）。
    pub fn with_data_dir(mut self, dir: impl Into<PathBuf>) -> Self {
        self.data_dir = Some(dir.into());
        self
    }

    /// 共享外部统计器（链式）。
    pub fn with_stats(mut self, stats: Stats) -> Self {
        self.stats = stats;
        self
    }

    /// 数据目录。
    pub fn data_dir(&self) -> Option<&Path> {
        self.data_dir.as_deref()
    }

    /// 统计器（克隆只加引用计数）。
    pub fn stats(&self) -> Stats {
        self.stats.clone()
    }

    /// 在数据目录下取一个子路径。没有数据目录时返回 `None`。
    ///
    /// 这里**只拼路径不创建目录**：创建目录是副作用，
    /// 该由真正要写入的插件在它自己的 `build` 里做，
    /// 而不是每个插件构造时都顺手 mkdir 一堆空目录。
    pub fn data_path(&self, name: impl AsRef<Path>) -> Option<PathBuf> {
        self.data_dir.as_ref().map(|d| d.join(name.as_ref()))
    }
}

/// 共享上下文的类型别名。装配方按这个形状持有。
pub type SharedContext = Arc<PluginContext>;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn empty_context_has_no_data_dir() {
        let ctx = PluginContext::new();
        assert!(ctx.data_dir().is_none());
        assert!(ctx.data_path("x").is_none());
    }

    #[test]
    fn data_path_joins_without_creating() {
        let dir = std::env::temp_dir().join("jarvis-ctx-test-should-not-exist");
        let _ = std::fs::remove_dir_all(&dir);
        let ctx = PluginContext::new().with_data_dir(&dir);
        let p = ctx.data_path("sub/file.txt").unwrap();
        assert_eq!(p, dir.join("sub/file.txt"));
        // 关键：拼路径不是创建目录
        assert!(!dir.exists());
    }

    #[test]
    fn stats_are_shared() {
        let ctx = PluginContext::new();
        let a = ctx.stats();
        a.record_turn(true);
        let b = ctx.stats();
        assert_eq!(b.snapshot().turns, 1);
    }
}
