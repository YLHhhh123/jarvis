//! 知识库工具的声明与执行。
//!
//! # 为什么放在 brain 而不是 core
//!
//! `core` 提供 [`KbService`]（入库 / 检索 / 展开），但它不认识「工具」这个概念 ——
//! 工具是**决策部**的词汇（模型能看见什么、参数怎么描述、结果怎么渲染给模型）。
//! 把 `ToolSpec` 放进 core 会让存储层依赖提示词格式，那是反向依赖。
//!
//! # 工具描述决定模型会不会用
//!
//! 需求里点明的一条：「描述要写清『不要凭记忆』」。
//!
//! 这不是修辞。模型的默认行为是「我知道答案就直接答」，而知识库的价值
//! 恰恰在于它知道模型**不知道**的东西（用户私有文档）。如果描述只写
//! 「检索文档」，模型会把它当成一个可选的补充手段，在它觉得「我记得」
//! 的时候跳过它 —— 于是用户在文档里写的东西永远不会被引用。
//!
//! 所以描述里必须有一句明确的行为指令：**回答文档相关问题时先查，
//! 不要凭记忆**。同理 `list_knowledge` 要说明「不确定有哪些文档时先列出来」。
//!
//! 这两条有测试盯着（`descriptions_carry_the_behavioural_instruction`），
//! 因为「描述被改短了」是一个不会报错、只会让命中率下降的退化。
//!
//! # 三个失败模式，三种文本
//!
//! | 情况 | 返回 |
//! |------|------|
//! | 参数错（空 query） | [`ToolOutcome::Failed`]，点名哪個参数错 |
//! | 检索能力不可用（没配嵌入） | [`ToolOutcome::Failed`]，说明是配置问题 |
//! | 检索成功但没命中 | [`ToolOutcome::Text`]，说明「这是空结果，不是失败」 |
//!
//! 第三种必须是 `Text` 而不是 `Failed`：模型需要知道「查了，文档里没有」，
//! 才能回答「文档里没提这件事」。把它报成失败会让模型以为工具坏了。

use std::sync::Arc;

use jarvis_core::kb::service::{KbService, SearchRequest};

use crate::tools::{ParamSpec, ToolCall, ToolKind, ToolSpec};
use crate::tools_exec::{InternalToolHandler, ToolOutcome};

/// `search_knowledge` 的工具名。
///
/// 导成常量：装配方（`jarvis` crate）要在注册表里挂它，
/// 两处各写一遍字符串迟早漂移，而漂移的表现是「模型调了一个不存在的工具」。
pub const SEARCH_KNOWLEDGE: &str = "search_knowledge";

/// `list_knowledge` 的工具名。
pub const LIST_KNOWLEDGE: &str = "list_knowledge";

/// `search_knowledge` 的默认条数（与配置 `[knowledge] top_k` 缺省一致）。
const DEFAULT_TOP_K: usize = 5;

/// `search_knowledge` 的条数硬上限。
///
/// 与 `search_memory` 的 64 同理但更紧：文档块比记忆条长一个数量级
/// （600 字 vs 几十字），一次塞 64 块就是四万字，上下文直接爆掉。
const MAX_TOP_K: usize = 20;

/// `search_knowledge` 的参数个数（query / top_k / doc_id）。
/// 保留这个常量是为了让「实现读几个参数」在代码里显式可见。
const SEARCH_PARAMS: usize = 3;

/// 两个工具的名字（`handles()` 的返回值）。
const KB_HANDLED: &[&str] = &[SEARCH_KNOWLEDGE, LIST_KNOWLEDGE];

// ---------------------------------------------------------------------------
// 工具声明
// ---------------------------------------------------------------------------

/// `search_knowledge` 的规格。
///
/// 描述里的三句话各有用途：
/// 1. 「在用户上传的文档里检索」—— 划清与 `search_memory` 的边界，
///    否则模型会在两个工具之间随机选；
/// 2. 「回答文档内容的问题时用它」—— 给出触发条件；
/// 3. 「不要凭记忆」—— 断掉「我知道就直接答」这条捷径。
pub fn search_knowledge_spec() -> ToolSpec {
    ToolSpec {
        name: SEARCH_KNOWLEDGE.into(),
        description: "在用户上传的文档（知识库）里检索相关片段。\
                      回答关于文档内容的问题时必须先用它查证，不要凭记忆直接答 —— \
                      文档里写的和你记得的经常不一致，凭记忆会答错。\
                      与 `search_memory` 不同：这里查的是用户上传的文件，不是聊天记录。"
            .into(),
        kind: ToolKind::Internal,
        params: vec![
            ParamSpec::required(
                "query",
                "string",
                "检索语句。用文档里可能出现的说法，而不是口语提问",
            ),
            ParamSpec::optional(
                "top_k",
                "integer",
                "返回条数，缺省 5。文档块较长，不建议超过 10",
            ),
            ParamSpec::optional(
                "doc_id",
                "string",
                "只在这一份文档里查。不确定 id 时先调 `list_knowledge`",
            ),
        ],
    }
}

/// `list_knowledge` 的规格。
pub fn list_knowledge_spec() -> ToolSpec {
    ToolSpec {
        name: LIST_KNOWLEDGE.into(),
        description: "列出知识库里已上传的全部文档（标题、格式、分块数、上传时间）。\
                      不确定有哪些文档可查、或需要拿到某份文档的 doc_id 来限定检索范围时用它。\
                      它只列清单，不返回正文 —— 要正文请用 `search_knowledge`。"
            .into(),
        kind: ToolKind::Internal,
        params: vec![],
    }
}

// ---------------------------------------------------------------------------
// handler
// ---------------------------------------------------------------------------

/// 知识库工具的执行器。
pub struct KbToolHandler {
    service: Arc<KbService>,
}

impl KbToolHandler {
    /// 构造。
    pub fn new(service: Arc<KbService>) -> Self {
        Self { service }
    }

    /// `search_knowledge`
    async fn do_search(&self, call: &ToolCall) -> ToolOutcome {
        let query = match call.require("query") {
            Ok(q) => q.trim(),
            Err(e) => return ToolOutcome::Failed(e.to_string()),
        };
        if query.is_empty() {
            return ToolOutcome::Failed(format!(
                "工具 `{SEARCH_KNOWLEDGE}` 的参数 `query` 是空串；\
                 要查什么，请写一句自然语言（用文档里的说法效果更好）"
            ));
        }

        let top_k = match parse_top_k(call) {
            Ok(n) => n,
            Err(e) => return ToolOutcome::Failed(e),
        };

        let mut req = SearchRequest::new(query).with_top_k(top_k);
        if let Some(id) = call.arg("doc_id").map(str::trim).filter(|s| !s.is_empty()) {
            req = req.with_doc(id);
        }

        match self.service.search(req).await {
            Ok(hits) => ToolOutcome::Text(render_hits(query, top_k, &hits)),
            // 不 `?` 上去：检索失败不该让整轮对话失败。错误原文进文本，
            // 让模型能如实告诉用户「知识库查不了」，而不是假装查过。
            Err(e) => ToolOutcome::Failed(format!("知识库检索失败：{e}")),
        }
    }

    /// `list_knowledge`
    fn do_list(&self) -> ToolOutcome {
        let docs = match self.service.list() {
            Ok(d) => d,
            Err(e) => return ToolOutcome::Failed(format!("读取知识库文档列表失败：{e}")),
        };
        if docs.is_empty() {
            return ToolOutcome::Text(
                "知识库里还没有任何文档（这是空结果，不是失败）。\
                 需要用户先上传文件。"
                    .to_string(),
            );
        }

        let mut s = format!("知识库里有 {} 份文档：", docs.len());
        for (i, d) in docs.iter().enumerate() {
            s.push_str(&format!(
                "\n{}. 《{}》（格式 {}，{} 块，{}，id={}）",
                i + 1,
                d.title,
                d.format,
                d.chunk_count,
                human_time(d.created_at_ms),
                d.id,
            ));
        }
        ToolOutcome::Text(s)
    }
}

impl std::fmt::Debug for KbToolHandler {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("KbToolHandler")
            .field("search_available", &self.service.search_available())
            .finish()
    }
}

#[async_trait::async_trait]
impl InternalToolHandler for KbToolHandler {
    async fn handle(&self, call: &ToolCall) -> ToolOutcome {
        match call.tool.as_str() {
            SEARCH_KNOWLEDGE => self.do_search(call).await,
            LIST_KNOWLEDGE => self.do_list(),
            other => {
                // 分发器只在 `handles()` 命中时才调进来，正常走不到这里。
                // 但不 panic：一个拼错的名字不该炸掉进程。
                tracing::warn!(tool = other, "KbToolHandler 不认识这个工具名，交回上层");
                ToolOutcome::Delegate
            }
        }
    }

    fn handles(&self) -> &[&str] {
        KB_HANDLED
    }
}

// ---------------------------------------------------------------------------
// 参数解析
// ---------------------------------------------------------------------------

/// 解析 `top_k`：缺省 5，夹到 `1..=20`。
///
/// 夹取而不是报错 —— 越界是资源边界问题，不该让模型重试一轮。
/// 但「不是整数」必须报错：静默回退会把「模型给了 `abc`」变成
/// 「系统用了 5」，事后无法解释结果。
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

/// 把命中渲染成给模型看的文本。
///
/// 带出处（标题 + 段号）而不是只给正文：模型需要它们才能说
/// 「《运维手册》第 3 段提到…」，用户才信得过这个答案。
fn render_hits(query: &str, top_k: usize, hits: &[jarvis_core::store::kb::KbHit]) -> String {
    if hits.is_empty() {
        return format!(
            "在知识库里没有找到与 `{query}` 相关的片段（检索成功，只是没有命中）。\
             可以换个说法再试，或用 `list_knowledge` 看看到底有哪些文档。"
        );
    }

    let mut s = format!(
        "在知识库里检索 `{query}`（取前 {top_k} 条），命中 {} 条：",
        hits.len()
    );
    for (i, h) in hits.iter().enumerate() {
        // 分数可能是 NaN 或越界（不同来源的后端），就地夹一下再展示。
        let score = if h.score.is_finite() {
            h.score.clamp(0.0, 1.0)
        } else {
            0.0
        };
        s.push_str(&format!(
            "\n{}. 《{}》第 {} 段（相关度 {:.2}，doc_id={}）\n{}",
            i + 1,
            h.doc_title,
            h.chunk_ordinal + 1,
            score,
            h.doc_id,
            h.text.trim(),
        ));
    }
    s.push_str("\n\n请基于以上片段回答，并注明出自哪份文档的第几段。");
    s
}

/// 毫秒时间戳 → `2026-12-09 03:11` 形式。
///
/// 为什么要格式化而不是直接给毫秒：模型看到 `1765000000000` 无法判断
/// 「这是多久以前」，也就说不出「这份文档是最新的」。给人看的时间
/// 比给人看的时间戳有用。
///
/// 手写而不是用 `chrono`：`jarvis-brain` 不依赖 `chrono`（那是 core 的
/// 依赖），为了一个日期格式化往决策部塞一条时间库依赖不值得。
/// 这里只需要「YYYY-MM-DD HH:MM」，用 UTC 时间做公历换算足够 ——
/// 时区差异对「这份文档是哪天传的」没有意义。
fn human_time(ms: i64) -> String {
    // 负时间戳（1970 前）在本场景不可能出现，但也不能 panic。
    if ms < 0 {
        return format!("{ms}ms");
    }
    let secs = ms / 1000;
    let days = secs / 86_400;
    let rem = secs % 86_400;
    let (h, m) = (rem / 3600, (rem % 3600) / 60);
    let (y, mo, d) = civil_from_days(days);
    format!("{y:04}-{mo:02}-{d:02} {h:02}:{m:02}")
}

/// 「1970-01-01 起的天数」→ `(年, 月, 日)`。
///
/// 用的是 Howard Hinnant 的 `civil_from_days` 算法：纯整数运算，
/// 对任何 `i64` 天数值都成立，没有查表也没有浮点。
fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64; // [0, 146096]
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365; // [0, 399]
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100); // [0, 365]
    let mp = (5 * doy + 2) / 153; // [0, 11]
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32; // [1, 31]
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32; // [1, 12]
    (if m <= 2 { y + 1 } else { y }, m, d)
}

/// 把知识库工具挂进注册表。
///
/// 单独一个函数而不是塞进 `ToolRegistry::with_builtins`：
/// 知识库是**可选能力**（没配 `[knowledge] enabled` 时连表都不建），
/// 而 `with_builtins` 是每个部署都有的骨架工具。混在一起会让
/// 「没开知识库的部署也在提示词里看到 search_knowledge」——
/// 模型会去调一个永远失败的具。
pub fn register_kb_tools(registry: &crate::tools::ToolRegistry) {
    registry.register(search_knowledge_spec());
    registry.register(list_knowledge_spec());
}

/// 知识库工具名清单，供装配方做白名单。
pub fn kb_tool_names() -> Vec<String> {
    KB_HANDLED.iter().map(|s| s.to_string()).collect()
}

/// 参数个数自检：规格里声明的参数名，与实现真正读取的参数名必须一致。
///
/// 为什么要这条：`ParamSpec` 只是提示词文本，运行时不做校验。
/// 如果有人给 spec 加了个参数却没在实现里读，模型会传一个
/// 永远被忽略的参数 —— 那种缺陷没有任何报错，只会让检索结果莫名变差。
#[cfg(test)]
fn declared_param_names() -> Vec<String> {
    search_knowledge_spec()
        .params
        .into_iter()
        .map(|p| p.name)
        .collect()
}

/// 实现真正从 `ToolCall` 里读的参数名。
///
/// 与 [`KbToolHandler::do_search`] 里的 `call.arg(..)` / `call.require(..)`
/// 一一对应。改实现时这张表必须同步改 —— 测试会比对两边，
/// 并顺带核对其条数等于 [`SEARCH_PARAMS`]。
#[cfg(test)]
fn implementation_param_names() -> Vec<String> {
    let v = vec!["query".to_string(), "top_k".to_string(), "doc_id".to_string()];
    assert_eq!(v.len(), SEARCH_PARAMS, "SEARCH_PARAMS 与实际读取数不一致");
    v
}

/// 便于测试注入：一个「不联网」的服务。
#[cfg(test)]
pub(crate) fn test_service() -> Arc<KbService> {
    use jarvis_core::store::kb::InMemoryKbBackend;
    Arc::new(KbService::new(
        Arc::new(InMemoryKbBackend::new()),
        None,
        600,
        80,
        5,
    ))
}

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use jarvis_core::store::kb::{KbBackend, KbChunk, KbDocument};
    use std::collections::HashMap;

    fn call(tool: &str, args: &[(&str, &str)]) -> ToolCall {
        ToolCall {
            tool: tool.into(),
            args: args
                .iter()
                .map(|(k, v)| (k.to_string(), v.to_string()))
                .collect::<HashMap<_, _>>(),
        }
    }

    /// 造一个装了文档、但没有嵌入服务的服务。
    fn service_with_docs() -> Arc<KbService> {
        let backend = Arc::new(jarvis_core::store::kb::InMemoryKbBackend::new());
        let b: &dyn KbBackend = backend.as_ref();
        b.put_document(&KbDocument {
            id: "d1".into(),
            title: "运维手册".into(),
            format: "md".into(),
            content: "全文".into(),
            sha256: "s1".into(),
            created_at_ms: 1_700_000_000_000,
            chunk_count: 2,
            bytes: 100,
        })
        .unwrap();
        b.put_chunks(&[
            KbChunk {
                id: "d1-0".into(),
                doc_id: "d1".into(),
                ordinal: 0,
                text: "端口是 8080。".into(),
                embedding: None,
            },
            KbChunk {
                id: "d1-1".into(),
                doc_id: "d1".into(),
                ordinal: 1,
                text: "数据库在 3306。".into(),
                embedding: None,
            },
        ])
        .unwrap();

        Arc::new(KbService::new(backend, None, 600, 80, 5))
    }

    // ---- 33. 两个工具都在注册表里 ----

    #[test]
    fn both_tools_are_in_the_registry_after_register() {
        let r = crate::tools::ToolRegistry::new();
        register_kb_tools(&r);
        assert!(
            r.get(SEARCH_KNOWLEDGE).is_some(),
            "search_knowledge 必须注册进注册表"
        );
        assert!(
            r.get(LIST_KNOWLEDGE).is_some(),
            "list_knowledge 必须注册进注册表"
        );
        assert_eq!(r.len(), 2, "只该有这两个 KB 工具");
    }

    #[test]
    fn kb_tools_coexist_with_builtins() {
        // 真实装配路径：内置工具 + KB 工具。
        let r = crate::tools::ToolRegistry::with_builtins();
        let before = r.len();
        register_kb_tools(&r);
        assert_eq!(r.len(), before + 2);
        assert!(r.get("search_memory").is_some(), "内置工具不能被顶掉");
        assert!(r.get(SEARCH_KNOWLEDGE).is_some());
    }

    // ---- 34. 描述含关键词 ----

    #[test]
    fn descriptions_carry_the_behavioural_instruction() {
        let spec = search_knowledge_spec();
        // 这三条是「模型会不会用它」的决定因素。
        assert!(
            spec.description.contains("不要凭记忆"),
            "描述必须明确禁止凭记忆作答（否则模型会跳过工具）：{}",
            spec.description
        );
        assert!(
            spec.description.contains("文档"),
            "描述要点明检索对象是文档：{}",
            spec.description
        );
        assert!(
            spec.description.contains("search_memory"),
            "描述要与 search_memory 划清边界：{}",
            spec.description
        );

        let list = list_knowledge_spec();
        assert!(
            list.description.contains("列出"),
            "list_knowledge 的描述要说清是「列出」：{}",
            list.description
        );
        assert!(
            list.description.contains("doc_id"),
            "要说明它的用处之一是拿 doc_id：{}",
            list.description
        );
    }

    #[test]
    fn kind_is_internal_for_both() {
        // Internal = 决策部自己处理，不下发给执行部。
        // 标成 Execute 会让它被拼成一条 shell 命令。
        assert_eq!(search_knowledge_spec().kind, ToolKind::Internal);
        assert_eq!(list_knowledge_spec().kind, ToolKind::Internal);
    }

    #[test]
    fn search_params_match_the_requirement() {
        let spec = search_knowledge_spec();
        assert_eq!(spec.params.len(), 3, "query / top_k / doc_id");
        assert_eq!(spec.params[0].name, "query");
        assert!(spec.params[0].required, "query 必填");
        assert_eq!(spec.params[1].name, "top_k");
        assert!(!spec.params[1].required);
        assert_eq!(spec.params[2].name, "doc_id");
        assert!(!spec.params[2].required);
        assert!(list_knowledge_spec().params.is_empty(), "list 不需要参数");
    }

    #[test]
    fn spec_and_implementation_agree_on_param_names() {
        let mut declared = declared_param_names();
        let mut implemented = implementation_param_names();
        declared.sort();
        implemented.sort();
        assert_eq!(
            declared, implemented,
            "规格声明与实现读取的参数必须一一对应（多一个 = 模型传了也没人用）"
        );
    }

    // ---- 35. 空 query 被拒 ----

    #[tokio::test]
    async fn empty_query_is_rejected() {
        let h = KbToolHandler::new(service_with_docs());
        let out = h.handle(&call(SEARCH_KNOWLEDGE, &[("query", "   ")])).await;
        match out {
            ToolOutcome::Failed(msg) => {
                assert!(msg.contains("query"), "报错要点名参数: {msg}");
                assert!(msg.contains("空串"), "报错要说清是空的: {msg}");
            }
            other => panic!("空 query 必须被拒绝，实际 {other:?}"),
        }
    }

    #[tokio::test]
    async fn missing_query_is_rejected() {
        let h = KbToolHandler::new(service_with_docs());
        let out = h.handle(&call(SEARCH_KNOWLEDGE, &[])).await;
        assert!(matches!(out, ToolOutcome::Failed(_)), "缺 query 必须失败");
    }

    #[tokio::test]
    async fn non_integer_top_k_is_rejected_not_defaulted() {
        // 静默回退会把「模型给了 abc」变成「系统用了 5」，事后无从解释。
        let h = KbToolHandler::new(service_with_docs());
        let out = h
            .handle(&call(SEARCH_KNOWLEDGE, &[("query", "端口"), ("top_k", "abc")]))
            .await;
        match out {
            ToolOutcome::Failed(msg) => assert!(msg.contains("top_k"), "{msg}"),
            other => panic!("非整数 top_k 必须报错，实际 {other:?}"),
        }
    }

    #[tokio::test]
    async fn top_k_is_clamped_not_rejected() {
        // 越界是资源边界问题，夹取即可，不该让模型重试。
        let h = KbToolHandler::new(service_with_docs());
        let out = h
            .handle(&call(SEARCH_KNOWLEDGE, &[("query", "端口"), ("top_k", "9999")]))
            .await;
        // 服务没配嵌入 → 会走到 Failed，但**不是**「top_k 非法」那条。
        match out {
            ToolOutcome::Failed(msg) => {
                assert!(
                    !msg.contains("不是整数"),
                    "有效整数不该被拒: {msg}"
                );
                assert!(msg.contains("嵌入") || msg.contains("未配置"), "{msg}");
            }
            other => panic!("{other:?}"),
        }
    }

    // ---- 行为 ----

    #[tokio::test]
    async fn search_without_embedder_fails_with_config_hint() {
        // 「没配服务」和「库里没有」必须可区分。
        let h = KbToolHandler::new(service_with_docs());
        let out = h.handle(&call(SEARCH_KNOWLEDGE, &[("query", "端口")])).await;
        match out {
            ToolOutcome::Failed(msg) => {
                assert!(msg.contains("未配置嵌入"), "要说明是配置问题: {msg}");
            }
            other => panic!("{other:?}"),
        }
    }

    #[tokio::test]
    async fn list_returns_documents_with_ids() {
        let h = KbToolHandler::new(service_with_docs());
        let out = h.handle(&call(LIST_KNOWLEDGE, &[])).await;
        match out {
            ToolOutcome::Text(s) => {
                assert!(s.contains("运维手册"), "要列出标题: {s}");
                assert!(s.contains("id=d1"), "要给出 doc_id: {s}");
                assert!(s.contains("2 块"), "要报分块数: {s}");
            }
            other => panic!("{other:?}"),
        }
    }

    #[tokio::test]
    async fn list_empty_is_text_not_failure() {
        // 空列表是正常状态，不是错误 —— 模型要能回答「还没上传文档」。
        let h = KbToolHandler::new(test_service());
        let out = h.handle(&call(LIST_KNOWLEDGE, &[])).await;
        match out {
            ToolOutcome::Text(s) => {
                assert!(s.contains("还没有"), "{s}");
                assert!(s.contains("不是失败"), "要明确这是空结果: {s}");
            }
            other => panic!("空列表不该是失败: {other:?}"),
        }
    }

    #[tokio::test]
    async fn unknown_tool_delegates_instead_of_panicking() {
        let h = KbToolHandler::new(service_with_docs());
        let out = h.handle(&call("nonexistent", &[])).await;
        assert_eq!(out, ToolOutcome::Delegate);
    }

    #[test]
    fn handles_lists_both_names() {
        let h = KbToolHandler::new(service_with_docs());
        let mut got = h.handles().to_vec();
        got.sort();
        assert_eq!(got, vec![LIST_KNOWLEDGE, SEARCH_KNOWLEDGE]);
        let mut names = kb_tool_names();
        names.sort();
        assert_eq!(names, vec![LIST_KNOWLEDGE.to_string(), SEARCH_KNOWLEDGE.to_string()]);
    }

    #[test]
    fn render_hits_includes_provenance() {
        let hits = vec![jarvis_core::store::kb::KbHit {
            doc_id: "d1".into(),
            doc_title: "运维手册".into(),
            chunk_ordinal: 2,
            text: "端口是 8080。".into(),
            score: 0.87,
        }];
        let s = render_hits("端口", 5, &hits);
        assert!(s.contains("《运维手册》"), "必须给文档名: {s}");
        assert!(s.contains("第 3 段"), "段号从 1 开始展示: {s}");
        assert!(s.contains("0.87"), "要给相关度: {s}");
        assert!(s.contains("doc_id=d1"), "要给 doc_id 供后续限定: {s}");
        assert!(s.contains("注明出自"), "要要求模型标出处: {s}");
    }

    #[test]
    fn render_empty_hits_says_it_is_not_a_failure() {
        // 「查了但没命中」与「查不了」是两件事，模型必须能区分。
        let s = render_hits("xyz", 5, &[]);
        assert!(s.contains("没有找到"), "{s}");
        assert!(s.contains("检索成功"), "{s}");
        assert!(s.contains("list_knowledge"), "要给出下一步: {s}");
    }

    #[test]
    fn human_time_is_readable() {
        let s = human_time(1_700_000_000_000);
        assert!(s.contains('-') && s.contains(':'), "应是日期时间格式: {s}");
        assert!(!s.contains("ms"), "不该露出毫秒: {s}");
    }

    #[test]
    fn render_clamps_insane_scores() {
        let hits = vec![jarvis_core::store::kb::KbHit {
            doc_id: "d".into(),
            doc_title: "T".into(),
            chunk_ordinal: 0,
            text: "x".into(),
            score: 2.5,
        }];
        let s = render_hits("q", 5, &hits);
        assert!(s.contains("1.00"), "越界分数要夹到 1.00: {s}");
    }

    #[test]
    fn render_handles_nan_score() {
        let hits = vec![jarvis_core::store::kb::KbHit {
            doc_id: "d".into(),
            doc_title: "T".into(),
            chunk_ordinal: 0,
            text: "x".into(),
            score: f32::NAN,
        }];
        let s = render_hits("q", 5, &hits);
        assert!(s.contains("0.00"), "NaN 必须被替换: {s}");
    }
}
