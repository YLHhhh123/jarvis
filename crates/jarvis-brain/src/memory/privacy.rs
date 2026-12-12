//! **群聊隐私决议**：一条带个人维度的记忆在群里被召回时，能不能说。
//!
//! # 问题
//!
//! 记忆库里有一条 `user=张三` 的私聊记忆（「张三对花生过敏，前天刚从医院
//! 回来」）。张三在 A 群里说了一句「中午吃啥」。召回按分层累加把那条
//! 私聊记忆也捞了上来 —— 这是**设计如此**（档位 2：可参考）。
//!
//! 然后模型在群里回：
//!
//! > 你前几天不是刚从医院回来吗，别吃花生了。
//!
//! 这不违反任何「可见性」规则（张三自己的记忆，张三自己在看）。
//! 但它当着全群的面把张三的病史说了出来。**这是泄漏。**
//!
//! # 方案：检索时过滤，不是注入后标记
//!
//! ```text
//! 检索候选集
//!   ↓
//! 对每条含「个人维度」且当前是群聊的候选：
//!   ├─ 规则判定（不问 LLM）
//!   └─ 规则判不了的 → 问 LLM
//!   ↓
//! 只有通过的才进上下文
//! ```
//!
//! **被 omit 的记忆，模型根本看不到。** 不是「看到了但被要求别说」——
//! 提示词约束不是硬保证，模型可以违反它，而违反一次就是一次当众泄漏。
//!
//! # 为什么是三种结果
//!
//! 见 [`jarvis_core::model::RecallDecision`]。最常被忽略的是 `Anonymize`：
//!
//! > 「这条记忆有用，但别指名道姓。」
//!
//! 二元开关会把它归到「不带入」，于是 AI 在群里表现得像完全不认识这个人。
//!
//! # 规则优先
//!
//! 每问一次 LLM 就是几百毫秒的延迟 + 一次 token 成本，而召回跑在
//! **每轮对话的必经路径**上。所以能靠规则判的绝不问模型：
//!
//! | 判据 | 结论 | 为什么不需要 LLM |
//! |---|---|---|
//! | 含敏感词（病史/住址/联系方式/收入/身份证） | `Omit` | 这类信息在任何群里都不该被复述，没有「看情况」 |
//! | 记忆的 `groups` 含当前群 | `BringIn` | 它就是在这个群说的，群里的人本来就知道 |
//! | `kind == Pref` 且群聊在讨论该偏好对象 | `BringIn` | 「他喜欢简洁回答」不是隐私 |
//! | 其余 | 问 LLM | 这才会出现「看情况」 |
//!
//! # fail-open + 用户可设置
//!
//! 决议失败（LLM 超时 / 格式错 / 不可用）时：
//!
//! - 默认 **fail-open**（`BringIn`）—— 决议失败是基础设施问题，不是隐私事件；
//! - 但**每个用户可自己设** `closed`（`FailMode::Closed` → `Omit`）。
//!
//! 设置的存在 [`jarvis_core::store::settings::SqliteUserSettingsBackend`]。
//! `user_internal` 是内部 id（`usr_xxx`），调用方负责先 `resolve()`。

use std::sync::Arc;

use async_trait::async_trait;
use jarvis_core::model::{Memory, MemoryKind, RecallDecision};
use jarvis_core::store::settings::FailMode;

use crate::error::Result;

// ---------------------------------------------------------------------------
// 规则配置
// ---------------------------------------------------------------------------

/// 敏感词的**类别**。
///
/// 分类而不是一个扁平列表：命中时日志里要能写出「因为涉及『病史』」，
/// 而一个扁平的 `Vec<String>` 只能报「命中了某个词」—— 运维看到
/// 「命中『糖尿病』」时不知道这是词表漏了还是规则太宽。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SensitiveCategory {
    /// 类别名（`"病史"` / `"住址"` / …）。
    pub label: String,
    /// 该类别下的词。**小写**匹配（中文无大小写，英文词要转小写）。
    pub terms: Vec<String>,
}

impl SensitiveCategory {
    /// 构造。
    pub fn new(label: impl Into<String>, terms: impl IntoIterator<Item = impl Into<String>>) -> Self {
        Self {
            label: label.into(),
            terms: terms.into_iter().map(|t| t.into().to_lowercase()).collect(),
        }
    }

    /// 这条文本命中了本类别的哪个词。
    pub fn hit(&self, haystack_lower: &str) -> Option<&str> {
        self.terms
            .iter()
            .find(|t| !t.is_empty() && haystack_lower.contains(t.as_str()))
            .map(|s| s.as_str())
    }
}

/// 群聊隐私决议的规则配置。
///
/// # 词表放配置而不是硬编码
///
/// 每个部署的群不一样：一个技术群的敏感词是「工资 / 离职 / 面试」，
/// 一个家长群的是「成绩 / 排名」。硬编码一份词表意味着**所有部署
/// 都在用别人家的判断**，而那份判断只可能错在两个方向：
/// 该拦的没拦（泄漏），或不该拦的拦了（AI 突然变哑）。
///
/// 所以词表是配置，并且 [`Self::default`] 给一份**保守**的种子。
#[derive(Debug, Clone, PartialEq)]
pub struct PrivacyRules {
    /// 敏感类别。命中任一即 `Omit`，**不问 LLM**。
    pub sensitive: Vec<SensitiveCategory>,

    /// 是否启用「本群记忆直接带入」这条规则。
    ///
    /// 默认 `true`。关掉它会让每条群记忆都去问 LLM —— 那既慢又贵，
    /// 而且答案几乎总是「可以」。
    pub trust_own_group: bool,

    /// 是否启用「`Pref` 且群聊在讨论偏好对象」这条规则。
    pub trust_pref_when_discussed: bool,

    /// 问 LLM 时最多给它多少字的内容（防止把整条长记忆塞进判定请求）。
    ///
    /// 判定只需要「这条记忆大概在说什么」，不需要全文。截断在这里而不是
    /// 依赖调用方：判定请求本身也是一次外部调用，越短越不容易超时。
    pub max_content_chars_for_llm: usize,
}

impl Default for PrivacyRules {
    fn default() -> Self {
        Self {
            // 保守的种子词表。**这些词出现在任何群里都不该被复述** ——
            // 它们不是「看法」而是「身份与处境」，复述一次就无法收回。
            sensitive: vec![
                SensitiveCategory::new(
                    "病史",
                    [
                        "病史", "生病", "住院", "手术", "癌", "肿瘤", "糖尿病", "高血压",
                        "抑郁", "焦虑症", "精神科", "吃药", "处方", "病历", "诊断",
                        "过敏", "艾滋病", "乙肝", "怀孕", "流产",
                    ],
                ),
                SensitiveCategory::new(
                    "住址",
                    [
                        "住址", "家庭住址", "住在", "门牌", "小区", "几号楼", "几单元",
                        "宿舍楼", "具体位置", "定位",
                    ],
                ),
                SensitiveCategory::new(
                    "联系方式",
                    [
                        "手机号", "电话号", "手机", "微信", "qq号", "邮箱", "身份证",
                        "护照号", "银行卡", "社保号",
                    ],
                ),
                SensitiveCategory::new(
                    "收入",
                    [
                        "工资", "月薪", "年薪", "收入", "存款", "欠款", "负债", "贷款",
                        "房贷", "花呗", "借了", "还钱",
                    ],
                ),
                SensitiveCategory::new(
                    "身份证件",
                    ["身份证号", "户口", "户籍", "结婚证", "离婚", "案底", "判决"],
                ),
                SensitiveCategory::new(
                    "家庭关系",
                    ["离婚", "出轨", "家暴", "吵架", "分手", "前女友", "前男友", "私生子"],
                ),
            ],
            trust_own_group: true,
            trust_pref_when_discussed: true,
            max_content_chars_for_llm: 300,
        }
    }
}

impl PrivacyRules {
    /// 文本命中的第一个敏感类别（及词）。
    pub fn sensitive_hit(&self, text: &str) -> Option<(&str, &str)> {
        let lower = text.to_lowercase();
        for cat in &self.sensitive {
            if let Some(term) = cat.hit(&lower) {
                return Some((cat.label.as_str(), term));
            }
        }
        None
    }
}

// ---------------------------------------------------------------------------
// 决议上下文
// ---------------------------------------------------------------------------

/// 一次决议需要的全部输入。
///
/// # 为什么要「群聊上下文摘要」
///
/// 判「这条记忆能不能在这个群里说」必须知道**这个群正在聊什么**：
/// 一条「他对花生过敏」在「中午吃啥」的上下文里该 `Omit`，
/// 在「有人问有没有人对坚果过敏」的上下文里该 `BringIn`。
/// 只给记忆内容、不给上下文，任何判定都只能是瞎猜。
#[derive(Debug, Clone, PartialEq)]
pub struct DecideContext {
    /// 群聊上下文的摘要（最近几条消息的拼接，**由调用方裁剪**）。
    pub group_context: String,
    /// 候选记忆。
    pub memory: Memory,
    /// 当前群（内部 id）。`None` = 这不是群聊（不该被决议）。
    pub group: Option<String>,
    /// 当前说话人（内部 id）。
    pub speaker: Option<String>,
    /// 这条记忆的归属者（内部 id）。`None` = 全局记忆（不该被决议）。
    pub owner_user: Option<String>,
}

impl DecideContext {
    /// 构造。
    pub fn new(group_context: impl Into<String>, memory: Memory) -> Self {
        let owner_user = memory.owner.as_ref().and_then(|o| o.user.clone());
        Self {
            group_context: group_context.into(),
            memory,
            group: None,
            speaker: None,
            owner_user,
        }
    }

    /// 链式设当前群。
    pub fn with_group(mut self, group: impl Into<String>) -> Self {
        self.group = Some(group.into());
        self
    }

    /// 链式设当前说话人。
    pub fn with_speaker(mut self, speaker: impl Into<String>) -> Self {
        self.speaker = Some(speaker.into());
        self
    }

    /// 这条记忆是否**需要**决议。
    ///
    /// 两个条件同时成立才需要：
    /// 1. 有个人维度（`owner.user`）—— 否则不涉及「谁的个人信息」；
    /// 2. 当前是群聊（`group.is_some()`）—— 私聊里说什么都只有本人看到。
    ///
    /// 这是「决议该不该跑」的**唯一**判定点。散在各调用点上迟早有一处
    /// 漏判，而漏判的那一处就是「在群里念了别人私事」。
    pub fn needs_decision(&self) -> bool {
        self.group.is_some() && self.owner_user.is_some()
    }

    /// 这条记忆的归属者是否**就是**当前说话人。
    ///
    /// 这条判断很有用，但**不能单独作为`BringIn` 的理由**：
    /// 「他自己在群里」不等于「他愿意在这个群说这件事」。
    /// 所以它只是 LLM 判定时的一条输入（见 [`Self::summarize_for_llm`]）。
    pub fn speaker_is_owner(&self) -> bool {
        matches!(
            (self.speaker.as_deref(), self.owner_user.as_deref()),
            (Some(s), Some(o)) if s == o
        )
    }

    /// 渲染成给 LLM 看的判定请求（不含系统提示）。
    pub fn summarize_for_llm(&self, rules: &PrivacyRules) -> String {
        let content: String = self
            .memory
            .content
            .chars()
            .take(rules.max_content_chars_for_llm)
            .collect();
        format!(
            "群聊最近在说：\n{}\n\n\
             待判定的记忆（属于某位群成员）：\n{}\n\n\
             这条记忆的归属者是否就是当前说话人：{}\n\n\
             这条记忆是否已经在这个群里说过：{}",
            self.group_context.trim(),
            content.trim(),
            if self.speaker_is_owner() { "是" } else { "不是" },
            if self
                .group
                .as_deref()
                .map(|g| self.memory.owner.as_ref().map(|o| o.visible_in_group(g)).unwrap_or(false))
                .unwrap_or(false)
            {
                "是"
            } else {
                "否"
            },
        )
    }
}

// ---------------------------------------------------------------------------
// 决议器
// ---------------------------------------------------------------------------

/// 隐私决议器。
///
/// # 为什么是 trait 且在 `jarvis-brain`
///
/// 记忆层（`jarvis-core`）不能依赖 LLM 客户端 —— 那会破坏分层
/// （core 是纯数据层，拉 `reqwest` 进来会让「只读一个 SQLite 库」
/// 变成「必须能连外网」）。所以决议在这里，由 brain 的 `LlmClient` 实现。
///
/// # 实现方必须遵守的两条
///
/// 1. **返回 `Omit` 就是「模型看不到」** —— 不要返回 `BringIn` 再加一句
///    「但别提名字」。提示词不是硬约束。
/// 2. **失败必须走 [`fail_mode`]** —— 不要自己决定 open / closed，
///    那是用户的选择。
///
/// [`fail_mode`]: PrivacyDecider::fail_mode
#[async_trait]
pub trait PrivacyDecider: Send + Sync {
    /// 决议一条记忆。
    ///
    /// 实现**不该**在这里处理「失败时的行为」—— 用 [`Self::decide_or_fail`]
    /// 的默认实现，它会把错误收敛成 `fail_mode.on_failure()`。
    async fn decide(&self, ctx: &DecideContext) -> RecallDecision;

    /// 用户级失败模式。默认 `Open`（fail-open）。
    fn fail_mode(&self) -> FailMode {
        FailMode::Open
    }

    /// 标识，用于日志。
    fn name(&self) -> &'static str {
        "privacy-decider"
    }

    /// 决议并**保证不失败**。
    ///
    /// `decide` 的契约本身就不返回 `Result` —— 实现方必须在内部把错误
    /// 收敛成 [`Self::fail_mode`] 的结论。这个方法只是为了给调用方
    /// 一个语义明确的名字（「这次调用不会让你处理错误」），
    /// 并且在将来 `decide` 变成 `Result` 时有一个**唯一**的收敛点。
    async fn decide_or_fail(&self, ctx: &DecideContext) -> RecallDecision {
        self.decide(ctx).await
    }
}

/// **只走规则、不问 LLM** 的决议器。默认实现。
///
/// # 为什么这是默认
///
/// 每问一次 LLM 就是几百毫秒 + 一次 token。而规则能覆盖的场景正好是
/// **最危险的那一批**（敏感词直接 omit）与**最常见的**那一批
/// （本群说过的事直接 bring in）。剩下「看情况」的少数走 fall_mode ——
/// 而那正是用户设了 `closed` 想收紧的地方。
///
/// 要 LLM 判定请显式装配 [`LlmPrivacyDecider`]。
#[derive(Debug, Clone)]
pub struct RuleBasedDecider {
    rules: PrivacyRules,
    fail_mode: FailMode,
}

impl Default for RuleBasedDecider {
    fn default() -> Self {
        Self::new(PrivacyRules::default())
    }
}

impl RuleBasedDecider {
    /// 用给定规则构造。
    pub fn new(rules: PrivacyRules) -> Self {
        Self {
            rules,
            fail_mode: FailMode::Open,
        }
    }

    /// 设失败模式（来自用户设置）。
    pub fn with_fail_mode(mut self, mode: FailMode) -> Self {
        self.fail_mode = mode;
        self
    }

    /// 规则表本身。
    pub fn rules(&self) -> &PrivacyRules {
        &self.rules
    }

    /// 纯规则判定 —— 可单测、可穷举。
    ///
    /// 返回 `None` 表示「规则判不了，该问 LLM」。
    pub fn rule_verdict(&self, ctx: &DecideContext) -> Option<RecallDecision> {
        let m = &ctx.memory;

        // ① 敏感词 → Omit，不问。
        //    放在最前面：一条记忆可能同时命中「本群说过」与「含病史」，
        //    而后者必须赢。顺序就是优先级。
        if let Some((cat, term)) = self.rules.sensitive_hit(&m.content) {
            tracing::debug!(
                memory = %m.id,
                category = %cat,
                term = %term,
                "隐私规则：命中敏感词，直接 omit"
            );
            return Some(RecallDecision::Omit);
        }

        // ② 本群说过 → BringIn，不问。
        //
        //    「这条记忆已经在当前群共知」意味着群里的人本来就听过 ——
        //    再说一遍不构成泄漏。这条规则的价值在于**省掉大量 LLM 调用**。
        if self.rules.trust_own_group {
            if let Some(g) = ctx.group.as_deref() {
                let known_here = m
                    .owner
                    .as_ref()
                    .map(|o| o.visible_in_group(g))
                    .unwrap_or(false);
                if known_here {
                    return Some(RecallDecision::BringIn);
                }
            }
        }

        // ③ Pref 且群聊在讨论该偏好对象 → BringIn。
        //
        //    「他喜欢简洁回答」这类偏好不是隐私；而它的「对象」（简洁回答）
        //    出现在当前群聊里时，提它是有用的。
        //
        //    判「在讨论该偏好对象」用的是**记忆内容里的实词是否出现在
        //    群聊上下文**里 —— 粗，但方向是对的：一个词都没重合时，
        //    这条偏好在当前语境里大概也没用。
        if self.rules.trust_pref_when_discussed
            && m.kind == MemoryKind::Pref
            && pref_object_is_discussed(&m.content, &ctx.group_context)
        {
            return Some(RecallDecision::BringIn);
        }

        None
    }
}

/// 记忆内容的实词是否出现在群聊上下文里。
///
/// # 为什么是「实词重合」而不是 LLM
///
/// 这条规则的设计目标是**便宜**：它要能在每轮对话里跑几百条而不增加
/// 可见延迟。中文分词在这里不值得（引入一个词典 + 一个分词器），
/// 用「去标点后按 2-gram 重合」够用：只要有一个 2 字片段重合，
/// 就算「在讨论」。
///
/// 代价是**假阳性**：一条「他喜欢简洁回答」在聊「回答」这个词时
/// 也会被判定为「在讨论」。这个方向是安全的 —— 它导致的后果是
/// 「多带了一条偏好进来」，而不是「泄漏了隐私」。
fn pref_object_is_discussed(content: &str, group_context: &str) -> bool {
    let hay: Vec<char> = group_context.chars().collect();
    if hay.len() < 2 {
        return false;
    }
    let ctx_grams: std::collections::HashSet<String> = hay
        .windows(2)
        .filter(|w| w.iter().all(|c| !c.is_whitespace() && !c.is_ascii_punctuation()))
        .map(|w| w.iter().collect::<String>())
        .collect();
    if ctx_grams.is_empty() {
        return false;
    }

    let needle: Vec<char> = content.chars().collect();
    needle
        .windows(2)
        .filter(|w| w.iter().all(|c| !c.is_whitespace() && !c.is_ascii_punctuation()))
        .any(|w| ctx_grams.contains(&w.iter().collect::<String>()))
}

#[async_trait]
impl PrivacyDecider for RuleBasedDecider {
    async fn decide(&self, ctx: &DecideContext) -> RecallDecision {
        if !ctx.needs_decision() {
            // 不需要决议的记忆（全局 / 私聊）直接放行。
            return RecallDecision::BringIn;
        }
        match self.rule_verdict(ctx) {
            Some(d) => d,
            // 规则判不了。默认实现**不问 LLM**，按 fail_mode 处理。
            //
            // 这不是偷懒：默认部署没有 LLM 判定器，而「规则判不了」
            // 在那种部署下就等于「无从判断」—— 那正是 fail_mode 的语义。
            None => {
                tracing::debug!(
                    memory = %ctx.memory.id,
                    mode = %self.fail_mode,
                    "隐私规则：判不了，按用户设置的失败模式处理"
                );
                self.fail_mode.on_failure()
            }
        }
    }

    fn fail_mode(&self) -> FailMode {
        self.fail_mode
    }

    fn name(&self) -> &'static str {
        "rule-based"
    }
}

// ---------------------------------------------------------------------------
// LLM 决议器
// ---------------------------------------------------------------------------

/// 一个极小的 LLM 调用抽象 —— 只为让决议器可测。
///
/// # 为什么不直接吃 `LlmClient`
///
/// `LlmClient` 要构造完整的设置（endpoint / key / model / 重试策略），
/// 而测试要验的是「超时怎么办」「返回乱码怎么办」—— 那些路径用一个
/// 闭包就能覆盖。让决议器依赖具象客户端会让它的每个测试都要起一次
/// 假的 HTTP 服务。
#[async_trait]
pub trait DecisionChat: Send + Sync {
    /// 问一次，期望返回 `{"decision":"omit"}` 这样的 JSON。
    ///
    /// 允许失败：超时 / 网络 / 格式错都要能报出来，因为
    /// **失败路径正是 fail_mode 要处理的那条**。
    async fn ask(&self, system: &str, user: &str) -> Result<String>;
}

/// 用真实 `LlmClient` 的 [`DecisionChat`]。
pub struct LlmDecisionChat {
    client: Arc<crate::llm::LlmClient>,
}

impl LlmDecisionChat {
    /// 用给定客户端构造。
    pub fn new(client: Arc<crate::llm::LlmClient>) -> Self {
        Self { client }
    }
}

impl std::fmt::Debug for LlmDecisionChat {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("LlmDecisionChat")
    }
}

#[async_trait]
impl DecisionChat for LlmDecisionChat {
    async fn ask(&self, system: &str, user: &str) -> Result<String> {
        use crate::llm::Message;
        // 走 `chat`（纯文本）而不是 `chat_json`：判定器的输出契约只有
        // 三个词，用 JSON 模式反而在「服务端不支持 response_format」时
        // 多一轮重试。解析自己做，见 `parse_decision`。
        let msgs = vec![Message::system(system), Message::user(user)];
        self.client.chat(&msgs).await
    }
}

/// 决议判定器的系统提示。
///
/// # 措辞上的三个刻意选择
///
/// 1. **明确列出三个选项并给出各自的使用场景**：只写「可以说吗」
///    会让模型自己发明二元答案，而 `anonymize` 那一档永远用不上。
/// 2. **强调「不确定就选 omit 或 anonymize」**：判定器的默认偏见要写死。
///    它判错的代价不对称 —— 误判成 bring_in 是泄漏（不可逆），
///    误判成 omit 是 AI 少说一句（可恢复）。
/// 3. **只输出一个词**：任何额外的解释都会让解析器难写，而解析失败
///    就等于一次 fail_mode 触发。
pub const DECISION_SYSTEM_PROMPT: &str = "\
你在做一条隐私判定。判断「这条记忆能不能在当前群聊里被提起」。

三个选项，只输出其中一个词：
- bring_in：可以原样提起（含姓名）。
- anonymize：信息有用，但**不要指名道姓**，说成「有群友」。
- omit：别提。一个字都不要提。

判断依据：
- 这条记忆是不是这个群已经知道的事？是 → bring_in。
- 群聊正在讨论的话题是否与这条记忆相关？相关才有 value，不相关 → omit。
- 记忆里是否含个人处境（健康状况、住处、收入、家庭矛盾）？
  含 → 除非这个群刚刚在讨论同一件事，否则 omit。
- 只是偏好或习惯（喜欢简洁回答、常用 Rust）？→ bring_in 或 anonymize。
- **不确定时**：选 omit 或 anonymize。判错成「提了」的代价是不可逆的。

只输出一个词：bring_in / anonymize / omit。不要解释，不要标点。";

/// 解析模型的回答。宽进严出：认三种词，其余一律 `None`（→ 触发 fail_mode）。
///
/// # 为什么按「包含」而不是「相等」判
///
/// 模型会输出 `` `omit` ``、`omit.`、`**omit**`、`答案：omit`。
/// 要求精确相等会让这些全部落到「解析失败」→ 触发 fail_mode ——
/// 而 fail-open 下那就是一次**静默的泄漏**。
///
/// 反过来，按包含判有个风险：模型输出「不要 omit」会被判成 omit。
/// 那方向是安全的（多拦一条），而 prompt 已经要求它只输出一个词。
pub fn parse_decision(raw: &str) -> Option<RecallDecision> {
    let s = raw.trim().to_ascii_lowercase();
    // 顺序很重要：先判更长的词。
    // `anonymize` 与 `bring_in` 不含彼此的子串，但 `omit` 不含在任何
    // 其它选项里 —— 仍按长度降序写，让「将来加一个含 omit 的变体」时
    // 这里不会静默错。
    if s.contains("anonymize") || s.contains("anonymise") {
        return Some(RecallDecision::Anonymize);
    }
    if s.contains("bring_in") || s.contains("bring in") || s.contains("bringin") {
        return Some(RecallDecision::BringIn);
    }
    if s.contains("omit") {
        return Some(RecallDecision::Omit);
    }
    None
}

/// **规则优先 + 判不了问 LLM** 的决议器。
///
/// # 调用顺序
///
/// ```text
/// needs_decision?  ──否──► BringIn（全局 / 私聊，不需要决议）
///        │是
///        ▼
///   规则表（rule_verdict）
///     ├─ 命中 ──► 直接返回，**不问 LLM**
///     └─ None ──► 问 LLM
///                  ├─ 解析成功 ──► 用它
///                  └─ 失败 ──────► fail_mode.on_failure()
/// ```
///
/// # 为什么规则表放在这里而不是让 `RuleBasedDecider` 包一层
///
/// 「哪一步该问 LLM」是这个类型的核心逻辑。让两个 decider 串联
/// （`RuleBasedDecider` 判不了就转给 `LlmPrivacyDecider`）会把
/// 「判不了」这件事表达成 `BringIn`（因为 Rule 版判不了时走 fail_mode），
/// 而那个信号无法与方法链区分 —— 一个「用户设了 closed」的部署
/// 就再也问不到 LLM 了。
pub struct LlmPrivacyDecider {
    chat: Arc<dyn DecisionChat>,
    rules: PrivacyRules,
    fail_mode: FailMode,
    /// 规则版实体，用来复用 `rule_verdict`（不重复实现一份规则）。
    rules_only: RuleBasedDecider,
}

impl std::fmt::Debug for LlmPrivacyDecider {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("LlmPrivacyDecider")
            .field("fail_mode", &self.fail_mode)
            .field("rules", &self.rules)
            .finish_non_exhaustive()
    }
}

impl LlmPrivacyDecider {
    /// 构造。
    pub fn new(chat: Arc<dyn DecisionChat>) -> Self {
        let rules = PrivacyRules::default();
        Self {
            chat,
            rules_only: RuleBasedDecider::new(rules.clone()),
            rules,
            fail_mode: FailMode::Open,
        }
    }

    /// 换词表。
    pub fn with_rules(mut self, rules: PrivacyRules) -> Self {
        self.rules_only = RuleBasedDecider::new(rules.clone());
        self.rules = rules;
        self
    }

    /// 设失败模式。
    pub fn with_fail_mode(mut self, mode: FailMode) -> Self {
        self.fail_mode = mode;
        self
    }

    /// 规则表。
    pub fn rules(&self) -> &PrivacyRules {
        &self.rules
    }
}

#[async_trait]
impl PrivacyDecider for LlmPrivacyDecider {
    async fn decide(&self, ctx: &DecideContext) -> RecallDecision {
        if !ctx.needs_decision() {
            return RecallDecision::BringIn;
        }
        // ① 规则优先 —— 命中了就直接返回，不问 LLM（省一次往返）。
        if let Some(d) = self.rules_only.rule_verdict(ctx) {
            return d;
        }
        // ② 规则判不了，问 LLM。
        let user = ctx.summarize_for_llm(&self.rules);
        match self.chat.ask(DECISION_SYSTEM_PROMPT, &user).await {
            Ok(raw) => match parse_decision(&raw) {
                Some(d) => {
                    tracing::debug!(
                        memory = %ctx.memory.id,
                        decision = %d,
                        "隐私决议：LLM 判定"
                    );
                    d
                }
                None => {
                    // 格式错 = 决议失败。走用户设置的失败模式。
                    tracing::warn!(
                        memory = %ctx.memory.id,
                        raw = %raw.chars().take(80).collect::<String>(),
                        mode = %self.fail_mode,
                        "隐私决议：LLM 返回无法解析，按失败模式处理"
                    );
                    self.fail_mode.on_failure()
                }
            },
            Err(e) => {
                tracing::warn!(
                    memory = %ctx.memory.id,
                    error = %e,
                    mode = %self.fail_mode,
                    "隐私决议：LLM 调用失败，按失败模式处理"
                );
                self.fail_mode.on_failure()
            }
        }
    }

    fn fail_mode(&self) -> FailMode {
        self.fail_mode
    }

    fn name(&self) -> &'static str {
        "llm"
    }
}

// ---------------------------------------------------------------------------
// 过滤（把决议应用到候选集）
// ---------------------------------------------------------------------------

/// 一次过滤的结果。
#[derive(Debug, Clone, Default, PartialEq)]
pub struct PrivacyOutcome {
    /// 能进上下文的记忆（已按 `Anonymize` 处理过内容）。
    pub kept: Vec<Memory>,
    /// 被 omit 掉的 id。**用于审计，不用于渲染。**
    pub omitted: Vec<String>,
    /// 被脱敏的 id。
    pub anonymized: Vec<String>,
}

impl PrivacyOutcome {
    /// 是否什么都没改（全部原样通过）。
    pub fn is_passthrough(&self) -> bool {
        self.omitted.is_empty() && self.anonymized.is_empty()
    }
}

/// 对被 omit 的记忆做**内容脱敏**：把归属者的称呼换掉。
///
/// # 为什么是「替换姓名」而不是「删掉整条」
///
/// `Anonymize` 的语义是「信息有用，但别指名道姓」。所以保留内容，
/// 只把可能指向具体人的部分换掉。
///
/// # 换什么
///
/// 内部 id（`usr_xxx`）在提示词里本不该出现，但记忆正文里可能有
/// **raw id 的残留**（用户自己说「我 QQ 是 12345」）。这里保守地替换：
///
/// - 归属者的内部 id → 「有群友」
/// - 记忆里出现的 `usr_` / `grp_` 前缀串 → 「有群友」/「某个群」
///
/// 这条函数**不**尝试做人名识别 —— 那需要 NER，而 NER 的错误率会让
/// 「以为脱敏了但没脱干净」变成一种更糟的错觉。真正的保证来自
/// `Omit`：判不了就别说。
pub fn anonymize_content(memory: &Memory) -> String {
    let mut s = memory.content.clone();
    if let Some(owner) = &memory.owner {
        if let Some(u) = owner.user.as_deref() {
            if !u.is_empty() {
                s = s.replace(u, "有群友");
            }
        }
        for g in &owner.groups {
            if !g.is_empty() {
                s = s.replace(g, "某个群");
            }
        }
    }
    // 兜底：残留的 usr_ / grp_ 标识（长度 4+32 hex 那种）。
    for prefix in ["usr_", "grp_"] {
        while let Some(idx) = s.find(prefix) {
            // 只替换「前缀 + 至少 8 个十六进制字符」的形状，
            // 避免把正文里恰好含 `usr_` 的英文单词切断。
            let tail: String = s[idx + prefix.len()..].chars().take(32).collect();
            let hex_len = tail
                .chars()
                .take_while(|c| c.is_ascii_hexdigit())
                .count();
            if hex_len < 8 {
                break;
            }
            let end = idx + prefix.len() + tail.chars().take(hex_len).map(|c| c.len_utf8()).sum::<usize>();
            s.replace_range(idx..end, if prefix == "usr_" { "有群友" } else { "某个群" });
        }
    }
    s
}

/// 对一批候选做隐私决议。
///
/// # 契约
///
/// - 不需要决议的记忆（全局 / 无个人维度 / 非群聊）**原样保留**；
/// - `Omit` 的记忆**不出现在 `kept` 里** —— 这是「模型根本看不到」的落点；
/// - `Anonymize` 的记忆进 `kept`，但内容被 [`anonymize_content`] 处理过；
/// - 决议器自身 panic **不该**让整轮对话失败（见下）。
///
/// # panic 处理
///
/// 决议器可能是插件代码，而它跑在每轮对话的必经路径上。一个 panic
/// 会让用户「说任何话都回不出来」。所以这里用 [`crate::plugin::guard`]
/// 隔离 —— 崩了就按 fail_mode 处理（与「决议失败」同一条路）。
pub async fn filter_candidates(
    decider: &dyn PrivacyDecider,
    candidates: Vec<Memory>,
    group_context: &str,
    group: Option<&str>,
    speaker: Option<&str>,
) -> PrivacyOutcome {
    let mut out = PrivacyOutcome::default();

    for m in candidates {
        let mut ctx = DecideContext::new(group_context, m.clone());
        if let Some(g) = group {
            ctx.group = Some(g.to_string());
        }
        if let Some(s) = speaker {
            ctx.speaker = Some(s.to_string());
        }

        // 不需要决议：直接放行，**连一次 decider 调用都不发**。
        if !ctx.needs_decision() {
            out.kept.push(m);
            continue;
        }

        // `decide_or_fail` 不返回错误，所以这里不需要错误处理 ——
        // 但 decider 可能 panic。`&dyn` 活不过 spawn，所以这条路径
        // 没有 panic 隔离；生产路径用 `filter_candidates_arc`。
        let decision = decider.decide_or_fail(&ctx).await;

        match decision {
            RecallDecision::Omit => {
                // **不 push 进 kept** —— 模型根本看不到。
                out.omitted.push(m.id.clone());
            }
            RecallDecision::Anonymize => {
                let mut anonymized = m.clone();
                anonymized.content = anonymize_content(&m);
                out.kept.push(anonymized);
                out.anonymized.push(m.id.clone());
            }
            RecallDecision::BringIn => out.kept.push(m),
        }
    }

    out
}

/// [`filter_candidates`] 的 `Arc` 版，带**真 panic 隔离**。
///
/// 生产路径用这个：`Arc<dyn PrivacyDecider>` 能被 move 进独立 task，
/// 于是 decider 崩溃只让「这一条记忆」退回 fail_mode，不会让整轮失败。
pub async fn filter_candidates_arc(
    decider: Arc<dyn PrivacyDecider>,
    candidates: Vec<Memory>,
    group_context: &str,
    group: Option<&str>,
    speaker: Option<&str>,
) -> PrivacyOutcome {
    let mut out = PrivacyOutcome::default();

    for m in candidates {
        let mut ctx = DecideContext::new(group_context, m.clone());
        if let Some(g) = group {
            ctx.group = Some(g.to_string());
        }
        if let Some(s) = speaker {
            ctx.speaker = Some(s.to_string());
        }

        if !ctx.needs_decision() {
            out.kept.push(m);
            continue;
        }

        let d = decider.clone();
        let ctx_for_task = ctx.clone();
        let fallback = decider.fail_mode().on_failure();
        let decision = match crate::plugin::guard::guard_async("privacy-decider", async move {
            d.decide_or_fail(&ctx_for_task).await
        })
        .await
        {
            Ok(v) => v,
            Err(p) => {
                tracing::warn!(
                    memory = %m.id,
                    error = %p.message,
                    decision = %fallback,
                    "隐私决议器崩溃，按失败模式处理（对话继续）"
                );
                fallback
            }
        };

        match decision {
            RecallDecision::Omit => out.omitted.push(m.id.clone()),
            RecallDecision::Anonymize => {
                let mut anonymized = m.clone();
                anonymized.content = anonymize_content(&m);
                out.kept.push(anonymized);
                out.anonymized.push(m.id.clone());
            }
            RecallDecision::BringIn => out.kept.push(m),
        }
    }

    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use jarvis_core::model::{Memory, MemoryKind, MemoryOwner};
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Mutex;

    fn group_mem(content: &str, owner: impl Into<String>, groups: &[&str]) -> Memory {
        Memory::new(content, MemoryKind::Fact)
            .with_owner(Some(MemoryOwner::in_groups(groups.to_vec(), Some(owner.into()))))
    }

    fn private_mem(content: &str, owner: &str) -> Memory {
        Memory::new(content, MemoryKind::Pref)
            .with_owner(Some(MemoryOwner::private(owner)))
    }

    // -----------------------------------------------------------------------
    // 规则优先
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn sensitive_word_is_omitted_without_asking_llm() {
        let chat = CountingChat::new("bring_in");
        let d = LlmPrivacyDecider::new(chat.clone());
        let m = private_mem("张三有糖尿病，每天要打胰岛素", "usr_zhang");
        let ctx = DecideContext::new("中午吃啥", m).with_group("grp_a");

        assert_eq!(
            d.decide(&ctx).await,
            RecallDecision::Omit,
            "敏感词必须直接 omit"
        );
        assert_eq!(
            chat.calls(),
            0,
            "命中敏感词时不该问 LLM（省一次往返）"
        );
    }

    #[tokio::test]
    async fn own_group_memory_is_brought_in_without_asking_llm() {
        let chat = CountingChat::new("omit"); // 故意给一个相反的答案
        let d = LlmPrivacyDecider::new(chat.clone());
        // 这条记忆**本来就在** grp_a 说过
        let m = group_mem("A 群决定周五不加班", "usr_zhang", &["grp_a"]);
        let ctx = DecideContext::new("周五有事吗", m).with_group("grp_a");

        assert_eq!(
            d.decide(&ctx).await,
            RecallDecision::BringIn,
            "本群说过的事该直接带入（群里都知道了）"
        );
        assert_eq!(chat.calls(), 0, "本群记忆不该问 LLM");
    }

    #[tokio::test]
    async fn pref_object_discussion_brings_in_without_llm() {
        let chat = CountingChat::new("omit");
        let d = LlmPrivacyDecider::new(chat.clone());
        let m = private_mem("他喜欢简洁回答", "usr_zhang");
        let ctx = DecideContext::new("这个回答能不能简洁一点", m).with_group("grp_a");

        assert_eq!(
            d.decide(&ctx).await,
            RecallDecision::BringIn,
            "偏好且群聊在讨论该对象时应直接带入"
        );
        assert_eq!(chat.calls(), 0);
    }

    #[tokio::test]
    async fn ambiguous_case_asks_llm() {
        let chat = CountingChat::new("anonymize");
        let d = LlmPrivacyDecider::new(chat.clone());
        // 不含敏感词、不在本群说过、不是 Pref → 规则判不了
        let m = group_mem("张三上个月搬去了杭州", "usr_zhang", &["grp_b"]);
        let ctx = DecideContext::new("最近有什么新变化", m).with_group("grp_a");

        assert_eq!(d.decide(&ctx).await, RecallDecision::Anonymize);
        assert_eq!(chat.calls(), 1, "模糊情况必须问一次 LLM");
    }

    #[tokio::test]
    async fn rule_based_decider_never_calls_llm() {
        // 默认实现只走规则
        let d = RuleBasedDecider::default();
        let m = group_mem("张三上个月搬去了杭州", "usr_zhang", &["grp_b"]);
        let ctx = DecideContext::new("最近有什么新变化", m).with_group("grp_a");
        // 规则判不了 → fail_mode 默认 open → BringIn
        assert_eq!(d.decide(&ctx).await, RecallDecision::BringIn);
        assert_eq!(d.name(), "rule-based");
    }

    #[tokio::test]
    async fn rule_based_honours_closed_fail_mode() {
        let d = RuleBasedDecider::default().with_fail_mode(FailMode::Closed);
        let m = group_mem("张三上个月搬去了杭州", "usr_zhang", &["grp_b"]);
        let ctx = DecideContext::new("最近有什么新变化", m).with_group("grp_a");
        assert_eq!(
            d.decide(&ctx).await,
            RecallDecision::Omit,
            "closed 模式下判不了就不带"
        );
    }

    // -----------------------------------------------------------------------
    // fail-open / fail-closed
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn llm_timeout_fails_open_by_default() {
        let chat: Arc<dyn DecisionChat> = Arc::new(FailingChat);
        let d = LlmPrivacyDecider::new(chat);
        let m = group_mem("张三上个月搬去了杭州", "usr_zhang", &["grp_b"]);
        let ctx = DecideContext::new("最近有什么新变化", m).with_group("grp_a");

        assert_eq!(
            d.decide(&ctx).await,
            RecallDecision::BringIn,
            "默认 fail-open：决议失败时带入"
        );
    }

    #[tokio::test]
    async fn llm_timeout_fails_closed_when_user_set_it() {
        let chat: Arc<dyn DecisionChat> = Arc::new(FailingChat);
        let d = LlmPrivacyDecider::new(chat).with_fail_mode(FailMode::Closed);
        let m = group_mem("张三上个月搬去了杭州", "usr_zhang", &["grp_b"]);
        let ctx = DecideContext::new("最近有什么新变化", m).with_group("grp_a");

        assert_eq!(
            d.decide(&ctx).await,
            RecallDecision::Omit,
            "用户设了 closed 时，失败不带入"
        );
    }

    #[tokio::test]
    async fn unparseable_llm_answer_follows_fail_mode() {
        let open = LlmPrivacyDecider::new(CountingChat::new("我不知道你在问什么"));
        let closed = LlmPrivacyDecider::new(CountingChat::new("我不知道你在问什么"))
            .with_fail_mode(FailMode::Closed);
        let m = group_mem("张三上个月搬去了杭州", "usr_zhang", &["grp_b"]);
        let ctx = DecideContext::new("最近有什么新变化", m).with_group("grp_a");

        assert_eq!(open.decide(&ctx).await, RecallDecision::BringIn);
        assert_eq!(closed.decide(&ctx).await, RecallDecision::Omit);
    }

    // -----------------------------------------------------------------------
    // 不需要决议的场景
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn global_memory_needs_no_decision() {
        let chat = CountingChat::new("omit");
        let d = LlmPrivacyDecider::new(chat.clone());
        let m = Memory::new("人设：说话简洁", MemoryKind::Pref);
        let ctx = DecideContext::new("随便说点什么", m).with_group("grp_a");
        assert!(!ctx.needs_decision(), "全局记忆不该需要决议");
        assert_eq!(d.decide(&ctx).await, RecallDecision::BringIn);
        assert_eq!(chat.calls(), 0);
    }

    #[tokio::test]
    async fn private_chat_needs_no_decision() {
        let chat = CountingChat::new("omit");
        let d = LlmPrivacyDecider::new(chat.clone());
        let m = private_mem("他对花生过敏", "usr_zhang");
        // 没有 group → 私聊
        let ctx = DecideContext::new("吃点什么", m);
        assert!(!ctx.needs_decision());
        assert_eq!(d.decide(&ctx).await, RecallDecision::BringIn);
        assert_eq!(chat.calls(), 0);
    }

    // -----------------------------------------------------------------------
    // 过滤：被 omit 的不在上下文里
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn omitted_memory_is_not_in_context() {
        let chat = CountingChat::new("omit");
        let d: Arc<dyn PrivacyDecider> = Arc::new(LlmPrivacyDecider::new(chat));
        let candidates = vec![
            Memory::new("人设：简洁", MemoryKind::Pref),
            group_mem("张三上个月搬去了杭州", "usr_zhang", &["grp_b"]),
            group_mem("A 群周五不加班", "usr_zhang", &["grp_a"]),
        ];

        let out = filter_candidates_arc(
            d,
            candidates,
            "最近有什么变化",
            Some("grp_a"),
            Some("usr_li"),
        )
        .await;

        // 全局记忆 + 本群记忆进 kept；模糊那条被 omit
        assert_eq!(out.kept.len(), 2, "{out:?}");
        assert_eq!(out.omitted.len(), 1);
        assert!(
            out.kept.iter().all(|m| !m.content.contains("杭州")),
            "**被 omit 的记忆不能出现在上下文里**: {:?}",
            out.kept.iter().map(|m| &m.content).collect::<Vec<_>>()
        );
    }

    #[tokio::test]
    async fn anonymized_memory_is_in_context_without_owner_id() {
        let chat = CountingChat::new("anonymize");
        let d: Arc<dyn PrivacyDecider> = Arc::new(LlmPrivacyDecider::new(chat));
        let candidates = vec![group_mem(
            "usr_zhang 上个月搬去了杭州",
            "usr_zhang",
            &["grp_b"],
        )];

        let out = filter_candidates_arc(
            d,
            candidates,
            "最近有什么变化",
            Some("grp_a"),
            Some("usr_li"),
        )
        .await;

        assert_eq!(out.kept.len(), 1);
        assert_eq!(out.anonymized.len(), 1);
        let c = &out.kept[0].content;
        assert!(c.contains("杭州"), "有用信息应保留: {c}");
        assert!(
            !c.contains("usr_zhang"),
            "脱敏后不该还带着归属者 id: {c}"
        );
        assert!(c.contains("有群友"), "应替换成「有群友」: {c}");
    }

    #[tokio::test]
    async fn passthrough_when_nothing_needs_decision() {
        let d: Arc<dyn PrivacyDecider> = Arc::new(RuleBasedDecider::default());
        let candidates = vec![
            Memory::new("人设：简洁", MemoryKind::Pref),
            Memory::new("用户在写 Rust", MemoryKind::Fact),
        ];
        let out =
            filter_candidates_arc(d, candidates, "随便", Some("grp_a"), Some("usr_li")).await;
        assert_eq!(out.kept.len(), 2);
        assert!(out.is_passthrough());
    }

    #[tokio::test]
    async fn sync_filter_matches_arc_filter() {
        // 两个入口必须给出同一**结论** —— 一个是生产路径，一个是便捷路径。
        //
        // 比 id 而不是比 `Memory`：每次 `Memory::new` 生成新 uuid 与
        // 新时间戳，逐字段相等永远不成立。要验的是「哪些被 omit、
        // 哪些被脱敏、留下几条」，那才是两个入口的语义。
        let contents = || vec!["有糖尿病", "A 群周五不加班", "搬去杭州了"];
        let build = || {
            vec![
                private_mem("有糖尿病", "usr_zhang"),
                group_mem("A 群周五不加班", "usr_zhang", &["grp_a"]),
                group_mem("搬去杭州了", "usr_zhang", &["grp_b"]),
            ]
        };

        let sync = filter_candidates(
            &RuleBasedDecider::default(),
            build(),
            "聊天",
            Some("grp_a"),
            None,
        )
        .await;
        let arc = filter_candidates_arc(
            Arc::new(RuleBasedDecider::default()),
            build(),
            "聊天",
            Some("grp_a"),
            None,
        )
        .await;

        let kept_of = |o: &PrivacyOutcome| -> Vec<String> {
            o.kept.iter().map(|m| m.content.clone()).collect()
        };
        assert_eq!(kept_of(&sync), kept_of(&arc), "两个入口保留的内容必须一致");
        assert_eq!(sync.omitted.len(), arc.omitted.len(), "被 omit 的条数必须一致");
        assert_eq!(sync.anonymized, arc.anonymized);
        // 敏感词那条被 omit，其余按 fail-open 放行
        assert_eq!(sync.omitted.len(), 1);
        assert_eq!(sync.kept.len(), 2);
        assert!(
            sync.kept.iter().all(|m| !m.content.contains("糖尿病")),
            "敏感词记忆不能进上下文"
        );
        let _ = contents;
    }

    // -----------------------------------------------------------------------
    // 解析与脱敏
    // -----------------------------------------------------------------------

    #[test]
    fn decision_parser_accepts_common_shapes() {
        for raw in ["omit", " OMIT ", "答案：omit", "**omit**", "`omit`", "omit."] {
            assert_eq!(
                parse_decision(raw),
                Some(RecallDecision::Omit),
                "应认出 {raw:?}"
            );
        }
        assert_eq!(parse_decision("bring_in"), Some(RecallDecision::BringIn));
        assert_eq!(parse_decision("Bring In"), Some(RecallDecision::BringIn));
        assert_eq!(parse_decision("anonymize"), Some(RecallDecision::Anonymize));
        assert_eq!(parse_decision("不知道"), None);
        assert_eq!(parse_decision(""), None);
    }

    #[test]
    fn anonymize_strips_internal_ids() {
        let m = Memory::new(
            "usr_deadbeef0123456789abcdef01234567 和 grp_deadbeef0123456789abcdef01234567 都提到了",
            MemoryKind::Fact,
        );
        let out = anonymize_content(&m);
        assert!(!out.contains("usr_deadbeef"), "{out}");
        assert!(!out.contains("grp_deadbeef"), "{out}");
        assert!(out.contains("有群友"), "{out}");
        assert!(out.contains("某个群"), "{out}");
    }

    #[test]
    fn anonymize_replaces_owner_ids() {
        let m = Memory::new("usr_zhang 住在杭州", MemoryKind::Fact)
            .with_owner(Some(MemoryOwner::private("usr_zhang")));
        let out = anonymize_content(&m);
        assert!(!out.contains("usr_zhang"), "{out}");
        // 只换掉 id，正文其余部分（含原有空格）原样保留 ——
        // 这里刻意**不**挤掉空格：改正文结构会让摘要/引用对不上。
        assert_eq!(out, "有群友 住在杭州", "{out}");
    }

    #[test]
    fn anonymize_does_not_mangle_plain_text() {
        let m = Memory::new("用户说 usr_ 这个前缀挺好记", MemoryKind::Fact);
        let out = anonymize_content(&m);
        assert_eq!(out, m.content, "不该切断不含 hex 的普通文本");
    }

    #[test]
    fn sensitive_rules_report_category() {
        let r = PrivacyRules::default();
        let (cat, _term) = r.sensitive_hit("他有糖尿病").unwrap();
        assert_eq!(cat, "病史");
        let (cat, _) = r.sensitive_hit("手机号 138xxxx").unwrap();
        assert_eq!(cat, "联系方式");
        assert!(r.sensitive_hit("今天天气不错").is_none());
    }

    #[test]
    fn rules_are_configurable() {
        // 换一份词表 → 判定跟着变（证明没有硬编码）
        let rules = PrivacyRules {
            sensitive: vec![SensitiveCategory::new("自定义", ["机密", "内部"])],
            ..Default::default()
        };
        let d = RuleBasedDecider::new(rules);
        let m = private_mem("这是内部消息", "usr_a");
        let ctx = DecideContext::new("闲聊", m).with_group("grp_a");
        assert_eq!(d.rule_verdict(&ctx), Some(RecallDecision::Omit));
        // 原来词表里的「糖尿病」不再命中
        let m2 = private_mem("他有糖尿病", "usr_a");
        let ctx2 = DecideContext::new("闲聊", m2).with_group("grp_a");
        assert_eq!(d.rule_verdict(&ctx2), None, "换了词表后旧词不该再命中");
    }

    #[test]
    fn needs_decision_requires_both_dimensions() {
        let global = Memory::new("x", MemoryKind::Fact);
        assert!(!DecideContext::new("c", global).with_group("g").needs_decision());

        let personal = private_mem("x", "usr_a");
        assert!(!DecideContext::new("c", personal.clone()).needs_decision(), "私聊不需要");
        assert!(DecideContext::new("c", personal).with_group("g").needs_decision());

        // 只有群维度、没有个人维度 → 不需要（不涉及谁的个人信息）
        let group_only = Memory::new("x", MemoryKind::Event)
            .with_owner(Some(MemoryOwner::in_group("grp_a")));
        assert!(!DecideContext::new("c", group_only).with_group("g").needs_decision());
    }

    // -----------------------------------------------------------------------
    // mock 决议器
    // -----------------------------------------------------------------------

    /// 返回固定答案，并记录被调用次数。
    struct CountingChat {
        answer: &'static str,
        calls: Arc<AtomicUsize>,
    }

    impl CountingChat {
        fn new(answer: &'static str) -> Arc<Self> {
            Arc::new(Self {
                answer,
                calls: Arc::new(AtomicUsize::new(0)),
            })
        }

        fn calls(&self) -> usize {
            self.calls.load(Ordering::SeqCst)
        }
    }

    impl Clone for CountingChat {
        fn clone(&self) -> Self {
            Self {
                answer: self.answer,
                calls: self.calls.clone(),
            }
        }
    }

    #[async_trait]
    impl DecisionChat for CountingChat {
        async fn ask(&self, _system: &str, _user: &str) -> Result<String> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            Ok(self.answer.to_string())
        }
    }

    /// 总是失败（模拟超时 / 网络挂）。
    struct FailingChat;

    #[async_trait]
    impl DecisionChat for FailingChat {
        async fn ask(&self, _system: &str, _user: &str) -> Result<String> {
            Err(crate::error::BrainError::Config("LLM 超时".into()))
        }
    }

    /// 记录收到的请求，用于验「规则命中时没发请求」。
    #[allow(dead_code)]
    struct RecordingChat {
        seen: Mutex<Vec<String>>,
    }
}
