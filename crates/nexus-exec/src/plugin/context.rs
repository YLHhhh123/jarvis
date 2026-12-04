//! 后端运行时上下文：一次执行里那些「所有后端都要知道」的东西。
//!
//! 为什么不是把参数直接塞进 `execute` 签名：
//! 后端需要的公共信息会随需求增长（截止时间、输出上限、任务 id、日志前缀……）。
//! 每加一项就改 trait 签名，意味着所有后端实现全部要改一遍 ——
//! 这正是「稳定内核 / 可替换插件」要避免的耦合。
//! 装进一个结构体后，新增字段只影响需要读它的后端。
//!
//! 刻意**不含**的东西：
//! - 后端自己的配置（那属于后端的构造参数，不是每次执行的公共上下文）；
//! - 沙箱（只有 local 需要，它是 local 的私事）。

use std::sync::atomic::AtomicU32;
use std::sync::Arc;
use std::time::{Duration, Instant};

/// 一次执行的公共上下文。
#[derive(Debug, Clone)]
pub struct BackendContext {
    /// 正在执行的后端 id。
    pub backend_id: String,
    /// 任务 id（回帧要用）。
    pub task_id: String,
    /// 本次执行的墙钟上限。`None` = 不设上限（由后端自己决定）。
    pub timeout: Option<Duration>,
    /// 单次执行保留的输出字节上限。0 表示不截断。
    pub max_output_bytes: usize,
    /// 子进程 pid 回填槽。非本地后端留空 / 保持 0。
    ///
    /// 为什么要传下来而不是后端自己存：
    /// 取消时要能报出「杀了哪个 pid」，而取消是协议层发起的。
    /// 槽位由进程表分配、由后端填、由取消路径读 —— 三者共享一块内存，
    /// 不需要轮询也不需要额外加锁。
    pub pid_slot: Option<Arc<AtomicU32>>,
    /// 开始时刻。用 `Instant` 而非 `SystemTime`：它不受系统时钟调整影响，
    /// 算耗时不能用会被 NTP 拨动的钟。
    started: Instant,
}

impl BackendContext {
    pub fn new(backend_id: impl Into<String>, task_id: impl Into<String>) -> Self {
        Self {
            backend_id: backend_id.into(),
            task_id: task_id.into(),
            timeout: None,
            max_output_bytes: 256 * 1024,
            pid_slot: None,
            started: Instant::now(),
        }
    }

    /// 绑定 pid 回填槽（进程表分配的那一块）。
    pub fn with_pid_slot(mut self, slot: Arc<AtomicU32>) -> Self {
        self.pid_slot = Some(slot);
        self
    }

    pub fn with_timeout(mut self, timeout: Duration) -> Self {
        // 0 秒超时会让任何任务立刻失败，通常是配置忘了填。
        // 按「不设上限」处理，并在日志里留痕，比静默全部超时好。
        if timeout.is_zero() {
            tracing::warn!(backend = %self.backend_id, "超时为 0，按不设上限处理");
            self.timeout = None;
        } else {
            self.timeout = Some(timeout);
        }
        self
    }

    pub fn with_max_output(mut self, bytes: usize) -> Self {
        self.max_output_bytes = bytes;
        self
    }

    /// 已消耗的时间。
    pub fn elapsed(&self) -> Duration {
        self.started.elapsed()
    }

    pub fn elapsed_ms(&self) -> u64 {
        self.started.elapsed().as_millis() as u64
    }

    /// 剩余预算。`None` = 不设上限。
    ///
    /// 已经超时返回 `Some(ZERO)` 而不是 `None` —— 
    /// 「没有预算了」和「预算无限」是相反的意思，混起来会让超时判断彻底失效。
    pub fn remaining(&self) -> Option<Duration> {
        self.timeout.map(|t| t.saturating_sub(self.elapsed()))
    }

    pub fn is_expired(&self) -> bool {
        self.remaining().map(|r| r.is_zero()).unwrap_or(false)
    }

    /// 取剩余预算，没有上限时用 `fallback`。
    /// 后端用这个给 `tokio::time::timeout` 直接取一个具体值。
    pub fn remaining_or(&self, fallback: Duration) -> Duration {
        self.remaining().unwrap_or(fallback)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn defaults() {
        let c = BackendContext::new("local", "t1");
        assert_eq!(c.backend_id, "local");
        assert_eq!(c.task_id, "t1");
        assert!(c.timeout.is_none());
        assert_eq!(c.max_output_bytes, 256 * 1024);
    }

    #[test]
    fn zero_timeout_means_unlimited() {
        let c = BackendContext::new("x", "t").with_timeout(Duration::ZERO);
        assert!(c.timeout.is_none(), "0 秒应视为不设上限");
        assert!(c.remaining().is_none());
        assert!(!c.is_expired(), "无上限时永不过期");
    }

    #[test]
    fn remaining_decreases() {
        let c = BackendContext::new("x", "t").with_timeout(Duration::from_secs(60));
        let r1 = c.remaining().expect("应有剩余");
        assert!(r1 <= Duration::from_secs(60));
        assert!(!c.is_expired());
    }

    #[test]
    fn expired_is_some_zero_not_none() {
        let c = BackendContext::new("x", "t");
        // 手工构造一个已过期的上下文：超时 1ms 并真的等过去。
        let c = BackendContext {
            timeout: Some(Duration::from_millis(1)),
            started: Instant::now() - Duration::from_secs(5),
            ..c
        };
        assert_eq!(c.remaining(), Some(Duration::ZERO));
        assert!(c.is_expired());
    }

    #[test]
    fn remaining_or_falls_back() {
        let c = BackendContext::new("x", "t");
        assert_eq!(
            c.remaining_or(Duration::from_secs(7)),
            Duration::from_secs(7)
        );
        let c2 = BackendContext::new("x", "t").with_timeout(Duration::from_secs(60));
        assert!(c2.remaining_or(Duration::from_secs(7)) <= Duration::from_secs(60));
    }

    #[test]
    fn elapsed_ms_is_non_decreasing() {
        let c = BackendContext::new("x", "t");
        let a = c.elapsed_ms();
        std::thread::sleep(Duration::from_millis(2));
        let b = c.elapsed_ms();
        assert!(b >= a);
    }
}
