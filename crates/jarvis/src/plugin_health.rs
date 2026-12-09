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
    /// 累计重启次数。
    ///
    /// # 为什么要报出来
    ///
    /// 宿主重启是**正常**的（崩溃后自愈），但「重启了 50 次」是告警信号 ——
    /// 说明有个稳定复现的崩溃在反复发生。只报 `host_dead: false` 会让
    /// 这种情况看起来完全健康。
    /// # 为什么是 `Arc<AtomicU64>` 而不是 `u64`
    ///
    /// 装配期读一次存成数字，之后的重启全都看不到 —— 报一个永远不变的 0，
    /// 比不报更糟：它看起来像「从没重启过」，而实际可能是「一直在重启」。
    restarts: Option<Arc<std::sync::atomic::AtomicU64>>,
    /// 是否已放弃重启。
    ///
    /// 放弃之后所有对话调用直接失败，直到人工介入。这是**必须报**的状态：
    /// 否则从外部看只是「对话不好用了」。
    given_up: Option<Arc<AtomicBool>>,
}

impl PluginHealthState {
    /// 非隔离形态（进程内 provider）。
    pub fn in_process() -> Self {
        Self::default()
    }

    /// 隔离形态（不带重启统计）。
    ///
    /// `dead` 要与 `RemoteChatProvider` 内部那个 `Arc<AtomicBool>`
    /// 是**同一个** —— 共享之后健康检查看到的就是真实状态。
    ///
    /// 生产装配用 [`Self::isolated_shared`]（要带重启计数）。
    /// 这个留给不需要重启语义的场景与测试。
    #[cfg_attr(not(test), allow(dead_code))]
    pub fn isolated(host_id: impl Into<String>, dead: Arc<AtomicBool>) -> Self {
        Self {
            isolated: true,
            host_id: Some(host_id.into()),
            host_dead: Some(dead),
            restarts: None,
            given_up: None,
        }
    }

    /// 带重启统计的隔离形态（静态值，仅测试用）。
    #[cfg_attr(not(test), allow(dead_code))]
    pub fn isolated_with_restarts(
        host_id: impl Into<String>,
        dead: Arc<AtomicBool>,
        restarts: u64,
        given_up: bool,
    ) -> Self {
        Self {
            isolated: true,
            host_id: Some(host_id.into()),
            host_dead: Some(dead),
            restarts: Some(Arc::new(std::sync::atomic::AtomicU64::new(restarts))),
            given_up: Some(Arc::new(AtomicBool::new(given_up))),
        }
    }

    /// 带**共享**重启统计的隔离形态（生产用）。
    ///
    /// 句柄来自 `SupervisedChatProvider::restarts_flag()` /
    /// `given_up_flag()` —— 同一个 `Arc`，读到的是当前值。
    pub fn isolated_shared(
        host_id: impl Into<String>,
        dead: Arc<AtomicBool>,
        restarts: Arc<std::sync::atomic::AtomicU64>,
        given_up: Arc<AtomicBool>,
    ) -> Self {
        Self {
            isolated: true,
            host_id: Some(host_id.into()),
            host_dead: Some(dead),
            restarts: Some(restarts),
            given_up: Some(given_up),
        }
    }

    /// 累计重启次数（非隔离时为 0）。
    pub fn restarts(&self) -> u64 {
        self.restarts
            .as_ref()
            .map(|r| r.load(Ordering::Relaxed))
            .unwrap_or(0)
    }

    /// 是否已放弃重启（非隔离时为 false）。
    pub fn given_up(&self) -> bool {
        self.given_up
            .as_ref()
            .map(|g| g.load(Ordering::Relaxed))
            .unwrap_or(false)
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

    /// 重启统计要如实报出。
    ///
    /// # 为什么这条值得单独测
    ///
    /// 「重启了 50 次」与「从没重启过」在 `host_dead` 上完全一样（都是
    /// false），但含义天差地别：前者有个稳定复现的崩溃在反复发生。
    /// 不报重启次数，这种情况看起来完全健康。
    #[test]
    fn restarts_are_reported() {
        let dead = Arc::new(AtomicBool::new(false));
        let s = PluginHealthState::isolated_with_restarts("h", dead, 50, false);
        assert_eq!(s.restarts(), 50);
        assert!(!s.given_up());
    }

    /// 「已放弃重启」必须报出来。
    ///
    /// 放弃之后所有对话调用直接失败。若不报，从外部看只是
    /// 「对话不好用了」，没人知道是重启到了上限。
    #[test]
    fn given_up_is_reported() {
        let dead = Arc::new(AtomicBool::new(true));
        let s = PluginHealthState::isolated_with_restarts("h", dead, 5, true);
        assert!(s.given_up(), "必须报出已放弃");
        assert_eq!(s.host_dead(), Some(true));
    }

    /// 非隔离形态下重启统计是零值，不是「未知」。
    ///
    /// 进程内 provider 不会重启（没有进程可重启），所以 0 是准确的。
    #[test]
    fn in_process_reports_zero_restarts() {
        let s = PluginHealthState::in_process();
        assert_eq!(s.restarts(), 0);
        assert!(!s.given_up());
    }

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
