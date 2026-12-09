//! 插件层的健康状态：把「看不见的防护」变成可观测的事实。
//!
//! # 这个模块解决什么
//!
//! 崩溃防护做了三层（panic 隔离 / 熔断 / 进程隔离），但**没有任何出口
//! 能看见它们的实际状态**。结果是：
//!
//! - 插件崩了 10 次，日志里有，但运维 `curl /v1/health` 什么都看不到
//! - 某个插件已经熔断（后续调用全被拒绝），从外部看只是「变慢了」
//! - 进程隔离开没开，只能去翻配置文件
//!
//! 这三件事都该在一个 GET 里看到。
//!
//! # 为什么不直接读 `guard` 的全局函数
//!
//! `guard::total_panics()` / `guard::broken_plugins()` 是**模块级**函数，
//! 读的是进程级全局静态。它们确实能读，但：
//!
//! 1. 隔离状态不在 guard 里 —— 它在装配期确定，是个「这一次装配的事实」
//! 2. 直接读全局会让 `health()` 依赖一个静态，测试里没法注入假值
//!
//! 所以这里分两层：**会变的**（隔离形态、宿主死活）放在这个结构体里，
//! 由装配期写入；**纯全局的**（panic 计数、熔断列表）在读取时现查。

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

/// 插件层的健康状态。
///
/// 装配期构造一次，之后只读（内部用原子量支持「宿主死了」这种突变）。
#[derive(Debug, Clone, Default)]
pub struct PluginHealthState {
    /// 对话 provider 是否跑在独立进程里。
    isolated: bool,
    /// 隔离模式下宿主进程的标识。
    host_id: Option<String>,
    /// 隔离模式下宿主的存活标记。
    ///
    /// # 为什么是 `Arc<AtomicBool>` 而不是 `bool`
    ///
    /// 宿主的死活是**运行期会变**的。装配期拿到的是「那一刻它活着」，
    /// 但之后它可能崩掉。共享同一个 `AtomicBool`（就是
    /// `RemoteChatProvider` 内部那个），健康检查才能看到真实状态，
    /// 而不是装配期的快照。
    host_dead: Option<Arc<AtomicBool>>,
}

impl PluginHealthState {
    /// 非隔离形态（进程内 provider）。
    pub fn in_process() -> Self {
        Self::default()
    }

    /// 隔离形态。
    ///
    /// `dead` 要与 `RemoteChatProvider` 内部那个 `Arc<AtomicBool>`
    /// 是**同一个** —— 共享之后健康检查看到的就是真实状态。
    pub fn isolated(host_id: impl Into<String>, dead: Arc<AtomicBool>) -> Self {
        Self {
            isolated: true,
            host_id: Some(host_id.into()),
            host_dead: Some(dead),
        }
    }

    /// 是否隔离。
    pub fn is_isolated(&self) -> bool {
        self.isolated
    }

    /// 宿主标识（非隔离时 `None`）。
    pub fn host_id(&self) -> Option<&str> {
        self.host_id.as_deref()
    }

    /// 宿主是否已死。非隔离时 `None`（这个概念不适用）。
    pub fn host_dead(&self) -> Option<bool> {
        self.host_dead
            .as_ref()
            .map(|d| d.load(Ordering::Relaxed))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn in_process_has_no_host_concepts() {
        let s = PluginHealthState::in_process();
        assert!(!s.is_isolated());
        assert_eq!(s.host_id(), None);
        assert_eq!(s.host_dead(), None, "非隔离时这个概念不适用");
    }

    #[test]
    fn isolated_reports_host_identity() {
        let dead = Arc::new(AtomicBool::new(false));
        let s = PluginHealthState::isolated("llm-1", dead);
        assert!(s.is_isolated());
        assert_eq!(s.host_id(), Some("llm-1"));
        assert_eq!(s.host_dead(), Some(false));
    }

    /// **关键：共享同一个 `AtomicBool` 才能看到真实状态。**
    ///
    /// 如果装配期克隆一份独立的值，宿主崩了健康检查还报「活着」——
    /// 那这个字段就是有害的（比不报更糟：它会让人以为一切正常）。
    #[test]
    fn host_death_is_visible_through_shared_flag() {
        let dead = Arc::new(AtomicBool::new(false));
        let s = PluginHealthState::isolated("h", Arc::clone(&dead));

        assert_eq!(s.host_dead(), Some(false));

        // 模拟宿主崩了：改的是**外部那一份**
        dead.store(true, Ordering::Relaxed);

        assert_eq!(
            s.host_dead(),
            Some(true),
            "共享同一个标记，宿主死后健康检查必须看到"
        );
    }
}
