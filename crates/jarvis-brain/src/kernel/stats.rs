//! 用量统计：把「花了多少 token、多少时间、多少成功」变成可查的数字。
//!
//! 为什么需要这一层：
//!
//! 现在的 token 用量只 `tracing::debug!` 打一行日志，然后消失。
//! 这意味着线上问不出这些问题：
//!
//! * 一次对话下来用掉多少 token？成本多少？
//! * 哪一步最慢 —— 判断、执行、还是汇总？
//! * 降级策略触发了几次？高的话说明 LLM 不稳。
//! * 工具调用成功率如何？某个工具一直失败就该摘掉。
//!
//! 设计取舍：
//!
//! 1. **进程内累计，不落盘**。落盘要处理并发写、轮转、损坏恢复；
//!    而这里的用途是「运行时观测」，重启归零可以接受。
//!    真要长期留存，把 `snapshot()` 定期推到监控系统即可。
//!
//! 2. **用原子操作而不是 Mutex**。统计发生在每次调用的热路径上，
//!    锁竞争会直接影响延迟。原子累加足够（允许极小的读偏）。
//!
//! 3. **分阶段计时**。只知道「总耗时」没用 —— 慢了要知道慢在判断还是执行。

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

/// 一个可累加的耗时统计（毫秒）。
#[derive(Debug, Default)]
pub struct Timer {
    total_ms: AtomicU64,
    count: AtomicU64,
    max_ms: AtomicU64,
}

impl Timer {
    pub fn new() -> Self {
        Self::default()
    }

    /// 记录一次耗时。
    pub fn record(&self, d: Duration) {
        let ms = d.as_millis() as u64;
        self.total_ms.fetch_add(ms, Ordering::Relaxed);
        self.count.fetch_add(1, Ordering::Relaxed);
        // max 用 CAS 循环：没有 fetch_max 的稳定版可用
        let mut cur = self.max_ms.load(Ordering::Relaxed);
        while ms > cur {
            match self.max_ms.compare_exchange_weak(
                cur,
                ms,
                Ordering::Relaxed,
                Ordering::Relaxed,
            ) {
                Ok(_) => break,
                Err(actual) => cur = actual,
            }
        }
    }

    pub fn count(&self) -> u64 {
        self.count.load(Ordering::Relaxed)
    }

    pub fn total_ms(&self) -> u64 {
        self.total_ms.load(Ordering::Relaxed)
    }

    pub fn max_ms(&self) -> u64 {
        self.max_ms.load(Ordering::Relaxed)
    }

    /// 平均耗时。没有样本时返回 0。
    pub fn avg_ms(&self) -> u64 {
        let c = self.count();
        if c == 0 {
            0
        } else {
            self.total_ms() / c
        }
    }
}

/// 一次 LLM 调用的用量。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct LlmUsage {
    pub prompt_tokens: u64,
    pub completion_tokens: u64,
    /// 推理 token（部分模型有，如 sensenova 的思维链）
    pub reasoning_tokens: u64,
}

impl LlmUsage {
    pub fn total(&self) -> u64 {
        self.prompt_tokens + self.completion_tokens
    }
}

/// 全量统计快照。
#[derive(Debug, Clone, Default)]
pub struct StatsSnapshot {
    // ---------- LLM ----------
    pub llm_calls: u64,
    pub llm_failures: u64,
    pub prompt_tokens: u64,
    pub completion_tokens: u64,
    pub reasoning_tokens: u64,

    // ---------- 分阶段耗时 ----------
    pub llm_decide: StageTiming,
    pub llm_summarize: StageTiming,
    pub exec_wait: StageTiming,

    // ---------- 编排 ----------
    pub turns: u64,
    pub executed_turns: u64,
    /// 走降级的次数（decide 或 summarize）
    pub degradations: u64,

    // ---------- 工具 ----------
    pub tool_calls: u64,
    pub tool_failures: u64,

    // ---------- 记忆 ----------
    pub recalls: u64,
    pub recall_hits: u64,
}

#[derive(Debug, Clone, Default)]
pub struct StageTiming {
    pub count: u64,
    pub total_ms: u64,
    pub max_ms: u64,
    pub avg_ms: u64,
}

impl StageTiming {
    fn from_timer(t: &Timer) -> Self {
        Self {
            count: t.count(),
            total_ms: t.total_ms(),
            max_ms: t.max_ms(),
            avg_ms: t.avg_ms(),
        }
    }
}

impl StatsSnapshot {
    /// 总 token 数。
    pub fn total_tokens(&self) -> u64 {
        self.prompt_tokens + self.completion_tokens
    }

    /// LLM 成功率（0..=1）。
    pub fn llm_success_rate(&self) -> f64 {
        if self.llm_calls == 0 {
            return 1.0;
        }
        let ok = self.llm_calls.saturating_sub(self.llm_failures);
        ok as f64 / self.llm_calls as f64
    }

    /// 降级率。高说明 LLM 不稳或提示词有问题。
    pub fn degradation_rate(&self) -> f64 {
        if self.turns == 0 {
            return 0.0;
        }
        self.degradations as f64 / self.turns as f64
    }

    /// 召回命中率：命中数 / 召回次数。低说明记忆库内容与查询不匹配。
    pub fn recall_hit_rate(&self) -> f64 {
        if self.recalls == 0 {
            return 0.0;
        }
        self.recall_hits as f64 / self.recalls as f64
    }

    /// 估算成本。按每百万 token 的单价算。
    ///
    /// 为什么把单价做成参数而不是内置常量：
    /// 不同模型、不同渠道的价差极大，硬编码一个数字会误导人。
    /// 调用方知道自己的计费方式。
    pub fn estimate_cost(&self, prompt_per_million: f64, completion_per_million: f64) -> f64 {
        let p = self.prompt_tokens as f64 / 1_000_000.0 * prompt_per_million;
        let c = self.completion_tokens as f64 / 1_000_000.0 * completion_per_million;
        p + c
    }

    /// 渲染成人类可读的多行文本。
    pub fn render(&self) -> String {
        let mut s = String::new();
        s.push_str("【用量统计】\n");
        s.push_str(&format!(
            "  对话轮次: {}（其中 {} 次走了执行部）\n",
            self.turns, self.executed_turns
        ));
        s.push_str(&format!(
            "  LLM 调用: {} 次，失败 {} 次（成功率 {:.1}%）\n",
            self.llm_calls,
            self.llm_failures,
            self.llm_success_rate() * 100.0
        ));
        s.push_str(&format!(
            "  Token: 输入 {} / 输出 {} / 推理 {}（合计 {}）\n",
            self.prompt_tokens,
            self.completion_tokens,
            self.reasoning_tokens,
            self.total_tokens()
        ));
        if self.degradations > 0 {
            s.push_str(&format!(
                "  降级: {} 次（占比 {:.1}%）\n",
                self.degradations,
                self.degradation_rate() * 100.0
            ));
        }
        if self.recalls > 0 {
            s.push_str(&format!(
                "  记忆召回: {} 次，命中 {} 条（命中率 {:.1}%）\n",
                self.recalls,
                self.recall_hits,
                self.recall_hit_rate() * 100.0
            ));
        }
        if self.tool_calls > 0 {
            s.push_str(&format!(
                "  工具调用: {} 次，失败 {} 次\n",
                self.tool_calls, self.tool_failures
            ));
        }
        s.push_str("  分阶段耗时:\n");
        for (name, t) in [
            ("判断", &self.llm_decide),
            ("汇总", &self.llm_summarize),
            ("执行等待", &self.exec_wait),
        ] {
            if t.count > 0 {
                // 字段不能直接进格式串（`{t.count}` 不支持），先取出来
                let (cnt, avg, mx) = (t.count, t.avg_ms, t.max_ms);
                s.push_str(&format!(
                    "    {name:<8} {cnt} 次，平均 {avg}ms，最长 {mx}ms\n"
                ));
            }
        }
        s
    }
}

/// 用量收集器。可克隆，克隆共享同一份数据。
#[derive(Clone, Default)]
pub struct Stats {
    inner: Arc<StatsInner>,
}

#[derive(Default)]
struct StatsInner {
    llm_calls: AtomicU64,
    llm_failures: AtomicU64,
    prompt_tokens: AtomicU64,
    completion_tokens: AtomicU64,
    reasoning_tokens: AtomicU64,

    llm_decide: Timer,
    llm_summarize: Timer,
    exec_wait: Timer,

    turns: AtomicU64,
    executed_turns: AtomicU64,
    degradations: AtomicU64,

    tool_calls: AtomicU64,
    tool_failures: AtomicU64,

    recalls: AtomicU64,
    recall_hits: AtomicU64,
}

impl Stats {
    pub fn new() -> Self {
        Self::default()
    }

    /// 记一次 LLM 调用（成功）。
    pub fn record_llm_success(&self, usage: LlmUsage) {
        self.inner.llm_calls.fetch_add(1, Ordering::Relaxed);
        self.inner
            .prompt_tokens
            .fetch_add(usage.prompt_tokens, Ordering::Relaxed);
        self.inner
            .completion_tokens
            .fetch_add(usage.completion_tokens, Ordering::Relaxed);
        self.inner
            .reasoning_tokens
            .fetch_add(usage.reasoning_tokens, Ordering::Relaxed);
    }

    /// 记一次 LLM 调用（失败）。失败也算一次调用 —— 否则成功率会虚高。
    pub fn record_llm_failure(&self) {
        self.inner.llm_calls.fetch_add(1, Ordering::Relaxed);
        self.inner.llm_failures.fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_decide_time(&self, d: Duration) {
        self.inner.llm_decide.record(d);
    }

    pub fn record_summarize_time(&self, d: Duration) {
        self.inner.llm_summarize.record(d);
    }

    pub fn record_exec_wait(&self, d: Duration) {
        self.inner.exec_wait.record(d);
    }

    /// 记一整轮完成。
    pub fn record_turn(&self, executed: bool) {
        self.inner.turns.fetch_add(1, Ordering::Relaxed);
        if executed {
            self.inner.executed_turns.fetch_add(1, Ordering::Relaxed);
        }
    }

    pub fn record_degradation(&self) {
        self.inner.degradations.fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_tool_call(&self, ok: bool) {
        self.inner.tool_calls.fetch_add(1, Ordering::Relaxed);
        if !ok {
            self.inner.tool_failures.fetch_add(1, Ordering::Relaxed);
        }
    }

    pub fn record_recall(&self, hits: usize) {
        self.inner.recalls.fetch_add(1, Ordering::Relaxed);
        self.inner
            .recall_hits
            .fetch_add(hits as u64, Ordering::Relaxed);
    }

    /// 取快照。
    pub fn snapshot(&self) -> StatsSnapshot {
        StatsSnapshot {
            llm_calls: self.inner.llm_calls.load(Ordering::Relaxed),
            llm_failures: self.inner.llm_failures.load(Ordering::Relaxed),
            prompt_tokens: self.inner.prompt_tokens.load(Ordering::Relaxed),
            completion_tokens: self.inner.completion_tokens.load(Ordering::Relaxed),
            reasoning_tokens: self.inner.reasoning_tokens.load(Ordering::Relaxed),
            llm_decide: StageTiming::from_timer(&self.inner.llm_decide),
            llm_summarize: StageTiming::from_timer(&self.inner.llm_summarize),
            exec_wait: StageTiming::from_timer(&self.inner.exec_wait),
            turns: self.inner.turns.load(Ordering::Relaxed),
            executed_turns: self.inner.executed_turns.load(Ordering::Relaxed),
            degradations: self.inner.degradations.load(Ordering::Relaxed),
            tool_calls: self.inner.tool_calls.load(Ordering::Relaxed),
            tool_failures: self.inner.tool_failures.load(Ordering::Relaxed),
            recalls: self.inner.recalls.load(Ordering::Relaxed),
            recall_hits: self.inner.recall_hits.load(Ordering::Relaxed),
        }
    }

    /// 清零（`/stats reset` 之类）。
    pub fn reset(&self) {
        for a in [
            &self.inner.llm_calls,
            &self.inner.llm_failures,
            &self.inner.prompt_tokens,
            &self.inner.completion_tokens,
            &self.inner.reasoning_tokens,
            &self.inner.turns,
            &self.inner.executed_turns,
            &self.inner.degradations,
            &self.inner.tool_calls,
            &self.inner.tool_failures,
            &self.inner.recalls,
            &self.inner.recall_hits,
        ] {
            a.store(0, Ordering::Relaxed);
        }
        // Timer 没有 reset，重建一份
        let fresh = StatsInner::default();
        self.inner.llm_decide.total_ms.store(0, Ordering::Relaxed);
        self.inner.llm_decide.count.store(0, Ordering::Relaxed);
        self.inner.llm_decide.max_ms.store(0, Ordering::Relaxed);
        self.inner.llm_summarize.total_ms.store(0, Ordering::Relaxed);
        self.inner.llm_summarize.count.store(0, Ordering::Relaxed);
        self.inner.llm_summarize.max_ms.store(0, Ordering::Relaxed);
        self.inner.exec_wait.total_ms.store(0, Ordering::Relaxed);
        self.inner.exec_wait.count.store(0, Ordering::Relaxed);
        self.inner.exec_wait.max_ms.store(0, Ordering::Relaxed);
        drop(fresh);
    }
}

impl std::fmt::Debug for Stats {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let s = self.snapshot();
        f.debug_struct("Stats")
            .field("turns", &s.turns)
            .field("llm_calls", &s.llm_calls)
            .field("total_tokens", &s.total_tokens())
            .finish()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn timer_accumulates() {
        let t = Timer::new();
        t.record(Duration::from_millis(10));
        t.record(Duration::from_millis(30));
        assert_eq!(t.count(), 2);
        assert_eq!(t.total_ms(), 40);
        assert_eq!(t.avg_ms(), 20);
        assert_eq!(t.max_ms(), 30);
    }

    #[test]
    fn timer_empty_average_is_zero() {
        let t = Timer::new();
        assert_eq!(t.avg_ms(), 0, "没样本时不该除零");
    }

    #[test]
    fn timer_tracks_max_correctly() {
        let t = Timer::new();
        for ms in [5, 100, 3, 50] {
            t.record(Duration::from_millis(ms));
        }
        assert_eq!(t.max_ms(), 100);
    }

    #[test]
    fn llm_usage_total() {
        let u = LlmUsage {
            prompt_tokens: 100,
            completion_tokens: 50,
            reasoning_tokens: 20,
        };
        assert_eq!(u.total(), 150, "total 不含 reasoning");
    }

    #[test]
    fn stats_counts_success_and_failure() {
        let s = Stats::new();
        s.record_llm_success(LlmUsage {
            prompt_tokens: 100,
            completion_tokens: 50,
            reasoning_tokens: 10,
        });
        s.record_llm_failure();
        let snap = s.snapshot();
        assert_eq!(snap.llm_calls, 2, "失败也算一次调用");
        assert_eq!(snap.llm_failures, 1);
        assert_eq!(snap.prompt_tokens, 100);
        assert!((snap.llm_success_rate() - 0.5).abs() < 1e-9);
    }

    #[test]
    fn success_rate_is_one_without_calls() {
        let s = Stats::new();
        assert_eq!(s.snapshot().llm_success_rate(), 1.0, "没调用时不该是 0");
    }

    #[test]
    fn turn_and_execution_counted() {
        let s = Stats::new();
        s.record_turn(false);
        s.record_turn(true);
        s.record_turn(true);
        let snap = s.snapshot();
        assert_eq!(snap.turns, 3);
        assert_eq!(snap.executed_turns, 2);
    }

    #[test]
    fn degradation_rate() {
        let s = Stats::new();
        for _ in 0..4 {
            s.record_turn(false);
        }
        s.record_degradation();
        let snap = s.snapshot();
        assert!((snap.degradation_rate() - 0.25).abs() < 1e-9);
    }

    #[test]
    fn recall_hit_rate() {
        let s = Stats::new();
        s.record_recall(3);
        s.record_recall(0);
        s.record_recall(5);
        let snap = s.snapshot();
        assert_eq!(snap.recalls, 3);
        assert_eq!(snap.recall_hits, 8);
        assert!((snap.recall_hit_rate() - 8.0 / 3.0).abs() < 1e-9);
    }

    #[test]
    fn cost_estimation() {
        let s = Stats::new();
        s.record_llm_success(LlmUsage {
            prompt_tokens: 1_000_000,
            completion_tokens: 500_000,
            reasoning_tokens: 0,
        });
        let snap = s.snapshot();
        // 输入 $2/M，输出 $8/M
        let cost = snap.estimate_cost(2.0, 8.0);
        assert!((cost - 6.0).abs() < 1e-9, "1M×2 + 0.5M×8 = 6.0，实际 {cost}");
    }

    #[test]
    fn render_contains_key_figures() {
        let s = Stats::new();
        s.record_llm_success(LlmUsage {
            prompt_tokens: 1234,
            completion_tokens: 567,
            reasoning_tokens: 89,
        });
        s.record_turn(true);
        s.record_decide_time(Duration::from_millis(120));
        let text = s.snapshot().render();
        assert!(text.contains("1234"), "应含输入 token: {text}");
        assert!(text.contains("567"), "应含输出 token");
        assert!(text.contains("判断"), "应含阶段名");
        assert!(text.contains("120"), "应含耗时");
    }

    #[test]
    fn reset_clears_everything() {
        let s = Stats::new();
        s.record_llm_success(LlmUsage {
            prompt_tokens: 100,
            completion_tokens: 50,
            reasoning_tokens: 10,
        });
        s.record_turn(true);
        s.record_recall(3);
        s.record_decide_time(Duration::from_millis(50));

        s.reset();
        let snap = s.snapshot();
        assert_eq!(snap.llm_calls, 0);
        assert_eq!(snap.turns, 0);
        assert_eq!(snap.recalls, 0);
        assert_eq!(snap.llm_decide.count, 0, "计时器也要清零");
    }

    #[test]
    fn clone_shares_data() {
        let a = Stats::new();
        let b = a.clone();
        a.record_turn(true);
        assert_eq!(b.snapshot().turns, 1, "克隆应共享同一份数据");
    }

    #[test]
    fn concurrent_updates_are_safe() {
        use std::thread;
        let s = Stats::new();
        let handles: Vec<_> = (0..8)
            .map(|_| {
                let s = s.clone();
                thread::spawn(move || {
                    for _ in 0..100 {
                        s.record_llm_success(LlmUsage {
                            prompt_tokens: 1,
                            completion_tokens: 1,
                            reasoning_tokens: 0,
                        });
                    }
                })
            })
            .collect();
        for h in handles {
            h.join().unwrap();
        }
        let snap = s.snapshot();
        assert_eq!(snap.llm_calls, 800, "并发累加不该丢计数");
        assert_eq!(snap.prompt_tokens, 800);
    }
}
