//! 四态生命周期：`Active → Silent → Disabled →（物理删除）`，cron 驱动。
//!
//! # 为什么需要它
//!
//! 记忆库只会变大。一条 2023 年的「明天要交周报」在与 2026 年的
//! 「本周要交周报」争夺同一个召回名额时，占用的是**提示词预算**和
//! **模型注意力** —— 而它显然不该赢。但没有淘汰机制时，它们一样重。
//!
//! 而**直接删掉**又是不可接受的：一条「沉默」的记忆可能只是最近没聊到
//! 那个话题，用户下次提起来时它还该在场。
//!
//! 所以退化是**两级**的：先静默（还在库里、检索跳过），再禁用
//! （连维护流程都跳过），最后**才**考虑物理删除 —— 而且默认不删。
//!
//! # 四态
//!
//! ```text
//!            相对频率 < 5% 且 30 天未用            相对频率 < 1% 且 90 天未用
//!   Active ─────────────────────────────► Silent ─────────────────────────► Disabled
//!      ▲                                     │                                  │
//!      └──── 用户又用了它（touch）───────────┘                                  │
//!                                                                              │
//!                        allow_delete=true 且 Disabled 满 120 天               ▼
//!                                                                        物理删除
//! ```
//!
//! 「删除」不入库 —— 它是物理删除，不是一个状态。见
//! [`crate::model::MemoryState`] 的说明。
//!
//! # 为什么用**相对频率**而不是绝对次数
//!
//! 「被召回 10 次」这个数字没有意义：一个用了一年的库，10 次是死掉的；
//! 一个刚建三天的库，10 次是热门的。
//!
//! 所以用：
//!
//! ```text
//! 频率 = (召回这条记忆的不同会话数) / (与该 owner 相关的总会话数)
//! ```
//!
//! # 为什么分母按**会话**而不是**轮数**
//!
//! 这是这一层最容易写错的地方。`Session.max_turns` 会裁掉旧轮次 ——
//! 于是「总轮数」这个分母会随时间**缩水**，而分子的会话数只会增长，
//! 结果是一条老记忆的频率会**自己往上飘**。用会话数则两边都单调不减。
//!
//! 分子也不按轮数：同一场对话里被召回 50 次，说明的是「这个话题聊了很久」，
//! 不是「这条记忆很重要」。按会话去重才表达「它在这几场对话里都有用」。
//!
//! # 最小样本量
//!
//! 只有 3 个会话的 owner 上算出的「频率 33%」是噪声：一次误召回就能
//! 让它翻倍。所以低于 [`LifecycleConfig::min_sessions`]（默认 20）
//! 时**一律不降级** —— 宁可留着，也不要因为样本不够而误杀。
//!
//! # `allow_delete` 默认 false
//!
//! 真删不可逆，而 SQLite 存文本很便宜。一条被误判成「死了」的记忆，
//! 用户下次提起时 AI 的失忆是**不可解释**的（用户不知道这是因为
//! 120 天没人提它）。所以默认只降到 `Disabled` 就停住，清理由人决定。
//!
//! **即使 `allow_delete = true`，也只删 `Summary` / `Kernel`，
//! `Full` 原文永不真删** —— 那条规则在 [`LifecycleConfig::allows_physical_delete`]
//! 与 [`plan_for`] 里落地。

use std::collections::HashMap;

use crate::error::Result;
use crate::model::memory::MemoryState;
use crate::model::{Memory, MemoryKind};

// ---------------------------------------------------------------------------
// 配置
// ---------------------------------------------------------------------------

/// 一天多少毫秒。写成常量让「30 天」在代码里可读。
const DAY_MS: i64 = 24 * 60 * 60 * 1000;

/// 生命周期阈值（**默认值，可配**）。
///
/// 每个字段都带默认值且 `Default` 与「改造前行为」兼容：改造前没有生命周期，
/// 所有记忆都是 `Active`，所以默认配置下**第一次 sweep 之前**行为逐字一致。
#[derive(Debug, Clone, PartialEq)]
pub struct LifecycleConfig {
    /// `Active → Silent` 的相对频率阈值（百分比，0..=100）。默认 5。
    pub silent_freq_pct: f32,
    /// `Active → Silent` 的空闲天数。默认 30。
    pub silent_idle_days: u32,
    /// `Silent → Disabled` 的相对频率阈值。默认 1。
    pub disabled_freq_pct: f32,
    /// `Silent → Disabled` 的空闲天数。默认 90。
    pub disabled_idle_days: u32,

    /// **是否允许物理删除。默认 `false`。**
    ///
    /// 打开后也只删 `Disabled` 满 `delete_after_days` 的
    /// `Summary` / `Kernel` 记忆；`Full` 原文永不真删。
    pub allow_delete: bool,
    /// 允许删除时的门槛（天）。默认 120。
    pub delete_after_days: u32,

    /// 算频率所需的最小会话数。低于它一律不降级。默认 20。
    ///
    /// 为什么是 20：在 20 个会话里「5%」意味着「只被 1 个会话用过」。
    /// 更小的样本下 5% / 1% 这两条线区分不出「偶尔有用」与「彻底没用」。
    pub min_sessions: usize,

    /// 单次 sweep 最多处理多少条。0 = 不限。
    ///
    /// 为什么要上限：一次全库 sweep 在大库上会占住写锁几十秒，
    /// 而它跑在「空闲检测」之后 —— 空闲不代表可以无限占用。
    /// 分批跑（每次 200 条）比一次跑完更友好。
    pub batch_size: usize,
}

impl Default for LifecycleConfig {
    fn default() -> Self {
        Self {
            silent_freq_pct: 5.0,
            silent_idle_days: 30,
            disabled_freq_pct: 1.0,
            disabled_idle_days: 90,
            // 默认关闭 —— 见模块文档。
            allow_delete: false,
            delete_after_days: 120,
            min_sessions: 20,
            batch_size: 200,
        }
    }
}

impl LifecycleConfig {
    /// 这条记忆是不是**可以**被物理删除的形态。
    ///
    /// # 这是「`Full` 原文永不真删」的落点
    ///
    /// 但**目前 `MemoryKind` 里没有 `Summary` / `Kernel`**（那是简化链
    /// 的目标形态，`Resolution` 枚举记录它）。所以这条方法现在的行为是：
    /// 只有「分辨率不是 Full」的记忆才可能被删。
    ///
    /// `Memory` 上没有 `resolution` 字段（那是简化链的事），所以这里
    /// 用一条保守规则：**所有现存记忆都是 `Full`**，于是全部不可删。
    /// 等 `Resolution` 真的落到 `Memory` 上时，这里改成读那个字段。
    ///
    /// 这不是「还没做完」，而是**刻意把保守的那一侧写死**：
    /// 一条写错的删除是不可逆的，而一条没删的过期记忆只是占几百字节。
    pub fn allows_physical_delete(&self, memory: &Memory, now_ms: i64) -> bool {
        if !self.allow_delete {
            return false;
        }
        if memory.state != MemoryState::Disabled {
            return false;
        }
        // 原文（Full）永不真删。见方法文档。
        if resolution_of(memory) == Resolution::Full {
            return false;
        }
        // Disabled 满 delete_after_days 天才删。
        let disabled_since = memory.updated_at.max(memory.last_used_at);
        if disabled_since <= 0 {
            return false;
        }
        let idle = now_ms.saturating_sub(disabled_since);
        idle >= days_to_ms(self.delete_after_days)
    }
}

/// 天 → 毫秒。`saturating_mul` 防溢出（`u32::MAX` 天是个荒谬但合法的输入）。
fn days_to_ms(days: u32) -> i64 {
    (days as i64).saturating_mul(DAY_MS)
}

// ---------------------------------------------------------------------------
// 分辨率（简化链的目标形态）
// ---------------------------------------------------------------------------

/// 一条记忆的**文本分辨率**。
///
/// # 它不属于 `Memory`
///
/// 简化链（`Full → Summary → Kernel`）会把一条记忆压成更短的形态。
/// 那件事的产物是**新的一条记忆**（挂在 `superseded_by` 链上），
/// 而不是原记录上的一个字段：
///
/// - 原文必须留着（「永不真删」要求它可回溯）；
/// - 摘要与原文的生命周期**不同**（摘要更耐淘汰）；
/// - 一个字段没法同时表达「原文 + 它的两个摘要」。
///
/// 所以这里用枚举描述**当前这条记录**的分辨率。默认 `Full`
/// （所有现存记忆都是原文）。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Hash)]
pub enum Resolution {
    /// 原文。**永不真删。**
    #[default]
    Full,
    /// 摘要（LLM 压缩）。可以删。
    Summary,
    /// 内核（一行要点 / 关键词）。可以删。
    Kernel,
}

impl Resolution {
    /// 全部变体。
    pub const ALL: [Resolution; 3] = [Resolution::Full, Resolution::Summary, Resolution::Kernel];

    /// 稳定字符串。
    pub fn as_str(self) -> &'static str {
        match self {
            Resolution::Full => "full",
            Resolution::Summary => "summary",
            Resolution::Kernel => "kernel",
        }
    }

    /// 中文展示名。
    pub fn label_zh(self) -> &'static str {
        match self {
            Resolution::Full => "原文",
            Resolution::Summary => "摘要",
            Resolution::Kernel => "内核",
        }
    }

    /// 是否是原文（不可删）。
    pub fn is_original(self) -> bool {
        matches!(self, Resolution::Full)
    }
}

/// 读一条记忆的分辨率。
///
/// # 现在恒为 `Full`，但它是**一个函数**而不是硬编码
///
/// 因为 `Memory` 上还没有记录分辨率的地方（见 [`Resolution`] 的说明）。
/// 把它写成函数的好处是：将来加字段时只改这一处，而所有
/// 「原文不删」的判断都经过它 —— 不会有一处漏改。
///
/// 一条可被伪造的分辨率意味着「一条原文被标成 Summary 然后删掉」，
/// 所以这个函数必须只有**一个**实现。
fn resolution_of(_memory: &Memory) -> Resolution {
    Resolution::Full
}

// ---------------------------------------------------------------------------
// 时间源
// ---------------------------------------------------------------------------

/// 时间源抽象：让「空闲检测」在测试里能被钉住。
///
/// 为什么不在 sweep 里直接 `now_ms()`：生命周期是**按天**判定的，
/// 而测试要验「30 天边界」时不可能真等 30 天。注入时钟是唯一
/// 能让「29 天不降级、30 天降级」这条断言成立的做法。
pub trait SystemClock: Send + Sync {
    /// 当前 unix 毫秒。
    fn now_ms(&self) -> i64;
}

/// 真实时钟。
#[derive(Debug, Clone, Copy, Default)]
pub struct RealClock;

impl SystemClock for RealClock {
    fn now_ms(&self) -> i64 {
        crate::model::now_ms()
    }
}

/// 空闲检测：决定「现在能不能跑 sweep」。
///
/// # 用真实负载信号，不用「深夜时间」
///
/// 「凌晨 3 点跑」看起来很自然，但深夜也可能有人在用 —— 那是一种
/// **假设**而不是观测。真实信号是：
///
/// ```text
/// 空闲 = active_turns == 0
///       AND 最近 N 分钟无新请求（滑动窗口）
///       AND（可选）适配器空闲时长 > 阈值
/// ```
///
/// 三个条件都是**可观测的**，且都偏向「不动」：
/// 一次误判不会毁掉任何东西（sweep 晚一小时跑没关系），
/// 而在忙碌时跑 sweep 会占写锁、拖慢对话。
#[derive(Debug, Clone, PartialEq)]
pub struct IdleGate {
    /// 最近一次观察到请求的时间（unix 毫秒）。`0` = 从未。
    pub last_request_at: i64,
    /// 当前还在跑的对话轮数。
    pub active_turns: usize,
    /// 判定空闲所需的静默时长（毫秒）。
    pub quiet_window_ms: i64,
    /// 适配器自报的空闲时长（毫秒）。`None` = 适配器不提供这个信号。
    pub adapter_idle_ms: Option<i64>,
    /// 适配器空闲要超过多久才算「真的没人用」。
    pub adapter_idle_threshold_ms: i64,
}

impl Default for IdleGate {
    fn default() -> Self {
        Self {
            last_request_at: 0,
            active_turns: 0,
            // 5 分钟静默。短于它，一轮长对话结束后的收尾还没落完；
            // 长于它，深夜的空档窗口就浪费了。
            quiet_window_ms: 5 * 60 * 1000,
            adapter_idle_ms: None,
            adapter_idle_threshold_ms: 10 * 60 * 1000,
        }
    }
}

impl IdleGate {
    /// 现在是否空闲。
    ///
    /// `last_request_at == 0`（从未有过请求，比如刚启动）**算空闲**：
    /// 那正是最适合跑维护的时刻。
    pub fn is_idle(&self, now_ms: i64) -> bool {
        if self.active_turns > 0 {
            return false;
        }
        if self.last_request_at > 0 {
            let quiet = now_ms.saturating_sub(self.last_request_at);
            if quiet < self.quiet_window_ms {
                return false;
            }
        }
        // 适配器信号是**可选的**：提供了就必须满足，不提供就跳过。
        // 反过来（没提供就当不空闲）会让所有未接入该信号的部署永不 sweep。
        if let Some(idle) = self.adapter_idle_ms {
            if idle < self.adapter_idle_threshold_ms {
                return false;
            }
        }
        true
    }
}

// ---------------------------------------------------------------------------
// 决策（纯函数）
// ---------------------------------------------------------------------------

/// 一条记忆的降级计划。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LifecyclePlan {
    /// 不动。
    Keep,
    /// `Active → Silent`。
    ToSilent,
    /// `Silent → Disabled`。
    ToDisabled,
    /// 物理删除（只在 `allow_delete` 且非原文时出现）。
    Delete,
}

impl LifecyclePlan {
    /// 中文名，用于日志与报表。
    pub fn label_zh(self) -> &'static str {
        match self {
            LifecyclePlan::Keep => "保持",
            LifecyclePlan::ToSilent => "转静默",
            LifecyclePlan::ToDisabled => "转禁用",
            LifecyclePlan::Delete => "删除",
        }
    }
}

/// 一条记忆的观测事实（sweep 从库里读出来的那几列）。
///
/// 与 [`Memory`] 分开：决策只需要 6 个数，而 `Memory` 带正文
/// （一条几 KB）。把正文读进内存只为判「该不该静默」是浪费 ——
/// 而 sweep 恰恰要在**大库**上跑。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LifecycleFacts {
    /// 记忆 id。
    pub id: String,
    /// 当前状态。
    pub state: MemoryState,
    /// 类型。
    pub kind: MemoryKind,
    /// 创建时间。
    pub created_at: i64,
    /// 最近一次被生命周期/检索用到的时间。`0` = 从未。
    pub last_used_at: i64,
    /// 最近一次被写（含状态变更）的时间。
    pub updated_at: i64,
    /// 召回它的不同会话数（分子）。
    pub recall_sessions: usize,
    /// 与该 owner 相关的总会话数（分母）。
    pub owner_sessions: usize,
    /// 分辨率（决定能不能真删）。
    pub resolution: Resolution,
}

impl LifecycleFacts {
    /// 相对频率（0..=1）。分母为 0 时返回 `None`（**无从判断**）。
    ///
    /// 返回 `Option` 而不是 0.0：0.0 意味着「一条都没召回过」，
    /// 而「没有分母」意味着「还没攒够数据」。两者对决策的影响完全不同 ——
    /// 前者该降级，后者不该。
    pub fn freq(&self) -> Option<f32> {
        if self.owner_sessions == 0 {
            return None;
        }
        Some((self.recall_sessions as f32) / (self.owner_sessions as f32))
    }

    /// 距今多少天没被用过（用 `last_used_at`，从未用过则用 `created_at`）。
    pub fn idle_days(&self, now_ms: i64) -> u32 {
        let anchor = if self.last_used_at > 0 {
            self.last_used_at
        } else {
            self.created_at
        };
        let idle = now_ms.saturating_sub(anchor).max(0);
        (idle / DAY_MS) as u32
    }
}

/// 对一条记忆做降级判定。**纯函数**：给定事实与配置，答案唯一。
///
/// 这是整个生命周期里唯一做决定的函数 —— sweep 只负责
/// 「读事实 → 调它 → 写状态」。两个后端、cron、手工运维全部走这一份，
/// 所以「跑在内存后端上结论不同」在结构上不可能。
///
/// # 判定顺序
///
/// 1. `Disabled`：只看能不能删（`allow_delete` + 非原文 + 满 120 天）。
/// 2. `Silent`：看要不要转 `Disabled`（频率 < 1% 且 90 天未用）。
/// 3. `Active`：看要不要转 `Silent`（频率 < 5% 且 30 天未用）。
/// 4. 样本不足（`owner_sessions < min_sessions`）或分母为 0：**不降级**。
///
/// 第 4 条放在最后判而不是最前：`Disabled` 的删除判定不依赖频率，
/// 所以它不该被「样本不足」挡住。
pub fn plan_for(
    facts: &LifecycleFacts,
    cfg: &LifecycleConfig,
    now_ms: i64,
) -> LifecyclePlan {
    // ---- Disabled：只可能被删 ----
    if facts.state == MemoryState::Disabled {
        if !cfg.allow_delete {
            return LifecyclePlan::Keep;
        }
        // 原文永不真删。
        if facts.resolution.is_original() {
            return LifecyclePlan::Keep;
        }
        // 从「被禁用的那一刻」算起。`updated_at` 是 set_state 写的，
        // `last_used_at` 可能更早 —— 取较晚的那个才是「禁用时长」。
        let since = facts.updated_at.max(facts.last_used_at);
        if since <= 0 {
            return LifecyclePlan::Keep;
        }
        return if now_ms.saturating_sub(since) >= days_to_ms(cfg.delete_after_days) {
            LifecyclePlan::Delete
        } else {
            LifecyclePlan::Keep
        };
    }

    // ---- 频率判定（Active / Silent 共用）----
    //
    // 样本不足：不降级。这条**必须**在拿到 freq 之后立刻判，
    // 不能挪到后面 —— `freq()` 返回 None 时下面两个 `?` 都会直接 Keep，
    // 但那是「碰巧」，不是「有意」。写清楚更好读。
    if facts.owner_sessions < cfg.min_sessions {
        return LifecyclePlan::Keep;
    }
    let Some(freq) = facts.freq() else {
        return LifecyclePlan::Keep;
    };
    let freq_pct = freq * 100.0;
    let idle = facts.idle_days(now_ms);

    match facts.state {
        MemoryState::Active => {
            if freq_pct < cfg.silent_freq_pct && idle >= cfg.silent_idle_days {
                LifecyclePlan::ToSilent
            } else {
                LifecyclePlan::Keep
            }
        }
        MemoryState::Silent => {
            if freq_pct < cfg.disabled_freq_pct && idle >= cfg.disabled_idle_days {
                LifecyclePlan::ToDisabled
            } else {
                LifecyclePlan::Keep
            }
        }
        // 上面已经 return 过了；这里是为了 match 穷尽（将来加变体时
        // 编译器会提醒这条）。
        MemoryState::Disabled => LifecyclePlan::Keep,
    }
}

// ---------------------------------------------------------------------------
// sweep 结果
// ---------------------------------------------------------------------------

/// 一次 sweep 干了什么。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct LifecycleOutcome {
    /// 被扫到的条数。
    pub scanned: usize,
    /// 转成 `Silent` 的条数。
    pub to_silent: usize,
    /// 转成 `Disabled` 的条数。
    pub to_disabled: usize,
    /// 物理删除的条数。**`allow_delete = false` 时恒为 0。**
    pub deleted: usize,
    /// 因为样本不足而跳过的条数（运维要能看出「有数据但判不了」）。
    pub skipped_thin_sample: usize,
}

impl LifecycleOutcome {
    /// 是否什么都没做。
    pub fn is_noop(&self) -> bool {
        self.to_silent == 0 && self.to_disabled == 0 && self.deleted == 0
    }
}

/// 一次 sweep 的执行记录（`plan` 与事实一起，供审计与测试断言）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LifecycleSweep {
    /// 每条记忆的 `(id, 计划)`，**只含非 Keep 的**。
    pub actions: Vec<(String, LifecyclePlan)>,
    /// 汇总。
    pub outcome: LifecycleOutcome,
}

impl LifecycleSweep {
    /// 空结果。
    pub fn empty() -> Self {
        Self {
            actions: Vec::new(),
            outcome: LifecycleOutcome::default(),
        }
    }
}

/// 对一批事实做 sweep 判定（**不落库**）。
///
/// 把「判定」与「落库」分开的理由：判定是纯的、可穷举测试的，
/// 而落库要碰后端。混在一起时，测「30 天边界」就得先建一个真实的库
/// 再把它调到 30 天前 —— 慢，而且测的是存储而不是规则。
pub fn sweep_plans(
    facts: Vec<LifecycleFacts>,
    cfg: &LifecycleConfig,
    now_ms: i64,
) -> LifecycleSweep {
    let mut out = LifecycleSweep::empty();
    let limit = if cfg.batch_size == 0 {
        usize::MAX
    } else {
        cfg.batch_size
    };

    for f in facts.into_iter().take(limit) {
        out.outcome.scanned += 1;
        // 样本不足单独计数：它不是一个「判定结果」，而是「判不了」。
        // 混进 Keep 里会让运维以为「这个库很健康」，而实际是
        // 「这个库太新，生命周期还没法工作」。
        if f.state != MemoryState::Disabled && f.owner_sessions < cfg.min_sessions {
            out.outcome.skipped_thin_sample += 1;
            continue;
        }
        match plan_for(&f, cfg, now_ms) {
            LifecyclePlan::Keep => {}
            LifecyclePlan::ToSilent => {
                out.outcome.to_silent += 1;
                out.actions.push((f.id, LifecyclePlan::ToSilent));
            }
            LifecyclePlan::ToDisabled => {
                out.outcome.to_disabled += 1;
                out.actions.push((f.id, LifecyclePlan::ToDisabled));
            }
            LifecyclePlan::Delete => {
                out.outcome.deleted += 1;
                out.actions.push((f.id, LifecyclePlan::Delete));
            }
        }
    }
    out
}

/// 按 owner 汇总会话数，供 `LifecycleFacts::owner_sessions` 填值。
///
/// # 为什么是一个显式的辅助函数
///
/// 「与该 owner 相关的总会话数」有两种可能的定义：
///
/// 1. 那个 owner 的**全部**记忆被召回到的 distinct 会话数；
/// 2. 那个 owner 名下**任何**记忆参与过的 distinct 会话数。
///
/// 两者在当前数据下等价（`recall_log` 只有被召回的行）。但 (2) 更稳：
/// 它不受「这条记忆有没有被召回」影响 —— 而分母恰恰不该由分子决定。
/// 所以这里按 `owner_user` 分组去重 `session_id`，实现的是 (2)。
pub fn owner_session_counts(
    rows: impl IntoIterator<Item = (Option<String>, String)>,
) -> HashMap<Option<String>, usize> {
    let mut sets: HashMap<Option<String>, std::collections::HashSet<String>> = HashMap::new();
    for (owner, session) in rows {
        sets.entry(owner).or_default().insert(session);
    }
    sets.into_iter().map(|(k, v)| (k, v.len())).collect()
}

/// 从后端读出一条记忆的事实。**这是 sweep 落库侧的入口。**
///
/// 抽成函数而不是让调用方自己拼：要读的东西分布在四张表/四种查询上
/// （memories 的列、recall_log 的两个计数），任何一处漏填都会让
/// 判定静默偏向某一侧。
pub fn facts_of(
    memory: &Memory,
    recall_sessions: usize,
    owner_sessions: usize,
) -> LifecycleFacts {
    LifecycleFacts {
        id: memory.id.clone(),
        state: memory.state,
        kind: memory.kind,
        created_at: memory.created_at,
        last_used_at: memory.last_used_at,
        updated_at: memory.updated_at,
        recall_sessions,
        owner_sessions,
        resolution: resolution_of(memory),
    }
}

/// 把一份计划落成动作名（供日志）。
pub fn plan_verb(plan: LifecyclePlan) -> &'static str {
    match plan {
        LifecyclePlan::Keep => "keep",
        LifecyclePlan::ToSilent => "to_silent",
        LifecyclePlan::ToDisabled => "to_disabled",
        LifecyclePlan::Delete => "delete",
    }
}

// ---------------------------------------------------------------------------
// 简化（LLM 压缩）
// ---------------------------------------------------------------------------

/// 记忆简化器。`Full → Summary → Kernel`。
///
/// # 为什么是 trait 且在 `jarvis-brain`
///
/// 记忆层（`jarvis-core`）**不能**依赖 LLM 客户端 —— 那会破坏分层
/// （core 是纯数据层，拉 `reqwest` 进来会让「只读一个 SQLite 库」
/// 变成「必须能连外网」）。
///
/// 所以 core 只定义**契约**（这个方法所在的 trait 可以留在 core 或
/// brain 任一侧；这里留在 core 是为了让「谁在用简化」这件事有类型可依），
/// 实现放在 brain（那边已经有 `LlmClient`）。
///
/// # 原文留在 `superseded_by` 链里
///
/// 简化产出的是**新的一条记忆**，原文被 `mark_superseded` 指向它。
/// 原文不删 —— 这是「`Full` 永不真删」的另一半：连简化都不销毁它。
#[async_trait::async_trait]
pub trait MemorySimplifier: Send + Sync {
    /// 把一条记忆压到 `target` 分辨率。返回新文本。
    async fn simplify(&self, memory: &Memory, target: Resolution) -> Result<String>;

    /// 标识，用于日志。
    fn name(&self) -> &'static str {
        "memory-simplifier"
    }
}

/// 不简化的实现：用于「没有 LLM」的部署。
///
/// 它返回原文而不是报错 —— 「这个部署不做简化」是正常状态，
/// 不是异常。报错会让调用方每轮都要处理一个「已知不会成功」的错误。
#[derive(Debug, Clone, Copy, Default)]
pub struct NoopSimplifier;

#[async_trait::async_trait]
impl MemorySimplifier for NoopSimplifier {
    async fn simplify(&self, memory: &Memory, _target: Resolution) -> Result<String> {
        Ok(memory.content.clone())
    }

    fn name(&self) -> &'static str {
        "noop-simplifier"
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 一个足够大的基准时间（2024 年初），避免与 `0` 的「从未」混淆。
    const T0: i64 = 1_700_000_000_000;

    fn facts(state: MemoryState, recall: usize, owner: usize, idle_days: u32) -> LifecycleFacts {
        LifecycleFacts {
            id: "m1".into(),
            state,
            kind: MemoryKind::Fact,
            created_at: T0 - days_to_ms(idle_days) - days_to_ms(1),
            last_used_at: if idle_days == 0 {
                T0
            } else {
                T0 - days_to_ms(idle_days)
            },
            updated_at: T0 - days_to_ms(idle_days),
            recall_sessions: recall,
            owner_sessions: owner,
            resolution: Resolution::Full,
        }
    }

    // -----------------------------------------------------------------------
    // 阈值边界
    // -----------------------------------------------------------------------

    #[test]
    fn active_to_silent_at_exact_boundary() {
        let cfg = LifecycleConfig::default();
        // 20 个会话里被 1 个召回 = 5%，恰好**不**小于 5% → 不降级
        let at = facts(MemoryState::Active, 1, 20, 30);
        assert_eq!(
            at.freq().unwrap() * 100.0,
            5.0,
            "构造的样本应该正好 5%"
        );
        assert_eq!(
            plan_for(&at, &cfg, T0),
            LifecyclePlan::Keep,
            "恰好 5% 不该降级（条件是「< 5%」）"
        );

        // 0 个召回 = 0% → 降级
        let below = facts(MemoryState::Active, 0, 20, 30);
        assert_eq!(plan_for(&below, &cfg, T0), LifecyclePlan::ToSilent);
    }

    #[test]
    fn active_to_silent_needs_both_freq_and_idle() {
        let cfg = LifecycleConfig::default();
        // 频率够低但只有 29 天
        let young = facts(MemoryState::Active, 0, 20, 29);
        assert_eq!(
            plan_for(&young, &cfg, T0),
            LifecyclePlan::Keep,
            "未满 30 天不该降级"
        );
        // 30 天整
        let exact = facts(MemoryState::Active, 0, 20, 30);
        assert_eq!(plan_for(&exact, &cfg, T0), LifecyclePlan::ToSilent);
        // 频率高但很久没用 → 不降级（它一直有用）
        let hot = facts(MemoryState::Active, 10, 20, 400);
        assert_eq!(
            plan_for(&hot, &cfg, T0),
            LifecyclePlan::Keep,
            "频率 50% 的记忆再久也不该静默"
        );
    }

    #[test]
    fn silent_to_disabled_at_exact_boundary() {
        let cfg = LifecycleConfig::default();
        // 1% 整 → 不降级（条件是「< 1%」）
        let at = facts(MemoryState::Silent, 1, 100, 90);
        assert!((at.freq().unwrap() * 100.0 - 1.0).abs() < 1e-4);
        assert_eq!(plan_for(&at, &cfg, T0), LifecyclePlan::Keep);

        let below = facts(MemoryState::Silent, 0, 100, 90);
        assert_eq!(plan_for(&below, &cfg, T0), LifecyclePlan::ToDisabled);

        // 89 天不够
        let young = facts(MemoryState::Silent, 0, 100, 89);
        assert_eq!(plan_for(&young, &cfg, T0), LifecyclePlan::Keep);
    }

    #[test]
    fn below_min_sessions_never_degrades() {
        let cfg = LifecycleConfig::default();
        // 19 个会话（差一个）—— 频率 0% 也不降级
        let thin = facts(MemoryState::Active, 0, 19, 999);
        assert_eq!(
            plan_for(&thin, &cfg, T0),
            LifecyclePlan::Keep,
            "样本不足必须不降级"
        );
        // 20 个会话就够了
        let enough = facts(MemoryState::Active, 0, 20, 999);
        assert_eq!(plan_for(&enough, &cfg, T0), LifecyclePlan::ToSilent);
    }

    #[test]
    fn zero_denominator_never_degrades() {
        let cfg = LifecycleConfig::default();
        let no_data = facts(MemoryState::Active, 0, 0, 999);
        assert!(no_data.freq().is_none(), "分母为 0 应返回 None");
        assert_eq!(
            plan_for(&no_data, &cfg, T0),
            LifecyclePlan::Keep,
            "无从判断时不该降级"
        );
    }

    // -----------------------------------------------------------------------
    // 删除
    // -----------------------------------------------------------------------

    #[test]
    fn allow_delete_false_never_plans_delete() {
        let cfg = LifecycleConfig {
            allow_delete: false,
            min_sessions: 1,
            ..Default::default()
        };
        // 禁用满 10000 天、分辨率是可删的 Summary —— 仍然不删
        let mut f = facts(MemoryState::Disabled, 0, 100, 10_000);
        f.resolution = Resolution::Summary;
        assert_eq!(
            plan_for(&f, &cfg, T0),
            LifecyclePlan::Keep,
            "allow_delete=false 时永不物理删除"
        );
    }

    #[test]
    fn full_text_is_never_deleted_even_when_allowed() {
        let cfg = LifecycleConfig {
            allow_delete: true,
            min_sessions: 1,
            ..Default::default()
        };
        let mut f = facts(MemoryState::Disabled, 0, 100, 10_000);
        f.resolution = Resolution::Full;
        assert_eq!(
            plan_for(&f, &cfg, T0),
            LifecyclePlan::Keep,
            "Full 原文永不真删"
        );
        // 而同一个事实、分辨率是 Summary 时会被删 —— 证明上一条不是因为
        // 「时间还没到」而碰巧 Keep。
        f.resolution = Resolution::Summary;
        assert_eq!(plan_for(&f, &cfg, T0), LifecyclePlan::Delete);
    }

    #[test]
    fn delete_requires_full_delete_after_days() {
        let cfg = LifecycleConfig {
            allow_delete: true,
            min_sessions: 1,
            ..Default::default()
        };
        let mut f = facts(MemoryState::Disabled, 0, 100, 0);
        f.resolution = Resolution::Summary;
        // 刚禁用 → 不删
        assert_eq!(plan_for(&f, &cfg, T0), LifecyclePlan::Keep);
        // 119 天 → 不删
        f.updated_at = T0 - days_to_ms(119);
        f.last_used_at = T0 - days_to_ms(119);
        assert_eq!(plan_for(&f, &cfg, T0), LifecyclePlan::Keep);
        // 120 天整 → 删
        f.updated_at = T0 - days_to_ms(120);
        f.last_used_at = T0 - days_to_ms(120);
        assert_eq!(plan_for(&f, &cfg, T0), LifecyclePlan::Delete);
    }

    #[test]
    fn config_allows_physical_delete_is_conservative_now() {
        let cfg = LifecycleConfig {
            allow_delete: true,
            ..Default::default()
        };
        // 现存的每一条记忆都是 Full（`resolution_of` 恒返回 Full），所以
        // 即使开 allow_delete，这条方法也必须返回 false。
        let mut m = Memory::new("x", MemoryKind::Fact);
        m.state = MemoryState::Disabled;
        m.updated_at = T0 - days_to_ms(1000);
        assert!(
            !cfg.allows_physical_delete(&m, T0),
            "原文永不真删：allow_delete 打开也不该放行"
        );
    }

    // -----------------------------------------------------------------------
    // 四态语义
    // -----------------------------------------------------------------------

    #[test]
    fn state_participation_semantics() {
        assert!(MemoryState::Active.participates_in_recall());
        assert!(!MemoryState::Silent.participates_in_recall());
        assert!(!MemoryState::Disabled.participates_in_recall());

        assert!(MemoryState::Active.participates_in_maintenance());
        assert!(
            MemoryState::Silent.participates_in_maintenance(),
            "静默的记忆仍该参与简化/合并"
        );
        assert!(!MemoryState::Disabled.participates_in_maintenance());
    }

    #[test]
    fn state_roundtrips_through_str() {
        for s in MemoryState::ALL {
            assert_eq!(s.as_str().parse::<MemoryState>().unwrap(), s);
            assert_eq!(s.to_string(), s.as_str());
        }
        assert!("deleted".parse::<MemoryState>().is_err(), "删除不是状态");
    }

    #[test]
    fn state_default_is_active() {
        assert_eq!(MemoryState::default(), MemoryState::Active);
        assert_eq!(Memory::new("x", MemoryKind::Fact).state, MemoryState::Active);
    }

    // -----------------------------------------------------------------------
    // sweep
    // -----------------------------------------------------------------------

    #[test]
    fn sweep_skips_thin_samples_and_counts_them() {
        let cfg = LifecycleConfig::default();
        let thin = LifecycleFacts {
            id: "thin".into(),
            owner_sessions: 5,
            ..facts(MemoryState::Active, 0, 5, 999)
        };
        let mut disabled = facts(MemoryState::Disabled, 0, 100, 10);
        disabled.id = "dis".into();

        let out = sweep_plans(vec![thin, disabled], &cfg, T0);
        assert_eq!(out.outcome.scanned, 2);
        assert_eq!(out.outcome.skipped_thin_sample, 1, "样本不足应单独计数");
        assert_eq!(out.outcome.to_silent, 0);
        assert!(out.actions.is_empty());
    }

    #[test]
    fn sweep_respects_batch_size() {
        let cfg = LifecycleConfig {
            batch_size: 2,
            ..Default::default()
        };
        let items: Vec<_> = (0..10)
            .map(|i| LifecycleFacts {
                id: format!("m{i}"),
                ..facts(MemoryState::Active, 0, 100, 999)
            })
            .collect();
        let out = sweep_plans(items, &cfg, T0);
        assert_eq!(out.outcome.scanned, 2, "batch_size 应限制处理条数");
    }

    #[test]
    fn sweep_zero_batch_size_means_unlimited() {
        let cfg = LifecycleConfig {
            batch_size: 0,
            ..Default::default()
        };
        let items: Vec<_> = (0..5)
            .map(|i| LifecycleFacts {
                id: format!("m{i}"),
                ..facts(MemoryState::Active, 0, 100, 999)
            })
            .collect();
        assert_eq!(sweep_plans(items, &cfg, T0).outcome.scanned, 5);
    }

    #[test]
    fn owner_session_counts_dedupes_sessions() {
        let rows = vec![
            (Some("usr_a".to_string()), "s1".to_string()),
            (Some("usr_a".to_string()), "s1".to_string()), // 同一会话重复
            (Some("usr_a".to_string()), "s2".to_string()),
            (Some("usr_b".to_string()), "s3".to_string()),
            (None, "s4".to_string()),
        ];
        let m = owner_session_counts(rows);
        assert_eq!(m.get(&Some("usr_a".to_string())), Some(&2), "应按会话去重");
        assert_eq!(m.get(&Some("usr_b".to_string())), Some(&1));
        assert_eq!(m.get(&None), Some(&1), "全局记忆的 owner 是 None");
    }

    // -----------------------------------------------------------------------
    // 空闲检测
    // -----------------------------------------------------------------------

    #[test]
    fn idle_gate_requires_quiet_window_and_no_active_turns() {
        let g = IdleGate::default();
        // 有活跃轮次 → 不空闲
        let busy = IdleGate {
            active_turns: 1,
            last_request_at: T0 - 10 * 60 * 1000,
            ..Default::default()
        };
        assert!(!busy.is_idle(T0));

        // 刚有请求 → 不空闲
        let recent = IdleGate {
            last_request_at: T0 - 60_000,
            ..Default::default()
        };
        assert!(!recent.is_idle(T0));

        // 静默够久 → 空闲
        let quiet = IdleGate {
            last_request_at: T0 - 6 * 60 * 1000,
            ..Default::default()
        };
        assert!(quiet.is_idle(T0));

        // 从未有过请求 → 空闲（刚启动正是维护的好时机）
        assert!(g.is_idle(T0));
    }

    #[test]
    fn idle_gate_honours_optional_adapter_signal() {
        let mut g = IdleGate {
            last_request_at: T0 - 10 * 60 * 1000,
            ..Default::default()
        };
        // 适配器说刚有活动 → 不空闲
        g.adapter_idle_ms = Some(1_000);
        assert!(!g.is_idle(T0));
        // 适配器说空闲够久 → 空闲
        g.adapter_idle_ms = Some(11 * 60 * 1000);
        assert!(g.is_idle(T0));
        // 不提供信号 → 跳过这条判据（否则未接入的部署永不 sweep）
        g.adapter_idle_ms = None;
        assert!(g.is_idle(T0));
    }

    // -----------------------------------------------------------------------
    // 简化器
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn noop_simplifier_returns_original() {
        let m = Memory::new("原文内容", MemoryKind::Fact);
        let s = NoopSimplifier;
        assert_eq!(s.simplify(&m, Resolution::Kernel).await.unwrap(), "原文内容");
        assert_eq!(s.name(), "noop-simplifier");
    }

    #[test]
    fn resolution_full_is_original() {
        assert!(Resolution::Full.is_original());
        assert!(!Resolution::Summary.is_original());
        assert!(!Resolution::Kernel.is_original());
        assert_eq!(Resolution::default(), Resolution::Full);
    }
}
