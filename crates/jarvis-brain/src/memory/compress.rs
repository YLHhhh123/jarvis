//! **记忆压缩**：`Full → Summary → Kernel`，以及多条 `Kernel` 的合并。
//!
//! # 为什么这个文件在 `jarvis-brain`
//!
//! 契约（[`jarvis_core::store::life::MemorySimplifier`]）在 core，
//! 实现在这里 —— 因为压缩要调 LLM，而 core **不能**依赖 LLM 客户端。
//! 这条分工与 [`super::privacy`] 完全一致，理由也完全一致：
//! core 是纯数据层，把 `reqwest` 拉进去会让「只读一个 SQLite 库」
//! 变成「必须能连外网」。
//!
//! # 与 `privacy` 的关系：同一个模式，两次使用
//!
//! ```text
//! privacy:   PrivacyDecider  ← RuleBasedDecider / LlmPrivacyDecider
//!                              └ 都吃一个极小的 DecisionChat
//! compress:  MemorySimplifier ← NoopSimplifier / LlmMemorySimplifier
//!                              └ 都吃一个极小的 SimplifyChat
//! ```
//!
//! 「不为一次判定拉起完整 `LlmClient`」这条理由在这里同样成立：
//! `LlmClient` 要构造完整的设置（endpoint / key / model / 重试策略），
//! 而测试要验的是「超时怎么办」「返回空怎么办」「返回比原文还长怎么办」
//! —— 那些路径用一个闭包就能覆盖。
//!
//! # 提示词设计：保什么、丢什么
//!
//! ## `Full → Summary`：保「谁、什么、关键约束」
//!
//! ```text
//! 原文：我之前跟你说过我对花生过敏，小学三年级的时候在学校食堂吃过一次
//!       花生酱三明治，结果全身起疹子差点送医院，从那以后就再也不敢碰了
//! 摘要：对花生严重过敏（曾因误食险些送医）
//! ```
//!
//! **丢掉**的：时间细节（小学三年级）、场景（学校食堂）、情绪
//! （再也不敢碰了 → 隐含在「严重」里）。
//!
//! **保住**的：过敏原（花生）、程度（严重）、后果（险些送医）。
//!
//! ## `Summary → Kernel`：只剩最核心的事实
//!
//! ```text
//! 内核：花生过敏（严重）
//! ```
//!
//! 连「曾因误食险些送医」都丢了 —— 那一档的用途是「让模型知道
//! 这个事实存在」，而不是「让模型复述细节」。
//!
//! ## 绝不能丢的四类
//!
//! 见 [`jarvis_core::store::life::key_tokens`]。提示词里把这四类写成
//! **硬约束**（不是「尽量」），因为丢否定词的后果是事故：
//! 「对花生过敏」压成「对花生」或「不过敏」，模型下一句就是
//! 「吃点花生没事」。
//!
//! # 失败路径
//!
//! 压缩失败（LLM 挂了 / 空返回 / 比原文长 / 丢关键信息）**不能丢记忆**。
//! 本模块的实现只负责「把 LLM 的原始回答交出去」，
//! **校验与「保持 Full 不动」的决策在 core**（[`jarvis_core::store::life::compress_one`]）。
//!
//! 这条分工是刻意的：校验必须能被穷举测试（不碰网络），
//! 而 LLM 调用必须能被测试替身替换。混在一起两件事都做不好。

use std::sync::Arc;

use async_trait::async_trait;
use jarvis_core::model::{Memory, MemoryKind, Resolution};
use jarvis_core::store::life::MemorySimplifier;
// 注意这里用的是 **core 的** `Result`，不是 brain 的。
//
// # 为什么
//
// `MemorySimplifier` 是 core 声明的 trait，它的签名写的是
// `core::error::Result<String>`（= `Result<String, CoreError>`）。
// brain 实现它时签名必须逐字匹配 —— 换一个错误类型不是「风格问题」，
// 是编译错误。
//
// 这个约束顺带产生了一个好的副作用：压缩器内部的错误类型与
// **core 侧校验器**一致，所以「LLM 失败」与「校验不过」两条路的
// 错误可以被同一个人处理，不必在中间翻译一次。
//
// brain 自己的 `BrainError` 在 [`LlmSimplifyChat`] 里被翻译成
// `CoreError::Invalid` —— 那一处翻译是唯一的边界。
use jarvis_core::error::Result;

// ---------------------------------------------------------------------------
// 极小的 LLM 调用抽象
// ---------------------------------------------------------------------------

/// 一次文本生成的抽象 —— 只为让压缩器可测。
///
/// # 为什么不直接吃 `LlmClient`
///
/// 与 [`super::privacy::DecisionChat`] 完全同一条理由。这里的测试要覆盖
/// 的失败形态还更多一种：**「模型返回了一段看起来合理但丢了否定词
/// 的摘要」** —— 那种情况只能靠 `FakeSimplifyChat` 直接吐出那段文本来造，
/// 没法靠一个真 LLM 稳定复现。
#[async_trait]
pub trait SimplifyChat: Send + Sync {
    /// 问一次。返回模型吐出的原始文本（**不经任何清洗**）。
    ///
    /// 允许失败：超时 / 网络 / 服务端错误都要能报出来 ——
    /// 那条路径正是「保持 Full 不动」要处理的那条。
    async fn ask(&self, system: &str, user: &str) -> Result<String>;
}

/// 用真实 `LlmClient` 的 [`SimplifyChat`]。
pub struct LlmSimplifyChat {
    client: Arc<crate::llm::LlmClient>,
}

impl LlmSimplifyChat {
    /// 用给定客户端构造。
    pub fn new(client: Arc<crate::llm::LlmClient>) -> Self {
        Self { client }
    }
}

impl std::fmt::Debug for LlmSimplifyChat {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("LlmSimplifyChat")
    }
}

#[async_trait]
impl SimplifyChat for LlmSimplifyChat {
    async fn ask(&self, system: &str, user: &str) -> Result<String> {
        use crate::llm::Message;
        // 走 `chat`（纯文本）而不是 `chat_json`：压缩的产物是一段自然语言，
        // 不是结构化数据。把它塞进 JSON 会让「模型在字符串里转义引号失败」
        // 变成一个额外的失败源，而那些失败与压缩质量无关。
        //
        // 代价：模型可能加一句「好的，这是压缩结果：」。
        // 那由 core 侧的 `compression_is_sane`（比例检查）拦下，
        // 而提示词里也明确要求「只输出压缩后的文本」。
        let msgs = vec![Message::system(system), Message::user(user)];
        // **唯一的错误类型边界**：brain 的 `BrainError` → core 的 `CoreError`。
        //
        // 折叠成 `Invalid` 而不是新加一个 core 错误变体：core 不该知道
        // 「LLM」这个概念存在（那正是分层）。而这条错误的用途只有
        // 「进日志 + 让 compress_one 走 Skipped」，`Invalid` 完全够。
        self.client
            .chat(&msgs)
            .await
            .map_err(|e| jarvis_core::error::CoreError::Invalid(format!("LLM 压缩失败: {e}")))
    }
}

// ---------------------------------------------------------------------------
// 提示词
// ---------------------------------------------------------------------------

/// `Full → Summary` 的系统提示。
///
/// # 措辞上的四个刻意选择
///
/// 1. **把「不能丢的四类」写成清单放在最前面**。放在后面的规则，
///    模型在长提示里会衰减掉。而这里的第一优先级就是「不丢信息」，
///    长度是第二优先级 —— 提示词必须反映这个顺序。
/// 2. **给出正反例**。只有一个抽象规则（「保留关键信息」）时，
///    模型会自己定义「关键」。两个具体例子（过敏 / 偏好）把它钉住。
/// 3. **明确说「只输出摘要本身」**。任何前言（「好的，压缩后：」）
///    都会让压缩率不达标（core 侧的比例检查会拒），而那是**白白浪费**
///    一次 LLM 往返。
/// 4. **不要求它数长度**。让模型数中文字数是它最不擅长的事之一。
///    长度由 core 侧的 `max_ratio` 判，模型只负责「简洁」。
pub const SUMMARY_SYSTEM_PROMPT: &str = "\
你在压缩一条记忆。把一段叙述压成摘要，只保留「谁、什么、关键约束」。

**绝对不能丢的四类信息**（丢了会造成真实事故）：
1. 否定词：不、没、别、无、未、禁、勿。\
「不吃辣」压成「吃辣」是严重错误，「对花生过敏」压成「对花生」或「不过敏」会害人。
2. 程度词：严重、轻微、偶尔、经常、绝不、完全。「严重过敏」不能只写「过敏」。
3. 数字：日期、剂量、次数、天数、型号。0.5mg、3 次、2024 年、X570 —— 全部照抄。
4. 专有名词：人名、地名、药名、食物名、产品型号。花生、青霉素、张三、5600X。

**可以丢的**：时间场景细节（「小学三年级的时候在学校食堂」）、
情绪与感叹（「再也不敢碰了」）、重复表述、铺垫与闲聊。

例子 1：
原文：我之前跟你说过我对花生过敏，小学三年级的时候在学校食堂吃过一次\
花生酱三明治，结果全身起疹子差点送医院，从那以后就再也不敢碰了
摘要：对花生严重过敏（曾因误食险些送医）

例子 2：
原文：我这人特别讨厌吃香菜，闻到味道就受不了，但是我挺喜欢吃甜的，\
尤其是蛋糕和冰淇淋，一周能吃四五次
摘要：讨厌香菜（闻味受不了）；喜欢甜食，每周 4~5 次

只输出摘要本身。不要写「摘要：」，不要解释，不要加引号。";

/// `Summary → Kernel` 的系统提示。
///
/// 比上一档更狠：只剩**核心事实**，连解释与后果都可以丢。
///
/// # 为什么这一档反而要强调「否定词仍不能丢」
///
/// 越是压缩，越容易把「不」这种单字当成冗余删掉 —— 而它恰恰是
/// 唯一一个能让语义反转的字。提示词在这里重复一遍那条规则，
/// 因为模型在「压到极致」的指令下会倾向于砍掉一切虚词。
pub const KERNEL_SYSTEM_PROMPT: &str = "\
你在把一条记忆压到极致。只留最核心的事实，一行，甚至几个关键词。

规则：
- 否定词仍然不能丢。「花生过敏（严重）」可以，「花生」不行。
- 程度词保留。「花生过敏（严重）」比「花生过敏」好 —— 括号里那三个字是关键。
- 数字照抄（剂量、次数、日期）。
- 去掉一切解释、后果、场景、情绪。

例子 1：
摘要：对花生严重过敏（曾因误食险些送医）
内核：花生过敏（严重）

例子 2：
摘要：讨厌香菜（闻味受不了）；喜欢甜食，每周 4~5 次
内核：不吃香菜；爱甜食（每周 4~5 次）

只输出内核本身。不要解释，不要加引号，不要换行。";

/// 合并多条 `Kernel` 的系统提示。
///
/// # 与压缩的关键差别：合并是**组织**，不是**丢弃**
///
/// 压缩允许丢信息（保留关键）；合并**一条都不许丢** —— 它只是把
/// 三条各说一件事的 Kernel 组织成一句更好读的话。
///
/// 所以提示词里明确写「每一条的事实都必须出现在结果里」，
/// 并给出一个带归类前缀的例子（「饮食：…」）。
pub const MERGE_SYSTEM_PROMPT: &str = "\
你在把同一个人的几条记忆要点合并成一条。这是**组织**信息，不是压缩 ——
每一条的事实都必须出现在结果里，一条都不许丢。

做法：
- 找出这些要点共同的类别（饮食、健康、技术偏好、作息……），用「类别：」开头。
- 用「；」分隔各条事实。
- **否定词、程度词、数字、专有名词全部照抄**，一个字都不能改。
- 不要新增原文没有的信息，不要解释，不要评价。

例子：
输入：
- 花生严重过敏
- 不吃香菜
- 喜欢甜食
输出：
饮食：花生严重过敏；不吃香菜；喜欢甜食

只输出合并后的那一行。不要解释，不要加引号。";

// ---------------------------------------------------------------------------
// LLM 压缩器
// ---------------------------------------------------------------------------

/// 用 LLM 做压缩与合并的 [`MemorySimplifier`]。
///
/// # 它只负责「问」与「拿到原始文本」
///
/// **不做校验**。校验（空/太长/丢关键信息）在 core 的
/// [`jarvis_core::store::life::compress_one`] 与 `merge_kernels` 里，
/// 因为它们必须能被穷举测试而不碰网络。
///
/// 这个分工有一个额外好处：本类型可以是一个**薄壳**，
/// 而它的每个测试都能用 [`SimplifyChat`] 的替身完全覆盖。
pub struct LlmMemorySimplifier {
    chat: Arc<dyn SimplifyChat>,
}

impl std::fmt::Debug for LlmMemorySimplifier {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("LlmMemorySimplifier")
    }
}

impl LlmMemorySimplifier {
    /// 构造。
    pub fn new(chat: Arc<dyn SimplifyChat>) -> Self {
        Self { chat }
    }

    /// 用真实 `LlmClient` 构造（生产路径）。
    pub fn from_client(client: Arc<crate::llm::LlmClient>) -> Self {
        Self::new(Arc::new(LlmSimplifyChat::new(client)))
    }
}

/// 记忆的**类型提示** —— 塞进 user 消息，让模型知道该保留什么。
///
/// # 为什么类型会影响压缩策略
///
/// - `Fact`：事实陈述，保留所有约束（「X570 主板」「Python 3.12」）。
/// - `Pref`：偏好，程度词最关键（「**特别**讨厌香菜」）。
/// - `Event`：一次经历，**时间与数字**最容易在这里被误删
///   （「上周三去了两次医院」）。
/// - `Task`：待办，**状态与截止**最关键（「明天之前」）。
///
/// 这一段是「让模型知道它在压什么」的最小成本做法 ——
/// 不写它，模型会用同一套标准压所有记忆，而 `Task` 的截止时间
/// 会被当成「场景细节」丢掉。
fn kind_hint(kind: MemoryKind) -> &'static str {
    match kind {
        MemoryKind::Fact => "这是一条事实。所有约束（型号、版本、条件）都要保留。",
        MemoryKind::Pref => "这是一条偏好。程度词（特别、有点、完全）最关键，不能丢。",
        MemoryKind::Event => "这是一次经历。时间、次数、数字最关键，不能丢。",
        MemoryKind::Task => "这是一条待办。状态（做完了没有）与截止时间最关键，不能丢。",
    }
}

/// 组装 `simplify` 的 user 消息。
///
/// 分成两段：类型提示 + 原文。用空行隔开 —— 那是模型区分
/// 「指令」与「待处理内容」最稳的方式（比 `###` 之类标记更不容易
/// 被原文里的内容混淆）。
fn simplify_user_message(memory: &Memory, target: Resolution) -> String {
    let directive = match target {
        Resolution::Summary => "把下面这条记忆压成摘要。",
        Resolution::Kernel => "把下面这条记忆压到极致（内核）。",
        // 不该发生（core 侧会拒），但写清楚比 panic 好。
        Resolution::Full => "下面这条记忆保持原样输出。",
    };
    format!(
        "{directive}\n{}\n\n原文：\n{}",
        kind_hint(memory.kind),
        memory.content
    )
}

/// 组装 `merge` 的 user 消息。
fn merge_user_message(memories: &[Memory]) -> String {
    let mut s = String::from("合并下面这些要点：\n");
    for (i, m) in memories.iter().enumerate() {
        s.push_str(&format!("{}. {}\n", i + 1, m.content.trim()));
    }
    s
}

#[async_trait]
impl MemorySimplifier for LlmMemorySimplifier {
    async fn simplify(&self, memory: &Memory, target: Resolution) -> Result<String> {
        let system = match target {
            Resolution::Summary => SUMMARY_SYSTEM_PROMPT,
            Resolution::Kernel => KERNEL_SYSTEM_PROMPT,
            // `Full` 不是压缩目标。返回原文（caller 的 sanity 检查会拒它，
            // 因为「没变短」），而不是报错 —— 「这个方向不该走」是调用方
            // 该判的事，实现方多抛一个错误只是噪音。
            Resolution::Full => return Ok(memory.content.clone()),
        };
        let user = simplify_user_message(memory, target);
        self.chat.ask(system, &user).await
    }

    async fn merge(&self, memories: &[Memory]) -> Result<String> {
        if memories.is_empty() {
            // 空输入返回空串。core 侧的 `merge_kernels` 会先把这种情况
            // 挡在 `should_merge` 之外，这里只是不让它变成 panic。
            return Ok(String::new());
        }
        let user = merge_user_message(memories);
        self.chat.ask(MERGE_SYSTEM_PROMPT, &user).await
    }

    fn name(&self) -> &'static str {
        "llm-memory-simplifier"
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    /// 记录调用的假 chat。`out` 决定它回什么。
    struct FakeChat {
        out: std::result::Result<String, String>,
        /// 每次调用的 `(system, user)` —— 用来断言提示词里有什么。
        seen: Mutex<Vec<(String, String)>>,
    }

    impl FakeChat {
        fn ok(s: &str) -> Self {
            Self {
                out: Ok(s.to_string()),
                seen: Mutex::new(Vec::new()),
            }
        }
        fn err(e: &str) -> Self {
            Self {
                out: Err(e.to_string()),
                seen: Mutex::new(Vec::new()),
            }
        }
        fn calls(&self) -> Vec<(String, String)> {
            self.seen.lock().unwrap().clone()
        }
    }

    #[async_trait]
    impl SimplifyChat for FakeChat {
        async fn ask(&self, system: &str, user: &str) -> Result<String> {
            self.seen
                .lock()
                .unwrap()
                .push((system.to_string(), user.to_string()));
            match &self.out {
                Ok(s) => Ok(s.clone()),
                // 用 core 的错误变体（与 `LlmSimplifyChat` 的边界一致）。
                Err(e) => Err(jarvis_core::error::CoreError::Invalid(format!(
                    "LLM 压缩失败: {e}"
                ))),
            }
        }
    }

    fn mem(content: &str, kind: MemoryKind) -> Memory {
        Memory::new(content, kind)
    }

    // -----------------------------------------------------------------------
    // 提示词内容
    // -----------------------------------------------------------------------

    #[test]
    fn summary_prompt_lists_the_four_protected_categories() {
        // 提示词必须显式列出四类「绝不能丢」的信息 —— 这是压缩质量的
        // 第一道防线（第二道是 core 侧的 token 检查）。
        for term in ["否定词", "程度词", "数字", "专有名词"] {
            assert!(
                SUMMARY_SYSTEM_PROMPT.contains(term),
                "摘要提示词应提到「{term}」"
            );
        }
        // 并且给出那条最关键的警告
        assert!(
            SUMMARY_SYSTEM_PROMPT.contains("不吃辣") || SUMMARY_SYSTEM_PROMPT.contains("不过敏"),
            "应给出「丢否定词会反转语义」的例子"
        );
        // 明确要求不要前言
        assert!(SUMMARY_SYSTEM_PROMPT.contains("只输出摘要本身"));
    }

    #[test]
    fn kernel_prompt_repeats_the_negation_rule() {
        // 越是压缩越容易砍虚词，所以这一档要再强调一次「不」不能丢。
        assert!(KERNEL_SYSTEM_PROMPT.contains("否定词仍然不能丢"));
        assert!(KERNEL_SYSTEM_PROMPT.contains("只输出内核本身"));
    }

    #[test]
    fn merge_prompt_says_organize_not_drop() {
        assert!(MERGE_SYSTEM_PROMPT.contains("一条都不许丢"));
        assert!(MERGE_SYSTEM_PROMPT.contains("组织"));
        // 给出带归类前缀的例子
        assert!(MERGE_SYSTEM_PROMPT.contains("饮食："));
    }

    // -----------------------------------------------------------------------
    // simplify
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn simplify_uses_summary_prompt_and_returns_raw_text() {
        let chat = Arc::new(FakeChat::ok("对花生严重过敏（曾因误食险些送医）"));
        let s = LlmMemorySimplifier::new(chat.clone());
        let m = mem(
            "我之前跟你说过我对花生过敏，小学三年级的时候在学校食堂吃过一次花生酱三明治",
            MemoryKind::Fact,
        );

        let out = s.simplify(&m, Resolution::Summary).await.unwrap();
        assert_eq!(out, "对花生严重过敏（曾因误食险些送医）");

        let calls = chat.calls();
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0].0, SUMMARY_SYSTEM_PROMPT);
        // user 消息里既有指令也有原文
        assert!(calls[0].1.contains("压成摘要"));
        assert!(calls[0].1.contains("花生过敏"));
    }

    #[tokio::test]
    async fn simplify_kernel_uses_kernel_prompt() {
        let chat = Arc::new(FakeChat::ok("花生过敏（严重）"));
        let s = LlmMemorySimplifier::new(chat.clone());
        let m = mem("对花生严重过敏", MemoryKind::Fact);
        let out = s.simplify(&m, Resolution::Kernel).await.unwrap();
        assert_eq!(out, "花生过敏（严重）");
        assert_eq!(chat.calls()[0].0, KERNEL_SYSTEM_PROMPT);
    }

    #[tokio::test]
    async fn simplify_with_full_target_returns_original_without_calling_llm() {
        let chat = Arc::new(FakeChat::ok("不该被用到"));
        let s = LlmMemorySimplifier::new(chat.clone());
        let m = mem("原文", MemoryKind::Fact);
        let out = s.simplify(&m, Resolution::Full).await.unwrap();
        assert_eq!(out, "原文");
        assert!(
            chat.calls().is_empty(),
            "目标是 Full 时不该浪费一次 LLM 往返"
        );
    }

    #[tokio::test]
    async fn llm_error_propagates_as_err() {
        // 失败必须冒泡成 Err —— core 侧靠它走「保持 Full 不动」那条路。
        // 如果这里把错误吞掉返回一个空串，core 会把它当成「模型返回空」，
        // 结论一样但日志里看不出是「LLM 挂了」还是「模型摆烂」。
        let chat = Arc::new(FakeChat::err("connection reset"));
        let s = LlmMemorySimplifier::new(chat);
        let m = mem("原文内容", MemoryKind::Fact);
        let err = s.simplify(&m, Resolution::Summary).await.unwrap_err();
        let msg = err.to_string();
        // 错误信息里必须能看出「是 LLM 那一层挂的」，而不是一个光秃秃的
        // 「参数非法」。这条断言守的是可诊断性。
        assert!(
            msg.contains("LLM 压缩失败") && msg.contains("connection reset"),
            "错误应可辨认: {msg}"
        );
    }

    #[tokio::test]
    async fn kind_hint_is_injected_into_user_message() {
        for (kind, expect) in [
            (MemoryKind::Fact, "约束"),
            (MemoryKind::Pref, "程度词"),
            (MemoryKind::Event, "时间"),
            (MemoryKind::Task, "截止"),
        ] {
            let chat = Arc::new(FakeChat::ok("x"));
            let s = LlmMemorySimplifier::new(chat.clone());
            let m = mem("内容", kind);
            let _ = s.simplify(&m, Resolution::Summary).await;
            let user = &chat.calls()[0].1;
            assert!(
                user.contains(expect),
                "{kind:?} 的类型提示应包含「{expect}」，实际: {user}"
            );
        }
    }

    // -----------------------------------------------------------------------
    // merge
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn merge_uses_merge_prompt_and_numbers_the_items() {
        let chat = Arc::new(FakeChat::ok("饮食：花生严重过敏；不吃香菜；喜欢甜食"));
        let s = LlmMemorySimplifier::new(chat.clone());
        let kernels = vec![
            mem("花生严重过敏", MemoryKind::Pref).with_resolution(Resolution::Kernel),
            mem("不吃香菜", MemoryKind::Pref).with_resolution(Resolution::Kernel),
            mem("喜欢甜食", MemoryKind::Pref).with_resolution(Resolution::Kernel),
        ];
        let out = s.merge(&kernels).await.unwrap();
        assert!(out.contains("花生"));
        let calls = chat.calls();
        assert_eq!(calls[0].0, MERGE_SYSTEM_PROMPT);
        // 三条要点都应出现在 user 消息里，且带序号
        assert!(calls[0].1.contains("1. 花生严重过敏"));
        assert!(calls[0].1.contains("2. 不吃香菜"));
        assert!(calls[0].1.contains("3. 喜欢甜食"));
    }

    #[tokio::test]
    async fn merge_empty_slice_returns_empty_without_calling_llm() {
        let chat = Arc::new(FakeChat::ok("不该被用到"));
        let s = LlmMemorySimplifier::new(chat.clone());
        let out = s.merge(&[]).await.unwrap();
        assert!(out.is_empty());
        assert!(chat.calls().is_empty());
    }

    #[test]
    fn name_is_stable() {
        let s = LlmMemorySimplifier::new(Arc::new(FakeChat::ok("x")));
        assert_eq!(s.name(), "llm-memory-simplifier");
        // Debug 不应泄漏内部结构（它只有一个 Arc）
        assert_eq!(format!("{s:?}"), "LlmMemorySimplifier");
    }

    // -----------------------------------------------------------------------
    // 端到端：brain 的实现 + core 的校验
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn llm_output_that_drops_negation_is_rejected_by_core_checks() {
        // **这是整个特性最重要的一条测试**：模型吐出一个「看起来很像
        // 摘要」但丢了否定词的结果，core 的校验必须拒它。
        let chat = Arc::new(FakeChat::ok("对花生过敏，可以吃花生酱"));
        let s = LlmMemorySimplifier::new(chat);
        let m = mem(
            "我对花生过敏，从来不吃花生酱，也不敢碰花生油",
            MemoryKind::Fact,
        );
        let cfg = jarvis_core::store::life::CompressionConfig::default();
        let out =
            jarvis_core::store::life::compress_one(&s, &m, Resolution::Summary, &cfg).await;
        assert!(
            !out.is_compressed(),
            "丢了否定词的摘要必须被拒，实际: {out:?}"
        );
        let reason = out.skip_reason().unwrap();
        assert!(
            reason.contains("否定词"),
            "拒绝理由应明确指向否定词: {reason}"
        );
    }

    #[tokio::test]
    async fn good_llm_output_passes_core_checks() {
        let chat = Arc::new(FakeChat::ok("对花生严重过敏，不吃花生酱"));
        let s = LlmMemorySimplifier::new(chat);
        let m = mem(
            "我之前跟你说过我对花生过敏，小学三年级的时候在学校食堂吃过一次\
             花生酱三明治，结果全身起疹子差点送医院，从那以后就再也不敢碰了",
            MemoryKind::Fact,
        );
        let cfg = jarvis_core::store::life::CompressionConfig::default();
        let out =
            jarvis_core::store::life::compress_one(&s, &m, Resolution::Summary, &cfg).await;
        match out {
            jarvis_core::store::life::CompressionOutcome::Compressed { content, .. } => {
                assert_eq!(content, "对花生严重过敏，不吃花生酱");
            }
            other => panic!("合理的摘要应通过，实际: {other:?}"),
        }
    }
}
