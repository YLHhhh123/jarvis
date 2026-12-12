//! 内部工具的真实执行器。
//!
//! # 这个模块补的是什么
//!
//! `tools.rs` 只负责「模型能看见哪些工具、每个工具要什么参数」；
//! `ToolKind::Internal` 这一类（`search_memory` / `remember`）在很长一段时间里
//! 被编排器直接**跳过**：模型调了它，什么也不会发生，而提示词里明明写着
//! 「可以从记忆库检索」。结果比不注册这个工具更糟 —— 模型以为自己查过了。
//!
//! 这里补上执行：把 [`ToolCall`] 变成一个真实结果，或者明确告诉上层
//! 「这个我不管」（[`ToolOutcome::Delegate`]，交给执行部）。
//!
//! # 三个设计取舍
//!
//! **1. [`ToolOutcome`] 是三态而不是 `Result`。**
//!    「没有 handler 认领」既不是成功也不是失败，而是一条**必须原样上传**的
//!    路由信息（这个工具归执行部）。用 `Result<Option<String>>` 表达它，
//!    调用点会写出 `Ok(None)` 这种谁也读不懂的代码，而且 `Ok` 会诱导调用方
//!    把它当成「拿到了一个空结果」。
//!
//! **2. 只暴露 [`MemoryAccess`] 抽象，不直接吃 `MemoryIndex` / `MemoryStore`。**
//!    记忆的存储形态会变（SQLite 关键词 / 向量索引 / 远端服务），
//!    而「把检索结果格式化成模型能读的文本」这件事不会变。
//!    把两者切开之后，本模块的全部测试**一个数据库都不用碰**
//!    （见文件末尾的 `FakeMemory`），真实存储适配放在
//!    `store_access` / `index_access` 两个 feature 段里。
//!
//! **3. 错误一律降级成 [`ToolOutcome::Failed`]，绝不 `?` 上去。**
//!    一次「记忆库临时读不到」不该让整轮对话失败 —— 用户这句话本身没问题。
//!    失败文本会原样进入提示词（`失败：…` 前缀），让模型如实告诉用户，
//!    而不是假装查过了。这条规则只在**参数错误**与**后端错误**上生效；
//!    handler 内部 panic 不在此列（见 `MemoryToolHandler` 的说明）。
//!
//! # 与 `ToolKind` 的关系
//!
//! 本模块**不检查** `ToolKind`：分类是注册表的事，由编排器在分发前过滤。
//! 一个 handler 只管「给我这个名字 + 参数，我给你结果」，这样它既能被
//! 编排器按 kind 调用，也能在测试里被单独调，不需要构造完整注册表。

use std::sync::Arc;

use tracing::{debug, warn};

use crate::error::Result;
use crate::tools::ToolCall;

// ---------------------------------------------------------------------------
// 执行结果
// ---------------------------------------------------------------------------

/// 内部工具的执行结果。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ToolOutcome {
    /// 拿到了文本结果，直接塞回给 LLM。
    ///
    /// 约定：这段文本是**给模型看的**，不是给终端用户看的。
    /// 所以它允许带 `id=`、`相关度 0.83` 这类内部信息 ——
    /// 模型需要它们来判断可信度，而最终措辞由模型负责。
    Text(String),
    /// 需要走执行部。
    Delegate,
    /// 工具不存在或参数不对。
    ///
    /// 文本必须说清**哪个工具、哪个参数、错在哪**：
    /// 它会被原样拼进下一轮提示词，模型靠它自我纠正。
    Failed(String),
}

// ---------------------------------------------------------------------------
// handler
// ---------------------------------------------------------------------------

/// 内部工具执行器。
///
/// 只处理 `ToolKind::Internal`。Execute 类返回 [`ToolOutcome::Delegate`] 交给上层 ——
/// 具体由编排器按注册表过滤，handler 只管名字匹配。
#[async_trait::async_trait]
pub trait InternalToolHandler: Send + Sync {
    async fn handle(&self, call: &ToolCall) -> ToolOutcome;

    /// 这个 handler 支持哪些工具名。
    ///
    /// 返回切片而不是 `HashSet`：工具名在编译期就固定了（一个 handler 三五个），
    /// 线性查找比哈希更快，也不需要在构造时分配。
    fn handles(&self) -> &[&str];
}

// ---------------------------------------------------------------------------
// 记忆访问抽象
// ---------------------------------------------------------------------------

/// 一条检索命中。
#[derive(Debug, Clone, PartialEq)]
pub struct MemoryHit {
    pub id: String,
    pub content: String,
    /// `fact` / `pref` / `event` / `task`
    pub kind: String,
    /// 相关度，约定 `0..=1`
    pub score: f32,
}

impl MemoryHit {
    pub fn new(
        id: impl Into<String>,
        content: impl Into<String>,
        kind: impl Into<String>,
        score: f32,
    ) -> Self {
        Self {
            id: id.into(),
            content: content.into(),
            kind: kind.into(),
            score,
        }
    }
}

/// 记忆访问的抽象（避免直接依赖 jarvis-core 的具体类型）。
///
/// 为什么 `remember` 不带「来源」参数：来源是**写入策略**，不是记忆内容。
/// 但工具层知道自己的会话 id，而某些实现（真实存储）需要把它落成
/// `source` 字段以便审计。所以额外提供一个带来源的 [`Self::remember_tagged`]，
/// 默认实现忽略来源、直接转调 [`Self::remember`] ——
/// 这样只想实现两个方法的 mock 不必为它写样板。
#[async_trait::async_trait]
pub trait MemoryAccess: Send + Sync {
    /// 语义检索，返回 `(id, content, kind, score)`。
    async fn search(&self, query: &str, top_k: usize) -> Result<Vec<MemoryHit>>;

    /// 写入一条记忆，返回它的 id。
    async fn remember(&self, content: &str, kind: &str, importance: f32) -> Result<String>;

    /// 带来源标记的写入。默认忽略 `source`。
    async fn remember_tagged(
        &self,
        content: &str,
        kind: &str,
        importance: f32,
        _source: &str,
    ) -> Result<String> {
        self.remember(content, kind, importance).await
    }

    /// 实现标识，只用于日志与错误文本。
    fn name(&self) -> &'static str {
        "memory-access"
    }
}

// ---------------------------------------------------------------------------
// 基于记忆库的实现
// ---------------------------------------------------------------------------

/// 工具名 → 处理函数的映射由这一个 handler 承担。
const MEMORY_HANDLED: &[&str] = &["search_memory", "remember"];

/// `search_memory` 的默认条数。与 `tools.rs` 里的参数说明保持一致（8）。
const DEFAULT_TOP_K: usize = 8;

/// `search_memory` 的条数硬上限。
///
/// 模型完全可能给 `top_k=10000`。不设上限的后果不是「慢」，而是
/// 「一次检索把整个记忆库塞进提示词」，把上下文预算一口气烧光，
/// 而后面的对话全部降级。上限 64 是「比默认值大得多但仍然装得下」的经验值。
const MAX_TOP_K: usize = 64;

/// `remember` 的默认类型与重要度。与 `tools.rs` 的参数说明一致。
const DEFAULT_KIND: &str = "fact";
const DEFAULT_IMPORTANCE: f32 = 0.5;

/// 记忆库支持的四种类型。
///
/// 与 `jarvis_core::model::MemoryKind` 的 `as_str` 保持字面一致，但**不引用它** ——
/// 这个模块要在不带 `core` feature 的构建里也能编译。
const KINDS: [&str; 4] = ["fact", "pref", "event", "task"];

/// 基于记忆库的实现：支持 `search_memory` / `remember`。
pub struct MemoryToolHandler {
    index: Arc<dyn MemoryAccess>,
    /// 会话 id，用于写入来源标记（`tool:remember:<session>`）。
    ///
    /// 为什么来源很重要：同一句话在 A 会话被记住、在 B 会话被反问时，
    /// 事后排查「这条记忆哪来的」只能靠它。空串表示调用方不关心，
    /// 此时来源退化成 `tool:remember`，不额外造一个尾巴冒号。
    session_id: String,
}

impl MemoryToolHandler {
    pub fn new(index: Arc<dyn MemoryAccess>, session_id: impl Into<String>) -> Self {
        Self {
            index,
            session_id: session_id.into(),
        }
    }

    pub fn session_id(&self) -> &str {
        &self.session_id
    }

    /// 写入时用的来源标记。
    fn source(&self) -> String {
        let s = self.session_id.trim();
        if s.is_empty() {
            "tool:remember".to_string()
        } else {
            format!("tool:remember:{s}")
        }
    }

    /// `search_memory`：查记忆。
    async fn do_search(&self, call: &ToolCall) -> ToolOutcome {
        let query = match call.require("query") {
            Ok(q) => q.trim(),
            Err(e) => return ToolOutcome::Failed(e.to_string()),
        };
        if query.is_empty() {
            return ToolOutcome::Failed(format!(
                "工具 `search_memory` 的参数 `query` 是空串；要检索什么，请写一句自然语言"
            ));
        }

        let top_k = match parse_top_k(call) {
            Ok(n) => n,
            Err(e) => return ToolOutcome::Failed(e),
        };

        let kind = match parse_kind(call) {
            Ok(k) => k,
            Err(e) => return ToolOutcome::Failed(e),
        };

        // 带类型过滤时要多取一点：过滤发生在检索之后，
        // 只取 top_k 条会让「全库前 top_k 里只有 1 条是 pref」的情况直接空手而归。
        // 这就是 `VectorRecallBackend` 里 overfetch 的同一条理由。
        let fetch = if kind.is_some() {
            top_k.saturating_mul(3).min(MAX_TOP_K)
        } else {
            top_k
        };

        debug!(
            tool = "search_memory",
            query,
            top_k,
            fetch,
            kind = kind.as_deref().unwrap_or("*"),
            "内部工具：检索记忆"
        );

        let hits = match self.index.search(query, fetch).await {
            Ok(h) => h,
            Err(e) => {
                // 不 `?`：记忆库抖动不该让整轮对话失败。错误原文进文本，
                // 让模型知道「没查到」和「查不了」是两件事。
                return ToolOutcome::Failed(format!(
                    "记忆检索失败（后端 {}）：{e}",
                    self.index.name()
                ));
            }
        };

        let mut kept: Vec<MemoryHit> = match &kind {
            Some(k) => hits.into_iter().filter(|h| h.kind == *k).collect(),
            None => hits,
        };
        kept.truncate(top_k);

        ToolOutcome::Text(render_hits(query, &kept))
    }

    /// `remember`：写记忆。
    async fn do_remember(&self, call: &ToolCall) -> ToolOutcome {
        let content = match call.require("content") {
            Ok(c) => c.trim(),
            Err(e) => return ToolOutcome::Failed(e.to_string()),
        };
        if content.is_empty() {
            return ToolOutcome::Failed(format!(
                "工具 `remember` 的参数 `content` 是空串；没有内容可记"
            ));
        }

        let kind = match parse_kind(call) {
            Ok(Some(k)) => k,
            Ok(None) => DEFAULT_KIND.to_string(),
            Err(e) => return ToolOutcome::Failed(e),
        };

        let importance = match parse_importance(call) {
            Ok(v) => v,
            Err(e) => return ToolOutcome::Failed(e),
        };

        let source = self.source();
        debug!(
            content,
            kind = %kind,
            importance,
            source = %source,
            "内部工具：写入记忆"
        );

        match self
            .index
            .remember_tagged(content, &kind, importance, &source)
            .await
        {
            Ok(id) if !id.trim().is_empty() => ToolOutcome::Text(format!(
                "已写入长期记忆（id={id}，类型 {kind}，重要度 {importance:.2}）：{content}"
            )),
            // 写入「成功」但没 id：说成失败，因为模型之后无法引用这条记忆，
            // 也无从确认写进去了。静默当成功会让「记忆写丢了」永远不被发现。
            Ok(_) => ToolOutcome::Failed(format!(
                "工具 `remember` 的记忆后端 {} 返回了空 id，无法确认这条记忆写到了哪里",
                self.index.name()
            )),
            Err(e) => ToolOutcome::Failed(format!(
                "记忆写入失败（后端 {}）：{e}",
                self.index.name()
            )),
        }
    }
}

impl std::fmt::Debug for MemoryToolHandler {
    /// `Arc<dyn MemoryAccess>` 不是 Debug，只打印能打印的部分。
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("MemoryToolHandler")
            .field("access", &self.index.name())
            .field("session_id", &self.session_id)
            .finish()
    }
}

#[async_trait::async_trait]
impl InternalToolHandler for MemoryToolHandler {
    async fn handle(&self, call: &ToolCall) -> ToolOutcome {
        match call.tool.as_str() {
            "search_memory" => self.do_search(call).await,
            "remember" => self.do_remember(call).await,
            // 分发器只在 `handles()` 命中时才调进来，所以这里正常不会走到。
            // 但**不 panic**：一个拼错的名字不该炸掉整个进程，
            // Delegate 让它退回执行部那条老路，行为可预期。
            other => {
                warn!(tool = other, "MemoryToolHandler 不认识这个工具名，交回上层");
                ToolOutcome::Delegate
            }
        }
    }

    fn handles(&self) -> &[&str] {
        MEMORY_HANDLED
    }
}

// ---------------------------------------------------------------------------
// 参数解析
// ---------------------------------------------------------------------------

/// 解析 `top_k`。缺省用 [`DEFAULT_TOP_K`]，越界夹到 `1..=MAX_TOP_K`。
///
/// 夹取而不是报错：`0` 和超大的数字都是「合法的整数，只是没意义」，
/// 属于资源边界问题，不该让模型为它重试一轮。而「不是整数」必须报错 ——
/// 静默回退会把「模型给了 `abc`」变成「系统用了 8」，事后无法解释结果。
fn parse_top_k(call: &ToolCall) -> std::result::Result<usize, String> {
    let Some(raw) = call.arg("top_k") else {
        return Ok(DEFAULT_TOP_K);
    };
    let n: i64 = raw.trim().parse().map_err(|_| {
        format!(
            "工具 `{}` 的参数 `top_k` 不是整数：{raw:?}",
            call.tool
        )
    })?;
    Ok((n.max(1) as usize).min(MAX_TOP_K))
}

/// 解析 `kind`。缺省 / 空串 → `None`（不过滤）。
///
/// 非法取值**报错而不是静默忽略**：如果忽略，`kind="pref"` 拼成 `kind="preference"`
/// 时检索会返回空结果，而空结果和「确实没有这条记忆」无法区分 ——
/// 模型会得出「用户没提过偏好」这个错误结论。报错让模型能自己改。
fn parse_kind(call: &ToolCall) -> std::result::Result<Option<String>, String> {
    let Some(raw) = call.arg("kind") else {
        return Ok(None);
    };
    let k = raw.trim().to_ascii_lowercase();
    if k.is_empty() {
        return Ok(None);
    }
    if KINDS.contains(&k.as_str()) {
        Ok(Some(k))
    } else {
        Err(format!(
            "工具 `{}` 的参数 `kind` 取值非法：{raw:?}（只支持 {}）",
            call.tool,
            KINDS.join(" / ")
        ))
    }
}

/// 解析 `importance`。缺省 0.5，夹到 `0..=1`，NaN 归一到 0.5。
///
/// NaN 单独处理：`f32::clamp` 遇到 NaN 返回 NaN，而 NaN 入库后所有比较都是
/// false，排序会变成随机 —— 与 `jarvis_core::model::clamp_importance` 同一条理由。
fn parse_importance(call: &ToolCall) -> std::result::Result<f32, String> {
    let Some(raw) = call.arg("importance") else {
        return Ok(DEFAULT_IMPORTANCE);
    };
    let v: f32 = raw.trim().parse().map_err(|_| {
        format!(
            "工具 `{}` 的参数 `importance` 不是数字：{raw:?}（应为 0~1）",
            call.tool
        )
    })?;
    if v.is_nan() {
        return Ok(DEFAULT_IMPORTANCE);
    }
    Ok(v.clamp(0.0, 1.0))
}

// ---------------------------------------------------------------------------
// 渲染
// ---------------------------------------------------------------------------

/// 把命中渲染成给模型读的一段。
///
/// 空结果与失败必须长得不一样：前者是「库里有，但没有相关的」，
/// 后者是「查不了」。混成一句「没有相关记忆」，模型就会把
/// 「记忆库挂了」讲成「你从没说过这件事」。
fn render_hits(query: &str, hits: &[MemoryHit]) -> String {
    if hits.is_empty() {
        return format!("在记忆库里没有找到与 `{query}` 相关的记录（这是检索结果为空，不是检索失败）。");
    }

    let mut s = format!("在记忆库里检索 `{query}`，命中 {} 条：", hits.len());
    for (i, h) in hits.iter().enumerate() {
        // 相似度可能来自不同后端，越界或 NaN 就地夹一下再展示，
        // 免得给模型一个「相关度 NaN」这种只能被忽略的字段。
        let score = if h.score.is_finite() {
            h.score.clamp(0.0, 1.0)
        } else {
            0.0
        };
        s.push_str(&format!(
            "\n{}. [{}] {}（相关度 {:.2}，id={}）",
            i + 1,
            h.kind,
            h.content.trim(),
            score,
            h.id
        ));
    }
    s
}

// ---------------------------------------------------------------------------
// 分发器
// ---------------------------------------------------------------------------

/// 工具分发器：把多个 handler 组合起来。
///
/// 为什么是「先到先得」而不是按名字建索引：handler 的 `handles()` 是
/// 静态名单，数量少（几个），线性扫描比维护一张 `HashMap<&str, Arc<dyn _>>`
/// 更简单，也不需要处理「两个 handler 抢同一个名字」的冲突报告 ——
/// 先注册的赢，行为可由注册顺序推导。
///
/// # 为什么 `Clone`
///
/// 多智能体团队要按白名单从主代理的分发器里**筛**出一个子集。
/// 内部装的是 `Arc<dyn InternalToolHandler>`，克隆只是加引用计数 ——
/// 克隆出来的分发器与原件共享同一批 handler（这正确：无状态 handler
/// 本来就该共享），但**白名单可以各自不同**（见 [`Self::filtered`]）。
#[derive(Default, Clone)]
pub struct ToolDispatcher {
    handlers: Vec<Arc<dyn InternalToolHandler>>,
    /// 名字白名单。`None` = 不限制。
    allow: Option<Vec<String>>,
}

impl ToolDispatcher {
    pub fn new() -> Self {
        Self {
            handlers: Vec::new(),
            allow: None,
        }
    }

    /// 追加一个 handler（链式）。同一个工具名重复注册时，先注册的赢。
    pub fn with(mut self, h: Arc<dyn InternalToolHandler>) -> Self {
        self.handlers.push(h);
        self
    }

    /// 把另一个分发器的 handler 并进来。
    ///
    /// # 为什么同名保留 `self` 的
    ///
    /// 与 [`crate::tools::ToolRegistry::merge`] 同一套规则：先加载的赢。
    /// 两个 handler 都声明处理 `search` 时，先来的那个负责 ——
    /// 否则「装了个插件」会悄悄改变已有工具的行为。
    ///
    /// # 白名单怎么办
    ///
    /// `self` 的白名单**保持不变**。如果 `self` 是 `None`（不限制），
    /// 合并后仍然不限制；如果 `self` 有名单，新来的 handler 只有
    /// 在名单内的工具才可能被调到（`dispatch` 里那道过滤会挡住）。
    ///
    /// 这个设计让「合并」不会意外放宽权限 —— 收窄白名单是显式的
    /// （[`Self::filtered`]），放宽不该有隐式通道。
    pub fn merge(&mut self, other: &ToolDispatcher) {
        for h in &other.handlers {
            // 判重按「声明的工具名集合是否有交集」：
            // 两个 handler 处理完全不同的工具时可以都在表里，
            // 有交集时先来的赢（`dispatch` 是按顺序取第一个命中的，
            // 所以这里只要不重复 push 同一个 Arc 就够了）。
            let dominated = self.handlers.iter().any(|existing| {
                let a = existing.handles();
                let b = h.handles();
                a.iter().any(|x| b.contains(x))
            });
            if dominated {
                debug!(
                    handler_tools = ?h.handles(),
                    "合并分发器：该 handler 声明的工具已被前面的 handler 占用，跳过"
                );
                continue;
            }
            self.handlers.push(Arc::clone(h));
        }
    }

    /// 合并时排除指定的工具名。
    ///
    /// 与 [`crate::tools::ToolRegistry::merge_excluding`] 配套：
    /// 「禁用插件」要让它的工具既不出现在注册表里，也不被分发器认领。
    /// 只做前者会留下一个「工具表里没有、但 handler 还在」的怪状态 ——
    /// 模型看不到它，但真有人手工构造调用时仍能打到 handler。
    pub fn merge_excluding(&mut self, other: &ToolDispatcher, exclude: &[String]) {
        for h in &other.handlers {
            // `handles()` 返回 `&[&str]`，保留未被排除的名字。
            let kept: Vec<&str> = h
                .handles()
                .iter()
                .copied()
                .filter(|n| !exclude.iter().any(|x| x == n))
                .collect();
            if kept.is_empty() {
                // 这个 handler 的工具全被排除，整个跳过。
                continue;
            }
            let dominated = self.handlers.iter().any(|existing| {
                let a = existing.handles();
                kept.iter().any(|x| a.iter().any(|y| y == x))
            });
            if dominated {
                continue;
            }
            self.handlers.push(Arc::clone(h));
        }
    }

    /// 分发一个调用。没有 handler 认领时返回 [`ToolOutcome::Delegate`]（交给执行部）。
    ///
    /// 白名单是**第一道过滤**：名单外的名字直接返回 [`ToolOutcome::Delegate`]，
    /// 连 handler 都碰不到。这个顺序很重要 —— 它保证「子智能体调
    /// delegate_task」不会走到 handler 的拒绝分支，而是在这里就变成
    /// 「没有 handler 认领」。
    pub async fn dispatch(&self, call: &ToolCall) -> ToolOutcome {
        if !self.allowed(&call.tool) {
            debug!(
                tool = %call.tool,
                "工具不在本分发器的白名单内，按无 handler 处理"
            );
            return ToolOutcome::Delegate;
        }
        for h in &self.handlers {
            if h.handles().iter().any(|name| *name == call.tool) {
                debug!(tool = %call.tool, "内部工具分发命中");
                // 防护：handler 是插件代码，一个 panic 不该让整轮对话消失。
                //
                // # 为什么这里最需要防护
                //
                // 工具执行器是**用户插件最常见的入口** —— 装一个第三方工具
                // 就是写一个 handler。越界、unwrap 失败、协议解析错误，
                // 都在这里发生。
                //
                // # 为什么把 call 和 handler 都 clone 进去
                //
                // `guard_async` 要求 `'static`（Future 要丢进独立 task）。
                // `ToolCall` 是几个 String，克隆代价可忽略；handler 是 `Arc`。
                //
                // # 为什么 panic 之后返回 `Delegate` 而不是 `Failed`
                //
                // `Delegate` 的语义是「没有 handler 认领，交给执行部」——
                // 那会让上层去执行一个已经被插件认领过的工具，结果不可预测。
                // 所以返回一个明确的失败，并说清是「插件崩了」而不是「工具不存在」。
                let h = Arc::clone(h);
                let call_owned = call.clone();
                let tool_name = call.tool.clone();
                match crate::plugin::guard::guard_async("tool-handler", async move {
                    h.handle(&call_owned).await
                })
                .await
                {
                    Ok(outcome) => return outcome,
                    Err(p) => {
                        return ToolOutcome::Failed(format!(
                            "工具 `{tool_name}` 的插件崩了：{}。\
                             这是插件自身的缺陷（不是工具不存在，也不是参数错误）。\
                             换一种方式完成，或让用户检查这个工具的实现。",
                            p.message
                        ));
                    }
                }
            }
        }
        debug!(tool = %call.tool, "没有内部 handler 认领，交回上层");
        ToolOutcome::Delegate
    }

    /// 有没有 handler 认领这个工具名（**且**被白名单允许）。
    ///
    /// 两个条件都要满足才算 `true`：只问「有没有 handler」会让人误以为
    /// 子智能体能调委派（它 handler 确实还在表里，只是被白名单挡住了）。
    pub fn handles(&self, tool: &str) -> bool {
        self.allowed(tool)
            && self
                .handlers
                .iter()
                .any(|h| h.handles().iter().any(|n| *n == tool))
    }

    /// 取一个认领 `tool` 的 handler 的**共享句柄**，用于在另一个分发器里复用。
    ///
    /// # 为什么需要它
    ///
    /// 多智能体团队里，每个智能体的分发器只能是主代理那份的**子集**。
    /// 无状态 handler（查记忆 / 写记忆）可以直接共享 `Arc` ——
    /// 它们不持有「本轮」状态，共享不会串味。
    ///
    /// 反过来，**有状态**的 handler 绝不能共享：`delegate_task` 的 handler
    /// 持有「本轮已委派几次」的计数，共享就等于让子智能体吃掉主代理的预算，
    /// 更糟的是它会带着委派能力 —— 那是递归炸弹。
    /// 所以调用方（`AgentFactory`）必须自己按名字决定「哪些可以续用」，
    /// 这里只提供机制，不提供策略。
    ///
    /// **不看白名单**：这是刻意设计的。调用方拿到 handler 后会在自己那份
    /// 分发器上用 [`Self::filtered`] 重新收窄，所以这里放行不会泄漏能力。
    /// 若这里也按白名单过滤，子智能体就没法从「已经收窄过的父分发器」
    /// 再派生孫分发器（虽然本版本不支持多层，但这个函数不该埋这种坑）。
    ///
    /// 返回 `None` 表示没有 handler 认领这个名字。
    pub fn reuse_handler(&self, tool: &str) -> Option<Arc<dyn InternalToolHandler>> {
        self.handlers
            .iter()
            .find(|h| h.handles().iter().any(|n| *n == tool))
            .cloned()
    }

    pub fn len(&self) -> usize {
        self.handlers.len()
    }

    pub fn is_empty(&self) -> bool {
        self.handlers.is_empty()
    }

    /// 当前白名单（`None` = 不限制）。诊断用。
    pub fn allowlist(&self) -> Option<&[String]> {
        self.allow.as_deref()
    }
}

impl std::fmt::Debug for ToolDispatcher {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let names: Vec<&str> = self.handlers.iter().flat_map(|h| h.handles()).copied().collect();
        f.debug_struct("ToolDispatcher")
            .field("handlers", &self.handlers.len())
            .field("tools", &names)
            .finish()
    }
}

/// 把 handler 的可认领名字收窄到给定名单 —— 通过给分发器加一层**白名单**实现。
///
/// # 为什么不做成「包装 handler」
///
/// 最初的写法是一个 `NameFilter` 包装器：`handles()` 返回交集、`handle()` 转发。
/// 但 `InternalToolHandler::handles` 的签名是 `fn handles(&self) -> &[&str]`，
/// 返回切片借自 `&self` —— 所以交集必须**存在包装器自己身上**，
/// 而它的元素来自 `inner.handles()`（借自 inner，不是 `'static`）。
/// 想存下来只能 `Box::leak`，那是为了一个纯过滤概念去泄漏内存。
///
/// 换个角度：白名单是**分发器**的属性，不是 handler 的属性。
/// handler 说「我会什么」，分发器说「这个实例允许用哪些」——
/// 后者本来就该在分发器上，把它塞进 handler 反而是概念错位。
///
/// # 语义
///
/// - `allow = None`：不限制（主代理、以及任何直接 `new()` 出来的分发器）
/// - `allow = Some([])`：**什么都不允许**（空白名单的智能体）
/// - `allow = Some([...])`：只允许名单里的名字
impl ToolDispatcher {
    /// 派生一个白名单受限的分发器。
    ///
    /// 共享同一批 handler（`Arc`），只是名字表不同 —— 所以「无状态 handler
    /// 复用」与「白名单收窄」自然同时成立，不需要额外的包装类型。
    pub fn filtered(&self, allow: &[String]) -> Self {
        Self {
            handlers: self.handlers.clone(),
            allow: Some(allow.to_vec()),
        }
    }

    /// 这个名字是否被白名单允许。`allow = None` 时恒真。
    fn allowed(&self, tool: &str) -> bool {
        match &self.allow {
            None => true,
            Some(list) => list.iter().any(|n| n == tool),
        }
    }
}

/// `MemoryStore` → [`MemoryAccess`] 的适配：关键词召回 + SQLite 写入。
///
/// 只依赖 `core` feature（`MemoryStore` 是 core 的基础设施），
/// 不依赖向量模块 —— 没有嵌入服务的部署走的就是这条。
///
/// 复用了 [`crate::memory::recall::core_adapter::KeywordRecallBackend`]
/// 而不是在这里重写一遍子串匹配：同一套匹配规则写在两处，
/// 迟早会出现「召回说命中、工具说没命中」这种无法解释的分歧。
#[cfg(feature = "core")]
pub mod store_access {
    use std::sync::Arc;

    use async_trait::async_trait;
    use jarvis_core::model::{Memory, MemoryKind};
    use jarvis_core::store::MemoryStore;

    use crate::error::{BrainError, Result};
    use crate::memory::recall::core_adapter::KeywordRecallBackend;
    use crate::memory::recall::RecallBackend;

    use super::{MemoryAccess, MemoryHit};

    /// 基于 `MemoryStore` 的记忆访问。
    pub struct MemoryStoreAccess {
        store: Arc<MemoryStore>,
        keyword: KeywordRecallBackend,
        /// 归属过滤。`None` = 不过滤（与改造前逐字一致）。
        ///
        /// 为什么放在这一层而不是 `remember` 的参数里：
        /// 检索的可见范围是**会话的属性**（谁在哪儿说话），
        /// 不是每次工具调用的参数 —— 模型不该有能力「这次检索放宽一点」。
        /// 把它做成构造期配置，模型无论怎么填参数都改不了它。
        owner: Option<jarvis_core::store::OwnerFilter>,
        /// 写入时附加的归属。`None` = 写成全局。
        ///
        /// 与 `owner`（检索过滤）分开：过滤问「能看什么」，
        /// 写入归属问「这条记在谁名下」。两者常常同时设置，
        /// 但一个群聊里**读**的是本群、**写**的也是本群，
        /// 而一条「用户明确要求记住的长期偏好」可能读得到却该写成全局。
        write_owner: Option<jarvis_core::model::MemoryOwner>,
        /// 写入时附加的来源展示信息。
        write_origin: Option<jarvis_core::model::MemoryOrigin>,
        /// 关键词扫描上限（0 = 用 limit）。存一份是为了重建后端时不丢设置。
        scan_limit: usize,
    }

    impl MemoryStoreAccess {
        pub fn new(store: Arc<MemoryStore>) -> Self {
            let keyword = KeywordRecallBackend::new(store.clone());
            Self {
                store,
                keyword,
                owner: None,
                write_owner: None,
                write_origin: None,
                scan_limit: 0,
            }
        }

        /// 关键词扫描的候选上限。
        ///
        /// `with_scan_limit` 是消费 `self` 的，没法从结构体字段里 move 出来，
        /// 所以这里用同一个 `store` 重建一份后端 —— 两行代码换掉一次
        /// `Option` + `mem::replace` 的绕路。
        pub fn with_scan_limit(mut self, scan_limit: usize) -> Self {
            self.scan_limit = scan_limit;
            self.keyword = KeywordRecallBackend::new(self.store.clone())
                .with_scan_limit(scan_limit)
                .with_owner(self.owner.clone());
            self
        }

        /// 按会话身份设置「读的可见范围」与「写的归属」。
        ///
        /// 一次设两个是刻意的：分开设最容易漏一个，而漏掉**读**的那次
        /// 就是隐私事故，漏掉**写**的那次是「记忆写成了全局」——
        /// 后者更隐蔽（要多一轮才发现，且已经无法回溯修正）。
        ///
        /// 顺手把 `origin` 也带上：它跟 owner 来自同一份身份上下文
        /// （平台、群名），分开传只会让调用点写两遍。
        pub fn with_session_identity(
            mut self,
            filter: Option<jarvis_core::store::OwnerFilter>,
            write_owner: Option<jarvis_core::model::MemoryOwner>,
            write_origin: Option<jarvis_core::model::MemoryOrigin>,
        ) -> Self {
            self.keyword = KeywordRecallBackend::new(self.store.clone())
                .with_scan_limit(self.scan_limit)
                .with_owner(filter.clone());
            self.owner = filter;
            self.write_owner = write_owner;
            self.write_origin = write_origin;
            self
        }
    }

    impl std::fmt::Debug for MemoryStoreAccess {
        fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.debug_struct("MemoryStoreAccess").finish_non_exhaustive()
        }
    }

    #[async_trait]
    impl MemoryAccess for MemoryStoreAccess {
        async fn search(&self, query: &str, top_k: usize) -> Result<Vec<MemoryHit>> {
            let items = self.keyword.recall(query, top_k).await?;
            Ok(items
                .into_iter()
                .map(|it| MemoryHit::new(it.id, it.content, it.kind, it.score))
                .collect())
        }

        async fn remember(&self, content: &str, kind: &str, importance: f32) -> Result<String> {
            self.remember_tagged(content, kind, importance, "tool:remember")
                .await
        }

        async fn remember_tagged(
            &self,
            content: &str,
            kind: &str,
            importance: f32,
            source: &str,
        ) -> Result<String> {
            let k: MemoryKind = kind
                .parse()
                .map_err(|e| BrainError::Config(format!("未知的记忆类型 `{kind}`：{e}")))?;
            let mut m = Memory::new(content, k)
                .with_importance(importance)
                .with_source(source);
            // 归属与来源：`None` 时**一个字段都不动**，
            // 于是写出的 `Memory` 与改造前逐字相同。
            if let Some(owner) = self.write_owner.clone() {
                m = m.with_owner(Some(owner));
            }
            if let Some(origin) = self.write_origin.clone() {
                m = m.with_origin(Some(origin));
            }
            self.store
                .upsert(&m)
                .map_err(|e| BrainError::Config(format!("记忆库写入失败：{e}")))?;
            // 注意：这里**不**打 doc_id。打标记意味着「有向量了」，
            // 而这条路径没有嵌入服务，打了会让 rebuild 跳过它。
            Ok(m.id)
        }

        fn name(&self) -> &'static str {
            "memory-store"
        }
    }
}

/// `jarvis_core::vector::MemoryIndex` → [`MemoryAccess`] 的适配：语义检索 + 向量写入。
///
/// 挂在 `vector` feature 下（`MemoryIndex` 属于向量模块，`vector = ["core"]`）：
/// 不带这个 feature 的构建里，本模块只剩 `MemoryAccess` 抽象与格式化逻辑，
/// 依然可编译、可测试，只是没有真实后端 —— 编排器会把 Internal 调用当成
/// 「没有 handler 认领」退回执行部，行为可预期。
#[cfg(feature = "vector")]
pub mod index_access {
    use std::sync::Arc;

    use async_trait::async_trait;
    use jarvis_core::model::{Memory, MemoryKind};
    use jarvis_core::vector::MemoryIndex;

    use crate::error::{BrainError, Result};

    use super::{MemoryAccess, MemoryHit};

    /// 基于向量索引的记忆访问。
    ///
    /// 内部用 `tokio::sync::Mutex` 而不是 `RwLock`：`MemoryIndex::add` 要 `&mut self`，
    /// 而检索与写入共享同一个索引结构 —— 用 `RwLock` 也只能拿到一个独占写锁，
    /// 换不来任何并发收益，反而多一层心智负担。
    /// 代价是「一次检索会挡住一次写入」，在这个量级（单会话串行）可以忽略。
    pub struct MemoryIndexAccess {
        index: Arc<tokio::sync::Mutex<MemoryIndex>>,
    }

    impl MemoryIndexAccess {
        pub fn new(index: Arc<tokio::sync::Mutex<MemoryIndex>>) -> Self {
            Self { index }
        }
    }

    impl std::fmt::Debug for MemoryIndexAccess {
        fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.debug_struct("MemoryIndexAccess").finish_non_exhaustive()
        }
    }

    #[async_trait]
    impl MemoryAccess for MemoryIndexAccess {
        async fn search(&self, query: &str, top_k: usize) -> Result<Vec<MemoryHit>> {
            let guard = self.index.lock().await;
            let hits = guard
                .search(query, top_k)
                .await
                .map_err(|e| BrainError::Config(format!("向量检索失败：{e}")))?;
            Ok(hits
                .into_iter()
                .map(|(m, score)| {
                    // 余弦相似度理论上可到 -1；夹到 0..=1 与
                    // `VectorRecallBackend` 的处理保持一致，避免同一份数据
                    // 在召回路径和工具路径上给出不同的分数口径。
                    let score = if score.is_finite() {
                        score.clamp(0.0, 1.0)
                    } else {
                        0.0
                    };
                    MemoryHit::new(m.id, m.content, m.kind.as_str(), score)
                })
                .collect())
        }

        async fn remember(&self, content: &str, kind: &str, importance: f32) -> Result<String> {
            self.remember_tagged(content, kind, importance, "tool:remember")
                .await
        }

        async fn remember_tagged(
            &self,
            content: &str,
            kind: &str,
            importance: f32,
            source: &str,
        ) -> Result<String> {
            let k: MemoryKind = kind
                .parse()
                .map_err(|e| BrainError::Config(format!("未知的记忆类型 `{kind}`：{e}")))?;
            let m = Memory::new(content, k)
                .with_importance(importance)
                .with_source(source);

            let mut guard = self.index.lock().await;
            guard
                .add(&m)
                .await
                .map_err(|e| BrainError::Config(format!("记忆写入失败：{e}")))?;

            // 每次写入后落一次快照。
            //
            // 为什么不等调用方批量落盘：`remember` 是「用户要求记住」的语义，
            // 这种写入之后进程重启的概率远高于批量导入场景。而索引是派生数据 ——
            // 不落盘不会丢记忆正文（正文已在 SQLite），但会让重启后的语义检索
            // 变成空结果，看起来就像「记忆丢了」。
            //
            // 落盘失败只告警不返错：记忆正文已经写进真相源了，
            // 把一次 IO 抖动报成「remember 失败」会让模型再写一遍，产生重复。
            if let Err(e) = guard.save() {
                tracing::warn!(error = %e, "向量索引快照落盘失败（记忆正文已写入 SQLite）");
            }
            Ok(m.id)
        }

        fn name(&self) -> &'static str {
            "memory-index"
        }
    }
}

// ---------------------------------------------------------------------------
// 测试替身（供本模块与 orchestrator 的测试共用）
// ---------------------------------------------------------------------------

/// 一个不碰任何数据库的 [`MemoryAccess`] 实现。
///
/// 为什么放在 `#[cfg(test)]` 的**生产文件里**而不是各测试模块内：
/// `tools_exec` 与 `orchestrator` 两个测试模块都要用它，
/// 各写一份会让「失败降级」这类行为的验证口径慢慢分叉。
#[cfg(test)]
pub(crate) mod test_support {
    use std::sync::Mutex;

    use async_trait::async_trait;

    use crate::error::{BrainError, Result};

    use super::{MemoryAccess, MemoryHit};

    /// 一次写入的记录。
    #[derive(Debug, Clone, PartialEq)]
    pub struct WriteRecord {
        pub content: String,
        pub kind: String,
        pub importance: f32,
        pub source: String,
    }

    /// 可控的记忆后端。
    pub struct FakeMemory {
        hits: Vec<MemoryHit>,
        searches: Mutex<Vec<(String, usize)>>,
        writes: Mutex<Vec<WriteRecord>>,
        fail_search: bool,
        fail_remember: bool,
        empty_id: bool,
    }

    impl FakeMemory {
        pub fn new(hits: Vec<MemoryHit>) -> Self {
            Self {
                hits,
                searches: Mutex::new(Vec::new()),
                writes: Mutex::new(Vec::new()),
                fail_search: false,
                fail_remember: false,
                empty_id: false,
            }
        }

        /// 检索永远报错（模拟向量库重建索引 / 嵌入服务超时）。
        pub fn failing_search(mut self) -> Self {
            self.fail_search = true;
            self
        }

        /// 写入永远报错。
        pub fn failing_remember(mut self) -> Self {
            self.fail_remember = true;
            self
        }

        /// 写入返回空 id（模拟实现缺陷）。
        pub fn returning_empty_id(mut self) -> Self {
            self.empty_id = true;
            self
        }

        pub fn searches(&self) -> Vec<(String, usize)> {
            self.searches.lock().unwrap().clone()
        }

        pub fn writes(&self) -> Vec<WriteRecord> {
            self.writes.lock().unwrap().clone()
        }
    }

    #[async_trait]
    impl MemoryAccess for FakeMemory {
        async fn search(&self, query: &str, top_k: usize) -> Result<Vec<MemoryHit>> {
            self.searches
                .lock()
                .unwrap()
                .push((query.to_string(), top_k));
            if self.fail_search {
                return Err(BrainError::Config("向量库不可用".into()));
            }
            Ok(self.hits.clone())
        }

        async fn remember(&self, content: &str, kind: &str, importance: f32) -> Result<String> {
            self.remember_tagged(content, kind, importance, "FakeMemory").await
        }

        async fn remember_tagged(
            &self,
            content: &str,
            kind: &str,
            importance: f32,
            source: &str,
        ) -> Result<String> {
            if self.fail_remember {
                return Err(BrainError::Config("记忆库只读".into()));
            }
            self.writes.lock().unwrap().push(WriteRecord {
                content: content.to_string(),
                kind: kind.to_string(),
                importance,
                source: source.to_string(),
            });
            if self.empty_id {
                return Ok(String::new());
            }
            // 固定 id 而不是 uuid：测试断言需要可预期，而 id 的唯一性
            // 由真实实现负责，不在这里证明。
            Ok(format!("mem-{}", self.writes.lock().unwrap().len()))
        }

        fn name(&self) -> &'static str {
            "fake"
        }
    }

    /// 造一条命中。
    pub fn hit(id: &str, content: &str, kind: &str, score: f32) -> MemoryHit {
        MemoryHit::new(id, content, kind, score)
    }
}

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use std::collections::HashMap;
    use std::sync::Arc;

    use super::test_support::{hit, FakeMemory};
    use super::*;

    fn call(tool: &str, args: &[(&str, &str)]) -> ToolCall {
        ToolCall {
            tool: tool.to_string(),
            args: args
                .iter()
                .map(|(k, v)| (k.to_string(), v.to_string()))
                .collect::<HashMap<_, _>>(),
        }
    }

    fn dispatcher_with(mem: &Arc<FakeMemory>) -> ToolDispatcher {
        let access: Arc<dyn MemoryAccess> = mem.clone();
        ToolDispatcher::new().with(Arc::new(MemoryToolHandler::new(access, "s-1")))
    }

    // -----------------------------------------------------------------------
    // search_memory
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn search_memory_is_dispatched_to_memory_handler() {
        let mem = Arc::new(FakeMemory::new(vec![
            hit("m1", "用户主力机是 5600X + X570", "fact", 0.93),
            hit("m2", "用户偏好简洁回答", "pref", 0.71),
        ]));
        let d = dispatcher_with(&mem);

        let out = d.dispatch(&call("search_memory", &[("query", "主板型号")])).await;

        match out {
            ToolOutcome::Text(t) => {
                assert!(t.contains("命中 2 条"), "{t}");
                assert!(t.contains("5600X"), "命中正文要在里面: {t}");
                assert!(t.contains("0.93"), "相关度要带上: {t}");
                assert!(t.contains("id=m1"), "id 要带上（模型可能要引用）: {t}");
            }
            other => panic!("应为 Text，实际 {other:?}"),
        }
        assert_eq!(
            mem.searches(),
            vec![("主板型号".to_string(), DEFAULT_TOP_K)],
            "应该真的打到记忆后端，且用默认条数"
        );
    }

    #[tokio::test]
    async fn search_memory_without_query_fails_explicitly() {
        let mem = Arc::new(FakeMemory::new(vec![]));
        let d = dispatcher_with(&mem);

        let out = d.dispatch(&call("search_memory", &[])).await;

        match out {
            ToolOutcome::Failed(e) => {
                assert!(e.contains("search_memory"), "要说清哪个工具: {e}");
                assert!(e.contains("query"), "要说清缺哪个参数: {e}");
            }
            other => panic!("应为 Failed，实际 {other:?}"),
        }
        assert!(mem.searches().is_empty(), "参数不会法时不该打后端");
    }

    #[tokio::test]
    async fn search_memory_empty_hits_says_empty_not_failed() {
        let mem = Arc::new(FakeMemory::new(vec![]));
        let d = dispatcher_with(&mem);

        let out = d.dispatch(&call("search_memory", &[("query", "不存在的主题")])).await;

        match out {
            ToolOutcome::Text(t) => {
                assert!(t.contains("没有找到"), "{t}");
                assert!(
                    t.contains("不是检索失败"),
                    "必须和故障区分开，否则模型会说「你没提过」: {t}"
                );
            }
            other => panic!("空结果应是 Text 而不是 Failed，实际 {other:?}"),
        }
    }

    #[tokio::test]
    async fn search_memory_filters_by_kind_with_overfetch() {
        let mem = Arc::new(FakeMemory::new(vec![
            hit("m1", "事实甲", "fact", 0.9),
            hit("m2", "偏好乙", "pref", 0.8),
            hit("m3", "偏好丙", "pref", 0.7),
        ]));
        let d = dispatcher_with(&mem);

        let out = d
            .dispatch(&call("search_memory", &[("query", "偏好"), ("kind", "pref")]))
            .await;

        match out {
            ToolOutcome::Text(t) => {
                assert!(t.contains("偏好乙") && t.contains("偏好丙"), "{t}");
                assert!(!t.contains("事实甲"), "类型过滤要生效: {t}");
            }
            other => panic!("应为 Text，实际 {other:?}"),
        }
        let got = mem.searches();
        assert_eq!(got[0].1, DEFAULT_TOP_K * 3, "带类型过滤要超取，否则会漏");
    }

    #[tokio::test]
    async fn search_memory_rejects_unknown_kind_with_allowed_list() {
        let mem = Arc::new(FakeMemory::new(vec![]));
        let d = dispatcher_with(&mem);

        let out = d
            .dispatch(&call("search_memory", &[("query", "x"), ("kind", "preference")]))
            .await;

        match out {
            ToolOutcome::Failed(e) => {
                assert!(e.contains("preference"), "要带上非法值: {e}");
                assert!(e.contains("fact"), "要列出合法取值: {e}");
            }
            other => panic!("应为 Failed，实际 {other:?}"),
        }
        assert!(mem.searches().is_empty(), "非法参数不该打后端");
    }

    #[tokio::test]
    async fn search_memory_backend_error_degrades_to_failed() {
        let mem = Arc::new(FakeMemory::new(vec![]).failing_search());
        let d = dispatcher_with(&mem);

        let out = d.dispatch(&call("search_memory", &[("query", "q")])).await;

        match out {
            ToolOutcome::Failed(e) => {
                assert!(e.contains("检索失败"), "{e}");
                assert!(e.contains("向量库不可用"), "要带上后端原因: {e}");
            }
            other => panic!("应为 Failed，实际 {other:?}"),
        }
    }

    #[tokio::test]
    async fn search_memory_caps_top_k() {
        let mem = Arc::new(FakeMemory::new(vec![]));
        let d = dispatcher_with(&mem);

        let _ = d
            .dispatch(&call("search_memory", &[("query", "q"), ("top_k", "10000")]))
            .await;
        assert_eq!(mem.searches()[0].1, MAX_TOP_K, "上限必须真的夹住");

        let _ = d
            .dispatch(&call("search_memory", &[("query", "q2"), ("top_k", "0")]))
            .await;
        assert_eq!(mem.searches()[1].1, 1, "0 夹到 1，不是 0");
    }

    #[tokio::test]
    async fn search_memory_rejects_non_integer_top_k() {
        let mem = Arc::new(FakeMemory::new(vec![]));
        let d = dispatcher_with(&mem);

        let out = d
            .dispatch(&call("search_memory", &[("query", "q"), ("top_k", "很多")]))
            .await;
        match out {
            ToolOutcome::Failed(e) => {
                assert!(e.contains("top_k"), "{e}");
                assert!(e.contains("很多"), "要带上原值: {e}");
            }
            other => panic!("应为 Failed，实际 {other:?}"),
        }
    }

    // -----------------------------------------------------------------------
    // remember
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn remember_writes_and_returns_non_empty_id() {
        let mem = Arc::new(FakeMemory::new(vec![]));
        let d = dispatcher_with(&mem);

        let out = d
            .dispatch(&call("remember", &[("content", "服务器是 api.example.com")]))
            .await;

        match out {
            ToolOutcome::Text(t) => {
                assert!(t.contains("已写入长期记忆"), "{t}");
                assert!(t.contains("id=mem-1"), "id 必须非空且回显: {t}");
                assert!(t.contains("api.example.com"), "内容要回显: {t}");
            }
            other => panic!("应为 Text，实际 {other:?}"),
        }

        let writes = mem.writes();
        assert_eq!(writes.len(), 1);
        assert_eq!(writes[0].content, "服务器是 api.example.com");
        assert_eq!(writes[0].kind, DEFAULT_KIND, "缺省类型应为 fact");
        assert!((writes[0].importance - DEFAULT_IMPORTANCE).abs() < 1e-6);
        assert_eq!(writes[0].source, "tool:remember:s-1", "会话 id 要落成来源标记");
    }

    #[tokio::test]
    async fn remember_without_content_fails_and_says_what_is_missing() {
        let mem = Arc::new(FakeMemory::new(vec![]));
        let d = dispatcher_with(&mem);

        let out = d.dispatch(&call("remember", &[("kind", "fact")])).await;

        match out {
            ToolOutcome::Failed(e) => {
                assert!(e.contains("remember"), "要说清哪个工具: {e}");
                assert!(e.contains("content"), "要说清缺哪个参数: {e}");
                assert!(e.contains("缺少必填参数"), "要说明是缺参数: {e}");
            }
            other => panic!("应为 Failed，实际 {other:?}"),
        }
        assert!(mem.writes().is_empty(), "参数不全时不该写入");
    }

    #[tokio::test]
    async fn remember_parses_kind_and_clamps_importance() {
        let mem = Arc::new(FakeMemory::new(vec![]));
        let d = dispatcher_with(&mem);

        let _ = d
            .dispatch(&call(
                "remember",
                &[("content", "喜欢简洁"), ("kind", "PREF"), ("importance", "9")],
            ))
            .await;

        let writes = mem.writes();
        assert_eq!(writes[0].kind, "pref", "kind 应小写归一");
        assert!((writes[0].importance - 1.0).abs() < 1e-6, "越界应夹到 1");
    }

    #[tokio::test]
    async fn remember_rejects_non_numeric_importance() {
        let mem = Arc::new(FakeMemory::new(vec![]));
        let d = dispatcher_with(&mem);

        let out = d
            .dispatch(&call("remember", &[("content", "x"), ("importance", "很高")]))
            .await;
        match out {
            ToolOutcome::Failed(e) => assert!(e.contains("importance"), "{e}"),
            other => panic!("应为 Failed，实际 {other:?}"),
        }
        assert!(mem.writes().is_empty());
    }

    #[tokio::test]
    async fn remember_backend_error_degrades_to_failed() {
        let mem = Arc::new(FakeMemory::new(vec![]).failing_remember());
        let d = dispatcher_with(&mem);

        let out = d.dispatch(&call("remember", &[("content", "x")])).await;

        match out {
            ToolOutcome::Failed(e) => {
                assert!(e.contains("写入失败"), "{e}");
                assert!(e.contains("记忆库只读"), "要带后端原因: {e}");
            }
            other => panic!("应为 Failed，实际 {other:?}"),
        }
    }

    #[tokio::test]
    async fn remember_with_empty_id_is_reported_as_failure() {
        let mem = Arc::new(FakeMemory::new(vec![]).returning_empty_id());
        let d = dispatcher_with(&mem);

        let out = d.dispatch(&call("remember", &[("content", "x")])).await;

        match out {
            ToolOutcome::Failed(e) => assert!(e.contains("空 id"), "{e}"),
            other => panic!("空 id 不能当成功，实际 {other:?}"),
        }
    }

    // -----------------------------------------------------------------------
    // 分发语义
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn unknown_tool_is_delegated() {
        let mem = Arc::new(FakeMemory::new(vec![]));
        let d = dispatcher_with(&mem);

        // fetch_url / run_command 是 Execute 类，不该被内部 handler 认领
        for tool in ["run_command", "fetch_url", "nonexistent_tool"] {
            let out = d.dispatch(&call(tool, &[("command", "ls")])).await;
            assert_eq!(out, ToolOutcome::Delegate, "工具 `{tool}` 应交给执行部");
        }
        assert!(mem.searches().is_empty() && mem.writes().is_empty());
    }

    #[tokio::test]
    async fn empty_dispatcher_delegates_everything() {
        let d = ToolDispatcher::new();
        assert!(d.is_empty());
        assert!(!d.handles("search_memory"));
        assert_eq!(
            d.dispatch(&call("search_memory", &[("query", "q")])).await,
            ToolOutcome::Delegate,
            "没配 handler 时应退回执行部，而不是假装查过了"
        );
    }

    #[tokio::test]
    async fn handles_lists_exactly_the_supported_tools() {
        let mem = Arc::new(FakeMemory::new(vec![]));
        let h = MemoryToolHandler::new(mem as Arc<dyn MemoryAccess>, "s");
        assert_eq!(h.handles(), &["search_memory", "remember"]);
        assert_eq!(h.session_id(), "s");
    }

    #[tokio::test]
    async fn blank_session_id_does_not_produce_dangling_colon() {
        let mem = Arc::new(FakeMemory::new(vec![]));
        let d = ToolDispatcher::new().with(Arc::new(MemoryToolHandler::new(
            mem.clone() as Arc<dyn MemoryAccess>,
            "   ",
        )));

        let _ = d.dispatch(&call("remember", &[("content", "x")])).await;
        assert_eq!(mem.writes()[0].source, "tool:remember", "空会话不该拼出尾部冒号");
    }

    #[tokio::test]
    async fn custom_handler_is_used_for_its_own_names() {
        // 分发器不该只认 MemoryToolHandler：任何实现都能挂进来。
        struct Echo;
        #[async_trait::async_trait]
        impl InternalToolHandler for Echo {
            async fn handle(&self, call: &ToolCall) -> ToolOutcome {
                ToolOutcome::Text(format!("echo:{}", call.arg("text").unwrap_or("")))
            }
            fn handles(&self) -> &[&str] {
                &["echo"]
            }
        }

        let d = ToolDispatcher::new().with(Arc::new(Echo));
        assert_eq!(
            d.dispatch(&call("echo", &[("text", "hi")])).await,
            ToolOutcome::Text("echo:hi".into())
        );
        assert_eq!(d.dispatch(&call("remember", &[])).await, ToolOutcome::Delegate);
    }

    #[test]
    fn dispatcher_debug_lists_tool_names() {
        let mem = Arc::new(FakeMemory::new(vec![]));
        let d = dispatcher_with(&mem);
        let s = format!("{d:?}");
        assert!(s.contains("search_memory"), "{s}");
        assert!(s.contains("handlers: 1"), "{s}");
    }

    // -----------------------------------------------------------------------
    // 纯函数
    // -----------------------------------------------------------------------

    #[test]
    fn render_hits_numbers_and_marks_items() {
        let s = render_hits("q", &[hit("a", "甲", "fact", 0.5), hit("b", "乙", "pref", 2.0)]);
        assert!(s.contains("1. [fact] 甲（相关度 0.50，id=a）"), "{s}");
        assert!(s.contains("2. [pref] 乙（相关度 1.00，id=b）"), "越界要夹: {s}");
    }

    #[test]
    fn render_hits_handles_nan_score() {
        let s = render_hits("q", &[hit("a", "甲", "fact", f32::NAN)]);
        assert!(s.contains("0.00"), "NaN 必须被替换，不能原样给模型: {s}");
    }
}

// ---------------------------------------------------------------------------
// 真实存储适配的集成测试
// ---------------------------------------------------------------------------

/// 用内存 SQLite 跑一遍闭环：写进去 → 检索出来。
///
/// 为什么必须有这一层：上面所有用例用的都是 `FakeMemory`，
/// 它们能证明「分发与格式化」是对的，但证明不了
/// **真的能把数据写进 `MemoryStore` 再按关键词取回来** ——
/// 而后者才是部署时唯一重要的那条路径。两者用同一个 trait，
/// 却各有一半的出错可能（类型换算、source 拼接、kind 解析）。
#[cfg(all(test, feature = "core"))]
mod store_tests {
    use std::sync::Arc;

    use jarvis_core::store::MemoryStore;

    use super::store_access::MemoryStoreAccess;
    use super::*;

    fn access() -> (Arc<MemoryStore>, Arc<dyn MemoryAccess>) {
        let store = Arc::new(MemoryStore::open_in_memory().expect("内存库"));
        let a: Arc<dyn MemoryAccess> = Arc::new(MemoryStoreAccess::new(store.clone()));
        (store, a)
    }

    #[tokio::test]
    async fn remember_then_search_roundtrips_through_sqlite() {
        let (store, access) = access();

        let id = access
            .remember_tagged("用户主力机是 5600X + X570", "fact", 0.8, "tool:remember:s1")
            .await
            .expect("写入应成功");
        assert!(!id.is_empty(), "必须返回 id");

        // 真的落库了
        assert_eq!(store.count().unwrap(), 1);
        let back = store.get(&id).unwrap().expect("库里应有这条");
        assert_eq!(back.content, "用户主力机是 5600X + X570");
        assert_eq!(back.kind.as_str(), "fact");
        assert_eq!(back.source, "tool:remember:s1", "来源标记要落进 source");
        assert!((back.importance - 0.8).abs() < 1e-6, "重要度要带上");

        // 关键词能检索回来
        let hits = access.search("5600X", 10).await.expect("检索应成功");
        assert_eq!(hits.len(), 1, "{hits:?}");
        assert_eq!(hits[0].id, id);
        assert!(hits[0].content.contains("5600X"));
    }

    #[tokio::test]
    async fn search_through_store_returns_empty_for_unrelated_query() {
        let (_store, access) = access();
        access
            .remember("用户在写 Rust 内核", "fact", 0.5)
            .await
            .unwrap();

        let hits = access.search("完全无关的话题", 10).await.unwrap();
        assert!(hits.is_empty(), "{hits:?}");
    }

    #[tokio::test]
    async fn remember_rejects_unknown_kind_without_writing() {
        let (store, access) = access();
        let err = access
            .remember("x", "nonsense", 0.5)
            .await
            .expect_err("非法 kind 必须报错");
        assert!(err.to_string().contains("nonsense"), "{err}");
        assert_eq!(store.count().unwrap(), 0, "报错时不该留下半条");
    }

    #[tokio::test]
    async fn handler_over_store_produces_model_readable_text() {
        // 端到端：MemoryToolHandler + 真实 SQLite → 模型能读的一段文本
        let (_store, access) = access();
        access
            .remember_tagged("上周部署了 CS2 专服", "event", 0.9, "t")
            .await
            .unwrap();

        let h = MemoryToolHandler::new(access, "s");
        let out = h
            .handle(&ToolCall {
                tool: "search_memory".into(),
                args: [("query".to_string(), "CS2".to_string())]
                    .into_iter()
                    .collect(),
            })
            .await;

        match out {
            ToolOutcome::Text(t) => {
                assert!(t.contains("命中 1 条"), "{t}");
                assert!(t.contains("CS2"), "{t}");
                assert!(t.contains("[event]"), "类型要带上: {t}");
            }
            other => panic!("应为 Text，实际 {other:?}"),
        }
    }

    // -----------------------------------------------------------------------
    // handler panic 隔离
    // -----------------------------------------------------------------------

    /// 会 panic 的 handler。用来验证工具分发的防护。
    struct PanicHandler;

    #[async_trait::async_trait]
    impl InternalToolHandler for PanicHandler {
        async fn handle(&self, _call: &ToolCall) -> ToolOutcome {
            panic!("handler 故意的崩溃");
        }
        fn handles(&self) -> &[&str] {
            &["boom"]
        }
    }

    /// handler panic 之后：返回明确的 Failed，**不是 Delegate**。
    ///
    /// # 为什么不能是 Delegate
    ///
    /// `Delegate` 的语义是「没有 handler 认领，交给执行部」。
    /// 但这里已经被认领过了 —— 交给执行部会去执行一个不该执行的命令，
    /// 结果不可预测。必须是「失败」，而且要说服模型别重试。
    #[tokio::test]
    async fn handler_panic_becomes_failed_not_delegate() {
        crate::plugin::guard::reset_panic_count();
        let d = ToolDispatcher::new().with(Arc::new(PanicHandler));
        let call = ToolCall {
            tool: "boom".into(),
            args: std::collections::HashMap::new(),
        };
        let out = d.dispatch(&call).await;
        match out {
            ToolOutcome::Failed(msg) => {
                assert!(msg.contains("boom"), "要说清是哪个工具: {msg}");
                assert!(
                    msg.contains("插件") || msg.contains("崩"),
                    "要说清这是插件缺陷: {msg}"
                );
            }
            other => panic!("应该是 Failed，实际是 {other:?}"),
        }
        assert!(
            crate::plugin::guard::total_panics() > 0,
            "panic 计数该增加"
        );
    }

    /// panic 之后**别的 handler 照常工作**。
    #[tokio::test]
    async fn other_handlers_still_work_after_one_panics() {
        // 一个认领 "boom" 的坏 handler + 一个认领 "ok" 的好 handler
        struct GoodHandler;
        #[async_trait::async_trait]
        impl InternalToolHandler for GoodHandler {
            async fn handle(&self, _c: &ToolCall) -> ToolOutcome {
                ToolOutcome::Text("好".into())
            }
            fn handles(&self) -> &[&str] {
                &["ok"]
            }
        }

        let d = ToolDispatcher::new()
            .with(Arc::new(PanicHandler))
            .with(Arc::new(GoodHandler));

        // 先让坏的崩一次
        let bad_call = ToolCall {
            tool: "boom".into(),
            args: Default::default(),
        };
        let bad_out = d.dispatch(&bad_call).await;
        assert!(matches!(bad_out, ToolOutcome::Failed(_)));

        // 好的照常
        let good_call = ToolCall {
            tool: "ok".into(),
            args: Default::default(),
        };
        let good_out = d.dispatch(&good_call).await;
        assert!(matches!(good_out, ToolOutcome::Text(t) if t == "好"));
    }
}
