//! 记忆召回：把「跟这句话有关的往事」取出来，供编排器拼进提示词。
//!
//! # 为什么召回在这里而不在 jarvis-core
//!
//! core 负责**存**（表结构、索引、向量），决策部负责**取什么**。
//! 取什么是一系列策略判断：
//! - 要不要按任务类型加权？
//! - 时间衰减怎么算？
//! - 召回的条数上限是多少？
//!
//! 这些是决策，会随对话效果调整；表结构不会。放一起的话，
//! 每次调参数都要动存储层，回归风险大。
//!
//! # 召回后端为什么是 trait 而不是一个具体函数
//!
//! 这里曾经有一个 `recall_from_store(query) -> Result<Vec<MemoryItem>>`，
//! 实现是 `Err("尚未交付")`。它被删掉了，理由是那种形状本身就是错的：
//!
//! - 调用方若 `?` 传播错误 → 整轮对话失败，用户为「记忆库没接上」付出代价；
//! - 调用方若 `unwrap_or_default()` 吞掉 → 等于永久失忆，而且没人会发现。
//!
//! 两种结果都不可接受，而根因是**签名把「没有后端」当成了异常**。
//! 「这个部署没有记忆库」是一件正常的事（`NoopRecallBackend`），
//! 「后端临时报错」才是异常，而异常的正确处理是**降级为本轮无记忆 + 告警**，
//! 不是让对话挂掉。所以现在：
//!
//! - [`RecallBackend`] 描述「谁能给出候选」，实现可替换（向量 / 关键词 / 空）；
//! - [`Recaller::recall_ranked`] 是唯一入口，它把后端错误**收敛成空结果**并 `warn!`；
//! - 想要错误本身（比如健康检查、指标上报）用 [`Recaller::try_recall_ranked`]。
//!
//! # 与 jarvis-core 的边界
//!
//! core 拉进来 `rusqlite(bundled)`（需要 C 工具链）。决策部的其余部分
//! （llm / guard / reflect / orchestrator）不该被这条链拖住，
//! 所以真正接触 core 类型的代码全部放在 feature 后面：
//!
//! - `core`：`Memory` → [`MemoryItem`] 的转换与 `MemoryStore` 适配；
//! - `vector`：`jarvis_core::vector::MemoryIndex` → [`VectorSearch`] 的桥接。
//!
//! 默认构建下本模块只包含**不依赖 core 的召回策略**（打分、衰减、去重、裁剪），
//! 用 [`MemoryItem`] 这个自有结构承接。

use std::collections::HashSet;
use std::sync::Arc;

use async_trait::async_trait;
use tracing::warn;

use crate::error::Result;

// ---------------------------------------------------------------------------
// 召回结果
// ---------------------------------------------------------------------------

/// 一条被召回的记忆（决策部视角）。
///
/// 不复用 core 的 `Memory`：召回结果只需要「够不够相关」「要不要放进提示词」，
/// 而 core 的 `Memory` 带有向量、原始时间戳、来源会话 id 等编排层用不到的重字段。
/// 转换在适配层做（见本文件末尾的 `core` / `vector` feature 段）。
#[derive(Debug, Clone, PartialEq)]
pub struct MemoryItem {
    /// 稳定 id，用于去重
    pub id: String,
    /// 记忆正文
    pub content: String,
    /// 种类标签（`fact` / `pref` / `event` / `task`），仅用于渲染分类
    pub kind: String,
    /// 相关度（0..=1），由召回策略打分
    pub score: f32,
    /// 距今多少小时（用于时间衰减）
    pub age_hours: f64,
    /// 来源场景的**展示串**（`"QQ 群「A群」"`）。`None` = 不知道。
    ///
    /// # 为什么是已经渲染好的字符串，而不是 core 的 `MemoryOrigin`
    ///
    /// 决策部要在**不带 `core` feature** 的构建里也能编译（见模块文档的
    /// 「与 jarvis-core 的边界」）。引入 `MemoryOrigin` 会把 rusqlite
    /// 拖进这条链。存一个 `String` 则只是数据 —— 转换发生在
    /// `core_adapter`，那里本来就依赖 core。
    ///
    /// 另一个好处：渲染策略（平台名怎么中文化）只写一份，
    /// 在 core 里；这里不重复实现一次然后两边分叉。
    pub origin: Option<String>,
}

impl MemoryItem {
    pub fn new(
        id: impl Into<String>,
        content: impl Into<String>,
        kind: impl Into<String>,
        score: f32,
        age_hours: f64,
    ) -> Self {
        Self {
            id: id.into(),
            content: content.into(),
            kind: kind.into(),
            score,
            age_hours,
            origin: None,
        }
    }

    /// 链式设来源展示串。
    pub fn with_origin(mut self, origin: Option<String>) -> Self {
        self.origin = origin.filter(|s| !s.trim().is_empty());
        self
    }
}

/// 把四个「外部字段」组装成 [`MemoryItem`]，相关度取 `1.0`。
///
/// 为什么要这个函数而不是让调用方手写结构体字面量：
/// 召回候选的初始分是**统一的约定**（「这是一条候选，排序交给 Recaller」），
/// 三条适配路径（core 存储、向量索引、测试 mock）各写一遍 `score: 1.0`
/// 迟早会有人写成 0.0，然后所有候选都在 `min_score` 那一关被静默丢光。
///
/// `age_hours` 用 `Option<f64>`：`None` 表示「上游不知道时间」，
/// 按刚发生处理（不衰减）。宁可多给一条，也不要因为时间戳缺失丢掉全部记忆。
pub fn to_item(
    id: impl Into<String>,
    content: impl Into<String>,
    kind: impl Into<String>,
    age_hours: Option<f64>,
) -> MemoryItem {
    MemoryItem {
        id: id.into(),
        content: content.into(),
        kind: kind.into(),
        score: 1.0,
        age_hours: age_hours.unwrap_or(0.0),
        origin: None,
    }
}

/// 带显式相关度的组装。向量检索有真实相似度时用它。
///
/// 与 [`to_item`] 分开而不是加一个 `Option<f32>` 参数：
/// 「候选池粗排」和「已经有相似度」是两种语义，混在一个签名里
/// 会让调用点看不出自己处在哪一种。
pub fn to_item_scored(
    id: impl Into<String>,
    content: impl Into<String>,
    kind: impl Into<String>,
    score: f32,
    age_hours: f64,
) -> MemoryItem {
    MemoryItem {
        id: id.into(),
        content: content.into(),
        kind: kind.into(),
        score,
        age_hours,
        origin: None,
    }
}

// ---------------------------------------------------------------------------
// 时间换算
// ---------------------------------------------------------------------------

/// 当前 unix 毫秒时间戳。
///
/// 决策部不引 `chrono`：这里只需要「现在是多少毫秒」，
/// 为一行换算拉一个日期库不划算。取不到系统时间时返回 0（等价于「不知道」），
/// 由 [`age_hours_from_ms`] 把它当成 0 岁处理。
pub fn now_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

/// 由创建时间算出「距今多少小时」。
///
/// 负值（时钟回拨、未来时间戳）夹到 0：负年龄会让衰减因子 >1，
/// 一条「未来的记忆」就会永远排在最前面，且这个错误极难从结果上看出来。
pub fn age_hours_from_ms(created_at_ms: i64, now_ms: i64) -> f64 {
    if created_at_ms <= 0 || now_ms <= 0 {
        return 0.0;
    }
    let diff_ms = now_ms.saturating_sub(created_at_ms);
    if diff_ms <= 0 {
        return 0.0;
    }
    diff_ms as f64 / 3_600_000.0
}

/// [`age_hours_from_ms`] 的便捷版：用系统当前时间做基准。
pub fn age_hours_since(created_at_ms: i64) -> f64 {
    age_hours_from_ms(created_at_ms, now_ms())
}

// ---------------------------------------------------------------------------
// 召回后端
// ---------------------------------------------------------------------------

/// 召回后端的抽象。决策部不关心是向量检索还是关键词匹配。
///
/// 契约（实现方必须遵守）：
/// 1. 只返回**候选**，不需要排序、去重、裁剪 —— 那是 [`Recaller`] 的事；
/// 2. `limit` 是「最多给几条」，实现可以少给，但不能多给（否则提示词预算失控）；
/// 3. 查询为空时返回空 vec 而不是报错（「没问什么」不是故障）。
///
/// 报错是允许的：后端会临时不可用（向量库在重建索引、嵌入服务超时）。
/// 决策部的应对是**本轮无记忆 + 告警**，而不是让用户这一轮白说。
#[async_trait]
pub trait RecallBackend: Send + Sync {
    /// 按 query 召回候选。
    async fn recall(&self, query: &str, limit: usize) -> Result<Vec<MemoryItem>>;

    /// 带归属过滤的召回。**这是生产部署必须走的那条路。**
    ///
    /// # 为什么是默认方法
    ///
    /// 加一个必选方法会让所有既有实现（含第三方插件、测试 mock）编不过。
    /// 默认实现转调 [`Self::recall`] —— 也就是「不过滤」，与改造前逐字一致。
    ///
    /// # 但这个默认值是有代价的，必须说清
    ///
    /// 一个**能**过滤却忘了 override 的实现会静默泄漏别人的私聊记忆，
    /// 而表现只是「AI 偶尔提起陌生人的事」。所以：
    ///
    /// - 仓库内两个真实实现（`KeywordRecallBackend` / `VectorRecallBackend`）
    ///   都 override 了，且各有测试钉住（见 `core_tests`）；
    /// - 拿不到 `Memory`（拿不到归属）的后端**本来也无法过滤**，
    ///   对它来说「不过滤」不是疏忽而是事实 —— 上层应当在接入这类后端
    ///   时把「记忆是全局的」当成前提（比如纯向量库没存归属列的情形）。
    async fn recall_scoped(
        &self,
        query: &str,
        limit: usize,
        _owner: Option<&jarvis_core::store::OwnerFilter>,
    ) -> Result<Vec<MemoryItem>> {
        self.recall(query, limit).await
    }

    /// 后端标识，只用于日志与指标。默认值让实现方不必关心它。
    fn name(&self) -> &'static str {
        "recall-backend"
    }
}

/// 一个永远返回空的实现，用于「没有记忆库」的部署。
///
/// 它不是「错误占位」：新装的内核、单测、回放历史对话时，
/// 「没有记忆」就是正确状态。用 `Err` 表达它会让调用方被迫写无意义的错误处理。
#[derive(Debug, Clone, Copy, Default)]
pub struct NoopRecallBackend;

#[async_trait]
impl RecallBackend for NoopRecallBackend {
    async fn recall(&self, _query: &str, _limit: usize) -> Result<Vec<MemoryItem>> {
        Ok(Vec::new())
    }

    fn name(&self) -> &'static str {
        "noop"
    }
}

/// 向量检索能力。
///
/// 单独抽一层而不是直接依赖 `jarvis_core::vector::MemoryIndex`，有两个理由：
///
/// 1. **可测**：`VectorRecallBackend` 的换算与降级逻辑用 mock 就能验，
///    不必等向量模块落地，也不必真跑一次嵌入。
/// 2. **隔离**：整个仓库里依赖 `jarvis_core::vector` 的地方只有
///    [`vector_adapter`] 一个模块（feature = `vector`），
///    那边接口变形时只需要改一处。
#[async_trait]
pub trait VectorSearch: Send + Sync {
    /// 返回 `(候选, 相似度)`。相似度约定在 `0..=1`。
    async fn search(&self, query: &str, k: usize) -> Result<Vec<(MemoryItem, f32)>>;

    /// 带归属过滤的检索。**拿得到 `Memory` 的实现必须 override 它。**
    ///
    /// 默认实现转调 [`Self::search`]（不过滤），理由与
    /// [`RecallBackend::recall_scoped`] 相同：既有的第三方索引不该因为
    /// 一个新增能力而编不过。
    ///
    /// 但这里的默认值比那边更值得警惕：向量检索**天然跨人**——
    /// 一个共享索引里躺着所有人的向量，少一次过滤就是把别人的私事
    /// 当成「语义最相关」递给模型。所以仓库内唯一的实现
    /// （`vector_adapter`）override 了它，并且是**过滤之后才截断 k**
    /// —— 先取 k 再过滤会让结果条数随过滤比例缩水。
    async fn search_scoped(
        &self,
        query: &str,
        k: usize,
        _owner: Option<&jarvis_core::store::OwnerFilter>,
    ) -> Result<Vec<(MemoryItem, f32)>> {
        self.search(query, k).await
    }

    /// 实现标识，用于日志。
    fn name(&self) -> &'static str {
        "vector-search"
    }
}

/// 基于向量索引的召回后端。
///
/// 持有 `Arc<dyn VectorSearch>`：`MemoryIndex` 会被多个调用方共享
/// （写入路径要 upsert，召回路径要 search），所有权只能共享。
/// 用 trait object 而不是泛型参数，是为了让 `Orchestrator` 能持有它
/// 而不把类型参数传染到整条调用链。
pub struct VectorRecallBackend {
    index: Arc<dyn VectorSearch>,
    /// 超取倍数：向量 top-k 交给 `Recaller` 后还会被时间衰减刷掉一部分，
    /// 只取 k 条会让「刚说过但相似度略低」的记忆没机会进榜。
    overfetch: usize,
}

impl VectorRecallBackend {
    /// 默认超取倍数。3 倍足以覆盖衰减过滤，又不会把提示词预算撑爆
    /// （默认 limit=8 → 取 24 条候选）。
    pub const DEFAULT_OVERFETCH: usize = 3;

    pub fn new(index: Arc<dyn VectorSearch>) -> Self {
        Self {
            index,
            overfetch: Self::DEFAULT_OVERFETCH,
        }
    }

    pub fn with_overfetch(mut self, overfetch: usize) -> Self {
        // 0 会让「超取」变成「不取」，直接按 1 处理
        self.overfetch = overfetch.max(1);
        self
    }

    /// 实际向索引请求的条数。
    fn fetch_k(&self, limit: usize) -> usize {
        limit.saturating_mul(self.overfetch)
    }
}

impl std::fmt::Debug for VectorRecallBackend {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        // `Arc<dyn VectorSearch>` 不是 Debug，只打印能打印的部分
        f.debug_struct("VectorRecallBackend")
            .field("index", &self.index.name())
            .field("overfetch", &self.overfetch)
            .finish()
    }
}

#[async_trait]
impl RecallBackend for VectorRecallBackend {
    async fn recall(&self, query: &str, limit: usize) -> Result<Vec<MemoryItem>> {
        self.recall_scoped(query, limit, None).await
    }

    async fn recall_scoped(
        &self,
        query: &str,
        limit: usize,
        owner: Option<&jarvis_core::store::OwnerFilter>,
    ) -> Result<Vec<MemoryItem>> {
        if limit == 0 || query.trim().is_empty() {
            return Ok(Vec::new());
        }

        let hits = self
            .index
            .search_scoped(query, self.fetch_k(limit), owner)
            .await?;

        // 相似度已经由索引给出，这里只做两件防御性处理：
        // - 越界的相似度夹回 0..=1（否则 rank 里的比较会失真）
        // - 缺 id 的条目补一个内容派生 id，让去重仍然有效
        let mut out = Vec::with_capacity(hits.len().min(limit));
        for (mut item, score) in hits {
            item.score = if score.is_finite() {
                score.clamp(0.0, 1.0)
            } else {
                0.0
            };
            if item.id.is_empty() {
                item.id = format!("vec:{}", item.content.chars().take(32).collect::<String>());
            }
            out.push(item);
            if out.len() >= limit {
                break;
            }
        }
        Ok(out)
    }

    fn name(&self) -> &'static str {
        "vector"
    }
}
// ---------------------------------------------------------------------------
// 召回配置
// ---------------------------------------------------------------------------

/// 召回配置。
#[derive(Debug, Clone)]
pub struct RecallConfig {
    /// 最终放进提示词的条数上限。
    ///
    /// 为什么是 8：经验上 8 条记忆约 400～800 字，占提示词 10% 以内。
    /// 再多会开始挤压人格描述和对话本身，模型会「只记得往事，忘了现在说什么」。
    pub limit: usize,
    /// 分数下限。低于此值宁可不给 —— 无关记忆比没有记忆更糟，
    /// 它会把模型的注意力引到错误的方向。
    pub min_score: f32,
    /// 时间衰减半衰期（小时）。168h = 一周。
    pub half_life_hours: f64,
    /// 单条内容的字符上限。超长记忆会挤掉其他条目。
    pub max_content_chars: usize,
}

impl Default for RecallConfig {
    fn default() -> Self {
        Self {
            limit: 8,
            min_score: 0.15,
            half_life_hours: 168.0,
            max_content_chars: 400,
        }
    }
}

/// 候选超取倍数：[`Recaller::recall_ranked`] 向后端要的条数是 `limit * 3`。
///
/// 因为 `rank()` 会按时间衰减刷掉一部分候选。如果只取 limit 条，
/// 一次衰减就可能让最终结果只剩两三条 —— 「记忆本来就少，还被我自己的过滤吃掉了」。
pub const CANDIDATE_OVERFETCH: usize = 3;

/// 单次召回的候选条数硬上限。
///
/// 防止有人把 `limit` 配成 10000 时把整个向量库拉进内存：
/// 召回这条路上任何一处失控的代价都是「提示词爆炸」或「OOM」。
pub const MAX_CANDIDATES: usize = 256;

// ---------------------------------------------------------------------------
// 召回器
// ---------------------------------------------------------------------------

/// 召回器。
///
/// 它只做「排序、去重、裁剪」三件事，不碰存储。
/// 数据来源由调用方提供 —— 这样它在测试里只需要喂一个 `Vec<MemoryItem>`。
#[derive(Debug, Clone)]
pub struct Recaller {
    config: RecallConfig,
}

impl Default for Recaller {
    fn default() -> Self {
        Self::new(RecallConfig::default())
    }
}

impl Recaller {
    pub fn new(config: RecallConfig) -> Self {
        Self { config }
    }

    pub fn config(&self) -> &RecallConfig {
        &self.config
    }

    /// 对候选记忆做时间衰减 + 过滤 + 去重 + 裁剪。
    ///
    /// 衰减用指数半衰期而不是线性：
    /// 线性衰减会让「一百小时前」和「两百小时前」的差距被无限拉平，
    /// 而指数衰减保证「越近越重要」这个顺序在任意时间尺度上都成立。
    pub fn rank(&self, candidates: Vec<MemoryItem>) -> Vec<MemoryItem> {
        let mut seen: HashSet<String> = HashSet::new();
        let mut scored: Vec<MemoryItem> = Vec::with_capacity(candidates.len());

        for mut item in candidates {
            // 正文为空 / 全空白的记忆没有任何信息量，直接丢
            if item.content.trim().is_empty() {
                continue;
            }

            // 去重：同 id 只保留第一条。上游如果已经把同一段记忆召回两次，
            // 重复放进提示词会让模型误以为「这条很重要」。
            if !item.id.is_empty() && !seen.insert(item.id.clone()) {
                continue;
            }

            item.score *= decay_factor(item.age_hours, self.config.half_life_hours);

            if item.score < self.config.min_score {
                continue;
            }

            // 截断到上限，避免单条挤掉其他
            if item.content.chars().count() > self.config.max_content_chars {
                item.content =
                    crate::llm::client::truncate_chars(&item.content, self.config.max_content_chars);
            }

            scored.push(item);
        }

        // 按分数降序；并列时按 id 排，保证结果稳定（同样的输入必须给同样的输出，
        // 否则同一句话两次请求拿到的上下文不一样，答案会飘）
        scored.sort_by(|a, b| {
            b.score
                .partial_cmp(&a.score)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| a.id.cmp(&b.id))
        });

        scored.truncate(self.config.limit);
        scored
    }

    /// 向后端要候选 —— 这是唯一会**传播错误**的召回入口。
    ///
    /// 典型用途：健康检查、指标、后台任务（它们需要知道「记忆库现在是不是坏的」）。
    /// 对话主路径请用 [`Self::recall_ranked`]，别让用户替存储层的抖动买单。
    ///
    /// 空 query 直接返回空，不打后端：用户只发了一个表情时，
    /// 一次向量检索既浪费又必然召回无关内容。
    pub async fn try_recall_ranked(
        &self,
        backend: &dyn RecallBackend,
        query: &str,
    ) -> Result<Vec<MemoryItem>> {
        if query.trim().is_empty() || self.config.limit == 0 {
            return Ok(Vec::new());
        }

        let want = self
            .config
            .limit
            .saturating_mul(CANDIDATE_OVERFETCH)
            .max(self.config.limit)
            .min(MAX_CANDIDATES);

        let candidates = backend.recall(query, want).await?;
        Ok(self.rank(candidates))
    }

    /// 同 [`Self::try_recall_ranked`]，但收 `Arc` —— 这样才能做 panic 隔离。
    ///
    /// # 为什么需要单独的 `Arc` 版本
    ///
    /// panic 隔离靠「把 Future 丢进独立 task」实现（见
    /// [`crate::plugin::guard`] 的模块文档），而那要求 Future 是 `'static`。
    /// `&dyn RecallBackend` 是借用，活不过 spawn；`Arc` 可以。
    ///
    /// # 为什么 `query` 也变成 owned
    ///
    /// 同一个理由。`String` 的克隆代价在一条 SQL/向量检索面前可忽略。
    pub async fn try_recall_ranked_owned(
        &self,
        backend: Arc<dyn RecallBackend>,
        query: String,
    ) -> Result<Vec<MemoryItem>> {
        if query.trim().is_empty() || self.config.limit == 0 {
            return Ok(Vec::new());
        }

        let want = self
            .config
            .limit
            .saturating_mul(CANDIDATE_OVERFETCH)
            .max(self.config.limit)
            .min(MAX_CANDIDATES);

        // 防护：召回后端是插件代码（向量库客户端、自定义实现）。
        //
        // # 为什么召回也值得防护
        //
        // 它跑在**每轮对话的必经路径**上。一个 recall 实现里的 panic
        // 会让「用户说任何话都回不出东西」—— 而根因在记忆模块，
        // 日志里却看不出关联。
        let candidates = match crate::plugin::guard::guard_async("recall-backend", async move {
            backend.recall(&query, want).await
        })
        .await
        {
            Ok(r) => r?,
            Err(p) => {
                // panic 按「后端错误」处理 —— 与真实的 recall 失败同一条路：
                // 上层 `recall_ranked` 会把它收敛成空结果 + warn。
                return Err(crate::error::BrainError::Orchestration(format!(
                    "召回后端崩溃：{}（按召回失败处理，对话继续）",
                    p.message
                )));
            }
        };
        Ok(self.rank(candidates))
    }

    /// 对话主路径的召回入口：**后端失败 → 空结果 + 告警，绝不传播错误**。
    ///
    /// 这个签名是刻意的（返回 `Vec` 而不是 `Result`）：
    /// 记忆是**加分项**，不是对话成立的前提。让「向量库重启中」
    /// 变成「用户这句话发不出去」，是把辅助系统的故障升级成主系统故障。
    ///
    /// 代价是错误不会自己冒泡，所以这里必须 `warn!`：
    /// 静默吞掉等于让运维永远发现不了召回早就坏了。
    pub async fn recall_ranked(&self, backend: &dyn RecallBackend, query: &str) -> Vec<MemoryItem> {
        match self.try_recall_ranked(backend, query).await {
            Ok(items) => items,
            Err(e) => {
                warn!(
                    backend = backend.name(),
                    error = %e,
                    "记忆召回失败，本轮按「无相关记忆」继续"
                );
                Vec::new()
            }
        }
    }

    /// 带归属过滤的召回（`Arc` 版，含 panic 隔离）。**生产主路径。**
    ///
    /// `owner` 为 `None` 时行为与 [`Self::try_recall_ranked_owned`]
    /// 逐字一致 —— 它最终调的就是本函数，只是参数是 `None`。
    ///
    /// # 为什么过滤条件要一路透传到后端
    ///
    /// 不能在 `rank` 之后过滤。原因有两个：
    ///
    /// 1. **候选数会被吃掉**。后端已经按 `want` 截断过一次，
    ///    再滤掉别人的私聊就会只剩两三条 —— 「记忆本来就少，
    ///    还被我自己的过滤吃了」。这与 `CANDIDATE_OVERFETCH` 的
    ///    那条理由同源，只是换了个起因。
    /// 2. **看不见的内容不该被读出来**。哪怕只是进个中间变量，
    ///    它也可能被 `debug!` 打进日志 —— 而日志会进第三方系统。
    pub async fn try_recall_ranked_owned_scoped(
        &self,
        backend: Arc<dyn RecallBackend>,
        query: String,
        owner: Option<jarvis_core::store::OwnerFilter>,
    ) -> Result<Vec<MemoryItem>> {
        if query.trim().is_empty() || self.config.limit == 0 {
            return Ok(Vec::new());
        }

        let want = self
            .config
            .limit
            .saturating_mul(CANDIDATE_OVERFETCH)
            .max(self.config.limit)
            .min(MAX_CANDIDATES);

        let candidates = match crate::plugin::guard::guard_async("recall-backend", async move {
            backend.recall_scoped(&query, want, owner.as_ref()).await
        })
        .await
        {
            Ok(r) => r?,
            Err(p) => {
                return Err(crate::error::BrainError::Orchestration(format!(
                    "召回后端崩溃：{}（按召回失败处理，对话继续）",
                    p.message
                )));
            }
        };
        Ok(self.rank(candidates))
    }

    /// 召回 + 渲染，一步到位。空结果返回空串（与 [`Self::render`] 一致）。
    pub async fn recall_and_render(&self, backend: &dyn RecallBackend, query: &str) -> String {
        let items = self.recall_ranked(backend, query).await;
        self.render(&items)
    }

    /// 渲染成提示词片段。
    ///
    /// 空结果返回空串而不是「（无相关记忆）」——
    /// 让调用方能简单地用 `if !s.is_empty()` 判断要不要拼这段，
    /// 不必再解析一句占位文本。
    ///
    /// # 来源标注的位置
    ///
    /// `origin` 存在时，在该条**尾部**追加一行缩进说明：
    ///
    /// ```text
    /// 1. [event] A群讨论过部署方案（相关度 0.82）
    ///    （这条来自：QQ 群「A群」）
    /// ```
    ///
    /// 三个选择及其理由：
    ///
    /// 1. **放尾部而不是头部**：头部是「正文」，模型读列表时先抓正文。
    ///    把来源塞在最前面会让每条记忆都以「（来自…）」开头，
    ///    8 条下来提示词里全是重复的前缀，挤掉真正的内容。
    /// 2. **独立一行而不是行内**：行内会让长正文把来源挤到视觉末尾、
    ///    或者被 `max_content_chars` 截断时连来源一起截掉。
    /// 3. **没有 origin 就整行不出现**：老数据（`origin: None`）渲染出的
    ///    字节与改造前**完全相同** —— 这是向后兼容的一部分，
    ///    不是偷懒。
    pub fn render(&self, items: &[MemoryItem]) -> String {
        if items.is_empty() {
            return String::new();
        }

        let mut s = String::from("【相关记忆】\n");
        for (i, m) in items.iter().enumerate() {
            s.push_str(&format!(
                "{}. [{}] {}（相关度 {:.2}）\n",
                i + 1,
                m.kind,
                m.content.trim(),
                m.score
            ));
            if let Some(origin) = m.origin.as_deref() {
                s.push_str(&format!("   （这条来自：{origin}）\n"));
            }
        }
        s
    }
}

/// 指数衰减因子：`0.5^(age / half_life)`。
///
/// 负数和 NaN 都按「刚发生」处理（factor = 1.0）：
/// 上游时间戳算错时，宁可当作新记忆，也不要把它衰减成 0 直接丢掉 ——
/// 丢掉是静默失败，而「当作新的」最多是多给了一条。
pub fn decay_factor(age_hours: f64, half_life_hours: f64) -> f32 {
    if !age_hours.is_finite() || age_hours <= 0.0 {
        return 1.0;
    }
    if !half_life_hours.is_finite() || half_life_hours <= 0.0 {
        return 1.0;
    }
    let ratio = age_hours / half_life_hours;
    0.5f64.powf(ratio) as f32
}

// ---------------------------------------------------------------------------
// jarvis-core 适配层
// ---------------------------------------------------------------------------

/// core 存储 / 模型的适配。
///
/// 只在 `core` feature 下编译。上层（orchestrator）始终只看到 `Vec<MemoryItem>`，
/// 不认识 `Memory` / `MemoryStore` —— 这条边界让 core 换实现时不波及决策逻辑。
#[cfg(feature = "core")]
pub mod core_adapter {
    use jarvis_core::model::memory::Memory;

    use super::{age_hours_since, MemoryItem, RecallBackend};
    use crate::error::Result;

    /// core 的 `MemoryOrigin` → `MemoryItem::origin` 的展示串（不含括号）。
    ///
    /// # 为什么在这里做，而不是让 `MemoryItem` 存结构化 origin
    ///
    /// 决策部要在不带 `core` 的构建里编译（见模块文档）。结构化类型
    /// 会把这个边界捅穿；一个 `String` 不会。
    ///
    /// 渲染规则与 `jarvis_core::model::MemoryOrigin::render_hint` 完全一致：
    /// 平台名中文化、群名用「」包起来。**复用 core 的那份实现**而不是
    /// 重写 —— 两处各写一份，迟早会在「微信」写成「wechat」这种细节上分叉，
    /// 而那种分叉没有任何测试会抓。
    ///
    /// `render_hint` 返回的是 `（这条来自：…）`（带全角括号），
    /// 而 `MemoryItem::origin` 的语义是「括号里面那段」，所以剥掉外壳。
    pub(crate) fn origin_display_of(m: &Memory) -> Option<String> {
        let hint = m.origin.as_ref()?.render_hint()?;
        // 前缀固定，剥错了宁可返回 None（不显示来源），
        // 也不要显示出一个畸形的半句。
        hint.strip_prefix("（这条来自：")
            .and_then(|s| s.strip_suffix('）'))
            .map(|s| s.to_string())
    }

    /// 把 core 的 `Memory` 转成决策部的 `MemoryItem`。
    ///
    /// 年龄由 `created_at`（毫秒）算出，`score` 从 `importance` 起算：
    /// 存储层没有相似度这个概念，能提供的只有「用户/写入方认为它有多重要」。
    /// 真正的相似度由召回后端（向量索引）给出，见 `vector` feature 段。
    ///
    /// 为什么用 `From` 而不是自由函数：`Memory` 的字段已经在
    /// `jarvis-core/src/model/memory.rs` 定稿（`created_at: i64` 毫秒、
    /// `kind: MemoryKind`），orphan rule 也允许（`MemoryItem` 是本 crate 的类型）。
    impl From<Memory> for MemoryItem {
        fn from(m: Memory) -> Self {
            let origin = origin_display_of(&m);
            let mut item = super::to_item_scored(
                m.id,
                m.content,
                m.kind.as_str(),
                m.importance,
                age_hours_since(m.created_at),
            );
            item.origin = origin;
            item
        }
    }

    /// 便捷转换：显式给年龄，避免测试里依赖系统时钟。
    ///
    /// 与 [`super::to_item`] 等价，放在这里只是为了让 core 侧的调用点
    /// 只 `use` 一个模块，不必同时记两个路径。
    pub fn to_item(
        id: String,
        content: String,
        kind: String,
        age_hours: Option<f64>,
    ) -> MemoryItem {
        super::to_item(id, content, kind, age_hours)
    }

    /// 基于 `MemoryStore` 的**关键词**召回后端。
    ///
    /// 这是向量索引不可用时的退化路径（也是没有嵌入服务的部署的唯一路径）：
    /// 拿最近的一批记忆，按子串命中做粗排。它当然不如向量检索，
    /// 但比 `NoopRecallBackend` 强 —— 用户昨天说过的偏好，
    /// 只要这句话里出现了同样的词，就能被捞回来。
    ///
    /// 为什么不在这里做分页扫描：召回的候选池上限就是
    /// [`super::MAX_CANDIDATES`]，`limit` 已经在后端之外被放大过，
    /// 这里再放大只会拖慢热路径。
    ///
    /// # 归属过滤（隐私边界）
    ///
    /// `owner` 有值时，这条后端**必须**过滤 —— 它是生产部署里唯一
    /// 真实的召回路径（没有嵌入服务时的退化路径就是常态）。
    /// 少了这一步，`SearchQuery` 那边的精心分层在召回上等于不存在，
    /// 而表现只是「AI 偶尔提起别人的事」，极难归因。
    ///
    /// 过滤走的是 core 的 [`OwnerFilter::tier_of`] —— **同一个判定函数**，
    /// 不是这里另写一份 `if scope == Private`。两份判定迟早会分叉，
    /// 而分叉的那一侧就是泄漏。
    pub struct KeywordRecallBackend {
        store: std::sync::Arc<jarvis_core::store::memory::MemoryStore>,
        /// 每次最多扫多少条最近记忆。0 表示用 `limit`。
        scan_limit: usize,
        /// 归属过滤。`None` = 不过滤（与改造前逐字一致）。
        owner: Option<jarvis_core::store::OwnerFilter>,
    }

    impl KeywordRecallBackend {
        pub fn new(store: std::sync::Arc<jarvis_core::store::memory::MemoryStore>) -> Self {
            Self {
                store,
                scan_limit: 0,
                owner: None,
            }
        }

        pub fn with_scan_limit(mut self, scan_limit: usize) -> Self {
            self.scan_limit = scan_limit;
            self
        }

        /// 按归属过滤。这是**唯一**让召回尊重隐私的入口。
        pub fn with_owner(mut self, owner: Option<jarvis_core::store::OwnerFilter>) -> Self {
            self.owner = owner;
            self
        }
    }

    impl std::fmt::Debug for KeywordRecallBackend {
        fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.debug_struct("KeywordRecallBackend")
                .field("scan_limit", &self.scan_limit)
                .field("owner_filtered", &self.owner.is_some())
                .finish_non_exhaustive()
        }
    }

    #[async_trait::async_trait]
    impl RecallBackend for KeywordRecallBackend {
        async fn recall(&self, query: &str, limit: usize) -> Result<Vec<MemoryItem>> {
            if limit == 0 || query.trim().is_empty() {
                return Ok(Vec::new());
            }
            // 扫描量：至少 limit 条，最多 MAX_CANDIDATES × 4（关键词匹配要宽广一点）
            let scan = if self.scan_limit > 0 {
                self.scan_limit
            } else {
                limit.clamp(1, super::MAX_CANDIDATES)
            }
            .min(super::MAX_CANDIDATES * 4);

            // 已被取代的记忆不进候选：软删除的语义就是「别再拿它当依据」
            let rows = self
                .store
                .list(None, scan, 0)
                .map_err(|e| crate::error::BrainError::Config(format!("记忆库读取失败: {e}")))?;

            let needle = query.trim().to_lowercase();
            let mut out = Vec::new();
            for m in rows {
                if m.is_superseded() {
                    continue;
                }
                // 归属过滤排在**取内容之前**：看不见的记忆不该被打分，
                // 也不该出现在任何中间变量里（调试日志、tracing span
                // 都可能把 `m` 打出来）。
                if let Some(f) = &self.owner {
                    if f.tier_of(&m).is_none() {
                        continue;
                    }
                }
                let hay = m.content.to_lowercase();
                // 命中率作为粗排分：整句包含 > 分词命中
                let score = if hay.contains(&needle) {
                    1.0
                } else {
                    let hit = needle
                        .split_whitespace()
                        .filter(|w| w.chars().count() >= 2 && hay.contains(w))
                        .count();
                    if hit == 0 {
                        continue;
                    }
                    (hit as f32 / needle.split_whitespace().count().max(1) as f32) * 0.8
                };
                let mut item = super::to_item_scored(
                    m.id.clone(),
                    m.content.clone(),
                    m.kind.as_str(),
                    score,
                    age_hours_since(m.created_at),
                );
                item.origin = origin_display_of(&m);
                out.push(item);
                if out.len() >= limit {
                    break;
                }
            }
            Ok(out)
        }

        /// 带归属过滤的召回。构造期已设好同一条过滤时走快路径。
        async fn recall_scoped(
            &self,
            query: &str,
            limit: usize,
            owner: Option<&jarvis_core::store::OwnerFilter>,
        ) -> Result<Vec<MemoryItem>> {
            if owner == self.owner.as_ref() {
                return self.recall(query, limit).await;
            }
            // 不同（或构造期没设）：临时构造一个带本次过滤的后端。
            // 复制 `store` 的 Arc 只加一次引用计数，代价可忽略。
            KeywordRecallBackend::new(self.store.clone())
                .with_scan_limit(self.scan_limit)
                .with_owner(owner.cloned())
                .recall(query, limit)
                .await
        }

        fn name(&self) -> &'static str {
            "keyword"
        }
    }
}

/// `jarvis_core::vector::MemoryIndex` → [`VectorSearch`] 的桥接。
///
/// **这是整个仓库里唯一依赖向量模块的地方**，默认不编译。
/// 启用方式：`cargo test -p jarvis-brain --features vector`。
///
/// 已对齐的 core 接口（`jarvis-core/src/vector/mod.rs`）：
/// ```ignore
/// impl MemoryIndex {
///     pub async fn search(&self, query: &str, k: usize) -> Result<Vec<(Memory, f32)>>;
/// }
/// ```
/// 换算规则：
/// - `Memory.id` / `content` / `kind` 原样带过来；
/// - `f32` 余弦相似度作为 `score`（由 [`VectorRecallBackend`] 夹到 `0..=1`）；
/// - 年龄由 `Memory.created_at` 算出（与关键词后端一致）。
///
/// core 的 `search` 已经做了两件我们本来要做的事：过取（它内部
/// `k*2+8` 后再过滤）与「跳过被取代的记忆」。所以这里**不再重复过滤**，
/// 只做类型换算 —— 同一条规则写在两处，迟早会有一处忘改。
#[cfg(feature = "vector")]
pub mod vector_adapter {
    use std::sync::Arc;

    use async_trait::async_trait;
    use jarvis_core::vector::MemoryIndex;

    use super::{
        age_hours_since, core_adapter::origin_display_of, to_item_scored, MemoryItem,
        VectorRecallBackend, VectorSearch,
    };
    use crate::error::{BrainError, Result};

    #[async_trait]
    impl VectorSearch for MemoryIndex {
        async fn search(&self, query: &str, k: usize) -> Result<Vec<(MemoryItem, f32)>> {
            // 显式限定到 trait 方法：`MemoryIndex` 自己也有一个
            // 返回 `(Memory, f32)` 的 `search_scoped`，不限定会撞上它。
            <MemoryIndex as VectorSearch>::search_scoped(self, query, k, None).await
        }

        async fn search_scoped(
            &self,
            query: &str,
            k: usize,
            owner: Option<&jarvis_core::store::OwnerFilter>,
        ) -> Result<Vec<(MemoryItem, f32)>> {
            // core 侧的 `search_scoped` 在**过取之后、截断之前**过滤：
            // 先截断再过滤会让结果条数随「别人的私聊占比」缩水。
            let hits = MemoryIndex::search_scoped(self, query, k, owner)
                .await
                .map_err(|e| BrainError::Config(format!("向量检索失败: {e}")))?;

            Ok(hits
                .into_iter()
                .map(|(m, score)| {
                    // 保留 core 给的相似度作为元组第二项：
                    // `VectorRecallBackend` 会把它写进 `MemoryItem::score`
                    // 并按 limit 截断，所以这里不能提前丢掉它。
                    let origin = origin_display_of(&m);
                    let mut item = to_item_scored(
                        m.id,
                        m.content,
                        m.kind.as_str(),
                        score,
                        age_hours_since(m.created_at),
                    );
                    item.origin = origin;
                    (item, score)
                })
                .collect())
        }

        fn name(&self) -> &'static str {
            "memory-index"
        }
    }

    impl VectorRecallBackend {
        /// 用 core 的向量索引构造后端。签名保持不变，调用方无从感知桥接细节。
        pub fn from_memory_index(index: Arc<MemoryIndex>) -> Self {
            Self::new(index)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::error::BrainError;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Mutex;

    fn item(id: &str, score: f32, age: f64) -> MemoryItem {
        MemoryItem::new(id, format!("内容 {id}"), "fact", score, age)
    }

    // -----------------------------------------------------------------------
    // mock 后端
    // -----------------------------------------------------------------------

    /// 返回固定候选，并记录每次调用的 `(query, limit)`。
    struct MockBackend {
        items: Vec<MemoryItem>,
        calls: Mutex<Vec<(String, usize)>>,
    }

    impl MockBackend {
        fn new(items: Vec<MemoryItem>) -> Self {
            Self {
                items,
                calls: Mutex::new(Vec::new()),
            }
        }

        fn calls(&self) -> Vec<(String, usize)> {
            self.calls.lock().unwrap().clone()
        }
    }

    #[async_trait]
    impl RecallBackend for MockBackend {
        async fn recall(&self, query: &str, limit: usize) -> Result<Vec<MemoryItem>> {
            self.calls
                .lock()
                .unwrap()
                .push((query.to_string(), limit));
            Ok(self.items.clone())
        }

        fn name(&self) -> &'static str {
            "mock"
        }
    }

    /// 总是失败的后端（模拟向量库重建索引 / 嵌入服务超时）。
    struct FailingBackend {
        calls: AtomicUsize,
    }

    impl FailingBackend {
        fn new() -> Self {
            Self {
                calls: AtomicUsize::new(0),
            }
        }
    }

    #[async_trait]
    impl RecallBackend for FailingBackend {
        async fn recall(&self, _query: &str, _limit: usize) -> Result<Vec<MemoryItem>> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            Err(BrainError::Config("向量库不可用".into()))
        }

        fn name(&self) -> &'static str {
            "failing"
        }
    }

    /// mock 向量索引：验证 `VectorRecallBackend` 的换算与裁剪。
    struct MockIndex {
        hits: Mutex<Vec<(MemoryItem, f32)>>,
        requested_k: Mutex<Vec<usize>>,
        fail: bool,
    }

    impl MockIndex {
        fn new(hits: Vec<(MemoryItem, f32)>) -> Arc<Self> {
            Arc::new(Self {
                hits: Mutex::new(hits),
                requested_k: Mutex::new(Vec::new()),
                fail: false,
            })
        }

        fn failing() -> Arc<Self> {
            Arc::new(Self {
                hits: Mutex::new(Vec::new()),
                requested_k: Mutex::new(Vec::new()),
                fail: true,
            })
        }

        fn requested_k(&self) -> Vec<usize> {
            self.requested_k.lock().unwrap().clone()
        }
    }

    #[async_trait]
    impl VectorSearch for MockIndex {
        async fn search(&self, _query: &str, k: usize) -> Result<Vec<(MemoryItem, f32)>> {
            self.requested_k.lock().unwrap().push(k);
            if self.fail {
                return Err(BrainError::Config("索引未加载".into()));
            }
            Ok(self.hits.lock().unwrap().clone())
        }

        fn name(&self) -> &'static str {
            "mock-index"
        }
    }

    // -----------------------------------------------------------------------
    // 衰减
    // -----------------------------------------------------------------------

    #[test]
    fn decay_half_life_is_half() {
        assert!((decay_factor(168.0, 168.0) - 0.5).abs() < 1e-5);
        assert!((decay_factor(0.0, 168.0) - 1.0).abs() < 1e-6);
        assert!((decay_factor(336.0, 168.0) - 0.25).abs() < 1e-5);
    }

    #[test]
    fn decay_handles_bad_input_as_fresh() {
        assert_eq!(decay_factor(f64::NAN, 168.0), 1.0);
        assert_eq!(decay_factor(-5.0, 168.0), 1.0);
        assert_eq!(decay_factor(10.0, 0.0), 1.0);
    }

    #[test]
    fn decay_ordering_is_preserved_across_scales() {
        // 任意时间尺度上，越近的因子越大
        let a = decay_factor(1.0, 168.0);
        let b = decay_factor(100.0, 168.0);
        let c = decay_factor(1000.0, 168.0);
        assert!(a > b && b > c);
    }

    // -----------------------------------------------------------------------
    // rank
    // -----------------------------------------------------------------------

    #[test]
    fn rank_sorts_by_decayed_score() {
        let r = Recaller::default();
        // 用 100 小时而不是 1000 小时：1000 小时已经远超半衰期，
        // 0.9 会衰减到 0.014，低于 min_score 被过滤掉 ——
        // 那样测的就不是「排序」，而是「过滤」了。
        // 100 小时衰减约 0.66，0.9 → 0.59，仍高于 new 的 0.6 × 1.0 = 0.6？
        // 不，要让它低于：0.9 × 0.66 = 0.594 < 0.6，正好验证「新的赢」。
        let out = r.rank(vec![
            item("old", 0.9, 100.0), // 老，衰减后 0.594
            item("new", 0.6, 0.0),   // 新，不衰减 0.600
        ]);
        assert_eq!(out.len(), 2, "两条都该保留: {out:?}");
        assert_eq!(
            out[0].id,
            "new",
            "{:?}",
            out.iter().map(|m| (&m.id, m.score)).collect::<Vec<_>>()
        );
        assert_eq!(out[1].id, "old");
    }

    #[test]
    fn rank_drops_low_score() {
        let r = Recaller::default();
        let out = r.rank(vec![item("weak", 0.1, 0.0)]);
        assert!(out.is_empty(), "低于下限应丢: {out:?}");
    }

    #[test]
    fn rank_dedupes_by_id() {
        let r = Recaller::default();
        let out = r.rank(vec![item("same", 0.5, 0.0), item("same", 0.9, 0.0)]);
        assert_eq!(out.len(), 1);
        // 保留第一条（上游给的顺序即优先级）
        assert!((out[0].score - 0.5).abs() < 1e-6);
    }

    #[test]
    fn rank_drops_blank_content() {
        let r = Recaller::default();
        let mut m = item("blank", 0.9, 0.0);
        m.content = "   \n ".into();
        assert!(r.rank(vec![m]).is_empty());
    }

    #[test]
    fn rank_respects_limit() {
        let r = Recaller::new(RecallConfig {
            limit: 3,
            ..Default::default()
        });
        let items: Vec<_> = (0..10).map(|i| item(&format!("m{i}"), 0.5, 0.0)).collect();
        assert_eq!(r.rank(items).len(), 3);
    }

    #[test]
    fn rank_is_deterministic_on_ties() {
        let r = Recaller::default();
        let items = vec![
            item("b", 0.5, 0.0),
            item("a", 0.5, 0.0),
            item("c", 0.5, 0.0),
        ];
        let ids: Vec<String> = r.rank(items).into_iter().map(|m| m.id).collect();
        assert_eq!(ids, vec!["a", "b", "c"], "并列时按 id 排，保证可复现");
    }

    #[test]
    fn rank_truncates_long_content() {
        let r = Recaller::new(RecallConfig {
            max_content_chars: 5,
            ..Default::default()
        });
        let mut m = item("long", 0.9, 0.0);
        m.content = "这是一条非常非常长的记忆内容".into();
        let out = r.rank(vec![m]);
        assert_eq!(out[0].content.chars().count(), 6, "5 字 + 省略号");
    }

    // -----------------------------------------------------------------------
    // 渲染
    // -----------------------------------------------------------------------

    #[test]
    fn render_empty_is_empty_string() {
        let r = Recaller::default();
        assert_eq!(r.render(&[]), "");
    }

    #[test]
    fn render_lists_items() {
        let r = Recaller::default();
        let out = r.render(&[item("x", 0.8, 0.0)]);
        assert!(out.contains("【相关记忆】"));
        assert!(out.contains("内容 x"));
        assert!(out.contains("0.80"));
    }

    #[test]
    fn render_without_origin_is_byte_identical_to_legacy() {
        // 向后兼容的**字节级**证据：没有 origin 时渲染结果必须与改造前
        // 一模一样的格式。改造前的格式就是下面这个字符串。
        let r = Recaller::default();
        let out = r.render(&[MemoryItem::new("x", "内容 x", "fact", 0.80, 0.0)]);
        assert_eq!(out, "【相关记忆】\n1. [fact] 内容 x（相关度 0.80）\n");
    }

    #[test]
    fn render_appends_origin_line_when_present() {
        let r = Recaller::default();
        let m = MemoryItem::new("x", "A群讨论过部署方案", "event", 0.82, 0.0)
            .with_origin(Some("QQ 群「A群」".into()));
        let out = r.render(&[m]);
        assert!(out.contains("1. [event] A群讨论过部署方案（相关度 0.82）"), "{out}");
        assert!(out.contains("   （这条来自：QQ 群「A群」）"), "{out}");
        // 来源在正文之后，不挤占正文
        let body_pos = out.find("A群讨论过部署方案").unwrap();
        let origin_pos = out.find("这条来自").unwrap();
        assert!(origin_pos > body_pos, "来源该在正文之后: {out}");
    }

    #[test]
    fn render_skips_blank_origin() {
        let r = Recaller::default();
        let m = MemoryItem::new("x", "正文", "fact", 0.5, 0.0).with_origin(Some("   ".into()));
        let out = r.render(&[m]);
        assert!(!out.contains("这条来自"), "空白 origin 不该渲染: {out}");
    }

    // -----------------------------------------------------------------------
    // to_item / 时间换算
    // -----------------------------------------------------------------------

    #[test]
    fn to_item_defaults_score_to_one_and_handles_unknown_age() {
        let a = to_item("id", "正文", "fact", None);
        assert_eq!(a.score, 1.0, "候选池初始分必须是 1.0");
        assert_eq!(a.age_hours, 0.0, "不知道时间就按刚发生处理");

        let b = to_item("id", "正文", "fact", Some(12.5));
        assert!((b.age_hours - 12.5).abs() < 1e-9);
        assert_eq!(b.id, "id");
        assert_eq!(b.kind, "fact");
    }

    #[test]
    fn age_hours_from_ms_clamps_skew() {
        let hour = 3_600_000i64;
        assert!((age_hours_from_ms(0, 10 * hour) - 0.0).abs() < 1e-9, "无创建时间");
        assert!(
            (age_hours_from_ms(10 * hour, 5 * hour) - 0.0).abs() < 1e-9,
            "未来时间戳（时钟回拨）夹到 0"
        );
        assert!((age_hours_from_ms(8 * hour, 10 * hour) - 2.0).abs() < 1e-9);
    }

    // -----------------------------------------------------------------------
    // 召回接线：mock backend → rank
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn mock_backend_candidates_are_ranked() {
        let r = Recaller::default();
        // 故意乱序：新鲜的弱分 vs 陈旧的强分
        let backend = MockBackend::new(vec![
            item("stale", 0.99, 500.0), // 衰减后 ≈ 0.125 → 被 min_score 刷掉
            item("fresh", 0.70, 0.0),
            item("mid", 0.60, 0.0),
        ]);

        let out = r.recall_ranked(&backend, "用户偏好").await;

        let ids: Vec<&str> = out.iter().map(|m| m.id.as_str()).collect();
        assert_eq!(ids, vec!["fresh", "mid"], "rank 应保留并降序: {out:?}");
    }

    #[tokio::test]
    async fn recall_requests_overfetched_limit() {
        let r = Recaller::new(RecallConfig {
            limit: 4,
            ..Default::default()
        });
        let backend = MockBackend::new(Vec::new());
        let _ = r.recall_ranked(&backend, "q").await;

        let calls = backend.calls();
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0].0, "q");
        assert_eq!(
            calls[0].1,
            4 * CANDIDATE_OVERFETCH,
            "必须超取，否则衰减会把候选吃光"
        );
    }

    #[tokio::test]
    async fn noop_backend_returns_empty_without_error() {
        let r = Recaller::default();
        let backend = NoopRecallBackend;

        assert!(r.try_recall_ranked(&backend, "任意").await.unwrap().is_empty());
        assert!(r.recall_ranked(&backend, "任意").await.is_empty());
        assert_eq!(r.recall_and_render(&backend, "任意").await, "");
        assert_eq!(backend.name(), "noop");
    }

    #[tokio::test]
    async fn backend_error_degrades_to_empty_not_failure() {
        let r = Recaller::default();
        let backend = FailingBackend::new();

        // 主路径：吞成空结果
        let out = r.recall_ranked(&backend, "用户偏好").await;
        assert!(out.is_empty(), "后端报错时按无记忆继续: {out:?}");

        // 但错误本身没被销毁，健康检查仍能看到
        let err = r.try_recall_ranked(&backend, "用户偏好").await.unwrap_err();
        assert!(matches!(err, BrainError::Config(_)), "{err:?}");

        assert_eq!(backend.calls.load(Ordering::SeqCst), 2, "两次都应真的打了后端");
    }

    #[tokio::test]
    async fn empty_query_skips_backend_entirely() {
        let r = Recaller::default();
        let backend = MockBackend::new(vec![item("x", 0.9, 0.0)]);

        assert!(r.recall_ranked(&backend, "   ").await.is_empty());
        assert!(
            backend.calls().is_empty(),
            "空 query 不该触发一次向量检索"
        );
    }

    #[tokio::test]
    async fn zero_limit_returns_empty_and_skips_backend() {
        let r = Recaller::new(RecallConfig {
            limit: 0,
            ..Default::default()
        });
        let backend = MockBackend::new(vec![item("x", 0.9, 0.0)]);
        assert!(r.recall_ranked(&backend, "q").await.is_empty());
        assert!(backend.calls().is_empty(), "limit=0 不该打后端");
    }

    #[tokio::test]
    async fn recall_and_render_produces_prompt_block() {
        let r = Recaller::default();
        let backend = MockBackend::new(vec![MemoryItem::new(
            "m1",
            "用户在写 Rust 内核",
            "fact",
            0.9,
            0.0,
        )]);
        let s = r.recall_and_render(&backend, "在写什么").await;
        assert!(s.contains("【相关记忆】"), "{s}");
        assert!(s.contains("用户在写 Rust 内核"), "{s}");
    }

    // -----------------------------------------------------------------------
    // VectorRecallBackend
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn vector_backend_converts_hits_and_clamps_score() {
        let index = MockIndex::new(vec![
            (MemoryItem::new("a", "命中一", "fact", 0.0, 0.0), 0.93),
            (MemoryItem::new("b", "命中二", "pref", 0.0, 0.0), 1.7), // 越界
        ]);
        let backend = VectorRecallBackend::new(index.clone());

        let out = backend.recall("查询", 5).await.unwrap();

        assert_eq!(out.len(), 2);
        assert!((out[0].score - 0.93).abs() < 1e-6);
        assert!((out[1].score - 1.0).abs() < 1e-6, "越界相似度必须夹回 0..=1");
        assert_eq!(out[0].id, "a");
        // 超取：5 × 3 = 15
        assert_eq!(index.requested_k(), vec![15]);
    }

    #[tokio::test]
    async fn vector_backend_respects_limit_and_fills_missing_id() {
        let index = MockIndex::new(vec![
            (MemoryItem::new("", "无 id 的候选", "fact", 0.0, 0.0), 0.8),
            (MemoryItem::new("b", "第二条", "fact", 0.0, 0.0), 0.7),
        ]);
        let backend = VectorRecallBackend::new(index).with_overfetch(1);

        let out = backend.recall("查询", 1).await.unwrap();

        assert_eq!(out.len(), 1, "不能超过 limit");
        assert!(!out[0].id.is_empty(), "缺 id 时应补一个派生 id");
        assert!(out[0].id.starts_with("vec:"));
    }

    #[tokio::test]
    async fn vector_backend_propagates_index_error() {
        let backend = VectorRecallBackend::new(MockIndex::failing());
        let err = backend.recall("查询", 5).await.unwrap_err();
        assert!(matches!(err, BrainError::Config(_)), "{err:?}");
    }

    #[tokio::test]
    async fn vector_backend_skips_empty_query_and_zero_limit() {
        let index = MockIndex::new(vec![]);
        let backend = VectorRecallBackend::new(index.clone());
        assert!(backend.recall("  ", 5).await.unwrap().is_empty());
        assert!(backend.recall("q", 0).await.unwrap().is_empty());
        assert!(
            index.requested_k().is_empty(),
            "空 query / limit=0 不该打索引"
        );
    }

    #[tokio::test]
    async fn vector_backend_output_flows_through_rank() {
        // 端到端：向量打分 → 衰减 → 裁剪
        //
        // 用 600 小时而不是 400：400 小时衰减后是 0.99 × 0.19 ≈ 0.19，
        // 仍高于默认 min_score=0.15 会被保留（只是排在后面）。
        // 这里要验的是「被刷掉」，所以得让它真的落到下限以下。
        let index = MockIndex::new(vec![
            (MemoryItem::new("old", "很久以前的事实", "fact", 0.0, 600.0), 0.99),
            (MemoryItem::new("new", "昨天的事实", "fact", 0.0, 1.0), 0.62),
        ]);
        let r = Recaller::default();
        let backend = VectorRecallBackend::new(index);

        let out = r.recall_ranked(&backend, "事实").await;

        assert_eq!(out.len(), 1, "陈旧的高分候选应被衰减刷掉: {out:?}");
        assert_eq!(out[0].id, "new");
    }

    #[tokio::test]
    async fn vector_backend_ranks_stale_candidate_below_fresh_one() {
        // 对照：400 小时时两条都保留，但顺序必须由衰减后的分数决定，
        // 而不是由向量相似度原样决定 —— 否则「越近越重要」这个策略就是空话。
        let index = MockIndex::new(vec![
            (MemoryItem::new("old", "较久以前的事实", "fact", 0.0, 400.0), 0.99),
            (MemoryItem::new("new", "昨天的事实", "fact", 0.0, 1.0), 0.62),
        ]);
        let r = Recaller::default();
        let backend = VectorRecallBackend::new(index);

        let out = r.recall_ranked(&backend, "事实").await;

        let ids: Vec<&str> = out.iter().map(|m| m.id.as_str()).collect();
        assert_eq!(ids, vec!["new", "old"], "衰减应压过原始相似度: {out:?}");
    }
}

// ---------------------------------------------------------------------------
// core feature 下的集成测试：关键词后端打到真实 MemoryStore
// ---------------------------------------------------------------------------

#[cfg(all(test, feature = "core"))]
mod core_tests {
    use std::sync::Arc;

    use jarvis_core::model::{Memory, MemoryKind, MemoryOrigin, MemoryOwner};
    use jarvis_core::store::{MemoryStore, OwnerFilter};

    use super::core_adapter::KeywordRecallBackend;
    use super::{MemoryItem, RecallBackend, RecallConfig, Recaller};

    fn store_with(items: &[(&str, MemoryKind)]) -> Arc<MemoryStore> {
        let s = MemoryStore::open_in_memory().expect("内存库");
        for (content, kind) in items {
            s.upsert(&Memory::new(*content, *kind)).expect("写入");
        }
        Arc::new(s)
    }

    /// `Memory` → `MemoryItem` 的字段映射（kind 用小写稳定串，年龄非负）。
    #[test]
    fn memory_converts_to_item() {
        let m = Memory::new("用户在写 Rust 内核", MemoryKind::Pref).with_importance(0.8);
        let item: MemoryItem = m.clone().into();

        assert_eq!(item.id, m.id);
        assert_eq!(item.content, "用户在写 Rust 内核");
        assert_eq!(item.kind, "pref", "kind 必须是入库用的稳定串");
        assert!((item.score - 0.8).abs() < 1e-6, "importance 作为初始分");
        // 年龄用容差断言，不能用 `== 0.0`。
        //
        // `Memory::new` 记录的是 `now_ms()`，转成 `age_hours_since` 时
        // 要除以 3_600_000。哪怕只过 1 毫秒，结果也是 2.78e-7 而不是精确 0
        // —— 实测在 Linux 上就这样挂了（Windows 上恰好没触发）。
        // 「刚写入」的语义是「年龄可以忽略」，不是「浮点值精确等于零」。
        assert!(
            item.age_hours < 1e-3,
            "刚写入的记忆年龄应接近 0（实际 {}）",
            item.age_hours
        );
    }

    #[tokio::test]
    async fn keyword_backend_matches_substring() {
        let store = store_with(&[
            ("用户主力机是 5600X", MemoryKind::Fact),
            ("用户喜欢简洁回答", MemoryKind::Pref),
        ]);
        let backend = KeywordRecallBackend::new(store);

        let hits = backend.recall("5600X", 10).await.unwrap();
        assert_eq!(hits.len(), 1, "只应命中含该词的记忆: {hits:?}");
        assert!(hits[0].content.contains("5600X"));
        assert!((hits[0].score - 1.0).abs() < 1e-6, "整句包含给满分");
    }

    #[tokio::test]
    async fn keyword_backend_returns_empty_on_no_match() {
        let store = store_with(&[("用户在写 Rust 内核", MemoryKind::Fact)]);
        let backend = KeywordRecallBackend::new(store);

        assert!(backend.recall("完全无关的话题", 10).await.unwrap().is_empty());
    }

    #[tokio::test]
    async fn keyword_backend_skips_superseded() {
        let store = MemoryStore::open_in_memory().unwrap();
        let old = Memory::new("旧结论：用 SQLite", MemoryKind::Fact);
        let new = Memory::new("新结论：用 Postgres", MemoryKind::Fact);
        store.upsert(&old).unwrap();
        store.upsert(&new).unwrap();
        store.mark_superseded(&old.id, &new.id).unwrap();
        let store = Arc::new(store);

        let backend = KeywordRecallBackend::new(store);
        let hits = backend.recall("结论", 10).await.unwrap();

        assert_eq!(hits.len(), 1, "被取代的记忆不该再被召回: {hits:?}");
        assert_eq!(hits[0].id, new.id);
    }

    #[tokio::test]
    async fn keyword_backend_works_through_recaller() {
        let store = store_with(&[("用户在写 Rust 内核", MemoryKind::Fact)]);
        let backend = KeywordRecallBackend::new(store);
        let r = Recaller::new(RecallConfig::default());

        let rendered = r.recall_and_render(&backend, "Rust").await;
        assert!(rendered.contains("【相关记忆】"), "{rendered}");
        assert!(rendered.contains("Rust 内核"), "{rendered}");
    }

    // -----------------------------------------------------------------------
    // 归属：召回路径上的隐私边界
    // -----------------------------------------------------------------------

    /// **关键**：召回后端必须过滤归属。
    ///
    /// 这是生产路径 —— 没有嵌入服务时关键词召回就是唯一入口。
    /// 少了这一步，`SearchQuery` 那边的分层在真实部署里等于不存在。
    #[tokio::test]
    async fn keyword_backend_hides_other_peoples_private_memories() {
        let store = MemoryStore::open_in_memory().unwrap();
        let a = Memory::new("alice 的手机号 138xxxx", MemoryKind::Fact)
            .with_owner(Some(MemoryOwner::private("usr_alice")));
        let b = Memory::new("bob 的手机号 139xxxx", MemoryKind::Fact)
            .with_owner(Some(MemoryOwner::private("usr_bob")));
        let global = Memory::new("人设：说话简洁", MemoryKind::Pref);
        for m in [&a, &b, &global] {
            store.upsert(m).unwrap();
        }
        let store = Arc::new(store);

        // Bob 的视角
        let as_bob = KeywordRecallBackend::new(store.clone())
            .with_owner(Some(OwnerFilter::private("usr_bob")));
        let hits = as_bob.recall("手机号", 10).await.unwrap();
        assert_eq!(hits.len(), 1, "Bob 应只看到自己的: {hits:?}");
        assert_eq!(hits[0].id, b.id);
        assert!(
            hits.iter().all(|h| !h.content.contains("138")),
            "隐私事故：Bob 看到了 Alice 的手机号: {hits:?}"
        );

        // 全局记忆对谁都可见
        let global_hits = as_bob.recall("人设", 10).await.unwrap();
        assert_eq!(global_hits.len(), 1);
        assert_eq!(global_hits[0].id, global.id);

        // 不过滤时（owner = None）三条全在 —— 向后兼容
        let unfiltered = KeywordRecallBackend::new(store).recall("手机号", 10).await.unwrap();
        assert_eq!(unfiltered.len(), 2, "owner=None 时必须与改造前一致: {unfiltered:?}");
    }

    #[tokio::test]
    async fn keyword_backend_layers_private_context() {
        let store = MemoryStore::open_in_memory().unwrap();
        let global = Memory::new("通用 rust 事实", MemoryKind::Fact);
        let mine = Memory::new("我的 rust 私事", MemoryKind::Fact)
            .with_owner(Some(MemoryOwner::private("usr_me")));
        let my_group = Memory::new("群1 的 rust 事", MemoryKind::Event)
            .with_owner(Some(MemoryOwner::in_group("grp_1")));
        let other_group = Memory::new("别的群 rust 事", MemoryKind::Event)
            .with_owner(Some(MemoryOwner::in_group("grp_9")));
        for m in [&global, &mine, &my_group, &other_group] {
            store.upsert(m).unwrap();
        }
        let store = Arc::new(store);

        // 私聊 + 参与过 grp_1：全局 + 自己私聊 + grp_1
        let backend = KeywordRecallBackend::new(store.clone())
            .with_owner(Some(OwnerFilter::private("usr_me").with_groups(["grp_1"])));
        let hits = backend.recall("rust", 10).await.unwrap();
        let ids: Vec<&str> = hits.iter().map(|h| h.id.as_str()).collect();
        assert_eq!(ids.len(), 3, "分层累加不对: {ids:?}");
        assert!(ids.contains(&global.id.as_str()));
        assert!(ids.contains(&mine.id.as_str()));
        assert!(ids.contains(&my_group.id.as_str()));
        assert!(!ids.contains(&other_group.id.as_str()), "看见了没参与的群");

        // 群聊 grp_1：全局 + grp_1 + 自己的私聊（档位 2）
        let backend = KeywordRecallBackend::new(store)
            .with_owner(Some(OwnerFilter::in_group("grp_1").with_user("usr_me")));
        let hits = backend.recall("rust", 10).await.unwrap();
        let ids: Vec<&str> = hits.iter().map(|h| h.id.as_str()).collect();
        assert_eq!(ids.len(), 3, "群聊可见集合: {ids:?}");
        assert!(ids.contains(&mine.id.as_str()), "群聊里自己的私聊应可见（档位 2）");
        assert!(!ids.contains(&other_group.id.as_str()));
    }

    /// `origin` 一路传到渲染出来的提示词里。
    #[tokio::test]
    async fn keyword_backend_carries_origin_into_prompt() {
        let store = MemoryStore::open_in_memory().unwrap();
        let m = Memory::new("A群讨论过部署方案", MemoryKind::Event)
            .with_owner(Some(MemoryOwner::in_group("grp_1")))
            .with_origin(Some(MemoryOrigin::qq().with_group_name("A群")));
        store.upsert(&m).unwrap();
        let store = Arc::new(store);

        let backend = KeywordRecallBackend::new(store);
        let r = Recaller::new(RecallConfig::default());
        let rendered = r.recall_and_render(&backend, "部署").await;

        assert!(rendered.contains("A群讨论过部署方案"), "{rendered}");
        assert!(
            rendered.contains("（这条来自：QQ 群「A群」）"),
            "来源未注入提示词: {rendered}"
        );
    }

    #[tokio::test]
    async fn keyword_backend_omits_origin_line_for_legacy_memories() {
        // 老数据（没有 origin）渲染出来不该多一行 —— 与改造前逐字一致。
        let store = store_with(&[("用户在写 Rust 内核", MemoryKind::Fact)]);
        let backend = KeywordRecallBackend::new(store);
        let r = Recaller::new(RecallConfig::default());
        let rendered = r.recall_and_render(&backend, "Rust").await;
        assert!(!rendered.contains("这条来自"), "老数据不该多出来源行: {rendered}");
    }

    #[test]
    fn memory_converts_origin_to_display_string() {
        let m = Memory::new("x", MemoryKind::Event)
            .with_origin(Some(MemoryOrigin::qq().with_group_name("A群")));
        let item: MemoryItem = m.into();
        assert_eq!(
            item.origin.as_deref(),
            Some("QQ 群「A群」"),
            "core 的 render_hint 外壳应被剥掉，只留内容"
        );

        // 只有平台、没有群名
        let m = Memory::new("x", MemoryKind::Event).with_origin(Some(MemoryOrigin::qq()));
        let item: MemoryItem = m.into();
        assert_eq!(item.origin.as_deref(), Some("QQ"));

        // 没有 origin
        let m = Memory::new("x", MemoryKind::Event);
        let item: MemoryItem = m.into();
        assert!(item.origin.is_none());
    }
}
