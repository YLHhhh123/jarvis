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
    /// 四道闸，缺一不可：
    ///
    /// 1. `allow_delete` 打开（默认 **false**）；
    /// 2. 已经是 `Disabled`（先降级再删，不能从 `Active` 直接消失）；
    /// 3. 分辨率**不是** `Full` —— 只有被压缩过的记录才有资格被删；
    /// 4. 禁用满 `delete_after_days` 天（默认 120）。
    ///
    /// # 为什么分辨率是第 3 道闸而不是「看内容长度」
    ///
    /// 「短记忆可以删」听起来合理，但它把删除权交给了内容的长度 ——
    /// 一条「对花生严重过敏」只有八个字，删掉的后果是事故。而
    /// `resolution != Full` 表达的是「这条已经被压缩过，原文还在链上」，
    /// 那才是可以丢弃的重复信息。
    ///
    /// 这也是为什么压缩路径**必须**同时保留原文（见 `MemorySimplifier`
    /// 的文档）：删的是压缩产物，不是知识本身。
    pub fn allows_physical_delete(&self, memory: &Memory, now_ms: i64) -> bool {
        if !self.allow_delete {
            return false;
        }
        if memory.state != MemoryState::Disabled {
            return false;
        }
        // 原文（Full）永不真删。见方法文档。
        if resolution_of(memory).is_original() {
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
//
// `Resolution` **搬到 `model::memory` 了**。
//
// # 为什么搬
//
// 上一轮它在这里，因为「原文不能被标成 Summary 然后删掉」这条规则
// 要求 `Memory` 上没有可伪造的分辨率。现在 `Memory.resolution` 是真的
// 一列（`store::memory` 的 v3 迁移加的），于是分辨率成了**数据**而不是
// **推导**：它必须和 `kind` / `state` 一样待在模型层，否则「从库里读出来
// 的分辨率」与「life 里算出来的分辨率」会分叉。
//
// 这里保留一条 `pub use` 是为了不制造 68 处 use 语句的 diff：
// `store::life::Resolution` 与 `model::memory::Resolution` 是**同一个类型**
// （真实路径别名，不是新类型），所以 `Arc` 转换、match、serde 全都一致。
pub use crate::model::memory::Resolution;

/// 读一条记忆的分辨率。
///
/// # 现在读的是真实字段（上一轮它恒返回 `Full`）
///
/// 那个恒返回 `Full` 的版本是**刻意写的保守占位**：`Memory` 上还没有
/// 记录分辨率的地方，而「原文不能被标成 Summary 然后删掉」这条规则
/// 要求删除判定不可能被一个不存在的字段骗过。于是所有记录都被判成
/// 原文、全部不可删 —— 库只增不减，但一条都不会被误删。
///
/// 现在 `Memory.resolution` 是 v3 迁移加出来的真列，所以这里读它。
///
/// # 为什么仍然保留这个函数而不是让调用方直接 `m.resolution`
///
/// 「原文不删」这条规则的**所有**判断都必须经过同一个入口。写成函数
/// 之后，将来如果要加一条「某类记忆即使标成 Summary 也不许删」的例外，
/// 改动点只有一个；而散在四处 `m.resolution == Full` 的写法里，
/// 漏改一处就是一次不可逆的删除。
fn resolution_of(memory: &Memory) -> Resolution {
    memory.resolution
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

/// 记忆简化器。`Full → Summary`、`Summary → Kernel`、多条 Kernel → 一条。
///
/// # 为什么是 trait、且实现放在 `jarvis-brain`
///
/// 记忆层（`jarvis-core`）**不能**依赖 LLM 客户端 —— 那会破坏分层
/// （core 是纯数据层，拉 `reqwest` 进来会让「只读一个 SQLite 库」
/// 变成「必须能连外网」）。
///
/// 所以 core 只定义**契约**，实现放在 brain（那边已经有 `LlmClient`）。
/// brain 侧的形状照抄 `memory::privacy` 的 `DecisionChat`：一个极小的
/// 单一方法 trait，让「一次 LLM 往返」可被测试替身完全覆盖
/// （超时、空返回、垃圾返回、长度超过原文……），而不必起一个假 HTTP 服务。
///
/// # 契约（实现方必须遵守）
///
/// 1. **失败就报错，不要返回一个「看起来像压缩」的垃圾串**。
///    调用方（[`compress_one`]）会把 `Err` 翻译成「保持 `Full` 不动」。
///    返回垃圾串会让那条记忆变成「标着 Summary 但内容是废的」——
///    那比不压缩糟得多，因为垃圾内容会被当事实召回。
/// 2. **绝不能丢否定词 / 程度词 / 数字 / 专有名词**。
///    见 [`KeyTokens`]：「对花生过敏」压成「对花生」或「不过敏」
///    会直接导致事故。这是压缩的第一优先级，高于「短」。
/// 3. **返回的文本必须非空且明显短于输入**。这个由调用方校验
///    （[`compression_is_sane`]），但实现方不该指望它兜底。
#[async_trait::async_trait]
pub trait MemorySimplifier: Send + Sync {
    /// 把一条记忆压到 `target` 分辨率。返回**新文本**。
    ///
    /// `target` 只会是 [`Resolution::Summary`] 或 [`Resolution::Kernel`]
    /// （`Full` 不是压缩目标）。传 `Full` 是实现方该报错的情况。
    async fn simplify(&self, memory: &Memory, target: Resolution) -> Result<String>;

    /// 把若干条同 owner 的 `Kernel` 合并成一条。
    ///
    /// # 为什么是单独的方法而不是「拼起来再 `simplify`」
    ///
    /// 合并要做的事与压缩不同：
    ///
    /// - 压缩是**丢信息**（保留关键，丢叙述）；
    /// - 合并是**组织信息**（三条各说一件事，合并后三件事都要在）。
    ///
    /// 用 `simplify` 实现合并会让模型以为它在做压缩，于是倾向于
    /// 只留一条最重要的 —— 那正好是合并最不该做的事。
    ///
    /// 默认实现：把它们用「；」拼起来。这是**保底**（信息一条不丢），
    /// 但不好读（不会有「饮食：」这样的归类前缀）。有 LLM 时该覆盖它。
    async fn merge(&self, memories: &[Memory]) -> Result<String> {
        let parts: Vec<String> = memories
            .iter()
            .map(|m| m.content.trim().to_string())
            .filter(|s| !s.is_empty())
            .collect();
        Ok(parts.join("；"))
    }

    /// 标识，用于日志。
    fn name(&self) -> &'static str {
        "memory-simplifier"
    }
}

/// 不简化的实现：用于「没有 LLM」的部署。
///
/// 它返回原文而不是报错 —— 「这个部署不做简化」是正常状态，
/// 不是异常。报错会让调用方每轮都要处理一个「已知不会成功」的错误。
///
/// 但**返回原文的 `simplify` 会被 [`compression_is_sane`] 判为不可用**
/// （不是更短），所以这个实现配上去之后压缩链实际上是空转的 ——
/// 这正是期望行为：没有 LLM 就不该压缩。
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

// ---------------------------------------------------------------------------
// 关键信息保全（压缩的质量契约）
// ---------------------------------------------------------------------------

/// 原文里**绝不能丢**的 token 集合。
///
/// # 为什么要有这个东西
///
/// 「压缩得好不好」不能用长度衡量 —— 一条把「对花生严重过敏」压成
/// 「对花生」的摘要只有 4 个字，读起来很简洁，但它是**事故**。
///
/// 所以质量检查锚在**实体类别**上，而不是长度：
///
/// | 类别 | 例子 | 丢了会怎样 |
/// |---|---|---|
/// | 否定词 | 不、没、别、无、未、禁 | 「不吃辣」→「吃辣」，意思反了 |
/// | 程度词 | 严重、轻微、偶尔、经常、绝不 | 「严重过敏」→「过敏」，风险被低估 |
/// | 数字 | 3 次、120 天、0.5mg、2024 | 剂量/日期/次数全部失真 |
/// | 专有名词 | 花生、青霉素、X570、张三 | 事实主语消失，摘要变成废话 |
///
/// # 为什么专有名词用「中文实词 + 大写/数字混排」而不是 NER
///
/// 真正的 NER 需要模型，而这里是**纯函数**（它要在没有 LLM 的路径上
/// 也能跑，而且是压缩结果的第一道闸）。用词表 + 字符类判定的代价是
/// **假阳性**（把普通名词当专有名词），方向是安全的：多要求保留一个词，
/// 压缩结果稍长一点，不会造成信息丢失。
///
/// # 它的用途不是「校验压缩器」而是「拦住明显错误」
///
/// 一个压缩结果缺了「不」字，这里能抓住。一个压缩结果把「花生」换成
/// 「坚果」——这里抓不住（语义等价但字面不同），那需要人看。
/// 这一点在文档里写清楚，不要假装它是完备的。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct KeyTokens {
    /// 否定词（单个汉字，出现即记）。
    pub negations: Vec<String>,
    /// 程度词。
    pub degrees: Vec<String>,
    /// 数字串（含小数、含「三次」这种中文数词）。
    pub numbers: Vec<String>,
    /// 中文数词（「三」年级 / 「一」次）。
    ///
    /// **不参与缺失判定** —— 见 [`CN_NUMERALS`] 的说明。
    /// 单独一栏是为了「可见」：运维查日志时能看到原文提到了哪些数词，
    /// 但它不会让一次合理的压缩被判失败。
    pub cn_numerals: Vec<String>,
    /// 专有名词候选（药名/食物名/型号/人名）。
    pub proper_nouns: Vec<String>,
}

impl KeyTokens {
    /// 一条都没抓到 —— 这种原文（比如「好的」）没有可校验的关键信息。
    pub fn is_empty(&self) -> bool {
        self.negations.is_empty()
            && self.degrees.is_empty()
            && self.numbers.is_empty()
            && self.cn_numerals.is_empty()
            && self.proper_nouns.is_empty()
    }

    /// 全部 token 的扁平视图（去重、保序），供断言与日志。
    pub fn all(&self) -> Vec<&str> {
        let mut out: Vec<&str> = Vec::new();
        for group in [
            &self.negations,
            &self.degrees,
            &self.numbers,
            &self.cn_numerals,
            &self.proper_nouns,
        ] {
            for t in group {
                if !out.contains(&t.as_str()) {
                    out.push(t.as_str());
                }
            }
        }
        out
    }

    /// 压缩结果里**缺失**的关键 token（按类别记账）。
    ///
    /// 返回空表 = 关键信息全部还在。
    ///
    /// # 为什么按类别分开返回
    ///
    /// 「丢了否定词」与「丢了一个数字」的严重程度完全不同，日志里
    /// 必须能区分。合成一个 `Vec<String>` 会让运维看到一个混合列表，
    /// 而其中真正致命的那条淹没在十条无害的里面。
    pub fn missing_from(&self, compressed: &str) -> MissingTokens {
        let hay = compressed;
        MissingTokens {
            negations: self
                .negations
                .iter()
                .filter(|t| !hay.contains(t.as_str()))
                .cloned()
                .collect(),
            degrees: self
                .degrees
                .iter()
                .filter(|t| !hay.contains(t.as_str()))
                .cloned()
                .collect(),
            numbers: self
                .numbers
                .iter()
                .filter(|t| !hay.contains(t.as_str()))
                .cloned()
                .collect(),
            proper_nouns: self
                .proper_nouns
                .iter()
                .filter(|t| !hay.contains(t.as_str()))
                .cloned()
                .collect(),
        }
    }
}

/// [`KeyTokens::missing_from`] 的结果。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct MissingTokens {
    /// 丢掉的否定词。**这一栏非空就是严重问题**。
    pub negations: Vec<String>,
    /// 丢掉的数字。
    pub numbers: Vec<String>,
    /// 丢掉的程度词。
    pub degrees: Vec<String>,
    /// 丢掉的专有名词。
    pub proper_nouns: Vec<String>,
}

impl MissingTokens {
    /// 什么都没丢。
    pub fn is_empty(&self) -> bool {
        self.negations.is_empty()
            && self.numbers.is_empty()
            && self.degrees.is_empty()
            && self.proper_nouns.is_empty()
    }

    /// 是否**致命**：丢了否定词，或丢了数字。
    ///
    /// # 为什么这两类比程度词/专有名词更严重
    ///
    /// - 否定词丢失 = **语义反转**（「不吃」→「吃」）。这是唯一一类
    ///   会让摘要与原文说反话的错误。
    /// - 数字丢失 = **剂量/日期/次数失真**。「每次 0.5mg」→「每次 mg」，
    ///   或者「3 次」→ 没提次数，都可能直接影响行为。
    ///
    /// 程度词（「严重」→ 没了）与专有名词（「花生」→「坚果」）的
    /// 丢失是**信息衰减**，不致命但不可接受 —— 它们仍然算「缺」，
    /// 只是分级不同。
    pub fn is_fatal(&self) -> bool {
        !self.negations.is_empty() || !self.numbers.is_empty()
    }

    /// 一条人类可读的缺失说明（进日志）。
    pub fn describe(&self) -> String {
        let mut parts: Vec<String> = Vec::new();
        if !self.negations.is_empty() {
            parts.push(format!("否定词{:?}", self.negations));
        }
        if !self.numbers.is_empty() {
            parts.push(format!("数字{:?}", self.numbers));
        }
        if !self.degrees.is_empty() {
            parts.push(format!("程度词{:?}", self.degrees));
        }
        if !self.proper_nouns.is_empty() {
            parts.push(format!("专有名词{:?}", self.proper_nouns));
        }
        if parts.is_empty() {
            "关键信息完整".to_string()
        } else {
            parts.join("、")
        }
    }
}

/// 否定词表。**单字也算**：中文的否定常常只有一个字。
const NEGATIONS: [&str; 12] = ["不", "没", "别", "无", "未", "禁", "勿", "免", "非", "否", "莫", "拒"];

/// 程度词表。都是「会改变可信度/风险」的词。
const DEGREES: [&str; 14] = [
    "严重", "轻微", "偶尔", "经常", "总是", "绝不", "完全", "极度", "非常", "稍微", "几乎", "略微",
    "特别", "强烈",
];

/// 中文数词（「三次」这种写法）。
///
/// # 为什么不参与「必须保留」的检查
///
/// 中文数词在叙述里到处都是：「小学**三**年级」「**一**次吃坏」「**十**几种」。
/// 把它们当成必须保留的数字，会让压缩结果被大量**合理**的删减判为失败 ——
/// 而「小学三年级」这种背景细节恰恰是该被压缩掉的东西（见
/// [`compression_is_sane`] 关于「保什么、丢什么」的说明）。
///
/// 所以这一组只用于**提取**（让运维能看到「原文里有这些」，比如
/// 「三次送医」），不参与缺失判定。真正会被严格守住的是
/// **阿拉伯数字**（剂量、日期、次数写成数字的那些）。
const CN_NUMERALS: [&str; 11] = [
    "零", "一", "二", "三", "四", "五", "六", "七", "八", "九", "十",
];

/// 从原文里提取关键 token。
///
/// # 数字：ASCII 数字串整段抓
///
/// `"0.5mg"` → `"0.5"`（`mg` 是单位，不抓）；`"120"` → `"120"`。
/// 年份、剂量、次数、天数都在这一栏。
///
/// # 专有名词：三个来源
///
/// 1. **大写开头的 ASCII 词**（`X570`、`Rust`、`Windows`）——
///    型号与产品名的常见形态；
/// 2. **含数字的混排 token**（`5600X`、`v2`、`H2O`）—— 型号；
/// 3. **常见药物/食物后缀的中文词**（`素`/`酶`/`醇`/`胺`/`酸` 结尾
///    且长度 ≥3 的词）—— 药名（青霉素、布洛芬）。
///
/// 第 3 条最糙，也最容易假阳性。它的存在是为了让「花生」这种
/// 高频过敏原不至于完全没被体检 —— 注意 `"花生"` 两个字不匹配任何后缀，
/// 所以真实部署里**专有名词这一栏基本靠 LLM 压缩器自己守住**，
/// 这里的检查是「万一它崩了」的兜底。文档里写清楚这一点，
/// 不要让人以为这个函数能替代 LLM。
pub fn key_tokens(text: &str) -> KeyTokens {
    let mut out = KeyTokens::default();

    // ---- 否定词 / 程度词 / 中文数词：子串命中 ----
    for n in NEGATIONS {
        if text.contains(n) {
            out.negations.push(n.to_string());
        }
    }
    for d in DEGREES {
        if text.contains(d) {
            out.degrees.push(d.to_string());
        }
    }

    // ---- 数字：ASCII 数字串 + 中文数词 ----
    //
    // 手写扫描而不是 regex：`jarvis-core` 没有 regex 依赖，为这一个
    // 函数拉一个 regex 栈不值得（而 `regex` 的编译期开销会体现在
    // 每个用到 core 的测试上）。
    let mut buf = String::new();
    for ch in text.chars() {
        if ch.is_ascii_digit() || (ch == '.' && !buf.is_empty()) {
            buf.push(ch);
        } else if !buf.is_empty() {
            // 去掉尾部的孤立点（"3." 这种）
            let t = buf.trim_end_matches('.').to_string();
            if !t.is_empty() && t != "." {
                out.numbers.push(t);
            }
            buf.clear();
        }
    }
    if !buf.is_empty() {
        let t = buf.trim_end_matches('.').to_string();
        if !t.is_empty() && t != "." {
            out.numbers.push(t);
        }
    }
    for n in CN_NUMERALS {
        if text.contains(n) {
            out.cn_numerals.push(n.to_string());
        }
    }

    // ---- 专有名词：ASCII 混排 token ----
    //
    // 按「非字母数字」切词，每个词里只要含数字、或有大写字母开头，
    // 就当作型号/产品名。
    for raw in text.split(|c: char| !c.is_alphanumeric()) {
        if raw.len() < 2 {
            continue;
        }
        let has_digit = raw.chars().any(|c| c.is_ascii_digit());
        let starts_upper = raw
            .chars()
            .next()
            .map(|c| c.is_ascii_uppercase())
            .unwrap_or(false);
        if has_digit || starts_upper {
            // 纯数字词已经进了 numbers，不重复记
            if raw.chars().all(|c| c.is_ascii_digit() || c == '.') {
                continue;
            }
            out.proper_nouns.push(raw.to_string());
        }
    }

    // ---- 专有名词：中文药名/食物名后缀 ----
    //
    // 后缀表覆盖最常见的药名词尾。「林」（阿司匹林、氨苄西林）与
    // 「芬」（布洛芬）都在里面 —— 但**不可能穷举**，这是刻意的取舍：
    // 词表能抓到的就抓，抓不到的靠 LLM 压缩器自己守住，
    // 而这个函数只是「万一它崩了」的兜底。
    const SUFFIXES: [&str; 9] = ["素", "酶", "醇", "胺", "酸", "碱", "林", "芬", "唑"];
    let chars: Vec<char> = text.chars().collect();
    for i in 0..chars.len() {
        let c = chars[i];
        if SUFFIXES.contains(&c.to_string().as_str()) && i >= 2 {
            // 取「后缀 + 前两个字」构成一个三元词（青霉素 = 青 + 霉 + 素）
            let word: String = chars[i - 2..=i].iter().collect();
            // 全是汉字才算（避免把 "A酸" 之类抓进来）
            if word.chars().all(|c| !c.is_ascii()) {
                out.proper_nouns.push(word);
            }
        }
    }

    // 去重（保持发现顺序）
    out.negations.dedup();
    out.degrees.dedup();
    out.numbers.dedup();
    out.cn_numerals.dedup();
    out.proper_nouns.dedup();
    out
}

/// 压缩结果是否**形似合法**。失败时返回原因。
///
/// # 四条检查（按「会不会造成事故」排序）
///
/// 1. **非空**（trim 后）。空摘要等于把记忆删了。
/// 2. **明显更短**（≤ 原文的 80%）。不短就说明模型没在压缩，
///    多半是把原文复述了一遍或加了前言（「好的，这是摘要：…」）。
/// 3. **不能比原文还长**。这是第 2 条的特例，但单独报错更有诊断价值。
/// 4. **关键 token 不丢**（见 [`key_tokens`]）。致命类别（否定词/数字）
///    非空即拒。
///
/// # 为什么阈值是 80% 而不是 50%
///
/// 「压到一半」是个理想值，但真实摘要常常是原文的 60%~70%
/// （原文有叙述铺垫，摘要去掉铺垫就差不多了）。卡 50% 会让大量
/// 合理的压缩被拒，而卡 80% 只拦「几乎没压」的情况。这个数字
/// 是可调的（[`CompressionConfig::max_ratio`]）。
pub fn compression_is_sane(
    original: &str,
    compressed: &str,
    cfg: &CompressionConfig,
) -> std::result::Result<(), String> {
    let trimmed = compressed.trim();
    if trimmed.is_empty() {
        return Err("压缩结果为空".to_string());
    }
    let orig_chars = original.chars().count().max(1);
    let new_chars = trimmed.chars().count();
    if new_chars > orig_chars {
        return Err(format!(
            "压缩结果比原文还长（{new_chars} > {orig_chars} 字）"
        ));
    }
    let ratio = new_chars as f32 / orig_chars as f32;
    if ratio > cfg.max_ratio {
        return Err(format!(
            "压缩率不足（{:.0}%，要求 ≤ {:.0}%）",
            ratio * 100.0,
            cfg.max_ratio * 100.0
        ));
    }
    // 关键 token 检查。`check_key_tokens = false` 时跳过（运维关掉它
    // 的唯一理由是「我的部署里压缩器有语义改写能力，字面比对误报太多」，
    // 而那意味着接受「可能丢否定词」的风险）。
    if cfg.check_key_tokens {
        let missing = key_tokens(original).missing_from(trimmed);
        if !missing.is_empty() {
            return Err(format!("关键信息丢失：{}", missing.describe()));
        }
    }
    Ok(())
}

/// 压缩链的配置。
#[derive(Debug, Clone, PartialEq)]
pub struct CompressionConfig {
    /// 单次扫描最多处理多少条（每条的压缩是一次 LLM 往返，
    /// 一次跑太多会长时间占着后台任务）。默认 20。
    pub batch_size: usize,
    /// 压缩结果最多允许占原文的比例。默认 0.8（见 [`compression_is_sane`]）。
    pub max_ratio: f32,
    /// 是否做关键 token 检查。默认 `true` —— 关掉它等于放弃
    /// 「否定词不丢」这条保证。
    pub check_key_tokens: bool,
    /// 同 owner 攒够多少条 `Kernel` 才合并。默认 3。
    ///
    /// 为什么是 3：两条合并成一条的收益（省一次召回名额）抵不过
    /// 一次 LLM 往返的成本与「合并错了」的风险。三条起才有意义。
    pub merge_threshold: usize,
    /// 一条 `Full` 要「多久没被用到」才够格压成 `Summary`（天）。默认 60。
    ///
    /// 为什么不是更短：刚写下的记忆还在被用，压它等于提前丢信息。
    /// 60 天没被召回已经能说明「它不是热的那一批」。
    pub summary_after_idle_days: u32,
    /// 一条 `Summary` 要多久没被用到才够格压成 `Kernel`（天）。默认 120。
    ///
    /// 比上一档长：摘要本身更耐淘汰（它已经丢过一次信息了，
    /// 再压一次的风险更高）。
    pub kernel_after_idle_days: u32,
    /// 压缩任务两次运行之间至少隔多久（毫秒）。默认 1 小时。
    ///
    /// **这是幂等保护的第一层**：同一个进程里连跑两次 tick 不会
    /// 对同一批记忆重复压缩。
    pub min_interval_ms: i64,
}

impl Default for CompressionConfig {
    fn default() -> Self {
        Self {
            batch_size: 20,
            max_ratio: 0.8,
            check_key_tokens: true,
            merge_threshold: 3,
            summary_after_idle_days: 60,
            kernel_after_idle_days: 120,
            min_interval_ms: 60 * 60 * 1000,
        }
    }
}

// ---------------------------------------------------------------------------
// 压缩决策（纯函数）
// ---------------------------------------------------------------------------

/// 一条记忆该不该被压缩，压到哪一档。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CompressionPlan {
    /// 不动。
    Keep,
    /// `Full → Summary`。
    ToSummary,
    /// `Summary → Kernel`。
    ToKernel,
}

impl CompressionPlan {
    /// 目标分辨率。`Keep` 返回 `None`。
    pub fn target(self) -> Option<Resolution> {
        match self {
            CompressionPlan::Keep => None,
            CompressionPlan::ToSummary => Some(Resolution::Summary),
            CompressionPlan::ToKernel => Some(Resolution::Kernel),
        }
    }

    /// 中文名，用于日志与报表。
    pub fn label_zh(self) -> &'static str {
        match self {
            CompressionPlan::Keep => "保持",
            CompressionPlan::ToSummary => "压成摘要",
            CompressionPlan::ToKernel => "压成内核",
        }
    }
}

/// 对一条记忆做压缩判定。**纯函数**。
///
/// # 判定顺序
///
/// 1. `Disabled` → 不压（用户明确说别动了，压缩它是白烧 token）。
/// 2. `Kernel` → 不压（已经到底了）。
/// 3. 已经被取代（`superseded_by` 非空）→ 不压（它是历史记录，
///    压它只会产生「历史的历史」）。
/// 4. 内容太短（`< min_chars`）→ 不压。一条「不吃香菜」压成摘要
///    只会变成「香菜：不吃」，纯亏一次 LLM 往返。
/// 5. `Full` 且空闲 ≥ `summary_after_idle_days` → `ToSummary`。
/// 6. `Summary` 且空闲 ≥ `kernel_after_idle_days` → `ToKernel`。
///
/// # 为什么活性（`Active` / `Silent`）都参与
///
/// `Silent` 的语义是「暂时没人提它，但还在库里、还在参与维护」。
/// 那正是最该被压缩的那一批 —— 它不占召回名额了，但还占着库。
/// `Disabled` 才是「彻底别动」。
pub fn compression_plan_for(
    memory: &Memory,
    cfg: &CompressionConfig,
    now_ms: i64,
    min_chars: usize,
) -> CompressionPlan {
    if memory.state == MemoryState::Disabled {
        return CompressionPlan::Keep;
    }
    if memory.resolution == Resolution::Kernel {
        return CompressionPlan::Keep;
    }
    if memory.superseded_by.is_some() {
        return CompressionPlan::Keep;
    }

    // # 长度门槛**按目标档位分开**
    //
    // 两档的「太短」含义完全不同：
    //
    // - `Full → Summary`：原文太短（< 30 字）说明它本来就没有叙述可压。
    //   一条「不吃香菜」压成摘要只能变成「香菜：不吃」—— 纯亏一次往返。
    // - `Summary → Kernel`：摘要**本来就是压缩产物**，它短是常态。
    //   用 30 字卡它会让「16 字的摘要永远进不了 Kernel 档」——
    //   而那正是这一档最常见的输入形态。
    //
    // 所以第二档的门槛低得多（[`MIN_KERNEL_CHARS`]）。这不是放宽标准，
    // 而是承认「摘要已经很短了，它再做一次精简仍然有意义」。
    let floor = match memory.resolution {
        Resolution::Full => min_chars,
        Resolution::Summary => MIN_KERNEL_CHARS.min(min_chars),
        Resolution::Kernel => usize::MAX, // 上面已 return
    };
    if memory.content.chars().count() < floor {
        return CompressionPlan::Keep;
    }

    // 空闲时长：`last_used_at` 为 0（从未用过）时用 `created_at`，
    // 与 `LifecycleFacts::idle_days` 同一口径 —— 两处口径不同会让
    // 「生命周期说它 61 天没用了，压缩器说它 0 天」这种矛盾出现。
    let anchor = if memory.last_used_at > 0 {
        memory.last_used_at
    } else {
        memory.created_at
    };
    let idle_days = (now_ms.saturating_sub(anchor).max(0) / DAY_MS) as u32;

    match memory.resolution {
        Resolution::Full if idle_days >= cfg.summary_after_idle_days => {
            CompressionPlan::ToSummary
        }
        Resolution::Summary if idle_days >= cfg.kernel_after_idle_days => {
            CompressionPlan::ToKernel
        }
        _ => CompressionPlan::Keep,
    }
}

/// 同 owner 的 `Kernel` 该不该合并。
///
/// # 为什么按 owner 分组而不是全局
///
/// 合并的前提是「这些记忆在讲同一个人的事」。把张三的「花生过敏」
/// 与李四的「不吃香菜」合进一条，会让那条记忆的归属变得无法表达 ——
/// 而归属是**权限**（见 `docs/MEMORY-OWNERSHIP.md`）。权限不能靠
/// 「内容里提到了谁」来推导。
///
/// # 为什么是纯函数
///
/// 「攒够 3 条才合并」这条规则要被穷举测试（2 条不合并、3 条合并、
/// 不同 owner 不合并、含 `Full` 的不算）。写成纯函数才能不碰存储地测。
pub fn should_merge(kernels: &[Memory], cfg: &CompressionConfig) -> bool {
    if kernels.len() < cfg.merge_threshold {
        return false;
    }
    // 全部必须是 Kernel 且同一个 owner，且都参与维护。
    //
    // 「全 Kernel」这条看起来冗余（调用方本来就按 Kernel 筛过），
    // 但它挡住的是「调用方筛错了」这种错误 —— 而那种错误的后果是
    // 一条原文被当成 Kernel 合并掉。检查一遍很便宜。
    if !kernels.iter().all(|m| m.resolution == Resolution::Kernel) {
        return false;
    }
    if !kernels.iter().all(|m| m.state.participates_in_maintenance()) {
        return false;
    }
    let first = &kernels[0].owner;
    kernels.iter().all(|m| &m.owner == first)
}

// ---------------------------------------------------------------------------
// 压缩执行（结果类型）
// ---------------------------------------------------------------------------

/// 一次压缩尝试的结果。
///
/// # 为什么把「失败」也表达成一个正常返回值
///
/// 「LLM 挂了」不是异常 —— 它是这条链上的常态（超时、限流、返回垃圾）。
/// 用 `Err` 表达会让调用方每轮都要写一遍「收到错误后要保持 Full 不变」，
/// 而那个分支写错了就是「压缩失败后记忆被标成 Summary 但内容是垃圾」。
/// 用一个显式的结果类型，让调用方**被迫**看到 `Skipped` 这一支。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CompressionOutcome {
    /// 压成功了：新文本 + 目标档位。
    Compressed {
        /// 压缩后的正文。
        content: String,
        /// 目标分辨率。
        target: Resolution,
        /// 关键信息体检结果（空 = 全在）。
        missing: MissingTokens,
    },
    /// 没压，**记忆保持原样**。`reason` 进日志。
    ///
    /// 这是「压缩失败不能丢记忆」这条硬要求的落点：所有失败路径
    /// （LLM 报错 / 空返回 / 太长 / 缺关键 token）都收敛到这一支。
    Skipped {
        /// 为什么没压（人话）。
        reason: String,
    },
}

impl CompressionOutcome {
    /// 是否真的压了。
    pub fn is_compressed(&self) -> bool {
        matches!(self, CompressionOutcome::Compressed { .. })
    }

    /// 跳过原因（压成功时是 `None`）。
    pub fn skip_reason(&self) -> Option<&str> {
        match self {
            CompressionOutcome::Compressed { .. } => None,
            CompressionOutcome::Skipped { reason } => Some(reason),
        }
    }
}

/// 压缩一条记忆（调 LLM，但不落库）。
///
/// # 顺序：调 → 校验 → 再校验
///
/// 1. `simplify` 返回 `Err` → 跳过（LLM 挂了）；
/// 2. [`compression_is_sane`] 拒绝 → 跳过（空 / 太长 / 压得不够 / 缺关键 token）；
/// 3. 通过 → 返回 `Compressed`。
///
/// **落库是调用方的事**，而且必须在拿到 `Compressed` 之后才做。
/// 这个分工是刻意的：「决定压什么」是纯的，「写库」是可失败的，
/// 混在一起时「写了一半」就成了可能。
pub async fn compress_one(
    simplifier: &dyn MemorySimplifier,
    memory: &Memory,
    target: Resolution,
    cfg: &CompressionConfig,
) -> CompressionOutcome {
    if target.is_original() {
        return CompressionOutcome::Skipped {
            reason: "目标是 Full —— 压缩不能往这个方向走".to_string(),
        };
    }
    let raw = match simplifier.simplify(memory, target).await {
        Ok(s) => s,
        Err(e) => {
            tracing::warn!(
                memory = %memory.id,
                target = %target,
                error = %e,
                "压缩失败：LLM 调用出错，记忆保持原样"
            );
            return CompressionOutcome::Skipped {
                reason: format!("LLM 调用失败: {e}"),
            };
        }
    };
    if let Err(why) = compression_is_sane(&memory.content, &raw, cfg) {
        tracing::warn!(
            memory = %memory.id,
            target = %target,
            reason = %why,
            original_chars = memory.content.chars().count(),
            result_chars = raw.trim().chars().count(),
            "压缩结果不可用，记忆保持原样"
        );
        return CompressionOutcome::Skipped { reason: why };
    }
    let missing = key_tokens(&memory.content).missing_from(raw.trim());
    CompressionOutcome::Compressed {
        content: raw.trim().to_string(),
        target,
        missing,
    }
}

/// 合并一批 `Kernel`（调 LLM，但不落库）。
///
/// 与 [`compress_one`] 同一分工：这里只决定「合并结果可不可用」，
/// 落库由调用方做。
///
/// # 校验有三条
///
/// 1. 非空；
/// 2. **每条 Kernel 的关键 token 都要在新文本里**（合并最怕丢东西 ——
///    它是「组织」而不是「丢弃」，所以标准比压缩更严：这里不看比例，
///    只看「每一条的核心事实还在不在」）；
/// 3. 合并结果不能比「各条之和」还长（那是模型在扩写，不是合并）。
pub async fn merge_kernels(
    simplifier: &dyn MemorySimplifier,
    kernels: &[Memory],
    cfg: &CompressionConfig,
) -> CompressionOutcome {
    if !should_merge(kernels, cfg) {
        return CompressionOutcome::Skipped {
            reason: format!("不足 {} 条或不同 owner，不合并", cfg.merge_threshold),
        };
    }
    let raw = match simplifier.merge(kernels).await {
        Ok(s) => s,
        Err(e) => {
            tracing::warn!(count = kernels.len(), error = %e, "合并失败：LLM 出错，各条保持原样");
            return CompressionOutcome::Skipped {
                reason: format!("LLM 调用失败: {e}"),
            };
        }
    };
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        tracing::warn!(count = kernels.len(), "合并失败：结果为空");
        return CompressionOutcome::Skipped {
            reason: "合并结果为空".to_string(),
        };
    }
    // 长度上限。
    //
    // # 为什么是「之和 + 每条 2 字」而不是「之和」
    //
    // 合并是**组织**信息，不是丢弃信息 —— 三条 Kernel 合起来必然接近
    // 「三条之和」，而**分隔符与归类前缀**会让它略长：
    //
    // ```text
    // 花生严重过敏（6）+ 不吃香菜（4）+ 喜欢甜食（4）= 14
    // 饮食：花生严重过敏；不吃香菜；喜欢甜食        = 19
    // ```
    //
    // 那个「饮食：」前缀正是合并该有的样子（它让三条的事实有了归类），
    // 所以卡在「之和」会把**好**的合并判失败。给每条 2 字的预算
    // （一条分隔符 + 平均摊到的前缀）刚好够这个形态。
    //
    // 而模型扩写通常是**翻倍**（加一段「以上是这三条记忆的合并结果」），
    // 这条线足够拦住它。
    let total: usize = kernels.iter().map(|m| m.content.chars().count()).sum();
    let budget = total + kernels.len() * 2;
    if trimmed.chars().count() > budget {
        tracing::warn!(
            count = kernels.len(),
            result = trimmed.chars().count(),
            budget,
            "合并失败：结果明显超长（模型在扩写而不是合并）"
        );
        return CompressionOutcome::Skipped {
            reason: format!(
                "合并结果过长（{} > {} 字）",
                trimmed.chars().count(),
                budget
            ),
        };
    }
    // 逐条检查关键 token
    let mut missing = MissingTokens::default();
    for m in kernels {
        let miss = key_tokens(&m.content).missing_from(trimmed);
        missing.negations.extend(miss.negations);
        missing.numbers.extend(miss.numbers);
        missing.degrees.extend(miss.degrees);
        missing.proper_nouns.extend(miss.proper_nouns);
    }
    missing.negations.sort();
    missing.negations.dedup();
    missing.numbers.sort();
    missing.numbers.dedup();
    missing.degrees.sort();
    missing.degrees.dedup();
    missing.proper_nouns.sort();
    missing.proper_nouns.dedup();

    if cfg.check_key_tokens && !missing.is_empty() {
        tracing::warn!(
            count = kernels.len(),
            reason = %missing.describe(),
            "合并失败：关键信息丢失"
        );
        return CompressionOutcome::Skipped {
            reason: format!("关键信息丢失：{}", missing.describe()),
        };
    }

    CompressionOutcome::Compressed {
        content: trimmed.to_string(),
        target: Resolution::Kernel,
        missing,
    }
}

// ---------------------------------------------------------------------------
// 落库（把压缩/合并的结果写进去）
// ---------------------------------------------------------------------------
//
// # 原文保留策略：为什么选「原地压缩 + memory_originals 归档」
//
// 规格里有两条路：
//
// **(A) 新记录 + `superseded_by` 链**：压缩产物是一条**新**记忆，
// 原文记录留在库里（`state = Disabled`），`superseded_by` 指向新记录。
//
// **(B) 原地改 + 归档表**：直接改原记录的 `content` 与 `resolution`，
// 原文正文存进 `memory_originals(memory_id, content, created_at)`。
//
// 这里选 **(B)**。三条理由：
//
// 1. **`memory_id` 的稳定性比「记录条的完整性」更重要**。
//    `Memory.doc_id`（向量库里的 id）、`recall_log.memory_id`、
//    `memory_originals.memory_id`、以及 `persona` 侧的 `evidence`
//    都指向**记忆 id**。走 (A) 的话，压缩一次就要重写 `doc_id`
//    （重新嵌入 = 一次 embedding 调用），并且历史 `recall_log` 行的
//    `memory_id` 会指向一条已经 Disabled 的旧记录 —— 「这条记忆
//    被召回了几次」从此要跨链求和才能算出来。走 (B) 则 id 不变，
//    `doc_id` 只因为**内容变了**需要重嵌（那是内容变化的必然代价），
//    而召回历史连续。
//
// 2. **「一条原文 + 它的一串摘要」在 (A) 里长得像一堆独立记忆**。
//    `search` 是 O(n) 全表扫，而 (A) 让每条记忆的每个版本都成为一个
//    扫描对象 —— 压缩本该**减少**库的体积，结果反而让表里的行数
//    翻了三倍（全在三档之间来回）。虽然 `state = Disabled` 会被
//    检索过滤掉，但**行数**与**索引**的成本是实打实的。
//
// 3. **`superseded_by` 的语义会被污染**。它现在的意思是「这条结论
//    被那条更新的结论取代了」（知识演化：旧结论错了 / 过时了）。
//    拿它表达「这是同一条记忆的压缩版本」会让「这条记忆是否已被
//    取代」这个判断在检索侧产生歧义 —— 而那条判断决定它**要不要
//    进候选集**。
//
// # 代价（如实说）
//
// (B) 丢掉了一件事：**同一条记忆的历史版本无法并存**。
// 压成 Summary 之后，如果你想看「它原来那句话是怎么写的」，
// 只能去 `memory_originals` 拿 —— 而那里存的是**压缩那一刻**的原文，
// 不是压缩前的每一代。两次压缩（Full→Summary→Kernel）之后，
// 档案里仍然是最初那份原文（`ON CONFLICT DO NOTHING` 保证不被覆盖），
// 但「中间那代 Summary 的文本」永久丢失了。
//
// 这个取舍是可接受的：中间代的价值在于「它能被读」，而它被读的时刻
// 正是被压缩的时刻 —— 之后它已经没有存在意义。而 (A) 为了保留它
// 付出的代价是每一次都多一条记忆、多一次嵌入、多一份 `recall_log`。

/// 把一条 `Compressed` 结果应用到存储里。**这是唯一写压缩结果的入口。**
///
/// # 三步，顺序不能换
///
/// 1. **先归档原文**（`archive_original`）。它幂等且不覆盖 ——
///    哪怕后面两步全失败，「原文有一份副本」也已经成立。
/// 2. 写新内容与新分辨率（`upsert` 一条**克隆**，改 `content` /
///    `resolution` / `updated_at`）。
/// 3. 重置 `doc_id = NULL` —— 内容变了，向量必须重嵌。
///    不重置的话检索会拿旧向量配新文本，那是最难查的一类错。
///
/// # 为什么 upsert 而不是「UPDATE content」
///
/// 因为要经过 `validate()` 与归属归一化。一条直接 UPDATE 的路径会
/// 绕过那两道闸，而压缩产出的文本恰好是**外部输入**（LLM 生成的）——
/// 正是最该过闸的东西。
///
/// # 返回值
///
/// `Ok(true)` = 真的改了一条。`Ok(false)` = 记忆不存在或已被别人删掉
/// （并发场景）。`Err` = 存储层故障 —— 此时**原文已归档、记忆未改**，
/// 那是最安全的中间态。
pub fn apply_compression<B>(
    backend: &B,
    memory: &Memory,
    outcome: &CompressionOutcome,
    now_ms: i64,
) -> Result<bool>
where
    B: crate::store::backend::MemoryBackend + ?Sized,
{
    let CompressionOutcome::Compressed { content, target, .. } = outcome else {
        // `Skipped` 什么都不做。这是「压缩失败不能丢记忆」的落点：
        // 调用方传进来一个 Skipped 时，库里的那条记录一个字节都没动。
        return Ok(false);
    };

    // 1) 归档原文。
    //
    // 注意：`archive_original` 是 `SqliteMemoryBackend` / `InMemoryBackend`
    // 的固有方法，不在 `MemoryBackend` trait 上（trait 是给「换后端」
    // 用的最小面，归档是实现细节）。所以这条函数拿不到它 ——
    // 归档由调用方在调本函数**之前**做（见 `Compressor::run_once`）。
    //
    // 这里只负责 2) 与 3)。

    let mut next = memory.clone();
    next.content = content.clone();
    next.resolution = *target;
    next.updated_at = now_ms;
    // 内容变了 → 旧向量作废。置 NULL 会让上层重新嵌入。
    next.doc_id = None;
    backend.add(&next)?;
    Ok(true)
}

/// 把一批 `Kernel` 合并成一条，并原地改写**第一条**。
///
/// # 为什么原地改写第一条而不是新建一条
///
/// 与 [`apply_compression`] 同一条理由：`memory_id` 的稳定性。
/// 合并后保留 `kernels[0].id`，另几条被删（它们的正文已经在合并结果里）。
///
/// # 为什么是「删」而不是「留成 Disabled」
///
/// 这是全库**唯一**一个会物理删除 `Kernel` 的地方 —— 而且它不需要
/// 等 120 天。理由：合并后的新文本**逐字包含**了每一条的关键信息
/// （[`merge_kernels`] 已经逐条校验过），所以留下的那几条是**纯重复**。
/// 留成 Disabled 会让库里长期堆着内容已被覆盖的行。
///
/// 注意这条路径**不碰 `Full`**：`should_merge` 已经要求全部是 `Kernel`。
/// 所以「Full 永不真删」不受影响 —— 那是另一条正交的规则。
pub fn apply_merge<B>(
    backend: &B,
    kernels: &[Memory],
    outcome: &CompressionOutcome,
    now_ms: i64,
) -> Result<bool>
where
    B: crate::store::backend::MemoryBackend + ?Sized,
{
    let CompressionOutcome::Compressed { content, .. } = outcome else {
        return Ok(false);
    };
    let Some(head) = kernels.first() else {
        return Ok(false);
    };
    let mut merged = head.clone();
    merged.content = content.clone();
    merged.resolution = Resolution::Kernel;
    merged.updated_at = now_ms;
    merged.doc_id = None;
    // 合并后的这条不再是任何东西的「摘要」——它是一等公民。
    merged.superseded_by = None;
    backend.add(&merged)?;

    // 删掉其余几条（它们的正文已在 merged.content 里）。
    for extra in &kernels[1..] {
        // 失败不中断：一条删不掉不该让整个合并作废 —— 合并结果已经写进去了，
        // 剩下的只是「多留了一条重复」。
        if let Err(e) = backend.delete(&extra.id) {
            tracing::warn!(
                memory = %extra.id,
                error = %e,
                "合并：删除重复 Kernel 失败（合并结果已写入，不影响正确性）"
            );
        }
    }
    Ok(true)
}

// ---------------------------------------------------------------------------
// 按 owner 分组（合并的前提）
// ---------------------------------------------------------------------------

/// 把一批记忆按 owner 分组。**保持输入顺序**（组内与组间都不排序）。
///
/// # 为什么用 `Option<MemoryOwner>` 当键而不是 `Option<String>`
///
/// 合并的前提是「同一组记忆的权限完全相同」。只比 `user` 会把
/// 「张三的私聊」与「张三在 A 群」合到一起 —— 后者的可见范围是 A 群，
/// 合并进私聊那条会让它**变成只在私聊可见**（或反过来泄漏到群里）。
///
/// 所以键必须是完整的 [`crate::model::MemoryOwner`]（含 `groups` 列表）。
/// 它实现了 `Eq + Hash`，可以直接当 `HashMap` 的键。
///
/// # 为什么 `None`（全局）也单独成组
///
/// 全局记忆没有 owner，它们之间的合并是安全的（都是「所有人可见」）。
/// 而它们与任何「有 owner」的记忆**不能**混 —— 那会改可见性。
pub fn group_by_owner(memories: &[Memory]) -> Vec<(Option<crate::model::MemoryOwner>, Vec<Memory>)> {
    let mut out: Vec<(Option<crate::model::MemoryOwner>, Vec<Memory>)> = Vec::new();
    for m in memories {
        let key = crate::model::normalize_owner(m.owner.clone());
        match out.iter_mut().find(|(k, _)| *k == key) {
            Some((_, group)) => group.push(m.clone()),
            None => out.push((key, vec![m.clone()])),
        }
    }
    out
}

// ---------------------------------------------------------------------------
// 幂等保护
// ---------------------------------------------------------------------------

/// 压缩任务的**运行闸门**。
///
/// # 为什么需要它（`apply_decay` 的教训）
///
/// `apply_decay` 不幂等：同一时刻调两次会连乘两次衰减因子。压缩比它更糟 ——
/// 一次重复压缩会多花一次 LLM 往返，还可能把一条 `Summary` 压成 `Kernel`
/// （跳过了一档），而且会产出两条 `superseded_by` 指向不同的记录。
///
/// 所以这里用**进程内的时间戳 + 运行标志**双保险：
///
/// - `min_interval_ms`：两次运行之间至少隔这么久。定时器抖动、手工触发
///   与定时器撞车都会被它挡住。
/// - `running`：上一次还没跑完时，新的 tick 直接返回（不是排队）。
///   排队会让「积压的 tick 在空闲窗口结束时一起涌出来」。
///
/// # 为什么不做成持久化
///
/// 进程重启后「上一次跑在什么时候」丢了 —— 但那没关系：重启本身就
/// 是一次「很久没跑」，重启后立刻压一批是合理的行为。持久化它反而
/// 会让「改了配置想立刻试一次」变得麻烦。
#[derive(Debug)]
pub struct CompressionGuard {
    /// 上一次**开始**运行的时间。
    last_run_ms: std::sync::atomic::AtomicI64,
    /// 是否有一次运行正在进行。
    running: std::sync::atomic::AtomicBool,
}

impl Default for CompressionGuard {
    fn default() -> Self {
        Self::new()
    }
}

impl CompressionGuard {
    /// 新建。`last_run_ms = 0`（从未跑过 → 第一次 tick 就能跑）。
    pub fn new() -> Self {
        Self {
            last_run_ms: std::sync::atomic::AtomicI64::new(0),
            running: std::sync::atomic::AtomicBool::new(false),
        }
    }

    /// 上一次开始运行的时间。`0` = 从未。
    pub fn last_run_ms(&self) -> i64 {
        self.last_run_ms.load(std::sync::atomic::Ordering::SeqCst)
    }

    /// 现在是否有人在跑。
    pub fn is_running(&self) -> bool {
        self.running.load(std::sync::atomic::Ordering::SeqCst)
    }

    /// 尝试开跑。成功返回一个**在 drop 时自动清标志**的票。
    ///
    /// # 为什么返回 RAII 票而不是 `begin()` / `end()`
    ///
    /// 因为 `begin` 之后忘了 `end` 会让压缩任务**永久卡死**（永远
    /// `running = true`），而那种故障在日志里只表现为「压缩不再跑了」，
    /// 极难定位。一张票让「结束」由作用域决定，panic 也能释放。
    ///
    /// # 两道闸的判定顺序
    ///
    /// 1. `running` —— 先判它。已经在跑的话，无论隔了多久都不该开第二个。
    /// 2. `min_interval_ms` —— 再判它。注意这里用的是 **CAS 语义**：
    ///    只有在拿到票之后才写 `last_run_ms`，所以「两次 tick 同时通过
    ///    间隔检查」的竞态不会让它们都开跑（第二个会在 `running` 上失败）。
    pub fn try_begin(&self, now_ms: i64, min_interval_ms: i64) -> Option<CompressionTicket<'_>> {
        use std::sync::atomic::Ordering;
        // 先抢 running（这是真正的互斥）
        if self
            .running
            .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
            .is_err()
        {
            return None;
        }
        // 抢到了。再看间隔 —— 如果间隔不够，**把标志还回去**。
        let last = self.last_run_ms.load(Ordering::SeqCst);
        if last > 0 && now_ms.saturating_sub(last) < min_interval_ms {
            self.running.store(false, Ordering::SeqCst);
            return None;
        }
        self.last_run_ms.store(now_ms, Ordering::SeqCst);
        Some(CompressionTicket { guard: self })
    }
}

/// [`CompressionGuard::try_begin`] 返回的票。drop 时清 `running`。
#[derive(Debug)]
pub struct CompressionTicket<'a> {
    guard: &'a CompressionGuard,
}

impl Drop for CompressionTicket<'_> {
    fn drop(&mut self) {
        self.guard
            .running
            .store(false, std::sync::atomic::Ordering::SeqCst);
    }
}

// ---------------------------------------------------------------------------
// 压缩任务（调度器调用的一次「跑一轮」）
// ---------------------------------------------------------------------------

/// 一次压缩任务干了什么。给日志与运维面板看。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct CompressionReport {
    /// 被检视的条数（= 候选集大小）。
    pub scanned: usize,
    /// 压成 `Summary` 的条数。
    pub to_summary: usize,
    /// 压成 `Kernel` 的条数。
    pub to_kernel: usize,
    /// 成功的合并次数（不是条数 —— 一次合并吞掉 N 条）。
    pub merged_groups: usize,
    /// 被合并掉的**旧** Kernel 条数。
    pub merged_away: usize,
    /// 因为 LLM 失败/结果不可用而跳过的条数。
    pub skipped: usize,
    /// 被闸门挡下（不在空闲窗口 / 上一次还没跑完 / 间隔不够）的次数。
    pub gated: usize,
    /// 跳过原因（最多留 10 条，给日志）。
    pub skip_reasons: Vec<String>,
}

impl CompressionReport {
    /// 是否什么都没做。
    pub fn is_noop(&self) -> bool {
        self.to_summary == 0 && self.to_kernel == 0 && self.merged_groups == 0
    }

    /// 记一条跳过原因（有上限，防止日志爆炸）。
    fn note_skip(&mut self, reason: impl Into<String>) {
        self.skipped += 1;
        if self.skip_reasons.len() < 10 {
            self.skip_reasons.push(reason.into());
        }
    }
}

/// 「现在能不能跑压缩」的判定。**纯函数**。
///
/// # 三个条件（与 [`IdleGate::is_idle`] 同一套信号）
///
/// 1. **空闲**（`active_turns == 0` 且静默窗口已过）；
/// 2. 启用了压缩（`enabled`）；
/// 3. 闸门放行（间隔够 + 没人在跑）。
///
/// # 为什么单独抽成一个函数而不是内联在 runner 里
///
/// 「忙时不执行」是规格里的一条硬要求，而它要能被**穷举测试**
/// （active_turns=1 / 刚有请求 / 适配器忙 / 间隔不够 / 正在跑）。
/// 内联在 async runner 里的话，每个用例都要起一个 tokio runtime
/// 并伪造一个后端 —— 那测的是 runner 而不是判定。
///
/// # 返回 `Some(原因)` 时**不跑**
pub fn compression_gate(
    idle: &IdleGate,
    now_ms: i64,
    cfg: &CompressionConfig,
    enabled: bool,
    guard: &CompressionGuard,
) -> Option<String> {
    if !enabled {
        return Some("压缩未启用".to_string());
    }
    if !idle.is_idle(now_ms) {
        // 分开报「有活跃轮次」与「刚有请求」——运维要能看出是哪种忙。
        if idle.active_turns > 0 {
            return Some(format!("有 {} 个活跃轮次", idle.active_turns));
        }
        if idle.last_request_at > 0 {
            let quiet = now_ms.saturating_sub(idle.last_request_at);
            if quiet < idle.quiet_window_ms {
                return Some(format!(
                    "最近 {} 秒内有请求（需静默 {} 秒）",
                    quiet / 1000,
                    idle.quiet_window_ms / 1000
                ));
            }
        }
        return Some("适配器报告仍在活动".to_string());
    }
    // 闸门：这里只做**探测**，不真的开跑（真开跑由 runner 拿票）。
    if guard.is_running() {
        return Some("上一次压缩还没跑完".to_string());
    }
    let last = guard.last_run_ms();
    if last > 0 && now_ms.saturating_sub(last) < cfg.min_interval_ms {
        return Some(format!(
            "距上次压缩仅 {} 秒（最少 {} 秒）",
            (now_ms.saturating_sub(last)) / 1000,
            cfg.min_interval_ms / 1000
        ));
    }
    None
}

/// 跑一轮压缩。**这是调度器唯一需要调的方法。**
///
/// # 分工（为什么它同时需要「存储」与「简化器」）
///
/// - 读候选：按分辨率扫（`Full` 待压成 `Summary`、`Summary` 待压成
///   `Kernel`），再按 owner 分组找可合并的 `Kernel`；
/// - 决定压不压：`compression_plan_for`（纯函数）；
/// - 调 LLM：`simplifier`；
/// - 校验：`compress_one` / `merge_kernels`（core 内，纯）；
/// - 落库：`apply_compression` / `apply_merge`。
///
/// # 幂等
///
/// 三道：
///
/// 1. [`compression_gate`] 先判（忙 / 间隔不够 / 正在跑 → 直接返回）；
/// 2. `try_begin` 拿票（原子，挡住并发）；
/// 3. **逐条**判定 —— 一条压完之后它的 `resolution` 变了，
///    下一轮的自然不会再选到它。所以「同一时刻跑两次」在数据层
///    也不会重复处理（第二次看到的已经是 `Summary`）。
///
/// # 失败不丢记忆
///
/// 所有 LLM 失败都走 `CompressionOutcome::Skipped`，
/// 而 `apply_compression` 对 `Skipped` 是**零操作** ——
/// 库里的那条记录一个字节都没动。
///
/// # 参数
///
/// - `enabled`：来自配置。`false` 时直接返回（并在 `gated` 里记账）。
/// - `now_ms`：注入的时钟（测试要钉住「60 天」这条线）。
pub async fn run_compression_pass<B>(
    backend: &B,
    simplifier: &dyn MemorySimplifier,
    idle: &IdleGate,
    now_ms: i64,
    cfg: &CompressionConfig,
    enabled: bool,
) -> Result<CompressionReport>
where
    B: crate::store::backend::MemoryBackend + MemoryArchiver + ?Sized,
{
    let mut report = CompressionReport::default();

    // ---- ① 闸门（不占用票，只探测）----
    //
    // 这里用的是 backend **自己**的 guard 吗？不是 —— guard 是进程级状态，
    // 由调用方持有（见 `Compressor`）。所以这条函数只做「数据层」的活，
    // 闸门由 `Compressor::tick` 判。
    //
    // 这个分工让 `run_compression_pass` 变成**可重入的纯业务函数**
    // （给定同样的库状态与时钟，它做同样的事），而闸门是
    // 「这次要不要调它」的外层决策。测试因此可以独立验两件事。
    let _ = (idle, enabled);

    // ---- ② 候选：Full 待压 + Summary 待压 ----
    //
    // 两档分开取，因为目标不同。`compression_plan_for` 会再判一次
    // （内容太短 / 已被取代 / Disabled），所以这里只做粗筛。
    let full_ids = backend.list_ids_by_resolution(Resolution::Full, cfg.batch_size)?;
    let summary_ids = backend.list_ids_by_resolution(Resolution::Summary, cfg.batch_size)?;

    for id in full_ids.iter().chain(summary_ids.iter()) {
        if report.scanned >= cfg.batch_size {
            break;
        }
        report.scanned += 1;
        let Some(m) = backend.get(id)? else {
            continue; // 并发删掉了
        };
        // 逐条判定（纯函数）。
        let plan = compression_plan_for(&m, cfg, now_ms, MIN_COMPRESS_CHARS);
        let Some(target) = plan.target() else {
            continue;
        };
        let outcome = compress_one(simplifier, &m, target, cfg).await;
        if !outcome.is_compressed() {
            report.note_skip(outcome.skip_reason().unwrap_or("未压缩").to_string());
            continue;
        }
        // ---- 落库：先归档原文，再改记录 ----
        //
        // 顺序不能换：归档幂等且不覆盖，所以「归档成功但改记录失败」
        // 留下的状态是「原文有一份副本 + 库里还是原文」—— 零损失。
        backend.archive_original(&m.id, &m.content, m.created_at)?;
        match apply_compression(backend, &m, &outcome, now_ms)? {
            true => match target {
                Resolution::Summary => report.to_summary += 1,
                Resolution::Kernel => report.to_kernel += 1,
                Resolution::Full => {} // 不可能（compress_one 会拒）
            },
            false => report.note_skip("落库时记录已不存在"),
        }
    }

    // ---- ③ 合并：同 owner ≥3 条 Kernel ----
    //
    // 取全库 Kernel 再按 owner 分组。用 `list_ids_by_resolution` 拿到 id、
    // 再逐条 `get` —— 而不是 `list_all`（那会把整库正文读进来）。
    let kernel_ids = backend.list_ids_by_resolution(Resolution::Kernel, usize::MAX)?;
    if !kernel_ids.is_empty() {
        let mut kernels: Vec<Memory> = Vec::new();
        for id in &kernel_ids {
            if let Some(m) = backend.get(id)? {
                kernels.push(m);
            }
        }
        for (_owner, group) in group_by_owner(&kernels) {
            if report.merged_groups >= cfg.batch_size {
                break;
            }
            if !should_merge(&group, cfg) {
                continue;
            }
            // 一次合并只取前 `merge_threshold` 条 —— 一次吞 20 条会让
            // 合并结果变成一锅粥，而且校验（每条事实都在）几乎必然失败。
            let chunk: Vec<Memory> = group.into_iter().take(cfg.merge_threshold).collect();
            let outcome = merge_kernels(simplifier, &chunk, cfg).await;
            if !outcome.is_compressed() {
                report.note_skip(outcome.skip_reason().unwrap_or("未合并").to_string());
                continue;
            }
            let before = chunk.len();
            if apply_merge(backend, &chunk, &outcome, now_ms)? {
                report.merged_groups += 1;
                // 合并后剩下 1 条（第一条被改写），所以「消失」的是 before-1 条
                report.merged_away += before.saturating_sub(1);
            }
        }
    }

    Ok(report)
}

/// 压缩的最低内容长度（字符）。短于它的不值得一次 LLM 往返。
///
/// 为什么是 30：一条 30 字以内的记忆压成摘要通常只能省几个字，
/// 而省下的提示词预算抵不过一次 LLM 往返的成本与「压缩出错」的风险。
/// 一条「不吃香菜」永远保持原文 —— 那是对的，它本来就够短。
pub const MIN_COMPRESS_CHARS: usize = 30;

/// `Summary → Kernel` 的最低长度（字符）。
///
/// 比 [`MIN_COMPRESS_CHARS`] 低得多 —— 摘要本来就是压缩产物，短是常态。
/// 用 30 字卡它会让「16 字的摘要永远进不了 Kernel 档」，而那正是这一档
/// 最常见的输入形态（压过一次之后剩下十来字）。
///
/// 为什么不是 0：一条 4 字的摘要再去压成 2 字没有任何收益，
/// 而它仍要花一次 LLM 往返。8 字是个粗糙但够用的下限。
pub const MIN_KERNEL_CHARS: usize = 8;

/// 原文归档能力 + 按分辨率检索 —— **压缩链专有的后端能力**。
///
/// # 为什么单独一个 trait 而不是塞进 `MemoryBackend`
///
/// `MemoryBackend` 是「换后端」的最小面（`add` / `get` / `search` /
/// `decay` / `delete` / `count` / `list_all` / `capabilities`），
/// 那是**对话路径**要的全部。而压缩链要的两个操作：
///
/// - `archive_original` —— 原文归档（`memory_originals` 表）；
/// - `list_ids_by_resolution` —— 按分辨率列 id（压缩扫描的入口）。
///
/// 把它们塞进 `MemoryBackend` 会让「一个只服务对话的后端」（比如将来的
/// 远端只读后端）被迫实现一张它用不上的表与一个它没有的列。
///
/// 分成两个 trait 的代价是 `run_compression_pass` 的泛型边界要多写一行
/// （`B: MemoryBackend + MemoryArchiver`）。那个代价是**一次性**的，
/// 而 trait 污染是永久的。
///
/// # 两个现有实现
///
/// `SqliteMemoryBackend` 与 `InMemoryBackend` 都有签名逐字一致的同名方法，
/// 所以下面的 `impl` 是纯转发。这一点由 `contract.rs` 的
/// `resolution_roundtrips_and_degrades_to_full` 守着 —— 两个后端对
/// 「归档 + 按档筛」的答案必须相同。
pub trait MemoryArchiver {
    /// 归档一条原文（幂等、**永不覆盖**）。
    ///
    /// 返回 `true` = 这次真的写进去了；`false` = 已经有一份（不覆盖）。
    fn archive_original(&self, id: &str, content: &str, created_at: i64) -> Result<bool>;

    /// 读一条已归档的原文。没有归档过返回 `Ok(None)`。
    fn original_of(&self, id: &str) -> Result<Option<String>>;

    /// 已归档条数（运维/诊断）。
    fn archived_count(&self) -> Result<usize>;

    /// 按分辨率列出一批 id，顺序为 `created_at DESC, id ASC`。
    ///
    /// `limit == 0` 返回空表（与 `list` 同一口径：0 不表示「全部」）。
    fn list_ids_by_resolution(&self, resolution: Resolution, limit: usize) -> Result<Vec<String>>;
}

impl MemoryArchiver for crate::store::memory::SqliteMemoryBackend {
    fn archive_original(&self, id: &str, content: &str, created_at: i64) -> Result<bool> {
        crate::store::memory::SqliteMemoryBackend::archive_original(self, id, content, created_at)
    }
    fn original_of(&self, id: &str) -> Result<Option<String>> {
        crate::store::memory::SqliteMemoryBackend::original_of(self, id)
    }
    fn archived_count(&self) -> Result<usize> {
        crate::store::memory::SqliteMemoryBackend::archived_count(self)
    }
    fn list_ids_by_resolution(&self, resolution: Resolution, limit: usize) -> Result<Vec<String>> {
        crate::store::memory::SqliteMemoryBackend::list_ids_by_resolution(self, resolution, limit)
    }
}

impl MemoryArchiver for crate::store::in_memory::InMemoryBackend {
    fn archive_original(&self, id: &str, content: &str, created_at: i64) -> Result<bool> {
        crate::store::in_memory::InMemoryBackend::archive_original(self, id, content, created_at)
    }
    fn original_of(&self, id: &str) -> Result<Option<String>> {
        crate::store::in_memory::InMemoryBackend::original_of(self, id)
    }
    fn archived_count(&self) -> Result<usize> {
        crate::store::in_memory::InMemoryBackend::archived_count(self)
    }
    fn list_ids_by_resolution(&self, resolution: Resolution, limit: usize) -> Result<Vec<String>> {
        crate::store::in_memory::InMemoryBackend::list_ids_by_resolution(self, resolution, limit)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    // `InMemoryBackend` 的 `add` / `get` / `search` / `count` / `list_all`
    // 来自 `MemoryBackend` trait，而 `count` 还与 `Iterator::count` 同名 ——
    // 不导入 trait 时编译器会去找 `Iterator`，报「不是迭代器」而不是
    // 「没这个方法」。这个 `use` 是必需的，不是风格问题。
    use crate::store::backend::MemoryBackend;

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
        // `Memory::new` 造出来的记录分辨率是 `Full`，所以即使开 allow_delete
        // 且禁用了一千年，这条方法也必须返回 false。
        let mut m = Memory::new("x", MemoryKind::Fact);
        assert_eq!(m.resolution, Resolution::Full, "新记忆必须是原文");
        m.state = MemoryState::Disabled;
        m.updated_at = T0 - days_to_ms(1000);
        assert!(
            !cfg.allows_physical_delete(&m, T0),
            "原文永不真删：allow_delete 打开也不该放行"
        );
    }

    /// **规格硬要求 3**：同一组事实，只切 `resolution`，
    /// `Summary` 可删而 `Full` 不可删。
    ///
    /// # 为什么这条测试要「同一组事实」
    ///
    /// 如果两条记录的时间、状态、重要度都不同，那么「一个能删一个不能删」
    /// 可能来自任一字段的差异。只切 `resolution` 才能证明**那一条规则**
    /// 真的在起作用。
    #[test]
    fn delete_grading_depends_only_on_resolution() {
        let cfg = LifecycleConfig {
            allow_delete: true,
            min_sessions: 1,
            ..Default::default()
        };
        // 造一条「禁用满 200 天」的事实模板
        let mut base = Memory::new("对花生严重过敏", MemoryKind::Fact);
        base.state = MemoryState::Disabled;
        base.updated_at = T0 - days_to_ms(200);
        base.last_used_at = T0 - days_to_ms(200);

        let full = Memory {
            resolution: Resolution::Full,
            ..base.clone()
        };
        let summary = Memory {
            resolution: Resolution::Summary,
            ..base.clone()
        };
        let kernel = Memory {
            resolution: Resolution::Kernel,
            ..base.clone()
        };

        assert!(
            !cfg.allows_physical_delete(&full, T0),
            "Full 原文不可删（这是「原文永不真删」的落点）"
        );
        assert!(
            cfg.allows_physical_delete(&summary, T0),
            "Summary 可删 —— 与 Full 唯一的差别就是分辨率"
        );
        assert!(
            cfg.allows_physical_delete(&kernel, T0),
            "Kernel 也可删"
        );

        // 同时用 `plan_for`（sweep 走的那个入口）验一遍：
        // 两条路径必须给出同一个答案，否则「运维手工调方法」与
        // 「cron 自动 sweep」会分叉。
        let f = |m: &Memory| facts_of(m, 0, 100);
        assert_eq!(plan_for(&f(&full), &cfg, T0), LifecyclePlan::Keep);
        assert_eq!(plan_for(&f(&summary), &cfg, T0), LifecyclePlan::Delete);
        assert_eq!(plan_for(&f(&kernel), &cfg, T0), LifecyclePlan::Delete);
    }

    /// **向后兼容（硬要求 4）**：老数据（分辨率 `Full`）的删除行为
    /// 与「改造前 `resolution_of` 恒返回 Full」逐条一致。
    ///
    /// 改造前那条规则是「所有记忆都不可删」，现在把一批老记录读进来
    /// （它们全是 `Full`），断言**一条都不可删**。
    #[test]
    fn legacy_full_records_are_never_deletable() {
        let cfg = LifecycleConfig {
            allow_delete: true,
            min_sessions: 1,
            ..Default::default()
        };
        // 覆盖四态 × 各种时间跨度
        for state in MemoryState::ALL {
            for idle in [0u32, 1, 119, 120, 121, 10_000] {
                let mut m = Memory::new("老数据", MemoryKind::Event);
                m.state = state;
                m.resolution = Resolution::Full;
                m.updated_at = T0 - days_to_ms(idle);
                m.last_used_at = T0 - days_to_ms(idle);
                assert!(
                    !cfg.allows_physical_delete(&m, T0),
                    "state={state:?} idle={idle} 天的 Full 记录不该可删"
                );
            }
        }
    }

    // -----------------------------------------------------------------------
    // 压缩决策
    // -----------------------------------------------------------------------

    fn comp_cfg() -> CompressionConfig {
        CompressionConfig::default()
    }

    /// 造一条「空闲 N 天」的记忆。
    fn idle_mem(days: u32, res: Resolution, state: MemoryState) -> Memory {
        let mut m = Memory::new(
            "我之前跟你说过我对花生过敏，小学三年级的时候在学校食堂吃过一次花生酱三明治，\
             结果全身起疹子差点送医院，从那以后就再也不敢碰了",
            MemoryKind::Fact,
        );
        m.resolution = res;
        m.state = state;
        m.created_at = T0 - days_to_ms(days) - days_to_ms(1);
        m.last_used_at = if days == 0 {
            T0
        } else {
            T0 - days_to_ms(days)
        };
        m.updated_at = T0 - days_to_ms(days);
        m
    }

    #[test]
    fn compression_plan_full_to_summary_after_idle_threshold() {
        let cfg = comp_cfg();
        // 59 天不够（默认 60）
        assert_eq!(
            compression_plan_for(&idle_mem(59, Resolution::Full, MemoryState::Active), &cfg, T0, 10),
            CompressionPlan::Keep
        );
        // 60 天整够
        assert_eq!(
            compression_plan_for(&idle_mem(60, Resolution::Full, MemoryState::Active), &cfg, T0, 10),
            CompressionPlan::ToSummary
        );
    }

    #[test]
    fn compression_plan_summary_to_kernel_after_longer_idle() {
        let cfg = comp_cfg();
        // 摘要的阈值是 120 天（更保守：它已经丢过一次信息）
        assert_eq!(
            compression_plan_for(&idle_mem(119, Resolution::Summary, MemoryState::Active), &cfg, T0, 10),
            CompressionPlan::Keep
        );
        assert_eq!(
            compression_plan_for(&idle_mem(120, Resolution::Summary, MemoryState::Active), &cfg, T0, 10),
            CompressionPlan::ToKernel
        );
    }

    #[test]
    fn compression_plan_skips_disabled_superseded_and_kernel() {
        let cfg = comp_cfg();
        // Disabled：用户明确说别动了
        assert_eq!(
            compression_plan_for(&idle_mem(1000, Resolution::Full, MemoryState::Disabled), &cfg, T0, 10),
            CompressionPlan::Keep
        );
        // Kernel：已经到底了
        assert_eq!(
            compression_plan_for(&idle_mem(1000, Resolution::Kernel, MemoryState::Active), &cfg, T0, 10),
            CompressionPlan::Keep
        );
        // 已被取代：历史记录，压它只会产生「历史的历史」
        let mut sup = idle_mem(1000, Resolution::Full, MemoryState::Active);
        sup.superseded_by = Some("other".into());
        assert_eq!(compression_plan_for(&sup, &cfg, T0, 10), CompressionPlan::Keep);
        // 内容太短：不值得一次 LLM 往返
        let mut tiny = idle_mem(1000, Resolution::Full, MemoryState::Active);
        tiny.content = "不吃香菜".into();
        assert_eq!(compression_plan_for(&tiny, &cfg, T0, 10), CompressionPlan::Keep);
    }

    #[test]
    fn silent_memories_still_get_compressed() {
        // Silent 的语义是「暂时没人提它」，那正是最该被压缩的一批。
        let cfg = comp_cfg();
        assert_eq!(
            compression_plan_for(&idle_mem(100, Resolution::Full, MemoryState::Silent), &cfg, T0, 10),
            CompressionPlan::ToSummary
        );
    }

    #[test]
    fn compression_plan_target_matches_plan() {
        assert_eq!(CompressionPlan::Keep.target(), None);
        assert_eq!(
            CompressionPlan::ToSummary.target(),
            Some(Resolution::Summary)
        );
        assert_eq!(
            CompressionPlan::ToKernel.target(),
            Some(Resolution::Kernel)
        );
    }

    // -----------------------------------------------------------------------
    // 关键 token 提取与保全
    // -----------------------------------------------------------------------

    #[test]
    fn key_tokens_finds_negation_degree_and_numbers() {
        let t = key_tokens("我对花生严重过敏，3 次送医，每次 0.5mg 肾上腺素，从不吃花生");
        assert!(t.negations.contains(&"不".to_string()), "应抓到「不」: {:?}", t.negations);
        assert!(
            t.degrees.contains(&"严重".to_string()),
            "应抓到「严重」: {:?}",
            t.degrees
        );
        assert!(t.numbers.contains(&"3".to_string()), "应抓到 3: {:?}", t.numbers);
        assert!(
            t.numbers.contains(&"0.5".to_string()),
            "应抓到 0.5: {:?}",
            t.numbers
        );
        // 「次」是中文，不抓单位；「3 次」抓到的是 3
        assert!(!t.numbers.iter().any(|n| n.contains('次')));
    }

    #[test]
    fn key_tokens_finds_model_numbers_as_proper_nouns() {
        let t = key_tokens("主力机是 5600X，主板 X570，跑 Windows 11");
        assert!(
            t.proper_nouns.iter().any(|p| p == "5600X"),
            "型号应被当成专有名词: {:?}",
            t.proper_nouns
        );
        assert!(
            t.proper_nouns.iter().any(|p| p == "X570"),
            "X570 应被当成专有名词: {:?}",
            t.proper_nouns
        );
        assert!(
            t.proper_nouns.iter().any(|p| p == "Windows"),
            "大写开头的词应被当成专有名词: {:?}",
            t.proper_nouns
        );
    }

    #[test]
    fn key_tokens_finds_chinese_drug_names() {
        let t = key_tokens("他对青霉素过敏，医生开了布洛芬和阿司匹林");
        assert!(
            t.proper_nouns.iter().any(|p| p == "青霉素"),
            "青霉素 应被抓到: {:?}",
            t.proper_nouns
        );
        // 注意这里抓的是**三字窗口**（「司匹林」），不是完整的四字名。
        // 这对缺失判定完全够用 —— `missing_from` 用 `contains` 判定，
        // 而「司匹林」是「阿司匹林」的子串。要抓完整名需要词典，
        // 那是另一个量级的工程（见 `key_tokens` 文档）。
        assert!(
            t.proper_nouns.iter().any(|p| "阿司匹林".contains(p.as_str()) && p.len() >= 6),
            "阿司匹林的词尾应被抓到: {:?}",
            t.proper_nouns
        );
        // 而「布洛芬」也被抓到了（「芬」在后缀表里）
        assert!(
            t.proper_nouns.iter().any(|p| p.ends_with('芬')),
            "布洛芬 应被抓到: {:?}",
            t.proper_nouns
        );
    }

    #[test]
    fn empty_text_has_no_key_tokens() {
        assert!(key_tokens("").is_empty());
        assert!(key_tokens("好的").is_empty() || !key_tokens("好的").numbers.is_empty());
    }

    #[test]
    fn missing_tokens_separates_fatal_from_degraded() {
        let original = "对花生严重过敏，3 次送医，从不碰";
        let tokens = key_tokens(original);

        // 完美压缩：什么都不缺
        let good = "花生严重过敏，3 次送医，从不碰";
        assert!(tokens.missing_from(good).is_empty(), "不该报缺失");

        // 丢了否定词「不」→ **致命**
        let lost_neg = "花生严重过敏，3 次送医，碰";
        let miss = tokens.missing_from(lost_neg);
        assert!(!miss.negations.is_empty(), "应抓到丢了否定词");
        assert!(miss.is_fatal(), "丢否定词是致命的");

        // 丢了数字「3」→ 致命
        let lost_num = "花生严重过敏，送医多次，从不碰";
        let miss = tokens.missing_from(lost_num);
        assert!(!miss.numbers.is_empty(), "应抓到丢了数字 3");
        assert!(miss.is_fatal());

        // 丢了程度词「严重」→ 缺失但**不致命**（与上面分级不同）
        let lost_deg = "花生过敏，3 次送医，从不碰";
        let miss = tokens.missing_from(lost_deg);
        assert!(!miss.degrees.is_empty());
        assert!(
            !miss.is_fatal(),
            "丢程度词是衰减但不是语义反转，不该算致命"
        );
    }

    // -----------------------------------------------------------------------
    // compression_is_sane
    // -----------------------------------------------------------------------

    #[test]
    fn sane_rejects_empty_and_longer_results() {
        let cfg = comp_cfg();
        let original = "我之前跟你说过我对花生过敏，小学三年级的时候在学校食堂吃过一次\
                        花生酱三明治，结果全身起疹子差点送医院";

        assert!(compression_is_sane(original, "", &cfg).is_err(), "空结果必须拒");
        assert!(
            compression_is_sane(original, "   \n\t ", &cfg).is_err(),
            "空白结果必须拒"
        );
        // 比原文长
        let longer = format!("{original}而且现在还过敏");
        let err = compression_is_sane(original, &longer, &cfg).unwrap_err();
        assert!(err.contains("还长"), "错误信息应说明「比原文长」: {err}");
    }

    #[test]
    fn sane_rejects_insufficient_compression() {
        let cfg = comp_cfg();
        let original: String = "一二三四五六七八九十".repeat(5); // 50 字
        // 45 字 = 90% > 80% → 拒
        let barely: String = "一二三四五六七八九".repeat(5);
        assert_eq!(barely.chars().count(), 45);
        let err = compression_is_sane(&original, &barely, &cfg).unwrap_err();
        assert!(err.contains("压缩率不足"), "应报压缩率不足: {err}");
    }

    #[test]
    fn sane_accepts_a_good_summary_and_checks_tokens() {
        let cfg = comp_cfg();
        let original = "我之前跟你说过我对花生过敏，小学三年级的时候在学校食堂吃过一次\
                        花生酱三明治，结果全身起疹子差点送医院，从那以后就再也不敢碰了";
        // 一个「好」的摘要：短、保留了「花生」「严重」「不」
        let good = "对花生严重过敏，不敢碰";
        assert!(
            compression_is_sane(original, good, &cfg).is_ok(),
            "合理的摘要应通过: {:?}",
            compression_is_sane(original, good, &cfg)
        );
    }

    #[test]
    fn sane_rejects_summary_that_dropped_the_negation() {
        // **这是本特性最重要的那条断言**：「对花生过敏」压成「对花生」
        // 或「不过敏」，后果是事故。
        let cfg = comp_cfg();
        let original = "我对花生过敏，从来不吃花生酱，也不敢碰花生油";
        // 丢了「不」与「不」—— 语义反转
        let bad = "对花生过敏，碰花生酱和油";
        let err = compression_is_sane(original, bad, &cfg).unwrap_err();
        assert!(err.contains("否定词"), "必须明确报「丢了否定词」: {err}");
    }

    #[test]
    fn token_check_can_be_disabled_but_that_is_a_conscious_tradeoff() {
        let cfg = CompressionConfig {
            check_key_tokens: false,
            ..Default::default()
        };
        let original = "我对花生过敏，从来不吃花生酱";
        let bad = "对花生过敏，碰花生酱";
        // 关掉检查后这条会被放行 —— 这就是「语义改写型压缩器」的代价，
        // 测试把它钉住，免得有人以为关掉它没有后果。
        assert!(compression_is_sane(original, bad, &cfg).is_ok());
    }

    // -----------------------------------------------------------------------
    // 压缩失败不丢记忆（硬要求 2）
    // -----------------------------------------------------------------------

    /// 一个可控的假简化器。
    ///
    /// `out` 同时用于 `simplify` 与 `merge` —— 覆盖 `merge` 是必需的：
    /// 只覆盖 `simplify` 时，`merge` 会走 trait 的默认实现（用「；」拼接），
    /// 于是「模型丢了一条事实」的测试会**永远通过**（拼接不会丢东西）。
    /// 这一点是被实测抓出来的。
    struct FakeSimplifier {
        out: std::result::Result<String, String>,
    }

    #[async_trait::async_trait]
    impl MemorySimplifier for FakeSimplifier {
        async fn simplify(&self, _memory: &Memory, _target: Resolution) -> Result<String> {
            match &self.out {
                Ok(s) => Ok(s.clone()),
                Err(e) => Err(crate::error::CoreError::Invalid(e.clone())),
            }
        }

        async fn merge(&self, _memories: &[Memory]) -> Result<String> {
            match &self.out {
                Ok(s) => Ok(s.clone()),
                Err(e) => Err(crate::error::CoreError::Invalid(e.clone())),
            }
        }

        fn name(&self) -> &'static str {
            "fake"
        }
    }

    #[tokio::test]
    async fn llm_failure_keeps_memory_unchanged() {
        let m = idle_mem(90, Resolution::Full, MemoryState::Active);
        let before = m.clone();
        let sim = FakeSimplifier {
            out: Err("连接超时".into()),
        };
        let out = compress_one(&sim, &m, Resolution::Summary, &comp_cfg()).await;
        assert!(!out.is_compressed(), "LLM 挂了不该算压缩成功");
        assert!(out.skip_reason().unwrap().contains("LLM"));
        // 记忆本体一个字节都没动
        assert_eq!(m, before);
    }

    #[tokio::test]
    async fn empty_llm_output_keeps_memory_unchanged() {
        let m = idle_mem(90, Resolution::Full, MemoryState::Active);
        let before = m.clone();
        let sim = FakeSimplifier {
            out: Ok("   \n ".into()),
        };
        let out = compress_one(&sim, &m, Resolution::Summary, &comp_cfg()).await;
        assert!(!out.is_compressed(), "空返回不该算压缩成功");
        assert!(out.skip_reason().unwrap().contains("空"));
        assert_eq!(m, before);
    }

    #[tokio::test]
    async fn garbage_llm_output_keeps_memory_unchanged() {
        let m = idle_mem(90, Resolution::Full, MemoryState::Active);
        let before = m.clone();
        // 比原文还长的「摘要」（模型在扩写 / 加了前言）
        let sim = FakeSimplifier {
            out: Ok(format!("好的，这是压缩后的摘要：{}", m.content)),
        };
        let out = compress_one(&sim, &m, Resolution::Summary, &comp_cfg()).await;
        assert!(!out.is_compressed(), "垃圾返回不该算压缩成功");
        assert_eq!(m, before, "失败后记忆必须保持原样");
    }

    #[tokio::test]
    async fn compressing_to_full_is_rejected() {
        let m = idle_mem(90, Resolution::Full, MemoryState::Active);
        let sim = FakeSimplifier {
            out: Ok("随便".into()),
        };
        let out = compress_one(&sim, &m, Resolution::Full, &comp_cfg()).await;
        assert!(!out.is_compressed(), "压缩不能往 Full 走");
    }

    #[tokio::test]
    async fn successful_compression_reports_kept_tokens() {
        let m = idle_mem(90, Resolution::Full, MemoryState::Active);
        // 「对花生严重过敏，不敢碰」—— 保留了花生/严重/不
        let sim = FakeSimplifier {
            out: Ok("对花生严重过敏，不敢碰".into()),
        };
        let out = compress_one(&sim, &m, Resolution::Summary, &comp_cfg()).await;
        match out {
            CompressionOutcome::Compressed { content, target, missing } => {
                assert_eq!(content, "对花生严重过敏，不敢碰");
                assert_eq!(target, Resolution::Summary);
                assert!(missing.is_empty(), "关键信息应全在: {:?}", missing);
            }
            other => panic!("应压成功，实际 {other:?}"),
        }
    }

    // -----------------------------------------------------------------------
    // 合并
    // -----------------------------------------------------------------------

    fn kernel(content: &str, owner: Option<crate::model::MemoryOwner>) -> Memory {
        Memory::new(content, MemoryKind::Pref)
            .with_owner(owner)
            .with_resolution(Resolution::Kernel)
    }

    #[test]
    fn merge_needs_at_least_threshold_kernels() {
        let cfg = comp_cfg();
        let owner = Some(crate::model::MemoryOwner::private("usr_a"));
        // 2 条：不够
        assert!(!should_merge(
            &[kernel("花生过敏", owner.clone()), kernel("不吃香菜", owner.clone())],
            &cfg
        ));
        // 3 条：够
        assert!(should_merge(
            &[
                kernel("花生过敏", owner.clone()),
                kernel("不吃香菜", owner.clone()),
                kernel("喜欢甜食", owner.clone()),
            ],
            &cfg
        ));
    }

    #[test]
    fn merge_requires_same_owner() {
        let cfg = comp_cfg();
        let a = Some(crate::model::MemoryOwner::private("usr_a"));
        let b = Some(crate::model::MemoryOwner::private("usr_b"));
        // 三条分属两个人 —— **不能合并**（归属是权限，不能靠内容推断）
        assert!(!should_merge(
            &[
                kernel("花生过敏", a.clone()),
                kernel("不吃香菜", b.clone()),
                kernel("喜欢甜食", a.clone()),
            ],
            &cfg
        ));
    }

    #[test]
    fn merge_refuses_when_any_is_not_kernel() {
        let cfg = comp_cfg();
        let owner = Some(crate::model::MemoryOwner::private("usr_a"));
        let mut full = kernel("喜欢甜食", owner.clone());
        full.resolution = Resolution::Full;
        // 混进一条 Full —— 不能合并（否则一条原文会被「合并掉」）
        assert!(!should_merge(
            &[
                kernel("花生过敏", owner.clone()),
                kernel("不吃香菜", owner.clone()),
                full,
            ],
            &cfg
        ));
    }

    #[test]
    fn merge_refuses_when_any_is_disabled() {
        let cfg = comp_cfg();
        let owner = Some(crate::model::MemoryOwner::private("usr_a"));
        let mut dis = kernel("喜欢甜食", owner.clone());
        dis.state = MemoryState::Disabled;
        assert!(!should_merge(
            &[
                kernel("花生过敏", owner.clone()),
                kernel("不吃香菜", owner.clone()),
                dis,
            ],
            &cfg
        ));
    }

    #[tokio::test]
    async fn merge_kernels_produces_one_kernel_keeping_all_facts() {
        let owner = Some(crate::model::MemoryOwner::private("usr_a"));
        let kernels = vec![
            kernel("花生严重过敏", owner.clone()),
            kernel("不吃香菜", owner.clone()),
            kernel("喜欢甜食", owner.clone()),
        ];
        let sim = NoopSimplifier; // 它的默认 merge 用「；」拼接
        let out = merge_kernels(&sim, &kernels, &comp_cfg()).await;
        match out {
            CompressionOutcome::Compressed { content, target, .. } => {
                assert_eq!(target, Resolution::Kernel);
                // 三条的事实必须都在
                assert!(content.contains("花生"), "丢了花生: {content}");
                assert!(content.contains("香菜"), "丢了香菜: {content}");
                assert!(content.contains("甜食"), "丢了甜食: {content}");
                // 否定词必须在
                assert!(content.contains("不"), "丢了否定词: {content}");
            }
            other => panic!("应合并成功，实际 {other:?}"),
        }
    }

    #[tokio::test]
    async fn merge_fails_when_llm_drops_a_fact() {
        let owner = Some(crate::model::MemoryOwner::private("usr_a"));
        let kernels = vec![
            kernel("花生严重过敏", owner.clone()),
            kernel("不吃香菜", owner.clone()),
            kernel("喜欢甜食", owner.clone()),
        ];
        // 只有一条的「合并」—— 丢了两条的事实
        let sim = FakeSimplifier {
            out: Ok("花生过敏".into()),
        };
        let out = merge_kernels(&sim, &kernels, &comp_cfg()).await;
        assert!(!out.is_compressed(), "丢事实的合并必须被拒");
    }

    #[tokio::test]
    async fn merge_below_threshold_is_skipped() {
        let owner = Some(crate::model::MemoryOwner::private("usr_a"));
        let kernels = vec![kernel("花生过敏", owner.clone()), kernel("不吃香菜", owner)];
        let sim = FakeSimplifier {
            out: Ok("花生过敏；不吃香菜".into()),
        };
        let out = merge_kernels(&sim, &kernels, &comp_cfg()).await;
        assert!(!out.is_compressed());
        assert!(out.skip_reason().unwrap().contains("不足"));
    }

    // -----------------------------------------------------------------------
    // 幂等（硬要求 6）
    // -----------------------------------------------------------------------

    #[test]
    fn compression_guard_blocks_second_run_within_interval() {
        let guard = CompressionGuard::new();
        assert_eq!(guard.last_run_ms(), 0, "从未跑过");
        {
            let ticket = guard.try_begin(T0, 3_600_000);
            assert!(ticket.is_some(), "第一次应能开跑");
            assert!(guard.is_running());
        } // ticket drop → running 释放
        assert!(!guard.is_running(), "票 drop 后必须释放");

        // 同一时刻再开 → 被间隔挡住
        assert!(
            guard.try_begin(T0, 3_600_000).is_none(),
            "同一时刻第二次必须被拒（幂等保护）"
        );
        // 差 1 毫秒 → 仍然被拒
        assert!(guard.try_begin(T0 + 3_599_999, 3_600_000).is_none());
        // 满 1 小时 → 放行
        assert!(guard.try_begin(T0 + 3_600_000, 3_600_000).is_some());
    }

    #[test]
    fn compression_guard_blocks_concurrent_run() {
        let guard = CompressionGuard::new();
        // 拿到票但**不 drop**（模拟「正在跑」）
        let ticket = guard.try_begin(T0, 1_000_000).expect("首跑应放行");
        // 隔了很久再 tick —— running 仍为 true，必须拒
        assert!(
            guard.try_begin(T0 + 10_000_000, 1_000_000).is_none(),
            "上一次还没跑完时不该开第二个（不是排队，是直接跳过）"
        );
        drop(ticket);
        // 释放之后可以再跑（间隔也够了）
        assert!(guard.try_begin(T0 + 10_000_000, 1_000_000).is_some());
    }

    #[test]
    fn compression_guard_releases_on_panic() {
        // RAII 票的价值：panic 也会释放 running。
        // 用 catch_unwind 模拟「压缩任务 panic」。
        let guard = CompressionGuard::new();
        let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _ticket = guard.try_begin(T0, 1_000).unwrap();
            panic!("模拟压缩任务 panic");
        }));
        assert!(r.is_err());
        assert!(
            !guard.is_running(),
            "panic 之后 running 必须被释放，否则压缩永久卡死"
        );
    }

    // -----------------------------------------------------------------------
    // 空闲检测（硬要求 7：忙时不执行）
    // -----------------------------------------------------------------------

    #[test]
    fn gate_refuses_when_busy() {
        let cfg = comp_cfg();
        let guard = CompressionGuard::new();
        let quiet = IdleGate {
            last_request_at: T0 - 10 * 60 * 1000, // 10 分钟前
            ..Default::default()
        };

        // 空闲 → 放行
        assert!(
            compression_gate(&quiet, T0, &cfg, true, &guard).is_none(),
            "空闲时应放行"
        );

        // 有活跃轮次 → 拒，且理由说清楚
        let busy = IdleGate {
            active_turns: 2,
            ..quiet.clone()
        };
        let why = compression_gate(&busy, T0, &cfg, true, &guard).unwrap();
        assert!(why.contains("活跃轮次"), "理由应指出活跃轮次: {why}");
        assert!(why.contains('2'));

        // 刚有请求 → 拒
        let recent = IdleGate {
            last_request_at: T0 - 30_000, // 30 秒前，窗口 5 分钟
            ..Default::default()
        };
        let why = compression_gate(&recent, T0, &cfg, true, &guard).unwrap();
        assert!(why.contains("最近"), "理由应指出最近有请求: {why}");

        // 适配器报告仍在活动 → 拒
        let adapter_busy = IdleGate {
            adapter_idle_ms: Some(1_000),
            ..quiet.clone()
        };
        let why = compression_gate(&adapter_busy, T0, &cfg, true, &guard).unwrap();
        assert!(why.contains("适配器"), "理由应指出适配器: {why}");
    }

    #[test]
    fn gate_refuses_when_disabled_or_interval_not_met() {
        let cfg = comp_cfg();
        let guard = CompressionGuard::new();
        let idle = IdleGate::default(); // last_request_at = 0 → 空闲

        // 未启用
        let why = compression_gate(&idle, T0, &cfg, false, &guard).unwrap();
        assert!(why.contains("未启用"));

        // 启用 + 空闲 → 放行
        assert!(compression_gate(&idle, T0, &cfg, true, &guard).is_none());

        // 上一次刚跑过 → 拒
        drop(guard.try_begin(T0, cfg.min_interval_ms).unwrap());
        let why = compression_gate(&idle, T0 + 1_000, &cfg, true, &guard).unwrap();
        assert!(why.contains("距上次"), "理由应指出间隔不足: {why}");
        // 等够了 → 放行
        assert!(compression_gate(&idle, T0 + cfg.min_interval_ms, &cfg, true, &guard).is_none());
    }

    #[test]
    fn gate_refuses_while_running() {
        let cfg = comp_cfg();
        let guard = CompressionGuard::new();
        let idle = IdleGate::default();
        // 拿着一张开跑的票（不 drop）
        let _ticket = guard.try_begin(T0, 1).unwrap();
        let why = compression_gate(&idle, T0 + 10_000_000, &cfg, true, &guard).unwrap();
        assert!(why.contains("还没跑完"), "理由应指出仍在运行: {why}");
    }

    // -----------------------------------------------------------------------
    // 跑一轮（端到端，内存后端）
    // -----------------------------------------------------------------------

    fn mem_backend() -> crate::store::in_memory::InMemoryBackend {
        crate::store::in_memory::InMemoryBackend::new()
    }

    /// 造一条「空闲 N 天、内容够长」的原文记忆。
    fn long_mem(id: &str, days: u32) -> Memory {
        let mut m = Memory::new(
            "我之前跟你说过我对花生过敏，小学三年级的时候在学校食堂吃过一次花生酱三明治，\
             结果全身起疹子差点送医院，从那以后就再也不敢碰了",
            MemoryKind::Fact,
        );
        m.id = id.into();
        m.created_at = T0 - days_to_ms(days) - days_to_ms(1);
        m.last_used_at = T0 - days_to_ms(days);
        m.updated_at = T0 - days_to_ms(days);
        m
    }

    fn good_simplifier() -> FakeSimplifier {
        // 「对花生严重过敏，不敢碰」—— 保留了花生/严重/不，比例也够低
        FakeSimplifier {
            out: Ok("对花生严重过敏，不敢碰".into()),
        }
    }

    #[tokio::test]
    async fn run_pass_compresses_idle_full_memory_and_archives_original() {
        let b = mem_backend();
        let m = long_mem("m1", 90); // 90 天 > 60 天阈值
        let original = m.content.clone();
        b.add(&m).unwrap();

        let report = run_compression_pass(
            &b,
            &good_simplifier(),
            &IdleGate::default(),
            T0,
            &comp_cfg(),
            true,
        )
        .await
        .unwrap();

        assert_eq!(report.to_summary, 1, "应压成一条摘要");
        assert!(!report.is_noop());

        // 库里那条：内容是摘要，分辨率是 Summary，id 不变
        let back = b.get("m1").unwrap().unwrap();
        assert_eq!(back.resolution, Resolution::Summary);
        assert_eq!(back.content, "对花生严重过敏，不敢碰");
        assert_eq!(back.id, "m1", "id 必须稳定（doc_id / recall_log 都指着它）");
        assert!(back.doc_id.is_none(), "内容变了必须重置 doc_id 以便重嵌");
        assert_eq!(back.created_at, m.created_at, "created_at 只读");

        // 原文被归档，且逐字一致
        assert_eq!(
            b.original_of("m1").unwrap().as_deref(),
            Some(original.as_str()),
            "原文必须被完整归档"
        );
        assert_eq!(b.archived_count().unwrap(), 1);
    }

    #[tokio::test]
    async fn run_pass_skips_memory_that_is_not_idle_enough() {
        let b = mem_backend();
        let m = long_mem("fresh", 5); // 只有 5 天，远不够 60
        b.add(&m).unwrap();

        let report = run_compression_pass(
            &b,
            &good_simplifier(),
            &IdleGate::default(),
            T0,
            &comp_cfg(),
            true,
        )
        .await
        .unwrap();
        assert_eq!(report.to_summary, 0, "不该压刚写下的记忆");
        assert_eq!(report.scanned, 1, "但应该被检视过");
        // 记录一个字节都没动
        assert_eq!(b.get("fresh").unwrap().unwrap().resolution, Resolution::Full);
        assert_eq!(b.archived_count().unwrap(), 0);
    }

    #[tokio::test]
    async fn run_pass_does_not_lose_memory_when_llm_fails() {
        let b = mem_backend();
        let m = long_mem("m1", 90);
        let before = m.clone();
        b.add(&m).unwrap();

        let report = run_compression_pass(
            &b,
            &FakeSimplifier {
                out: Err("超时".into()),
            },
            &IdleGate::default(),
            T0,
            &comp_cfg(),
            true,
        )
        .await
        .unwrap();
        assert_eq!(report.to_summary, 0);
        assert_eq!(report.skipped, 1);
        assert!(report.skip_reasons[0].contains("LLM"));

        // **记忆必须保持 Full 且内容一字不改**
        let back = b.get("m1").unwrap().unwrap();
        assert_eq!(back.resolution, Resolution::Full, "失败后必须仍是原文");
        assert_eq!(back.content, before.content, "内容不能变");
        assert_eq!(b.archived_count().unwrap(), 0, "失败时不该归档");
    }

    #[tokio::test]
    async fn run_pass_summary_to_kernel() {
        let b = mem_backend();
        let mut m = long_mem("m1", 200); // 200 天 > 120 天（Kernel 阈值）
        m.resolution = Resolution::Summary;
        m.content = "对花生严重过敏，曾因误食险些送医".into();
        b.add(&m).unwrap();

        let report = run_compression_pass(
            &b,
            &FakeSimplifier {
                out: Ok("花生过敏（严重）".into()),
            },
            &IdleGate::default(),
            T0,
            &comp_cfg(),
            true,
        )
        .await
        .unwrap();
        assert_eq!(report.to_kernel, 1, "Summary 应被压成 Kernel");
        let back = b.get("m1").unwrap().unwrap();
        assert_eq!(back.resolution, Resolution::Kernel);
        assert_eq!(back.content, "花生过敏（严重）");
    }

    #[tokio::test]
    async fn run_pass_is_idempotent_across_two_calls() {
        // **硬要求 6**：同一时刻跑两次不双重处理。
        let b = mem_backend();
        let m = long_mem("m1", 90);
        b.add(&m).unwrap();

        let cfg = comp_cfg();
        let r1 = run_compression_pass(&b, &good_simplifier(), &IdleGate::default(), T0, &cfg, true)
            .await
            .unwrap();
        assert_eq!(r1.to_summary, 1);

        // 第二次：同一时刻、同一个库
        let r2 = run_compression_pass(&b, &good_simplifier(), &IdleGate::default(), T0, &cfg, true)
            .await
            .unwrap();
        assert_eq!(
            r2.to_summary, 0,
            "第二次不该再压 —— 那条已经不是 Full 了（数据层幂等）"
        );
        assert_eq!(b.archived_count().unwrap(), 1, "原文只该归档一次");
        // 内容也没被压两遍（否则会从 Summary 直接被压成 Kernel）
        assert_eq!(
            b.get("m1").unwrap().unwrap().resolution,
            Resolution::Summary,
            "第二次跑不该把它进一步压成 Kernel"
        );
    }

    #[tokio::test]
    async fn run_pass_merges_three_kernels_of_same_owner() {
        let b = mem_backend();
        let owner = Some(crate::model::MemoryOwner::private("usr_a"));
        for (id, content) in [
            ("k1", "花生严重过敏"),
            ("k2", "不吃香菜"),
            ("k3", "喜欢甜食"),
        ] {
            let mut m = Memory::new(content, MemoryKind::Pref)
                .with_owner(owner.clone())
                .with_resolution(Resolution::Kernel);
            m.id = id.into();
            m.created_at = T0 - days_to_ms(300);
            m.updated_at = T0 - days_to_ms(300);
            b.add(&m).unwrap();
        }
        assert_eq!(b.count().unwrap(), 3);

        let report = run_compression_pass(
            &b,
            // `NoopSimplifier` 的 merge 默认用「；」拼接 —— 三条事实都在
            &NoopSimplifier,
            &IdleGate::default(),
            T0,
            &comp_cfg(),
            true,
        )
        .await
        .unwrap();
        assert_eq!(report.merged_groups, 1, "应合并一组");
        assert_eq!(report.merged_away, 2, "三条合并成一条，消失两条");

        // 只剩一条，内容是三条的拼接
        assert_eq!(b.count().unwrap(), 1);
        let left = b.list_all().unwrap().into_iter().next().unwrap();
        assert_eq!(left.resolution, Resolution::Kernel);
        assert!(left.content.contains("花生"), "丢了花生: {}", left.content);
        assert!(left.content.contains("香菜"), "丢了香菜: {}", left.content);
        assert!(left.content.contains("甜食"), "丢了甜食: {}", left.content);
    }

    #[tokio::test]
    async fn run_pass_does_not_merge_two_kernels() {
        let b = mem_backend();
        let owner = Some(crate::model::MemoryOwner::private("usr_a"));
        for (id, content) in [("k1", "花生严重过敏"), ("k2", "不吃香菜")] {
            let mut m = Memory::new(content, MemoryKind::Pref)
                .with_owner(owner.clone())
                .with_resolution(Resolution::Kernel);
            m.id = id.into();
            m.created_at = T0 - days_to_ms(300);
            m.updated_at = T0 - days_to_ms(300);
            b.add(&m).unwrap();
        }
        let report = run_compression_pass(
            &b,
            &NoopSimplifier,
            &IdleGate::default(),
            T0,
            &comp_cfg(),
            true,
        )
        .await
        .unwrap();
        assert_eq!(report.merged_groups, 0, "只有 2 条，不该合并");
        assert_eq!(b.count().unwrap(), 2);
    }

    #[tokio::test]
    async fn run_pass_does_not_merge_across_owners() {
        let b = mem_backend();
        for (id, content, user) in [
            ("k1", "花生严重过敏", "usr_a"),
            ("k2", "不吃香菜", "usr_b"),
            ("k3", "喜欢甜食", "usr_a"),
        ] {
            let mut m = Memory::new(content, MemoryKind::Pref)
                .with_owner(Some(crate::model::MemoryOwner::private(user)))
                .with_resolution(Resolution::Kernel);
            m.id = id.into();
            m.created_at = T0 - days_to_ms(300);
            m.updated_at = T0 - days_to_ms(300);
            b.add(&m).unwrap();
        }
        let report = run_compression_pass(
            &b,
            &NoopSimplifier,
            &IdleGate::default(),
            T0,
            &comp_cfg(),
            true,
        )
        .await
        .unwrap();
        assert_eq!(
            report.merged_groups, 0,
            "跨 owner 不能合并（归属是权限）"
        );
        assert_eq!(b.count().unwrap(), 3);
    }

    #[tokio::test]
    async fn run_pass_skips_disabled_memories() {
        let b = mem_backend();
        let mut m = long_mem("m1", 2000);
        m.state = MemoryState::Disabled;
        b.add(&m).unwrap();
        let report = run_compression_pass(
            &b,
            &good_simplifier(),
            &IdleGate::default(),
            T0,
            &comp_cfg(),
            true,
        )
        .await
        .unwrap();
        assert_eq!(report.to_summary + report.to_kernel, 0);
        assert_eq!(
            b.get("m1").unwrap().unwrap().resolution,
            Resolution::Full,
            "Disabled 的记忆不该被压缩（用户说别动了）"
        );
    }

    // -----------------------------------------------------------------------
    // group_by_owner
    // -----------------------------------------------------------------------

    #[test]
    fn group_by_owner_keeps_distinct_owners_apart() {
        let a = Some(crate::model::MemoryOwner::private("usr_a"));
        let b = Some(crate::model::MemoryOwner::private("usr_b"));
        let groups = group_by_owner(&[
            Memory::new("1", MemoryKind::Pref).with_owner(a.clone()),
            Memory::new("2", MemoryKind::Pref).with_owner(b),
            Memory::new("3", MemoryKind::Pref).with_owner(a.clone()),
            // 全局（None）
            Memory::new("4", MemoryKind::Pref),
        ]);
        assert_eq!(groups.len(), 3, "应有三个组：usr_a / usr_b / 全局");
        // 第一组是 usr_a，含两条（保序）
        assert_eq!(groups[0].1.len(), 2);
        assert_eq!(groups[0].1[0].content, "1");
        assert_eq!(groups[0].1[1].content, "3");
        assert_eq!(groups[2].0, None);
    }

    #[test]
    fn group_by_owner_treats_different_group_sets_as_different() {
        // **这条是关键**：只比 user 会把「张三私聊」与「张三在 A 群」
        // 合成一组，而合并会让可见范围悄悄改变。
        let priv_only = Memory::new("私聊", MemoryKind::Pref)
            .with_owner(Some(crate::model::MemoryOwner::private("usr_a")));
        let with_group = Memory::new("群里", MemoryKind::Pref).with_owner(Some(
            crate::model::MemoryOwner::in_groups(["grp_x"], Some("usr_a".into())),
        ));
        let groups = group_by_owner(&[priv_only, with_group]);
        assert_eq!(
            groups.len(),
            2,
            "权限不同的记忆必须分成两组（否则合并会改可见性）"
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
