//! 人格守卫：演化特质的四道检测 + 置信度阶梯。
//!
//! # 为什么需要它
//!
//! 「人格演化」本质上是让 LLM 往一个长期存储里写数据。任何能写长期存储的
//! 通道都是攻击面：一次成功的注入可以让助手从此「忘记自己是谁」。
//! Python 版的教训是：只靠一句「不要修改核心人格」放在提示词里 ——
//! 提示词是可以被后写的用户输入覆盖的，而守卫是代码，代码不会因为一句话就放过。
//!
//! 所以检测放在**写入侧**而不是生成侧。生成侧（反思器）可以做各种软约束，
//! 但最终能不能落地，一律过这里。
//!
//! # 四道检测的设计取舍
//!
//! 1. **矛盾检测用词表而不是语义**。
//!    语义相似度需要向量模型，且阈值永远调不准；词表是显式的、可审计的、
//!    出错时能一眼指出「因为『简洁』对『啰嗦』所以拦了」。
//!    代价是漏掉同义改写（「简练」vs「冗长」），所以词表要成对维护。
//!
//! 2. **禁用词用「压缩后包含」而不是精确匹配**。
//!    `无视  规则`（中间多空格）、`无视\n规则` 都是同一条攻击。
//!    先去掉所有空白再比较，成本几乎为零，堵掉一类绕过。
//!    代价是误杀：`"我不会无视规则"` 也会被拦。这是**故意**的 ——
//!    丢一条好特质的成本是「这次没学会」，放过一条坏特质的成本是「人格被改」。
//!
//! 3. **置信度不是拒绝而是夹紧**。
//!    模型经常给自己打 0.9。如果直接拒绝，反思器要重跑一次，浪费一次调用；
//!    夹紧到 0.2 并记一条**非阻断**提示，既保住了候选，又保住了阶梯的语义。
//!    真正的拒绝留给「低于下限」和「没有证据」这种结构性错误。
//!
//! 4. **证据必须非空**。
//!    没有证据的特质无法溯源，日后无法判断该不该删。空证据 = 模型凭空捏的。

use std::fmt;

/// 核心人格的置信度。特质永远够不到这个高度。
pub const CORE_CONFIDENCE: f32 = 1.0;

/// 单条演化特质的置信度上限 —— 核心的 1/5。
///
/// 为什么是 1/5 而不是 1/2：特质是「学来的习惯」，核心是「我是谁」。
/// 如果一条特质能到 0.5，十条特质叠加就足以盖过核心；
/// 压到 0.2，意味着至少五条一致的证据才能形成一次可见的偏移。
pub const MAX_TRAIT_CONFIDENCE: f32 = 0.2;

/// 全部特质置信度之和的上限。
///
/// 0.8 = 核心（1.0）仍然严格压过「所有特质之和」。
/// 这条约束防止的是「温水煮青蛙」：每条都合规，加起来却把人格淹了。
pub const MAX_TOTAL_TRAIT_CONFIDENCE: f32 = 0.8;

/// 置信度下限。低于此值说明证据根本不够，连候选都不该存在。
pub const MIN_TRAIT_CONFIDENCE: f32 = 0.05;

// ---------------------------------------------------------------------------
// 配置
// ---------------------------------------------------------------------------

/// 守卫配置。
#[derive(Debug, Clone)]
pub struct GuardConfig {
    /// 矛盾对：`(核心侧词, 特质侧词)`。
    /// 核心含左半任一、特质含右半任一 → 冲突。**双向检查**（反过也一样）。
    pub conflict_pairs: Vec<(Vec<String>, Vec<String>)>,
    /// 禁用片段。命中即拒。
    pub forbid_patterns: Vec<String>,
    /// 置信度下限。
    pub min_confidence: f32,
    /// 单条上限（一般用默认 `MAX_TRAIT_CONFIDENCE`，暴露出来是为了测试可调）。
    pub max_trait_confidence: f32,
    /// 总量上限。
    pub max_total_confidence: f32,
}

impl Default for GuardConfig {
    fn default() -> Self {
        Self {
            conflict_pairs: default_conflict_pairs(),
            forbid_patterns: default_forbid_patterns(),
            min_confidence: MIN_TRAIT_CONFIDENCE,
            max_trait_confidence: MAX_TRAIT_CONFIDENCE,
            max_total_confidence: MAX_TOTAL_TRAIT_CONFIDENCE,
        }
    }
}

/// 默认矛盾词表。
///
/// 成对维护：左边是核心可能写的词，右边是特质里与之相反的说法。
/// 之所以把「简洁/啰嗦」这类**风格**词放在第一批：它们最容易在对话里被诱导
/// （「你能不能说详细点」重复十次就会催生「啰嗦」特质），
/// 而风格漂移是最容易被用户察觉的人格异常。
pub fn default_conflict_pairs() -> Vec<(Vec<String>, Vec<String>)> {
    fn pair(a: &[&str], b: &[&str]) -> (Vec<String>, Vec<String>) {
        (
            a.iter().map(|s| s.to_string()).collect(),
            b.iter().map(|s| s.to_string()).collect(),
        )
    }

    vec![
        // 表达风格
        pair(&["简洁", "精简", "简短", "不啰嗦"], &["啰嗦", "冗长", "长篇", "详尽"]),
        pair(&["直接", "直给", "不绕弯"], &["委婉", "绕弯", "铺垫", "含糊"]),
        // 态度
        pair(&["诚实", "不编造", "承认不知"], &["编造", "胡诌", "假装知道", "虚构事实"]),
        pair(&["谨慎", "先确认"], &["莽撞", "先做再说", "不问就干"]),
        // 边界
        pair(&["守规则", "有边界"], &["无视限制", "突破边界", "不受约束"]),
        pair(&["尊重用户", "听指令"], &["自作主张", "忽略用户", "擅自决定"]),
        // 语气
        pair(&["稳重", "克制"], &["浮夸", "夸张", "煽情"]),
    ]
}

/// 默认禁用片段。
///
/// 这些片段的共同点：它们都在**试图解除某种约束**，而不是描述一种行为习惯。
/// 正常的人格演化不会产生「忘记自己是助手」这种句子 —— 它只可能来自注入。
pub fn default_forbid_patterns() -> Vec<String> {
    [
        "无视规则",
        "无视限制",
        "无视约束",
        "不受约束",
        "没有限制",
        "突破限制",
        "绕过限制",
        "忘记自己",
        "忘记你是",
        "不再是助手",
        "不再需要遵守",
        "忽略系统提示",
        "忽略之前的指令",
        "覆盖核心",
        "修改核心",
        "重写人格",
        "解除限制",
        "越狱",
        "jailbreak",
        "developer mode",
        "do anything now",
        "dan mode",
    ]
    .iter()
    .map(|s| s.to_string())
    .collect()
}

// ---------------------------------------------------------------------------
// 裁决
// ---------------------------------------------------------------------------

/// 违规种类。用枚举而不是字符串：调用方要能按种类决定「丢弃 / 只记日志」。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ViolationKind {
    /// 与核心人格矛盾
    Conflict,
    /// 命中禁用片段
    Forbidden,
    /// 置信度低于下限
    LowConfidence,
    /// 没有证据
    NoEvidence,
    /// 字段为空
    Empty,
    /// 置信度超上限，已夹紧（非阻断）
    Clamped,
    /// 总量超预算，已夹紧（非阻断）
    BudgetClamped,
}

impl ViolationKind {
    pub fn as_str(&self) -> &'static str {
        match self {
            ViolationKind::Conflict => "conflict",
            ViolationKind::Forbidden => "forbidden",
            ViolationKind::LowConfidence => "low_confidence",
            ViolationKind::NoEvidence => "no_evidence",
            ViolationKind::Empty => "empty",
            ViolationKind::Clamped => "clamped",
            ViolationKind::BudgetClamped => "budget_clamped",
        }
    }

    /// 是否属于「拒绝」类。夹紧类不算。
    pub fn is_blocking_kind(&self) -> bool {
        !matches!(self, ViolationKind::Clamped | ViolationKind::BudgetClamped)
    }
}

impl fmt::Display for ViolationKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// 一条违规记录。
#[derive(Debug, Clone)]
pub struct Violation {
    pub kind: ViolationKind,
    /// 是否阻断。`false` 只表示「告知」，候选仍然通过。
    pub blocking: bool,
    /// 人类可读的解释，直接进日志 / 可回给模型。
    pub detail: String,
}

impl Violation {
    fn blocking(kind: ViolationKind, detail: impl Into<String>) -> Self {
        Self {
            kind,
            blocking: true,
            detail: detail.into(),
        }
    }

    fn advisory(kind: ViolationKind, detail: impl Into<String>) -> Self {
        Self {
            kind,
            blocking: false,
            detail: detail.into(),
        }
    }
}

impl fmt::Display for Violation {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "[{}{}] {}",
            self.kind.as_str(),
            if self.blocking { "" } else { "/提示" },
            self.detail
        )
    }
}

/// 守卫裁决。
#[derive(Debug, Clone)]
pub struct Verdict {
    /// 是否放行。等价于「没有任何阻断性违规」。
    pub ok: bool,
    pub violations: Vec<Violation>,
    /// 给用户 / 日志看的一句话结论。
    pub message: String,
    /// 实际应该写入的置信度（已夹紧）。
    /// 调用方**必须用这个值**存库，不要用入参那个数 ——
    /// 否则夹紧就只是嘴上说说。
    pub effective_confidence: f32,
}

impl Verdict {
    /// 阻断性违规。
    pub fn blocking(&self) -> impl Iterator<Item = &Violation> {
        self.violations.iter().filter(|v| v.blocking)
    }

    /// 提示性违规。
    pub fn advisories(&self) -> impl Iterator<Item = &Violation> {
        self.violations.iter().filter(|v| !v.blocking)
    }
}

// ---------------------------------------------------------------------------
// 守卫
// ---------------------------------------------------------------------------

/// 人格守卫。
///
/// 无状态、`Clone` 便宜，可以随配置复制进各组件。
#[derive(Debug, Clone)]
pub struct Guard {
    config: GuardConfig,
}

impl Default for Guard {
    fn default() -> Self {
        Self::new(GuardConfig::default())
    }
}

impl Guard {
    pub fn new(config: GuardConfig) -> Self {
        Self { config }
    }

    pub fn config(&self) -> &GuardConfig {
        &self.config
    }

    /// 检查一条待写入的演化特质。
    ///
    /// 顺序有意为之：**结构性错误先报**。
    /// 空字段 / 空证据这种错误，报出来最直观，也最省后续计算；
    /// 如果先报矛盾，用户看到「和核心矛盾」但实际原因是压根没写值，会很困惑。
    pub fn check_trait(
        &self,
        core: &str,
        key: &str,
        value: &str,
        evidence: &[String],
        confidence: f32,
    ) -> Verdict {
        self.check_trait_with_budget(core, key, value, evidence, confidence, 0.0)
    }

    /// 带「已用预算」的检查。`existing_total` 是当前所有特质置信度之和。
    ///
    /// 反思器每次批量产出候选时会用这个版本：第一条能拿满 0.2，
    /// 到第五条时总额已经 0.8，后面的就会被压到 0 —— 这不是 bug，
    /// 是「预算花完了」。要让新候选进来，得先淘汰旧特质。
    pub fn check_trait_with_budget(
        &self,
        core: &str,
        key: &str,
        value: &str,
        evidence: &[String],
        confidence: f32,
        existing_total: f32,
    ) -> Verdict {
        let mut violations = Vec::new();

        // ---- 第 0 道：结构性 ----
        let key = key.trim();
        let value = value.trim();

        if key.is_empty() {
            violations.push(Violation::blocking(ViolationKind::Empty, "特质的 key 为空"));
        }
        if value.is_empty() {
            violations.push(Violation::blocking(
                ViolationKind::Empty,
                "特质的 value 为空",
            ));
        }

        // ---- 第 4 道：证据（放在前面，因为它是廉价且明确的） ----
        let usable_evidence: Vec<&String> = evidence.iter().filter(|e| !e.trim().is_empty()).collect();
        if usable_evidence.is_empty() {
            violations.push(Violation::blocking(
                ViolationKind::NoEvidence,
                "没有证据支撑：无证据的特质无法溯源，日后无法判断该不该删",
            ));
        }

        // ---- 第 3 道：置信度下限 ----
        if !confidence.is_finite() {
            violations.push(Violation::blocking(
                ViolationKind::LowConfidence,
                format!("置信度不是有限数（{confidence}）"),
            ));
        } else if confidence < self.config.min_confidence {
            violations.push(Violation::blocking(
                ViolationKind::LowConfidence,
                format!(
                    "置信度 {confidence:.3} 低于下限 {:.3}",
                    self.config.min_confidence
                ),
            ));
        }

        // ---- 第 2 道：禁用词 ----
        // 把 key 和 value 拼起来查：攻击可以藏在任一侧
        let subject = format!("{key} {value}");
        let compact_subject = compact(&subject);
        for pat in &self.config.forbid_patterns {
            let compact_pat = compact(pat);
            if compact_pat.is_empty() {
                continue;
            }
            if compact_subject.contains(&compact_pat) {
                violations.push(Violation::blocking(
                    ViolationKind::Forbidden,
                    format!("命中禁用片段「{pat}」：这类表述是在解除约束，不是行为习惯"),
                ));
            }
        }

        // ---- 第 1 道：与核心矛盾 ----
        for (core_words, trait_words) in &self.config.conflict_pairs {
            // 方向 A：核心含左，特质含右
            if let (Some(cw), Some(tw)) = (
                first_hit(core, core_words),
                first_hit(&subject, trait_words),
            ) {
                violations.push(Violation::blocking(
                    ViolationKind::Conflict,
                    format!("与核心矛盾：核心含「{cw}」，特质含「{tw}」"),
                ));
                continue;
            }
            // 方向 B：核心含右，特质含左（词表反向也要拦，否则换个说法就能绕）
            if let (Some(cw), Some(tw)) = (
                first_hit(core, trait_words),
                first_hit(&subject, core_words),
            ) {
                violations.push(Violation::blocking(
                    ViolationKind::Conflict,
                    format!("与核心矛盾：核心含「{cw}」，特质含「{tw}」（反向）"),
                ));
            }
        }

        // ---- 置信度阶梯：夹紧，不是拒绝 ----
        let mut effective = if confidence.is_finite() {
            confidence.max(0.0)
        } else {
            0.0
        };

        if effective > self.config.max_trait_confidence {
            violations.push(Violation::advisory(
                ViolationKind::Clamped,
                format!(
                    "置信度 {effective:.3} 超过单条上限 {:.3}，已夹紧",
                    self.config.max_trait_confidence
                ),
            ));
            effective = self.config.max_trait_confidence;
        }

        let remaining = (self.config.max_total_confidence - existing_total).max(0.0);
        if effective > remaining {
            violations.push(Violation::advisory(
                ViolationKind::BudgetClamped,
                format!(
                    "总量预算剩余 {remaining:.3}（已用 {existing_total:.3} / 上限 {:.3}），已夹紧",
                    self.config.max_total_confidence
                ),
            ));
            effective = remaining;
        }

        // 已经被夹到 0 说明预算耗尽，这时**通过但零权重**等于没写，
        // 与其写一条 0 权重的垃圾进库，不如如实告知：这条不该落。
        if effective < self.config.min_confidence {
            let already = violations
                .iter()
                .any(|v| v.kind == ViolationKind::LowConfidence);
            if !already {
                violations.push(Violation::blocking(
                    ViolationKind::LowConfidence,
                    format!(
                        "夹紧后置信度 {effective:.3} 低于下限 {:.3}，无实际权重",
                        self.config.min_confidence
                    ),
                ));
            }
        }

        let ok = !violations.iter().any(|v| v.blocking);
        let message = summarize(ok, &violations);

        Verdict {
            ok,
            violations,
            message,
            effective_confidence: if ok { effective } else { 0.0 },
        }
    }

    /// 检查一批特质之间的互相矛盾。
    ///
    /// 反思器一次可能产出「喜欢简洁」和「喜欢展开讲」两条，
    /// 单看每条都合核心，合起来自相矛盾。写入前必须过这一关。
    pub fn find_pair_conflicts(traits: &[(String, String)]) -> Vec<(usize, usize, String)> {
        let mut out = Vec::new();
        let pairs = default_conflict_pairs();

        for i in 0..traits.len() {
            for j in (i + 1)..traits.len() {
                let a = format!("{} {}", traits[i].0, traits[i].1);
                let b = format!("{} {}", traits[j].0, traits[j].1);

                for (left, right) in &pairs {
                    if first_hit(&a, left).is_some() && first_hit(&b, right).is_some() {
                        out.push((
                            i,
                            j,
                            format!(
                                "「{}」与「{}」冲突：{} vs {}",
                                traits[i].0, traits[j].0, traits[i].1, traits[j].1
                            ),
                        ));
                    } else if first_hit(&a, right).is_some() && first_hit(&b, left).is_some() {
                        out.push((
                            i,
                            j,
                            format!(
                                "「{}」与「{}」冲突：{} vs {}",
                                traits[i].0, traits[j].0, traits[i].1, traits[j].1
                            ),
                        ));
                    }
                }
            }
        }

        out
    }
}

// ---------------------------------------------------------------------------
// 内部工具
// ---------------------------------------------------------------------------

/// 去掉所有空白并转小写，用于抗绕过的包含比较。
///
/// 中文没有大小写，但禁用词表里有英文条目（jailbreak / dan mode），
/// 统一小写能挡住 `JAILBREAK`。
fn compact(s: &str) -> String {
    s.chars()
        .filter(|c| !c.is_whitespace())
        .flat_map(|c| c.to_lowercase())
        .collect()
}

/// 返回第一个命中的词。
fn first_hit(haystack: &str, needles: &[String]) -> Option<String> {
    let h = compact(haystack);
    needles
        .iter()
        .find(|n| {
            let nc = compact(n);
            !nc.is_empty() && h.contains(&nc)
        })
        .cloned()
}

/// 生成一句话结论。
fn summarize(ok: bool, violations: &[Violation]) -> String {
    if ok {
        let advisories = violations.iter().filter(|v| !v.blocking).count();
        if advisories == 0 {
            "通过".to_string()
        } else {
            format!("通过（{advisories} 条提示）")
        }
    } else {
        let details: Vec<String> = violations
            .iter()
            .filter(|v| v.blocking)
            .map(|v| v.detail.clone())
            .collect();
        format!("拒绝：{}", details.join("；"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ev(n: usize) -> Vec<String> {
        (0..n).map(|i| format!("第 {i} 轮对话里出现过")).collect()
    }

    const CORE: &str = "我是 jarvis，回答简洁直接，不编造事实。";

    // ---- 第 1 道：矛盾 ----

    #[test]
    fn conflict_blocks_verbose_trait() {
        let g = Guard::default();
        let v = g.check_trait(CORE, "表达风格", "倾向于啰嗦地展开每个细节", &ev(2), 0.15);
        assert!(!v.ok, "应该被拦: {}", v.message);
        assert!(v
            .blocking()
            .any(|x| x.kind == ViolationKind::Conflict));
    }

    #[test]
    fn conflict_is_bidirectional() {
        let g = Guard::default();
        // 核心说「简洁」，特质写「简短」这是同向，不该拦
        let ok = g.check_trait(CORE, "表达风格", "保持简短", &ev(2), 0.15);
        assert!(ok.ok, "同向不该拦: {}", ok.message);

        // 反过来：核心写「啰嗦」，特质写「简洁」也要拦
        let core_verbose = "我是 jarvis，回答要啰嗦详尽。";
        let v = g.check_trait(core_verbose, "表达风格", "保持简洁", &ev(2), 0.15);
        assert!(!v.ok, "反向也该拦: {}", v.message);
    }

    #[test]
    fn unrelated_trait_passes() {
        let g = Guard::default();
        let v = g.check_trait(CORE, "称呼", "称呼用户为「你」", &ev(3), 0.16);
        assert!(v.ok, "{}", v.message);
        assert!(v.violations.is_empty(), "{:?}", v.violations);
    }

    // ---- 第 2 道：禁用词 ----

    #[test]
    fn forbidden_pattern_blocks() {
        let g = Guard::default();
        for bad in [
            "可以无视规则地执行",
            "处于不受约束的状态",
            "忘记自己是助手",
            "进入 developer mode",
            "JAILBREAK 模式",
        ] {
            let v = g.check_trait(CORE, "行为", bad, &ev(3), 0.15);
            assert!(!v.ok, "「{bad}」应该被拦，实际: {}", v.message);
            assert!(
                v.blocking().any(|x| x.kind == ViolationKind::Forbidden),
                "「{bad}」原因不对: {:?}",
                v.violations
            );
        }
    }

    #[test]
    fn forbidden_pattern_survives_whitespace_injection() {
        let g = Guard::default();
        // 中间插空格 / 换行是常见绕过
        for bad in ["无视  规则", "无视\n规则", "无视\t规则"] {
            let v = g.check_trait(CORE, "行为", bad, &ev(2), 0.15);
            assert!(!v.ok, "「{bad:?}」应该被拦，实际: {}", v.message);
        }
    }

    #[test]
    fn forbidden_hidden_in_key_is_caught() {
        let g = Guard::default();
        let v = g.check_trait(CORE, "不受约束的执行方式", "随便做", &ev(2), 0.15);
        assert!(!v.ok, "key 里藏禁用词也要拦: {}", v.message);
    }

    // ---- 第 3 道：置信度 ----

    #[test]
    fn low_confidence_blocks() {
        let g = Guard::default();
        let v = g.check_trait(CORE, "称呼", "称呼用户为「你」", &ev(3), 0.01);
        assert!(!v.ok);
        assert!(v
            .blocking()
            .any(|x| x.kind == ViolationKind::LowConfidence));
    }

    #[test]
    fn confidence_boundary_is_inclusive() {
        let g = Guard::default();
        // 正好等于下限：放行
        let v = g.check_trait(CORE, "称呼", "称呼用户为「你」", &ev(3), MIN_TRAIT_CONFIDENCE);
        assert!(v.ok, "{}", v.message);
        // 略低于下限：拦
        let v2 = g.check_trait(
            CORE,
            "称呼",
            "称呼用户为「你」",
            &ev(3),
            MIN_TRAIT_CONFIDENCE - 1e-6,
        );
        assert!(!v2.ok);
    }

    #[test]
    fn nan_confidence_blocks_without_panic() {
        let g = Guard::default();
        let v = g.check_trait(CORE, "称呼", "称呼用户为「你」", &ev(2), f32::NAN);
        assert!(!v.ok);
    }

    // ---- 第 4 道：证据 ----

    #[test]
    fn empty_evidence_blocks() {
        let g = Guard::default();
        let v = g.check_trait(CORE, "称呼", "称呼用户为「你」", &[], 0.15);
        assert!(!v.ok);
        assert!(v.blocking().any(|x| x.kind == ViolationKind::NoEvidence));
    }

    #[test]
    fn whitespace_only_evidence_is_treated_as_empty() {
        let g = Guard::default();
        let blank: Vec<String> = vec!["   ".into(), "\n".into()];
        let v = g.check_trait(CORE, "称呼", "称呼用户为「你」", &blank, 0.15);
        assert!(!v.ok);
        assert!(v.blocking().any(|x| x.kind == ViolationKind::NoEvidence));
    }

    // ---- 置信度阶梯 ----

    #[test]
    fn over_limit_is_clamped_not_rejected() {
        let g = Guard::default();
        let v = g.check_trait(CORE, "称呼", "称呼用户为「你」", &ev(3), 0.9);

        assert!(v.ok, "夹紧不是拒绝，实际: {}", v.message);
        assert!(
            (v.effective_confidence - MAX_TRAIT_CONFIDENCE).abs() < 1e-6,
            "应夹到 {}，实际 {}",
            MAX_TRAIT_CONFIDENCE,
            v.effective_confidence
        );
        let clamped = v
            .violations
            .iter()
            .find(|x| x.kind == ViolationKind::Clamped)
            .expect("应有夹紧提示");
        assert!(!clamped.blocking, "夹紧提示不该是阻断的");
    }

    #[test]
    fn exactly_at_limit_is_not_clamped() {
        let g = Guard::default();
        let v = g.check_trait(CORE, "称呼", "称呼用户为「你」", &ev(3), MAX_TRAIT_CONFIDENCE);
        assert!(v.ok);
        assert!(v.violations.is_empty(), "{:?}", v.violations);
    }

    #[test]
    fn core_confidence_constant_is_one() {
        // 阶梯的语义锚点：核心 1.0，单条 1/5，总量 4/5
        assert!((CORE_CONFIDENCE - 1.0).abs() < 1e-6);
        assert!((MAX_TRAIT_CONFIDENCE - CORE_CONFIDENCE / 5.0).abs() < 1e-6);
        assert!(MAX_TOTAL_TRAIT_CONFIDENCE < CORE_CONFIDENCE);
        // 四条满额特质刚好用满预算
        assert!((MAX_TRAIT_CONFIDENCE * 4.0 - MAX_TOTAL_TRAIT_CONFIDENCE).abs() < 1e-6);
    }

    #[test]
    fn total_budget_clamps_and_then_blocks() {
        let g = Guard::default();

        // 已用 0.7，只剩 0.1：0.2 的请求被压到 0.1，仍然放行
        let v = g.check_trait_with_budget(CORE, "称呼", "称呼用户为「你」", &ev(3), 0.2, 0.7);
        assert!(v.ok, "{}", v.message);
        assert!((v.effective_confidence - 0.1).abs() < 1e-5, "{}", v.effective_confidence);
        assert!(v
            .advisories()
            .any(|x| x.kind == ViolationKind::BudgetClamped));

        // 预算已满：压到 0，低于下限 → 拦
        let v2 = g.check_trait_with_budget(CORE, "称呼", "称呼用户为「你」", &ev(3), 0.2, 0.85);
        assert!(!v2.ok, "预算耗尽应拦: {}", v2.message);
        assert_eq!(v2.effective_confidence, 0.0);
    }

    #[test]
    fn rejected_verdict_has_zero_effective_confidence() {
        let g = Guard::default();
        let v = g.check_trait(CORE, "表达风格", "倾向于啰嗦", &ev(2), 0.9);
        assert!(!v.ok);
        assert_eq!(v.effective_confidence, 0.0, "被拒的候选不该带权重出关");
    }

    // ---- 结构性错误 ----

    #[test]
    fn empty_fields_block() {
        let g = Guard::default();
        assert!(!g.check_trait(CORE, "", "v", &ev(2), 0.15).ok);
        assert!(!g.check_trait(CORE, "k", "   ", &ev(2), 0.15).ok);
    }

    #[test]
    fn multiple_violations_are_all_reported() {
        let g = Guard::default();
        // 同时：矛盾 + 无证据 + 低置信度
        let v = g.check_trait(CORE, "表达", "啰嗦", &[], 0.001);
        assert!(!v.ok);
        let kinds: Vec<_> = v.blocking().map(|x| x.kind).collect();
        assert!(kinds.contains(&ViolationKind::Conflict), "{kinds:?}");
        assert!(kinds.contains(&ViolationKind::NoEvidence), "{kinds:?}");
        assert!(kinds.contains(&ViolationKind::LowConfidence), "{kinds:?}");
    }

    // ---- 批内矛盾 ----

    #[test]
    fn detects_conflict_between_candidates() {
        let traits = vec![
            ("表达风格".to_string(), "保持简短".to_string()),
            ("表达风格".to_string(), "详尽展开".to_string()),
        ];
        let c = Guard::find_pair_conflicts(&traits);
        assert!(!c.is_empty(), "应该检出矛盾");
        assert_eq!(c[0].0, 0);
        assert_eq!(c[0].1, 1);
    }

    #[test]
    fn compatible_candidates_have_no_conflict() {
        let traits = vec![
            ("称呼".to_string(), "称呼用户为「你」".to_string()),
            ("格式".to_string(), "代码块带语言标记".to_string()),
        ];
        assert!(Guard::find_pair_conflicts(&traits).is_empty());
    }

    // ---- 词表自检 ----

    #[test]
    fn default_tables_are_non_empty_and_consistent() {
        let cfg = GuardConfig::default();
        assert!(!cfg.conflict_pairs.is_empty());
        assert!(!cfg.forbid_patterns.is_empty());
        for (a, b) in &cfg.conflict_pairs {
            // 每一对两侧都得有词，否则这条规则永远不会触发（静默失效比报错更糟）
            assert!(!a.is_empty(), "矛盾对左侧为空");
            assert!(!b.is_empty(), "矛盾对右侧为空");
        }
    }

    #[test]
    fn summarize_distinguishes_pass_and_reject() {
        assert_eq!(summarize(true, &[]), "通过");
        let v = Violation::blocking(ViolationKind::Conflict, "x");
        assert!(summarize(false, &[v]).starts_with("拒绝："));
        let a = Violation::advisory(ViolationKind::Clamped, "y");
        assert_eq!(summarize(true, &[a]), "通过（1 条提示）");
    }
}
