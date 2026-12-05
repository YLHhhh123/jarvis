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
///
/// # 为什么这几个字段都是 `u64` 而不是 `u32`
///
/// 上游 schema 里是整数，`u32` 够用。但这一层是**累加器**：
/// 一轮里 decide + summarize + N 次委派会加在一起，
/// 长时间跑批量任务时理论上能越过 `u32` 上限。
/// 用 `u64` 让「加到溢出」这件事在类型上就不成立。
///
/// # 关于「没有数据就是 0」
///
/// 这里的 0 **只表示上游没给**，绝不表示「我估出来是 0」。
/// 任何按字符数除出来的近似值都不许写进这个结构 ——
/// 客户端会拿 `usage` 计费，估算值等于给用户算错钱。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct LlmUsage {
    pub prompt_tokens: u64,
    pub completion_tokens: u64,
    /// 推理 token（部分模型有，如 sensenova 的思维链）
    pub reasoning_tokens: u64,
    /// 命中 prompt 缓存的 token 数（上游 `prompt_tokens_details.cached_tokens`）。
    ///
    /// 它是 `prompt_tokens` 的**子集**，不参与 `total()` ——
    /// 否则同一个 token 会被算两遍。这里单独留一个字段，
    /// 是因为按缓存计费的客户端需要知道「这部分便宜」。
    /// 上游不给就保持 0。
    pub cache_hit_tokens: u64,
}

impl LlmUsage {
    /// 总量。
    ///
    /// 公式与 OpenAI 一致：`prompt + completion`。
    /// `reasoning_tokens` **不加**：它已经包含在 `completion_tokens` 里
    /// （上游的 `completion_tokens_details.reasoning_tokens` 是子集），
    /// 加进来就是重复计数。`cache_hit_tokens` 同理。
    pub fn total(&self) -> u64 {
        self.prompt_tokens + self.completion_tokens
    }

    /// 累加到自身。
    ///
    /// # 为什么需要它
    ///
    /// 一轮对话可能调多次 LLM（decide + summarize，团队路径还有 N 次委派）。
    /// OpenAI 的 `usage` 语义是「整轮总量」，所以这里也累计 ——
    /// 只报最后一次调用的量会让多步轮次严重低报。
    ///
    /// 注意这是**纯加法**：没有数据的那次贡献 0，不会被「平均」掉。
    pub fn add(&mut self, other: &LlmUsage) {
        self.prompt_tokens += other.prompt_tokens;
        self.completion_tokens += other.completion_tokens;
        self.reasoning_tokens += other.reasoning_tokens;
        self.cache_hit_tokens += other.cache_hit_tokens;
    }

    /// 累加并返回自身，便于链式写法。
    pub fn plus(mut self, other: &LlmUsage) -> Self {
        self.add(other);
        self
    }

    /// 有没有拿到任何真实计数。
    ///
    /// 用来区分「上游一句话都没给」与「上游给了但确实是 0」——
    /// 两者在响应里都写 0，但日志里要能分开，
    /// 否则排查「用量面板全 0」时无法判断是上游不返回还是解析坏了。
    pub fn is_empty(&self) -> bool {
        self.prompt_tokens == 0
            && self.completion_tokens == 0
            && self.reasoning_tokens == 0
            && self.cache_hit_tokens == 0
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
            cache_hit_tokens: 0,
        };
        assert_eq!(u.total(), 150, "total 不含 reasoning");
    }

    /// 用例 1：`add` 逐字段累加，一个都不许漏。
    ///
    /// 为什么这条要单独钉：`cache_hit_tokens` 是后加的字段，
    /// 手写 `+=` 的时代最容易漏的正是「新加的那个」——
    /// 而漏掉的表现是「缓存命中量悄悄少了一半」，没人会立刻发现。
    #[test]
    fn llm_usage_add_sums_every_field() {
        let mut a = LlmUsage {
            prompt_tokens: 100,
            completion_tokens: 40,
            reasoning_tokens: 10,
            cache_hit_tokens: 30,
        };
        let b = LlmUsage {
            prompt_tokens: 7,
            completion_tokens: 3,
            reasoning_tokens: 2,
            cache_hit_tokens: 5,
        };
        a.add(&b);
        assert_eq!(a.prompt_tokens, 107);
        assert_eq!(a.completion_tokens, 43);
        assert_eq!(a.reasoning_tokens, 12);
        assert_eq!(a.cache_hit_tokens, 35, "缓存命中也要累加，不许漏");
    }

    /// 用例 2：`total()` 只算 prompt + completion。
    ///
    /// reasoning 与 cached 都是各自父项的子集，加进来就是重复计数，
    /// 而客户端会按 `total_tokens` 做校验，重复计数的后果是「账对不上」。
    #[test]
    fn llm_usage_total_excludes_subset_fields() {
        let u = LlmUsage {
            prompt_tokens: 1000,
            completion_tokens: 200,
            reasoning_tokens: 150,
            cache_hit_tokens: 800,
        };
        assert_eq!(u.total(), 1200);
        assert_ne!(u.total(), 1200 + 150, "reasoning 不许加进去");
        assert_ne!(u.total(), 1200 + 800, "cached 不许加进去");
    }

    /// 累加空用量不该改变任何东西：这是「上游某次没返回 usage」的核心语义。
    #[test]
    fn llm_usage_add_default_is_identity() {
        let mut a = LlmUsage {
            prompt_tokens: 5,
            completion_tokens: 6,
            reasoning_tokens: 1,
            cache_hit_tokens: 2,
        };
        let before = a;
        a.add(&LlmUsage::default());
        assert_eq!(a, before, "加一个全 0 必须原样不变");
        assert!(!a.is_empty());
        assert!(LlmUsage::default().is_empty(), "全 0 才能叫 empty");
    }

    /// `plus` 与 `add` 等价（链式写法不能有独立的语义）。
    #[test]
    fn llm_usage_plus_matches_add() {
        let a = LlmUsage {
            prompt_tokens: 3,
            completion_tokens: 4,
            reasoning_tokens: 1,
            cache_hit_tokens: 0,
        };
        let b = LlmUsage {
            prompt_tokens: 10,
            completion_tokens: 20,
            reasoning_tokens: 5,
            cache_hit_tokens: 6,
        };
        let mut via_add = a;
        via_add.add(&b);
        assert_eq!(a.plus(&b), via_add);
    }

    /// 只有 reasoning 有值的用量不能被当成「空」。
    ///
    /// 实测场景：sensenova 这类模型把 token 全花在思维链上，
    /// `completion_tokens` 可能给 0 而 `reasoning_tokens` 有值。
    /// 若 `is_empty` 只看 prompt/completion，就会误判成「上游没给」。
    #[test]
    fn llm_usage_reasoning_only_is_not_empty() {
        let u = LlmUsage {
            prompt_tokens: 0,
            completion_tokens: 0,
            reasoning_tokens: 42,
            cache_hit_tokens: 0,
        };
        assert!(!u.is_empty(), "只有 reasoning 也算拿到了真实计数");
    }

    /// 只有缓存命中量有值时同理。
    #[test]
    fn llm_usage_cache_only_is_not_empty() {
        let u = LlmUsage {
            prompt_tokens: 0,
            completion_tokens: 0,
            reasoning_tokens: 0,
            cache_hit_tokens: 9,
        };
        assert!(!u.is_empty());
    }

    #[test]
    fn stats_counts_success_and_failure() {
        let s = Stats::new();
        s.record_llm_success(LlmUsage {
            prompt_tokens: 100,
            completion_tokens: 50,
            reasoning_tokens: 10,
            cache_hit_tokens: 0,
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
            cache_hit_tokens: 0,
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
            cache_hit_tokens: 0,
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
            cache_hit_tokens: 0,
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
                            cache_hit_tokens: 0,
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
