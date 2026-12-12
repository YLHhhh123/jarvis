//! **记忆压缩的后台调度**：空闲时把 `Full` 压成 `Summary`、把多条
//! `Kernel` 合并成一条。
//!
//! # 为什么是「独立定时器」而不是内置 cron job
//!
//! 规格里给了两条路。这里选**独立定时器**，三条理由：
//!
//! ## 1. cron job 的调度单位是「日历」，「空闲」不是日历事件
//!
//! `cron::Schedule` 的全部能力是「每天 9 点 / 每 30 分钟 / 每周一」。
//! 而压缩要的条件是「**现在没人在用**」—— 那与几点钟无关：一个人
//! 凌晨 2 点还在聊天，另一个部署白天全天没人用。把空闲检测塞进
//! cron 的 `prompt` 里（「如果空闲就压缩」）意味着：
//!
//! - 任务「跑了」（`last_status = ok`）但其实什么都没做 —— 统计失真；
//! - 空闲窗口落在两次 tick 之间时，那一轮被浪费（`tick_seconds`
//!   默认 30 秒，而空闲窗口可能是几分钟）；
//! - 每次 tick 都要打一轮日志，而多数 tick 会被闸门拒掉。
//!
//! ## 2. cron job 的执行语义是「把 prompt 交给决策部」
//!
//! 一个内置 cron job 会走 `BrainHandle::handle_turn` —— 那意味着：
//!
//! - 一次 LLM 对话（模型可能决定「不需要压缩」）；
//! - 一个独立会话（`cron:<job_id>`），会写 `recall_log`；
//! - 一次完整的编排（人格、工具表、召回）。
//!
//! 而压缩要的是「调 N 次 `simplify`，每次一条记忆」—— 直接调
//! `MemorySimplifier` 就够。绕一圈编排会让成本翻几倍，且引入
//! 「模型决定不压缩」这个不该存在的自由度。
//!
//! ## 3. cron job 是**用户可见、可编辑**的
//!
//! 用户能在 `/v1/cron` 里删掉任何任务。删掉「记忆压缩」不会报错，
//! 只会让库慢慢涨 —— 那是一种**静默失效**。而独立定时器没有
//! 这个暴露面：它由 `[memory] compress` 配置控制，删不掉。
//!
//! # 但它**必须能被关掉**
//!
//! `[memory] compress.enabled = false` 时不起这个定时器（`spawn` 返回
//! `None`）。这样「不想要它」的部署行为与改造前逐字一致。
//!
//! # 调度节奏
//!
//! ```text
//! 每 tick（默认 60 秒）：
//!   空闲？（active_turns == 0 且静默 ≥ 5 分钟）
//!     ├─ 否 → 跳过（记 debug 日志，不产生噪音）
//!     └─ 是 → 闸门放行？（间隔 ≥ 1 小时 且 没人在跑）
//!              ├─ 否 → 跳过
//!              └─ 是 → 跑一轮，记 info 日志
//! ```
//!
//! 「每 tick 都问一遍空闲」而不是「等到某个时刻再问」：空闲是**瞬时**
//! 状态，只有高频探测才能抓住它。而探测本身极便宜（读两个原子量）。

use std::sync::Arc;
use std::time::Duration;

use jarvis_core::store::life::{
    compression_gate, run_compression_pass, CompressionConfig, CompressionGuard,
    CompressionReport, IdleGate, MemorySimplifier,
};

/// 压缩定时器的默认 tick 间隔（秒）。
///
/// 60 秒：比空闲窗口（5 分钟）短得多，于是「窗口一打开就能抓住」；
/// 又比一次压缩运行（几条 × 几百毫秒）长，不会自己叠上去。
///
/// 为什么不做成配置项：这个数字是**纯调度开销**的取舍，不是业务参数。
/// 暴露它只会让运维在「为什么压缩不跑」时多一个要查的地方。
pub const DEFAULT_TICK_SECS: u64 = 60;

/// 压缩定时器的运行时状态。
///
/// # 为什么它不是 `Compressor` 的一部分
///
/// 状态（`guard` / 最近的 `IdleGate` 快照）必须能被**测试**读到，
/// 而 `Compressor` 持有的是一个 `Arc<dyn MemoryBackend>` + LLM ——
/// 那些在测试里要替身。把状态单独抽出来，测试就能直接构造它并
/// 断言「跑了几轮、被挡了几次」。
pub struct CompressorState {
    /// 幂等闸门（间隔 + 互斥）。
    pub guard: CompressionGuard,
    /// 最近一次观测到的空闲信号。由入口在每轮请求里更新。
    ///
    /// # 为什么是 `Mutex` 而不是 `AtomicI64` 两个字段
    ///
    /// `IdleGate` 有四个字段（含 `Option<i64>`），它们必须**一起**
    /// 被读（一次判定用同一个快照）。拆成四个原子量会出现
    /// 「读到新的 active_turns 与旧的 last_request_at」的撕裂 ——
    /// 那种撕裂的方向不确定（可能判空闲，也可能判忙），
    /// 而「判空闲」的那一侧会在忙时跑压缩。
    idle: std::sync::Mutex<IdleGate>,
    /// 最近一次报告的条数（运维面板用）。
    last_report: std::sync::Mutex<Option<CompressionReport>>,
}

impl std::fmt::Debug for CompressorState {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("CompressorState")
            .field("last_run_ms", &self.guard.last_run_ms())
            .field("running", &self.guard.is_running())
            .field("last_report", &self.last_report.lock().ok().map(|r| r.clone()))
            .finish()
    }
}

impl Default for CompressorState {
    fn default() -> Self {
        Self::new()
    }
}

impl CompressorState {
    /// 新建。空闲信号是默认值（`last_request_at = 0` → 第一次 tick 就空闲）。
    pub fn new() -> Self {
        Self {
            guard: CompressionGuard::new(),
            idle: std::sync::Mutex::new(IdleGate::default()),
            last_report: std::sync::Mutex::new(None),
        }
    }

    /// 更新「最近有请求」的时间戳。**入口在每次收到请求时调。**
    ///
    /// # 为什么要把这个信号喂进来
    ///
    /// 空闲检测的第二条判据是「最近 N 分钟无新请求」。而这句话的
    /// 主语是**请求** —— 只有入口知道请求什么时候来的。
    /// 让压缩定时器自己去猜（比如读会话表的 `last_active`）会引入
    /// 一个错误假设：会话表的清理任务（5 分钟一次）会把空闲会话删掉，
    /// 于是「会话表为空」既可能是「没人用」也可能是「刚被清了」。
    pub fn note_request(&self, now_ms: i64) {
        if let Ok(mut g) = self.idle.lock() {
            g.last_request_at = now_ms;
        }
    }

    /// 更新活跃轮数。**入口在轮次开始/结束时调。**
    pub fn set_active_turns(&self, n: usize) {
        if let Ok(mut g) = self.idle.lock() {
            g.active_turns = n;
        }
    }

    /// 更新适配器的空闲时长（`None` = 适配器不提供这个信号）。
    pub fn set_adapter_idle(&self, idle_ms: Option<i64>) {
        if let Ok(mut g) = self.idle.lock() {
            g.adapter_idle_ms = idle_ms;
        }
    }

    /// 当前的空闲快照（拷贝）。
    pub fn idle_snapshot(&self) -> IdleGate {
        self.idle
            .lock()
            .map(|g| g.clone())
            .unwrap_or_else(|_| IdleGate::default())
    }

    /// 最近一次运行报告。
    pub fn last_report(&self) -> Option<CompressionReport> {
        self.last_report.lock().ok().and_then(|r| r.clone())
    }
}

/// 压缩定时器。持有后端与简化器，按 tick 跑。
///
/// # 为什么它需要一个 `enabled` 而不是「不 enabled 就不构造」
///
/// 构造发生在装配期，而配置可以热重载。`enabled` 每次 tick 都读一次
/// （由调用方传进来），于是「在页面上关掉压缩」立刻生效 ——
/// 不需要重启。这与 `[cron] enabled` 的处理方式一致（那里也是
/// 每次 tick 判一次）。
pub struct Compressor {
    backend: Arc<dyn ArchivableBackend>,
    simplifier: Arc<dyn MemorySimplifier>,
    cfg: CompressionConfig,
    state: Arc<CompressorState>,
}

/// `Compressor` 需要的后端面。
///
/// # 为什么要这个组合 trait 而不是两个泛型参数
///
/// `run_compression_pass` 的签名是
/// `B: MemoryBackend + MemoryArchiver + ?Sized`。而 `Compressor` 要把它
/// **存进结构体**（`Arc<dyn ...>`），两个非 `Sized` trait 拼不出一个
/// trait object —— 必须有一个把它们合并起来的 trait。
///
/// 用一个 blanket impl 让「任何同时实现两者的类型」自动成为
/// `ArchivableBackend`，于是 `Arc<SqliteMemoryBackend>` 与
/// `Arc<InMemoryBackend>` 都能直接传进来，不必为每个后端写一遍转发。
pub trait ArchivableBackend:
    jarvis_core::store::backend::MemoryBackend + jarvis_core::store::life::MemoryArchiver
{
}

impl<T> ArchivableBackend for T where
    T: jarvis_core::store::backend::MemoryBackend + jarvis_core::store::life::MemoryArchiver
{
}

impl Compressor {
    /// 构造。
    pub fn new(
        backend: Arc<dyn ArchivableBackend>,
        simplifier: Arc<dyn MemorySimplifier>,
        cfg: CompressionConfig,
        state: Arc<CompressorState>,
    ) -> Self {
        Self {
            backend,
            simplifier,
            cfg,
            state,
        }
    }

    /// 跑一次「如果条件满足就压一轮」。
    ///
    /// 返回 `Some(report)` = 真的跑了；`None` = 被闸门挡下（不跑）。
    ///
    /// # 闸门在这里，不在 `run_compression_pass` 里
    ///
    /// 那个分工的理由见 `run_compression_pass` 的文档：让那条函数
    /// 保持「给定库状态与时钟，做同样的事」的可重入性，而
    /// 「这次要不要调它」是外层的决策。测试因此能独立验两件事。
    ///
    /// # 幂等三层，这是第二层
    ///
    /// 1. `compression_gate` 探测（忙 / 间隔 / 正在跑）；
    /// 2. `try_begin` 拿票（**原子**，挡住「探测通过但两个 tick 同时进来」
    ///    那个竞态）；
    /// 3. 数据层（压过的记录 `resolution` 变了，下一轮不会再选到）。
    pub async fn tick(&self, now_ms: i64, enabled: bool) -> Option<CompressionReport> {
        let idle = self.state.idle_snapshot();

        // ① 探测（不占票）
        if let Some(why) = compression_gate(&idle, now_ms, &self.cfg, enabled, &self.state.guard) {
            // 用 debug 而不是 info：这条在忙时每 60 秒出现一次，
            // info 会把日志刷满。
            tracing::debug!(reason = %why, "记忆压缩：本轮跳过");
            return None;
        }

        // ② 拿票（原子）。探测与拿票之间有微小窗口，这里兜住它。
        let Some(_ticket) = self.state.guard.try_begin(now_ms, self.cfg.min_interval_ms) else {
            tracing::debug!("记忆压缩：闸门在拿票时被拒（另一个 tick 抢先）");
            return None;
        };

        // ③ 跑
        let report = match run_compression_pass(
            &*self.backend,
            &*self.simplifier,
            &idle,
            now_ms,
            &self.cfg,
            enabled,
        )
        .await
        {
            Ok(r) => r,
            Err(e) => {
                // 存储层故障：记错误，不 panic（这是在后台任务里）。
                tracing::error!(error = %e, "记忆压缩：跑一轮失败");
                return None;
            }
        };

        if report.is_noop() {
            tracing::debug!(scanned = report.scanned, "记忆压缩：本轮无改动");
        } else {
            tracing::info!(
                to_summary = report.to_summary,
                to_kernel = report.to_kernel,
                merged_groups = report.merged_groups,
                merged_away = report.merged_away,
                skipped = report.skipped,
                "记忆压缩：本轮完成"
            );
        }
        if let Ok(mut slot) = self.state.last_report.lock() {
            *slot = Some(report.clone());
        }
        Some(report)
    }

    /// 起后台循环。返回 `JoinHandle`；`enabled = false` 时返回 `None`
    /// （**零足迹**：与其他「关闭即无痕迹」的开关同一口径）。
    ///
    /// # 为什么循环里再判一次 `enabled`
    ///
    /// 配置可以热重载。起循环之后在页面上关掉压缩，循环必须**停下
    /// 干活**（而不是退出 —— 退出了就再也开不回来）。
    /// 所以 `spawn` 时的 `enabled` 只决定「起不起循环」，
    /// 而 `is_enabled` 闭包决定「每轮干不干活」。
    ///
    /// 两者的组合语义：
    ///
    /// | 启动时 | 运行时 | 结果 |
    /// |---|---|---|
    /// | false | — | 没有循环（要重启才能开） |
    /// | true | true | 正常跑 |
    /// | true | false | 循环活着但什么都不做（改回 true 立刻恢复） |
    pub fn spawn(
        self: Arc<Self>,
        enabled: bool,
        is_enabled: impl Fn() -> bool + Send + Sync + 'static,
    ) -> Option<tokio::task::JoinHandle<()>> {
        if !enabled {
            tracing::info!("[memory] 压缩未启用，不起后台定时器");
            return None;
        }
        Some(tokio::spawn(async move {
            let mut tick = tokio::time::interval(Duration::from_secs(DEFAULT_TICK_SECS));
            // `Delay` 而不是 `Burst`：一次跑得比 60 秒长时（LLM 慢），
            // 不要在结束后立刻补跑积压的 tick。
            tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
            tracing::info!(
                tick_secs = DEFAULT_TICK_SECS,
                min_interval_ms = self.cfg.min_interval_ms,
                "记忆压缩定时器已启动（只在空闲时执行）"
            );
            loop {
                tick.tick().await;
                let now = jarvis_core::model::now_ms();
                // 每轮读一次配置：热重载立刻生效。
                let on = is_enabled();
                let _ = self.tick(now, on).await;
            }
        }))
    }
}

impl std::fmt::Debug for Compressor {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Compressor")
            .field("cfg", &self.cfg)
            .field("simplifier", &self.simplifier.name())
            .finish_non_exhaustive()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use jarvis_core::model::{Memory, MemoryKind, MemoryOwner, Resolution};
    use jarvis_core::store::backend::MemoryBackend;
    use jarvis_core::store::life::{CompressionOutcome, MemorySimplifier};
    use jarvis_core::store::InMemoryBackend;

    /// 一个恒回固定文本的假简化器。
    struct FixedSimplifier {
        text: String,
    }

    #[async_trait::async_trait]
    impl MemorySimplifier for FixedSimplifier {
        async fn simplify(&self, _m: &Memory, _t: Resolution) -> jarvis_core::error::Result<String> {
            Ok(self.text.clone())
        }
        fn name(&self) -> &'static str {
            "fixed"
        }
    }

    fn backend() -> Arc<InMemoryBackend> {
        Arc::new(InMemoryBackend::new())
    }

    fn comp(t: &str, days: u32, id: &str) -> Memory {
        let now = jarvis_core::model::now_ms();
        let mut m = Memory::new(
            "我之前跟你说过我对花生过敏，小学三年级的时候在学校食堂吃过一次\
             花生酱三明治，结果全身起疹子差点送医院，从那以后就再也不敢碰了",
            MemoryKind::Fact,
        );
        m.id = id.into();
        m.created_at = now - days as i64 * 86_400_000 - 1_000;
        m.last_used_at = now - days as i64 * 86_400_000;
        m.updated_at = m.last_used_at;
        let _ = t;
        m
    }

    // -----------------------------------------------------------------------
    // 空闲检测（规格测试 7：忙时不执行）
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn busy_server_never_compresses() {
        let b = backend();
        let now = jarvis_core::model::now_ms();
        b.add(&comp("x", 100, "m1")).unwrap();

        let state = Arc::new(CompressorState::new());
        // 有活跃轮次
        state.set_active_turns(1);
        let c = Compressor::new(
            b.clone(),
            Arc::new(FixedSimplifier {
                text: "对花生严重过敏".into(),
            }),
            CompressionConfig::default(),
            state.clone(),
        );
        assert!(
            c.tick(now, true).await.is_none(),
            "忙时不该跑（有活跃轮次）"
        );
        assert_eq!(
            b.get("m1").unwrap().unwrap().resolution,
            Resolution::Full,
            "忙时记忆必须保持原文"
        );

        // 刚有请求
        let state2 = Arc::new(CompressorState::new());
        state2.note_request(now - 1_000); // 1 秒前
        let c2 = Compressor::new(
            b.clone(),
            Arc::new(FixedSimplifier {
                text: "对花生严重过敏".into(),
            }),
            CompressionConfig::default(),
            state2,
        );
        assert!(c2.tick(now, true).await.is_none(), "刚有请求时不该跑");
        assert_eq!(b.get("m1").unwrap().unwrap().resolution, Resolution::Full);
    }

    #[tokio::test]
    async fn idle_server_compresses() {
        let b = backend();
        let now = jarvis_core::model::now_ms();
        b.add(&comp("x", 100, "m1")).unwrap();

        let state = Arc::new(CompressorState::new());
        // 空闲：没有活跃轮次、上次请求是 10 分钟前
        state.note_request(now - 10 * 60 * 1000);
        let c = Compressor::new(
            b.clone(),
            Arc::new(FixedSimplifier {
                text: "对花生严重过敏，不敢碰".into(),
            }),
            CompressionConfig::default(),
            state.clone(),
        );
        let report = c.tick(now, true).await.expect("空闲时应该跑");
        assert_eq!(report.to_summary, 1);
        assert_eq!(
            b.get("m1").unwrap().unwrap().resolution,
            Resolution::Summary
        );
        assert_eq!(
            b.original_of("m1").unwrap().as_deref().map(|s| s.len()),
            Some(
                "我之前跟你说过我对花生过敏，小学三年级的时候在学校食堂吃过一次\
                 花生酱三明治，结果全身起疹子差点送医院，从那以后就再也不敢碰了"
                    .len()
            ),
            "原文应被完整归档"
        );
        // 报告被记下来（运维面板用）
        assert!(state.last_report().is_some());
    }

    #[tokio::test]
    async fn second_tick_within_interval_does_not_rerun() {
        // **规格测试 6**：同一时刻跑两次不双重处理（在调度器这一层）。
        let b = backend();
        let now = jarvis_core::model::now_ms();
        b.add(&comp("x", 100, "m1")).unwrap();

        let state = Arc::new(CompressorState::new());
        let c = Compressor::new(
            b.clone(),
            Arc::new(FixedSimplifier {
                text: "对花生严重过敏，不敢碰".into(),
            }),
            CompressionConfig::default(),
            state.clone(),
        );
        let r1 = c.tick(now, true).await.expect("第一次应跑");
        assert_eq!(r1.to_summary, 1);

        // 同一时刻第二次 → 被间隔挡住
        assert!(
            c.tick(now, true).await.is_none(),
            "同一时刻第二次必须被闸门挡住"
        );
        assert_eq!(b.archived_count().unwrap(), 1, "原文只该归档一次");

        // 隔了一小时之后 → 又能跑（但那时已经没有 Full 可压了）
        let later = now + 3_600_001;
        let r3 = c.tick(later, true).await;
        assert!(r3.is_some(), "间隔够了应该能跑");
        assert_eq!(r3.unwrap().to_summary, 0, "没有可压的了");
    }

    #[tokio::test]
    async fn disabled_flag_makes_tick_a_noop() {
        let b = backend();
        let now = jarvis_core::model::now_ms();
        b.add(&comp("x", 100, "m1")).unwrap();

        let state = Arc::new(CompressorState::new());
        let c = Compressor::new(
            b.clone(),
            Arc::new(FixedSimplifier {
                text: "对花生严重过敏，不敢碰".into(),
            }),
            CompressionConfig::default(),
            state,
        );
        assert!(c.tick(now, false).await.is_none(), "未启用时不该跑");
        assert_eq!(b.get("m1").unwrap().unwrap().resolution, Resolution::Full);
    }

    #[tokio::test]
    async fn llm_failure_leaves_memory_untouched_via_compressor() {
        // **规格测试 3**：LLM 挂了 → 保持 Full 不动。
        struct Failing;
        #[async_trait::async_trait]
        impl MemorySimplifier for Failing {
            async fn simplify(
                &self,
                _m: &Memory,
                _t: Resolution,
            ) -> jarvis_core::error::Result<String> {
                Err(jarvis_core::error::CoreError::Invalid("超时".into()))
            }
            fn name(&self) -> &'static str {
                "failing"
            }
        }

        let b = backend();
        let now = jarvis_core::model::now_ms();
        let before = comp("x", 100, "m1");
        let original_content = before.content.clone();
        b.add(&before).unwrap();

        let state = Arc::new(CompressorState::new());
        let c = Compressor::new(b.clone(), Arc::new(Failing), CompressionConfig::default(), state);
        let report = c.tick(now, true).await.expect("应该跑（并失败）");
        assert_eq!(report.to_summary, 0);
        assert_eq!(report.skipped, 1);

        let back = b.get("m1").unwrap().unwrap();
        assert_eq!(back.resolution, Resolution::Full, "失败后必须仍是原文");
        assert_eq!(back.content, original_content, "内容不能变");
        assert_eq!(b.archived_count().unwrap(), 0, "失败时不该归档");
    }

    #[tokio::test]
    async fn merge_via_compressor() {
        let b = backend();
        let now = jarvis_core::model::now_ms();
        let owner = Some(MemoryOwner::private("usr_a"));
        for (id, text) in [("k1", "花生严重过敏"), ("k2", "不吃香菜"), ("k3", "喜欢甜食")] {
            let mut m = Memory::new(text, MemoryKind::Pref)
                .with_owner(owner.clone())
                .with_resolution(Resolution::Kernel);
            m.id = id.into();
            m.created_at = now - 300 * 86_400_000;
            m.updated_at = m.created_at;
            b.add(&m).unwrap();
        }
        let state = Arc::new(CompressorState::new());
        let c = Compressor::new(
            b.clone(),
            Arc::new(FixedSimplifier {
                // 合并走 trait 的默认实现（「；」拼接），`FixedSimplifier`
                // 没覆盖 merge —— 所以这里不需要 text 特别巧妙
                text: "不该被用到".into(),
            }),
            CompressionConfig::default(),
            state,
        );
        let report = c.tick(now, true).await.expect("应该跑");
        assert_eq!(report.merged_groups, 1);
        assert_eq!(report.merged_away, 2);
        assert_eq!(b.count().unwrap(), 1);
    }

    #[test]
    fn state_snapshot_reflects_updates() {
        let s = CompressorState::new();
        assert_eq!(s.idle_snapshot().active_turns, 0);
        assert_eq!(s.idle_snapshot().last_request_at, 0);

        s.note_request(12_345);
        s.set_active_turns(3);
        s.set_adapter_idle(Some(99_000));
        let snap = s.idle_snapshot();
        assert_eq!(snap.last_request_at, 12_345);
        assert_eq!(snap.active_turns, 3);
        assert_eq!(snap.adapter_idle_ms, Some(99_000));

        s.set_adapter_idle(None);
        assert_eq!(s.idle_snapshot().adapter_idle_ms, None);
    }

    #[test]
    fn last_report_starts_empty() {
        assert!(CompressorState::new().last_report().is_none());
    }

    /// 只为让它编译：`CompressionOutcome` 在别处被用到但这里没直接用。
    #[test]
    fn compression_outcome_is_importable() {
        let o = CompressionOutcome::Skipped {
            reason: "x".into(),
        };
        assert!(!o.is_compressed());
    }
}
