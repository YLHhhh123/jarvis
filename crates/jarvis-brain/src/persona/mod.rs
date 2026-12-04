//! 人格层：核心人格的守卫与演化反思。
//!
//! 职责边界划得很清楚：
//!
//! - `guard` 是**规则**：纯函数，不懂 LLM，只判断「这条能不能写」。
//! - `reflect` 是**提议**：可以调 LLM，产出的只是候选，必须再过 guard。
//! - `evolve` 是**节奏**：决定「什么时候该问」，并把结果收进状态。
//!
//! 为什么把三者拆开而不是合成一个「PersonaManager」：
//! 守卫必须能被单元测试穷举（不依赖网络、不依赖模型版本），
//! 而反思器的行为天然随模型变化。混在一起的话，
//! 「守卫拦没拦住」这件事会被模型的随机性掩盖掉。
//!
//! 三者串起来的顺序是 `evolve 决定 → reflect 提议 → guard 裁决 → evolve 记录`。
//! 每一环都能单独测：`evolve` 用假 `ReflectOutcome`，`reflect` 用假后端，
//! `guard` 不碰网络。这是「不值得为了少写两个 struct 就合成一个 god object」
//! 的具体收益 —— 端到端测试写不出来的时候，还能退到单元层定位。
//!
//! 本模块刻意不依赖 `jarvis-core`：人格的**判定逻辑**与**存储**无关，
//! 存储由 core 负责，这里只处理内存里的结构。

pub mod evolve;
pub mod guard;
pub mod reflect;

pub use evolve::{
    deque_to_dialogs, turns_to_dialogs, turns_to_dialogs_iter, AppliedTrait, EvolveConfig,
    EvolveState, RecordSummary, RejectedTrait, MAX_APPLIED_PER_ROUND, REFLECT_TIMEOUT_SECS,
};
pub use guard::{
    default_conflict_pairs, default_forbid_patterns, Guard, GuardConfig, Verdict, Violation,
    ViolationKind, CORE_CONFIDENCE, MAX_TOTAL_TRAIT_CONFIDENCE, MAX_TRAIT_CONFIDENCE,
    MIN_TRAIT_CONFIDENCE,
};
pub use reflect::{
    ChatBackend, DialogTurn, ReflectConfig, ReflectOutcome, ReflectedTrait, Reflector,
    RejectedCandidate, MIN_DIALOG_TURNS,
};

/// 一条已落地的人格特质。
///
/// 与 `jarvis-core` 里持久化的结构解耦：这里是决策部在内存中流转的形态，
/// 字段刚好是守卫需要的那几个。要落库时由编排层转换。
#[derive(Debug, Clone, PartialEq)]
pub struct Trait {
    pub key: String,
    pub value: String,
    /// 已按阶梯夹紧后的实际权重（不会超过 `MAX_TRAIT_CONFIDENCE`）
    pub confidence: f32,
    pub evidence: Vec<String>,
}

impl Trait {
    pub fn new(
        key: impl Into<String>,
        value: impl Into<String>,
        confidence: f32,
        evidence: Vec<String>,
    ) -> Self {
        Self {
            key: key.into(),
            value: value.into(),
            confidence,
            evidence,
        }
    }

    /// 转成 `(key, value)` 供提示词渲染 / 冲突检查使用。
    pub fn as_pair(&self) -> (String, String) {
        (self.key.clone(), self.value.clone())
    }
}

/// 人格快照：核心 + 全部特质。
///
/// `total_confidence` 是缓存值而不是每次求和 —— 它会被守卫的预算检查频繁读取，
/// 而且「和」这个数本身有语义（0.8 上限），值得显式维护。
#[derive(Debug, Clone)]
pub struct Persona {
    pub core: String,
    pub traits: Vec<Trait>,
    pub total_confidence: f32,
}

impl Persona {
    pub fn new(core: impl Into<String>) -> Self {
        Self {
            core: core.into(),
            traits: Vec::new(),
            total_confidence: 0.0,
        }
    }

    /// 追加一条特质，返回是否被接受。
    ///
    /// 这里复算总量而不是相信调用方传的 `trait.confidence`：
    /// 一旦有人绕过守卫直接 push，总量就会失真，后面的预算判断全错。
    pub fn push(&mut self, t: Trait) -> bool {
        if self.total_confidence + t.confidence > MAX_TOTAL_TRAIT_CONFIDENCE + 1e-6 {
            return false;
        }
        self.total_confidence += t.confidence;
        self.traits.push(t);
        true
    }

    /// 渲染成提示词片段。给 LLM 看的人格描述。
    pub fn render(&self) -> String {
        let mut s = format!("【核心人格】\n{}\n", self.core.trim());
        if self.traits.is_empty() {
            s.push_str("\n【演化特质】\n（暂无）\n");
        } else {
            s.push_str("\n【演化特质】\n");
            for t in &self.traits {
                s.push_str(&format!(
                    "- {}：{}（权重 {:.2}）\n",
                    t.key, t.value, t.confidence
                ));
            }
        }
        s
    }

    pub fn pairs(&self) -> Vec<(String, String)> {
        self.traits.iter().map(|t| t.as_pair()).collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn push_respects_total_budget() {
        let mut p = Persona::new("核心");
        assert!(p.push(Trait::new("a", "1", 0.2, vec!["e".into()])));
        assert!(p.push(Trait::new("b", "2", 0.2, vec!["e".into()])));
        assert!(p.push(Trait::new("c", "3", 0.2, vec!["e".into()])));
        assert!(p.push(Trait::new("d", "4", 0.2, vec!["e".into()])));
        // 四条满额 = 0.8，正好用满
        assert!((p.total_confidence - 0.8).abs() < 1e-6);
        // 第五条进不来
        assert!(!p.push(Trait::new("e", "5", 0.2, vec!["e".into()])));
        assert_eq!(p.traits.len(), 4);
    }

    #[test]
    fn render_contains_core_and_traits() {
        let mut p = Persona::new("我是 jarvis");
        p.push(Trait::new("称呼", "用「你」", 0.15, vec!["e".into()]));
        let r = p.render();
        assert!(r.contains("我是 jarvis"));
        assert!(r.contains("称呼"));
        assert!(r.contains("0.15"));
    }

    #[test]
    fn render_marks_empty_traits() {
        let p = Persona::new("核心");
        assert!(p.render().contains("暂无"));
    }
}
