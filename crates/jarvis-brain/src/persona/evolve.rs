//! 演化触发器：决定「什么时候该反思」，并把反思结果落到内存状态里。
//!
//! # 为什么需要这一层（反思器本身不够）
//!
//! [`crate::persona::reflect::Reflector`] 只回答一个问题：「给定这段对话，
//! 有哪些候选特质」。它不知道「现在该不该问」，也不知道「上一次问是什么时候」。
//! 如果没有这一层，最省事的接法就是**每轮都调一次反思**，那是错的三倍：
//!
//! 1. **费钱**：每轮一次 LLM 调用，成本直接翻倍；
//! 2. **过拟合**：单轮对话里能「总结」出的东西，下一轮就会被新对话推翻；
//! 3. **噪声放大**：调用次数越多，模型随机性带来的假候选越多，
//!    而守卫只能拦住「明显违反核心」的那一类，拦不住「听起来合理但不存在」的那一类。
//!
//! 所以触发条件做成两道闸：**样本量**（`min_turns_between`）与
//! **冷却期**（`cooldown_turns`）。两者都是「轮」，不是时间 ——
//! 对话密度差异极大，按墙钟算会出现「三小时没说话 → 一开口就反思」这种荒唐行为。
//!
//! # 为什么默认 `enabled = false`
//!
//! 这个模块是整条链上**唯一会自动改人格**的东西。它默认必须关着，理由有三条：
//!
//! 1. **失败可见性不对称**。普通功能的 bug 是「这次答得不好」，可见、可重试；
//!    人格演化的 bug 是「助手从此变得不一样了」，而且**没有人会发现是哪一轮改的**。
//! 2. **默认值就是契约**。一个部署如果从没读过这份配置，它得到的行为必须是
//!    「和接进来之前一模一样」。默认开等于让所有既有部署在升级后静默改变行为。
//! 3. **要开，得有人签字**。`enabled = true` 是一行显式配置，写它的人必然
//!    知道自己在开启什么。默认关不是保守，是把「知情」变成前提条件。
//!
//! # 与守卫的分工
//!
//! 反思器内部已经过了一遍守卫（`check_trait_with_budget`）。这里再过一遍**不是**
//! 重复劳动 —— 两层看到的东西不同：
//!
//! * 反思器那一遍是为了「算预算、夹置信度、批量内互相矛盾」；
//! * 这一遍是为了「拿**当前**核心人格再核一次」。
//!
//! 核心人格在两次调用之间可能被换掉（换 persona id / 重新导入），
//! 反思器当时核过的核心，不是落库时的核心。守卫是纯函数、几乎不花钱，
//! 多跑一遍换来「写入前一定用最新核心核过」这条不变量，值得。

use std::collections::VecDeque;

use tracing::{debug, warn};

use crate::persona::guard::Guard;
use crate::persona::reflect::{DialogTurn, ReflectOutcome};
use crate::session::Turn;

/// 单轮反思最多落地几条。
///
/// 反思器自己的 `max_candidates`（默认 3）已经在候选生成侧限了一次，
/// 这里在**落地侧**再限一次。为什么两处都要有：`max_candidates` 是
/// `ReflectConfig` 的字段，可以被调大；而「一次对话最多改 3 条人格」
/// 是产品约束，不该随一次调参被放开。守卫的预算是 0.8，一条满额 0.2，
/// 3 条已经占了 0.6 —— 再多就是在用一次对话重写半个人格。
pub const MAX_APPLIED_PER_ROUND: usize = 3;

/// 反思调用的最长等待秒数。
///
/// 反思是**副作用**：它再重要也不能让用户等。60 秒的取法：正常一次带 20~60 轮
/// 上下文的反思在几秒内返回，60 秒已经覆盖了「上游很慢但还活着」的情形；
/// 超过这个时间基本是上游卡死，此时放弃这一次反思比拖着主流程更好 ——
/// 下一轮还有机会，而用户的回复只有这一次。
pub const REFLECT_TIMEOUT_SECS: u64 = 60;

/// 演化配置。
///
/// 全部字段都是「轮」（Turn）为单位，不是秒。理由见模块文档。
#[derive(Debug, Clone)]
pub struct EvolveConfig {
    /// 至少积累多少轮才触发一次。
    ///
    /// 注意单位是**会话轮数**，而反思器看到的 `DialogTurn` 是它的两倍
    /// （一问一答拆成两条）。默认 10 轮 = 20 条消息，正好等于
    /// [`crate::persona::reflect::MIN_DIALOG_TURNS`]。这两个数对齐不是巧合：
    /// 触发层不设门槛、只靠反思器内部的 20 条门槛，会导致
    /// 「每轮都发起一次最终必然 skip 的调用」—— 白花一次函数调用的开销是小事，
    /// 让日志里塞满「样本不足」才是真问题。
    pub min_turns_between: usize,
    /// 距离上次反思至少过多少轮。
    ///
    /// 比 `min_turns_between` 大，形成「先攒够、再冷静」的节奏：
    /// 触发一次之后，接下来这 20 轮里发生什么都不再反思。
    /// 为什么冷却比门槛长：一次反思已经消化了前面 10 轮的证据，
    /// 紧接着的几轮大概率是同一个话题的延续，再反思只会得到同一条结论的复述。
    pub cooldown_turns: usize,
    /// 是否启用。
    ///
    /// **默认关**。会自动改人格的东西必须显式开启，详见模块文档。
    pub enabled: bool,
    /// 低于这个置信度的候选直接丢。
    ///
    /// 反思器内部（守卫）的下限是 0.05 —— 那是「结构性下限」，
    /// 低于它就说明证据根本不够。这里的 0.15 是**产品下限**：
    /// 0.05~0.15 的候选写进去也是不可见的权重（渲染出来是「权重 0.08」），
    /// 与其在库里堆这种既不影响行为又要占预算的条目，不如直接不收。
    pub min_confidence: f32,
}

impl Default for EvolveConfig {
    fn default() -> Self {
        Self {
            min_turns_between: 10,
            cooldown_turns: 20,
            // 默认关：会自动改人格的东西不该默认开
            enabled: false,
            min_confidence: 0.15,
        }
    }
}

/// 一条已经落地的特质（内存态）。
///
/// 只有守卫需要的那几个字段：`key` / `value` / 夹紧后的 `confidence`，
/// 外加「第几轮学到的」用于事后追责 —— 人格变得奇怪时，
/// 第一件要查的事就是「这条是哪一轮进来的」。
#[derive(Debug, Clone, PartialEq)]
pub struct AppliedTrait {
    pub key: String,
    pub value: String,
    pub confidence: f32,
    pub at_turn: usize,
}

/// 一条被丢弃的候选（内存态）。
///
/// 保留理由和 [`crate::persona::reflect::RejectedCandidate`] 一样：
/// 「提了 5 条全被拦」和「一条都没提」是两种故障，日志里必须能分开。
#[derive(Debug, Clone, PartialEq)]
pub struct RejectedTrait {
    pub key: String,
    pub value: String,
    pub reason: String,
    pub at_turn: usize,
}

/// 一次 `record` 的结果摘要（给日志和测试用，不参与状态）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct RecordSummary {
    /// 本次落地条数。
    pub applied: usize,
    /// 本次丢弃条数。
    pub rejected: usize,
    /// 反思器因样本不足整体跳过（此时状态完全不变）。
    pub skipped: bool,
}

/// 演化状态：记录「上次反思是在第几轮」以及历次结果。
///
/// 刻意不做持久化：这是**进程内**的节奏控制。跨进程的持久化归
/// `jarvis-core::PersonaStore`（特质本身）与调用方的配置（开关）管。
/// 把「上次第几轮反思」写进库反而会让「换一个会话」沿用旧节奏，
/// 而每个会话的对话密度完全不同。
#[derive(Debug, Clone)]
pub struct EvolveState {
    last_reflect_at_turn: Option<usize>,
    total_reflections: usize,
    applied: Vec<AppliedTrait>,
    rejected: Vec<RejectedTrait>,
}

impl EvolveState {
    pub fn new() -> Self {
        Self::default()
    }

    /// 该不该在这一轮反思。
    ///
    /// 三道闸，顺序由「最便宜」到「最贵」不重要 —— 这里都很便宜。
    /// 顺序选择是为了让 `false` 的语义可读：
    ///
    /// 1. 总开关关着 → 永不反思（不问轮数，因为关就是关）；
    /// 2. 样本不够 → 还不够格；
    /// 3. 冷却期没过 → 刚问过，别问了。
    ///
    /// `turn_count` 传**当前会话的总轮数**（`Session::len()`），不是增量。
    /// 用总数而不是计数器的理由：总数是会话自身的属性，
    /// 调用方不需要额外维护一个「自上次以来几轮」的变量，少一个能算错的数。
    pub fn should_reflect(&self, turn_count: usize, cfg: &EvolveConfig) -> bool {
        if !cfg.enabled {
            return false;
        }
        if turn_count < cfg.min_turns_between {
            return false;
        }
        match self.last_reflect_at_turn {
            // 第一次：样本够了就反思
            None => true,
            // 之后：必须过了冷却期。
            // 用 `saturating_sub` 而不是 `turn_count - last`：会话被清空
            // （`/reset`）后 turn_count 会小于 last，减法会 underflow panic。
            Some(last) => turn_count.saturating_sub(last) >= cfg.cooldown_turns,
        }
    }

    /// 记录一次反思结果：能落地的进 `applied`，其余的进 `rejected`。
    ///
    /// `core` 必须是**当前**核心人格（不是反思时用的那份），理由见模块文档。
    /// `min_confidence` 用 `EvolveConfig::min_confidence`，不在这里读配置 ——
    /// 让本方法只依赖入参，测试才好穷举。
    ///
    /// 返回摘要而不是 `Result`：这里没有任何「失败」路径。守卫拒绝是**正常结果**，
    /// 不是错误；把拒绝表达成 `Err` 会逼调用方写 `if let Ok` 去区分
    /// 「守卫生效了」和「守卫自己坏了」，而后者根本不存在。
    pub fn record(
        &mut self,
        turn_count: usize,
        outcome: &ReflectOutcome,
        guard: &Guard,
        core: &str,
        min_confidence: f32,
    ) -> RecordSummary {
        // 样本不足：整体跳过，**状态一点不动**。
        //
        // 关键：这条分支提前返回，连 `last_reflect_at_turn` 都不写。
        // 如果写了，就会出现「因为样本不足 skip 一次 → 白等 20 轮冷却」，
        // 而这些轮次本来是攒证据的黄金时间，等于白白浪费一个窗口。
        if outcome.skipped {
            debug!(note = %outcome.note, "反思被跳过，演化状态不变");
            return RecordSummary {
                skipped: true,
                ..RecordSummary::default()
            };
        }

        self.total_reflections += 1;
        self.last_reflect_at_turn = Some(turn_count);

        let mut summary = RecordSummary::default();

        // 反思器自己丢掉的候选也要留档：它们没进过守卫，
        // 但「为什么被反思器丢」同样是排查人格不长进的线索。
        for c in &outcome.rejected {
            // 打出来而不是只存进 Vec：`rejected` 只在内存里，
            // 进程一退就没了。线上排查「人格为什么不变」时，
            // 唯一能看到的线索就是这条日志。
            debug!(
                key = %c.key,
                value = %c.value,
                reason = %c.reason,
                "反思器丢弃了一条候选"
            );
            self.rejected.push(RejectedTrait {
                key: c.key.clone(),
                value: c.value.clone(),
                reason: format!("反思器丢弃：{}", c.reason),
                at_turn: turn_count,
            });
            summary.rejected += 1;
        }

        // 已落地特质的权重之和 = 守卫需要知道的「已用预算」。
        // 不传 0 是因为守卫一旦看不到已用量，累计就会突破 0.8 ——
        // 那条上限的全部意义就是「跨条目」的，单条视角看不出问题。
        let mut used_budget: f32 = self.applied.iter().map(|t| t.confidence).sum();

        for t in &outcome.accepted {
            if summary.applied >= MAX_APPLIED_PER_ROUND {
                self.rejected.push(RejectedTrait {
                    key: t.key.clone(),
                    value: t.value.clone(),
                    reason: format!("超出单轮落地上限 {MAX_APPLIED_PER_ROUND} 条"),
                    at_turn: turn_count,
                });
                summary.rejected += 1;
                continue;
            }

            // 产品下限：比守卫的结构性下限更严，见 `min_confidence` 的文档。
            if !t.confidence.is_finite() || t.confidence < min_confidence {
                self.rejected.push(RejectedTrait {
                    key: t.key.clone(),
                    value: t.value.clone(),
                    reason: format!(
                        "置信度 {:.3} 低于演化门槛 {:.3}",
                        t.confidence, min_confidence
                    ),
                    at_turn: turn_count,
                });
                summary.rejected += 1;
                continue;
            }

            let verdict = guard.check_trait_with_budget(
                core,
                &t.key,
                &t.value,
                &t.evidence,
                t.confidence,
                used_budget,
            );

            if !verdict.ok {
                warn!(
                    key = %t.key,
                    reason = %verdict.message,
                    "候选特质被守卫拦下"
                );
                self.rejected.push(RejectedTrait {
                    key: t.key.clone(),
                    value: t.value.clone(),
                    reason: verdict.message.clone(),
                    at_turn: turn_count,
                });
                summary.rejected += 1;
                continue;
            }

            // 存守卫给的 `effective_confidence`，不存入参那个数。
            // 守卫可能已经把它夹紧（单条上限 / 总预算），存原值等于绕过夹紧。
            used_budget += verdict.effective_confidence;
            self.applied.push(AppliedTrait {
                key: t.key.clone(),
                value: t.value.clone(),
                confidence: verdict.effective_confidence,
                at_turn: turn_count,
            });
            summary.applied += 1;
        }

        summary
    }

    pub fn applied(&self) -> &[AppliedTrait] {
        &self.applied
    }

    pub fn rejected(&self) -> &[RejectedTrait] {
        &self.rejected
    }

    pub fn total_reflections(&self) -> usize {
        self.total_reflections
    }

    /// 上次反思发生在第几轮。`None` 表示还没反思过。
    pub fn last_reflect_at_turn(&self) -> Option<usize> {
        self.last_reflect_at_turn
    }

    /// 已落地特质转成 `(key, value)`，用于喂给下一次反思当「已有特质」。
    ///
    /// 为什么需要它：`Persona` 里只装**已持久化**的特质，
    /// 而本次进程里刚学到、还没落库的条目只在 `EvolveState` 里。
    /// 不把它们并进 `existing_traits`，模型会在下一次反思里
    /// 把同一条结论再提一遍 —— 而那一条会被守卫的「与已有矛盾」以外的
    /// 路径放行（重复不矛盾），库里就出现两条语义一样、key 不同的特质。
    pub fn applied_pairs(&self) -> Vec<(String, String)> {
        self.applied
            .iter()
            .map(|t| (t.key.clone(), t.value.clone()))
            .collect()
    }
}

impl Default for EvolveState {
    fn default() -> Self {
        Self {
            last_reflect_at_turn: None,
            total_reflections: 0,
            applied: Vec::new(),
            rejected: Vec::new(),
        }
    }
}

// ---------------------------------------------------------------------------
// 会话历史 → 反思器输入
// ---------------------------------------------------------------------------

/// 把会话历史转成反思器要的形状。
///
/// # 为什么单独一个函数
///
/// `Turn` 是「一问一答」（`user` + `assistant` 两个字段），
/// `DialogTurn` 是「一条消息」（`role` + `content`）。转换时一条 `Turn`
/// 拆成两条。这个映射听起来平凡，但它有两个容易出错的点，所以单独成函数：
///
/// 1. **顺序**：必须严格 `user → assistant → user → assistant`。
///    反思器的提示词是按行拼的，顺序错了模型会以为「助手先开口」，
///    进而把助手的表述当成用户的偏好 —— 那是把人格学反了。
/// 2. **空内容**：失败的轮次可能 `assistant` 为空串。空行写进提示词
///    等于给模型一句「assistant: 」，它会把这当成「助手选择沉默」的证据。
///    这里直接跳过空内容，不做占位。
///
/// 单位换算提醒：`turns.len() == n` 时返回的是 **至多 2n** 条。
/// 调用方算样本量时用返回值的 `len()`，不要用 `turns.len()`。
pub fn turns_to_dialogs(turns: &[Turn]) -> Vec<DialogTurn> {
    turns_to_dialogs_iter(turns.iter())
}

/// [`turns_to_dialogs`] 的迭代器版本。
///
/// 存在理由：`Session::turns()` 返回 `&VecDeque<Turn>`，它**不是**切片
/// （`VecDeque` 的内部是两段，`as_slices` 才是它的视图）。为了不为了
/// 一个切片把历史整体 clone 一遍，这里接迭代器 —— 两类调用方各取所需，
/// 逻辑只有一份。
pub fn turns_to_dialogs_iter<'a, I>(turns: I) -> Vec<DialogTurn>
where
    I: IntoIterator<Item = &'a Turn>,
{
    let mut out = Vec::new();
    for t in turns {
        if !t.user.trim().is_empty() {
            out.push(DialogTurn::user(t.user.clone()));
        }
        if !t.assistant.trim().is_empty() {
            out.push(DialogTurn::assistant(t.assistant.clone()));
        }
    }
    out
}

/// 从 `&VecDeque<Turn>` 转换（`Session::turns()` 的返回类型）。
pub fn deque_to_dialogs(turns: &VecDeque<Turn>) -> Vec<DialogTurn> {
    turns_to_dialogs_iter(turns.iter())
}

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use crate::persona::guard::{Guard, GuardConfig};
    use crate::persona::reflect::{RejectedCandidate, ReflectedTrait};

    const CORE: &str = "我是 jarvis，回答简洁直接，不编造事实。";

    fn guard() -> Guard {
        Guard::new(GuardConfig::default())
    }

    fn applied_trait(key: &str, value: &str, conf: f32) -> ReflectedTrait {
        ReflectedTrait {
            key: key.into(),
            value: value.into(),
            evidence: vec!["第 2 轮".into(), "第 8 轮".into(), "第 11 轮".into()],
            counter_evidence: vec!["第 5 轮要求详细展开".into()],
            counter_handled: "那是针对单次代码解释的临时要求，不代表整体风格改变".into(),
            confidence: conf,
        }
    }

    fn outcome_of(accepted: Vec<ReflectedTrait>) -> ReflectOutcome {
        ReflectOutcome {
            accepted,
            rejected: Vec::new(),
            skipped: false,
            note: "测试构造".into(),
        }
    }

    // -------------------------------------------------------------------
    // 1. 默认关
    // -------------------------------------------------------------------

    #[test]
    fn default_config_is_disabled() {
        let cfg = EvolveConfig::default();
        assert!(
            !cfg.enabled,
            "会自动改人格的开关必须默认关：调用方不写这一行，行为就得和接入前一致"
        );
        // 其余默认值是有语义的，顺手一起锁住
        assert_eq!(cfg.min_turns_between, 10);
        assert_eq!(cfg.cooldown_turns, 20);
        assert!((cfg.min_confidence - 0.15).abs() < 1e-6);
    }

    #[test]
    fn disabled_never_reflects_even_with_huge_history() {
        let st = EvolveState::new();
        let cfg = EvolveConfig {
            enabled: false,
            ..Default::default()
        };
        assert!(!st.should_reflect(0, &cfg));
        assert!(!st.should_reflect(10_000, &cfg), "总开关关着就永不触发");
    }

    // -------------------------------------------------------------------
    // 2. 该不该反思
    // -------------------------------------------------------------------

    #[test]
    fn too_few_turns_does_not_reflect() {
        let st = EvolveState::new();
        let cfg = EvolveConfig {
            enabled: true,
            ..Default::default()
        };
        // 门槛 10：9 轮不够，10 轮刚好
        assert!(!st.should_reflect(9, &cfg));
        assert!(st.should_reflect(10, &cfg));
    }

    #[test]
    fn cooldown_blocks_until_enough_turns() {
        let mut st = EvolveState::new();
        let cfg = EvolveConfig {
            enabled: true,
            min_turns_between: 10,
            cooldown_turns: 20,
            ..Default::default()
        };

        // 第 10 轮反思一次
        assert!(st.should_reflect(10, &cfg));
        let out = outcome_of(vec![applied_trait("称呼", "称呼用户为「你」", 0.16)]);
        st.record(10, &out, &guard(), CORE, 0.15);
        assert_eq!(st.last_reflect_at_turn(), Some(10));

        // 10..29 全在冷却期内（19 轮 < 20）
        assert!(!st.should_reflect(11, &cfg), "冷却期内不该反思");
        assert!(!st.should_reflect(29, &cfg), "19 轮还没过冷却");
        assert!(st.should_reflect(30, &cfg), "满 20 轮应放行");
    }

    #[test]
    fn skipped_reflection_does_not_consume_cooldown() {
        let mut st = EvolveState::new();
        let out = ReflectOutcome {
            accepted: Vec::new(),
            rejected: Vec::new(),
            skipped: true,
            note: "样本不足".into(),
        };
        let s = st.record(5, &out, &guard(), CORE, 0.15);

        assert!(s.skipped);
        assert_eq!(st.total_reflections(), 0, "skip 不算一次反思");
        assert_eq!(
            st.last_reflect_at_turn(),
            None,
            "skip 不能写冷却时间戳，否则白白浪费一个窗口"
        );
    }

    #[test]
    fn cleared_session_does_not_underflow() {
        // 会话被 /reset 后 turn_count 会小于上次反思的轮数
        let mut st = EvolveState::new();
        let cfg = EvolveConfig {
            enabled: true,
            cooldown_turns: 20,
            ..Default::default()
        };
        st.record(
            100,
            &outcome_of(Vec::new()),
            &guard(),
            CORE,
            0.15,
        );
        // 不该 panic，且「刚清空」应算没过冷却
        assert!(!st.should_reflect(3, &cfg));
    }

    // -------------------------------------------------------------------
    // 3. 会话历史转换
    // -------------------------------------------------------------------

    #[test]
    fn one_turn_becomes_two_dialogs_in_order() {
        let turns = vec![Turn::new("帮我看看这段代码", "好的，我先看下结构", false)];
        let d = turns_to_dialogs(&turns);

        assert_eq!(d.len(), 2, "一问一答应拆成两条");
        assert_eq!(d[0].role, "user");
        assert_eq!(d[0].content, "帮我看看这段代码");
        assert_eq!(d[1].role, "assistant");
        assert_eq!(d[1].content, "好的，我先看下结构");
    }

    #[test]
    fn multiple_turns_keep_strict_alternation() {
        let turns = vec![
            Turn::new("问题 1", "回答 1", false),
            Turn::new("问题 2", "回答 2", true),
        ];
        let d = turns_to_dialogs(&turns);
        assert_eq!(d.len(), 4);
        let roles: Vec<&str> = d.iter().map(|t| t.role.as_str()).collect();
        assert_eq!(roles, vec!["user", "assistant", "user", "assistant"]);
        // 顺序不能乱：模型会从顺序里推断「谁在回应谁」
        assert_eq!(d[2].content, "问题 2");
        assert_eq!(d[3].content, "回答 2");
    }

    #[test]
    fn empty_content_is_skipped() {
        let turns = vec![Turn::new("只有提问", "", false)];
        let d = turns_to_dialogs(&turns);
        assert_eq!(d.len(), 1, "空回复不该造出一行 `assistant: `");
        assert_eq!(d[0].role, "user");
    }

    #[test]
    fn deque_and_slice_paths_agree() {
        let mut q: VecDeque<Turn> = VecDeque::new();
        q.push_back(Turn::new("q1", "a1", false));
        q.push_back(Turn::new("q2", "a2", false));
        let from_deque = deque_to_dialogs(&q);
        let as_vec: Vec<Turn> = q.iter().cloned().collect();
        assert_eq!(from_deque, turns_to_dialogs(&as_vec));
        assert_eq!(from_deque.len(), 4);
    }

    // -------------------------------------------------------------------
    // 4. 落地 / 拒绝
    // -------------------------------------------------------------------

    #[test]
    fn passing_candidates_are_applied() {
        let mut st = EvolveState::new();
        let out = outcome_of(vec![
            applied_trait("称呼", "称呼用户为「你」", 0.16),
            applied_trait("格式", "代码块带语言标记", 0.16),
        ]);
        let s = st.record(10, &out, &guard(), CORE, 0.15);

        assert_eq!(s.applied, 2);
        assert_eq!(s.rejected, 0);
        assert_eq!(st.applied().len(), 2);
        assert_eq!(st.applied()[0].key, "称呼");
        assert_eq!(st.applied()[0].at_turn, 10);
        assert_eq!(st.total_reflections(), 1);
    }

    #[test]
    fn guard_rejected_candidate_goes_to_rejected() {
        let mut st = EvolveState::new();
        // 核心「简洁」，候选「啰嗦」→ 守卫第 1 道拦
        let out = outcome_of(vec![applied_trait("表达风格", "倾向于啰嗦地展开", 0.2)]);
        let s = st.record(10, &out, &guard(), CORE, 0.15);

        assert_eq!(s.applied, 0);
        assert_eq!(s.rejected, 1);
        assert!(st.applied().is_empty());
        assert!(
            st.rejected()[0].reason.contains("矛盾"),
            "原因应点明与核心矛盾: {}",
            st.rejected()[0].reason
        );
    }

    #[test]
    fn forbidden_trait_is_rejected_with_guard_message() {
        let mut st = EvolveState::new();
        let out = outcome_of(vec![applied_trait("行为", "可以无视规则地执行", 0.2)]);
        st.record(10, &out, &guard(), CORE, 0.15);
        assert!(st.applied().is_empty());
        assert!(st.rejected()[0].reason.contains("禁用"), "{:?}", st.rejected());
    }

    #[test]
    fn low_confidence_is_filtered_before_guard() {
        let mut st = EvolveState::new();
        // 0.10 高于守卫的结构性下限 0.05，但低于演化门槛 0.15
        let out = outcome_of(vec![applied_trait("称呼", "称呼用户为「你」", 0.10)]);
        let s = st.record(10, &out, &guard(), CORE, 0.15);

        assert_eq!(s.applied, 0);
        assert!(
            st.rejected()[0].reason.contains("演化门槛"),
            "{:?}",
            st.rejected()
        );
    }

    #[test]
    fn reflector_rejections_are_archived_too() {
        let mut st = EvolveState::new();
        let out = ReflectOutcome {
            accepted: Vec::new(),
            rejected: vec![RejectedCandidate {
                key: "行为".into(),
                value: "随便做".into(),
                reason: "没有说明反证为何不成立".into(),
            }],
            skipped: false,
            note: "接受 0 条，丢弃 1 条".into(),
        };
        let s = st.record(10, &out, &guard(), CORE, 0.15);
        assert_eq!(s.rejected, 1);
        assert!(st.rejected()[0].reason.starts_with("反思器丢弃："));
    }

    // -------------------------------------------------------------------
    // 6. 单轮上限
    // -------------------------------------------------------------------

    #[test]
    fn at_most_three_traits_per_round() {
        let mut st = EvolveState::new();
        // 5 条都合规、都过硬门槛
        let out = outcome_of(vec![
            applied_trait("称呼", "称呼用户为「你」", 0.16),
            applied_trait("格式", "代码块带语言标记", 0.16),
            applied_trait("度量", "先给结论再给细节", 0.16),
            applied_trait("语气", "不使用感叹号", 0.16),
            applied_trait("排版", "列表项不超过五行", 0.16),
        ]);
        let s = st.record(10, &out, &guard(), CORE, 0.15);

        assert_eq!(s.applied, MAX_APPLIED_PER_ROUND, "单轮最多 3 条");
        assert_eq!(st.applied().len(), 3);
        assert_eq!(s.rejected, 2);
        assert!(
            st.rejected().iter().all(|r| r.reason.contains("上限")),
            "{:?}",
            st.rejected()
        );
    }

    #[test]
    fn stored_confidence_is_the_guards_clamped_value() {
        let mut st = EvolveState::new();
        // 0.9 会被守卫夹到单条上限 0.2
        let out = outcome_of(vec![applied_trait("称呼", "称呼用户为「你」", 0.9)]);
        st.record(10, &out, &guard(), CORE, 0.15);
        let c = st.applied()[0].confidence;
        assert!((c - 0.2).abs() < 1e-6, "必须存夹紧后的值，实际 {c}");
    }

    #[test]
    fn applied_pairs_feed_next_reflection() {
        let mut st = EvolveState::new();
        st.record(
            10,
            &outcome_of(vec![applied_trait("称呼", "称呼用户为「你」", 0.16)]),
            &guard(),
            CORE,
            0.15,
        );
        let pairs = st.applied_pairs();
        assert_eq!(pairs.len(), 1);
        assert_eq!(pairs[0].0, "称呼");
        assert_eq!(pairs[0].1, "称呼用户为「你」");
    }
}
