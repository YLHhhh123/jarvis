//! 知识库服务：把提取 / 分块 / 嵌入 / 存储缝成一条链。
//!
//! # 为什么需要这一层
//!
//! 上面三个模块各自是纯函数或纯存储，而「上传一份文件」要按顺序做完
//! 六件事，每一件都可能失败且**失败的处理方式不同**：
//!
//! | 步骤 | 失败时 |
//! |------|--------|
//! | 提取正文 | 整次上传失败（没有正文就没有意义） |
//! | 分块 | 整次上传失败（同上） |
//! | 嵌入 | 部分失败可接受 —— 块照写，向量留空 |
//! | 落库 | 整次失败（写不进去就没上传成功） |
//!
//! 把这套编排放在 HTTP handler 里，就会出现「HTTP 层知道 chunks 怎么写、
//! 嵌入怎么降级」的知识泄漏，而 CLI / 测试 / 将来的适配器还要各写一遍。
//!
//! # 嵌入失败为什么不算上传失败
//!
//! 用户上传了一份手册，嵌入服务临时挂了。此时有两种做法：
//!
//! - **整次失败**：用户白等，文件没了，必须重传。嵌入恢复了还得手动再传。
//! - **照写、向量留空**：文件在库里，`chunks_of` 能读到全文（「展开上下文」
//!   依然可用），只是语义检索暂时命中不到。嵌入恢复后可以补嵌。
//!
//! 第二种明显更好，但**必须诚实**：[`IngestOutcome::embedded_chunks`] 与
//! [`IngestOutcome::embed_error`] 如实回报，让调用方能告诉用户
//! 「上传成功，但 12 块里 0 块完成语义索引」。静默成功是最坏的选择。

use std::sync::Arc;

use sha2::{Digest, Sha256};

use crate::error::{CoreError, Result};
use crate::kb::chunk::{chunk_text, DEFAULT_CHUNK_OVERLAP, DEFAULT_CHUNK_TARGET};
use crate::kb::extract::{self, Extracted};
use crate::model::now_ms;
use crate::store::kb::{KbBackend, KbChunk, KbDocument, KbHit, KbStats};
use crate::vector::Embedder;

/// 一次入库请求。
#[derive(Debug, Clone)]
pub struct IngestRequest {
    /// 文件名或用户给的标题。空串时用 `untitled`。
    pub title: String,
    /// 原始字节。
    pub bytes: Vec<u8>,
    /// 原始格式。空串时按 `title` 的扩展名猜。
    pub format: String,
    /// 分块目标长度。`None` 用 [`DEFAULT_CHUNK_TARGET`]。
    pub chunk_target: Option<usize>,
    /// 分块重叠。`None` 用 [`DEFAULT_CHUNK_OVERLAP`]。
    pub chunk_overlap: Option<usize>,
}

impl IngestRequest {
    /// 用标题与字节造一个请求，格式按扩展名猜。
    pub fn new(title: impl Into<String>, bytes: Vec<u8>) -> Self {
        Self {
            title: title.into(),
            bytes,
            format: String::new(),
            chunk_target: None,
            chunk_overlap: None,
        }
    }

    /// 显式指定格式。
    pub fn with_format(mut self, format: impl Into<String>) -> Self {
        self.format = format.into();
        self
    }

    /// 显式指定分块参数。
    pub fn with_chunking(mut self, target: usize, overlap: usize) -> Self {
        self.chunk_target = Some(target);
        self.chunk_overlap = Some(overlap);
        self
    }
}

/// 一次入库的结果。
///
/// # 两个字段为什么必须同时存在
///
/// `deduped = true` 表示这份内容库里已经有了，本次**没有**重新分块/嵌入，
/// 返回的是已有文档。调用方要能区分「这次真的写进去了」与
/// 「查到一份一样的」—— 前者要报分块数与嵌入数，后者报「已存在，未改动」。
#[derive(Debug, Clone)]
pub struct IngestOutcome {
    /// 最终落库的文档（新建的，或判重命中的那份）。
    pub document: KbDocument,
    /// 是否命中了 sha256 判重（`true` = 未重新入库）。
    pub deduped: bool,
    /// 本次成功嵌入的块数。判重时为 0。
    pub embedded_chunks: usize,
    /// 嵌入失败的原因（部分或全部失败时非 `None`）。
    ///
    /// 与 `embedded_chunks` 分开：0 块嵌入成功且 `embed_error = None`
    /// 意味着「压根没配嵌入服务」，而 0 块 + 有 error 意味着
    /// 「配了但这次调用失败」。两者的处置完全不同。
    pub embed_error: Option<String>,
}

/// 一次检索请求。
#[derive(Debug, Clone)]
pub struct SearchRequest {
    /// 检索语句（自然语言）。
    pub query: String,
    /// 返回条数。`None` 用服务默认值。
    pub top_k: Option<usize>,
    /// 只在这份文档里检索。`None` = 全库。
    pub doc_id: Option<String>,
}

impl SearchRequest {
    /// 用一句话造检索请求。
    pub fn new(query: impl Into<String>) -> Self {
        Self {
            query: query.into(),
            top_k: None,
            doc_id: None,
        }
    }

    /// 限定条数。
    pub fn with_top_k(mut self, top_k: usize) -> Self {
        self.top_k = Some(top_k);
        self
    }

    /// 限定文档。
    pub fn with_doc(mut self, doc_id: impl Into<String>) -> Self {
        self.doc_id = Some(doc_id.into());
        self
    }
}

/// 知识库服务。
///
/// # 为什么 `embedder` 是 `Option`
///
/// 没有嵌入服务的部署仍然可以用知识库的**存储与展开**能力
/// （上传、列表、按序号读全文），只是语义检索不可用。
/// 用 `Option` 让这个状态显式存在，而不是塞一个「永远返回空」的假
/// embedder —— 后者会让 [`Self::search`] 静默返空，
/// 而「库里有文档但检索永远为空」是最难排查的故障形态。
pub struct KbService {
    backend: Arc<dyn KbBackend>,
    embedder: Option<Arc<Embedder>>,
    /// 默认分块参数（来自配置）。
    chunk_target: usize,
    chunk_overlap: usize,
    /// 默认 top_k（来自配置）。
    default_top_k: usize,
}

impl KbService {
    /// 构造。三个数值参数为 0 时取默认值。
    ///
    /// # 为什么 0 表示「用默认」而不是「真的不要重叠」
    ///
    /// 配置层（`[knowledge] chunk_overlap = 0`）里 0 不表达任何合理意图：
    /// 零重叠就是「允许答案正好落在边界时被切断」，那正是分块要避免的。
    /// 把 0 当成「没配」与 `chunk_target = 0` 的口径一致，
    /// 也避免「用户删掉一行配置后行为悄悄变差」。
    pub fn new(
        backend: Arc<dyn KbBackend>,
        embedder: Option<Arc<Embedder>>,
        chunk_target: usize,
        chunk_overlap: usize,
        default_top_k: usize,
    ) -> Self {
        Self {
            backend,
            embedder,
            chunk_target: if chunk_target == 0 {
                DEFAULT_CHUNK_TARGET
            } else {
                chunk_target
            },
            chunk_overlap: if chunk_overlap == 0 {
                DEFAULT_CHUNK_OVERLAP
            } else {
                chunk_overlap
            },
            default_top_k: default_top_k.max(1),
        }
    }

    /// 存储后端（供上层做「我只想读列表」这类只读操作）。
    pub fn backend(&self) -> &Arc<dyn KbBackend> {
        &self.backend
    }

    /// 语义检索是否可用（配了嵌入服务）。
    pub fn search_available(&self) -> bool {
        self.embedder.is_some()
    }

    /// 默认条数。
    pub fn default_top_k(&self) -> usize {
        self.default_top_k
    }

    // -----------------------------------------------------------------
    // 入库
    // -----------------------------------------------------------------

    /// 入库一份文档。
    ///
    /// 步骤见模块文档。判重命中时**不重新分块**，直接返回已有文档 ——
    /// 同一份文件传两次不该让分块数翻倍。
    pub async fn ingest(&self, req: IngestRequest) -> Result<IngestOutcome> {
        let formatted = extract::extract(&req.bytes, &req.title, &req.format)?;
        let sha = sha256_hex(&req.bytes);

        // 判重必须在分块之前：分块 + 嵌入是重活，为一份已存在的文件
        // 再付一遍代价毫无意义。
        if let Some(existing) = self.backend.find_by_sha(&sha)? {
            return Ok(IngestOutcome {
                document: existing,
                deduped: true,
                embedded_chunks: 0,
                embed_error: None,
            });
        }

        let target = req.chunk_target.unwrap_or(self.chunk_target);
        let overlap = req.chunk_overlap.unwrap_or(self.chunk_overlap);
        // 带标题前缀：向量模型看不到「这块属于哪篇文档」，而标题本身
        // 是相关性信号（「运维手册里讲端口的那节」）。
        let texts = crate::kb::chunk::chunk_with_prefix(
            &formatted.text,
            &req.title,
            target,
            overlap,
        );
        if texts.is_empty() {
            return Err(CoreError::Invalid(
                "分块结果为空（原文可能有内容但全是空白）".into(),
            ));
        }

        let doc_id = uuid::Uuid::new_v4().to_string();
        let (embeddings, embed_error) = self.embed_all(&texts).await;

        let chunks: Vec<KbChunk> = texts
            .iter()
            .enumerate()
            .map(|(i, text)| KbChunk {
                id: KbChunk::make_id(&doc_id, i),
                doc_id: doc_id.clone(),
                ordinal: i,
                text: text.clone(),
                embedding: embeddings.get(i).cloned().flatten(),
            })
            .collect();

        let embedded = chunks.iter().filter(|c| c.embedding.is_some()).count();
        let doc = KbDocument {
            id: doc_id,
            title: normalize_title(&req.title),
            format: formatted.format.clone(),
            content: formatted.text,
            sha256: sha,
            created_at_ms: now_ms(),
            chunk_count: chunks.len(),
            bytes: req.bytes.len(),
        };

        // 先写分块再写文档？不行 —— SQLite 那边有外键。
        // 顺序固定为「文档 → 分块」，且分块在一个事务里写。
        self.backend.put_document(&doc)?;
        self.backend.put_chunks(&chunks)?;

        Ok(IngestOutcome {
            document: doc,
            deduped: false,
            embedded_chunks: embedded,
            embed_error,
        })
    }

    /// 重新嵌入一份已入库的文档（嵌入服务恢复后补嵌用）。
    ///
    /// 返回成功嵌入的块数。已有的向量会被覆盖。
    pub async fn reembed(&self, doc_id: &str) -> Result<usize> {
        let chunks = self.backend.chunks_of(doc_id)?;
        if chunks.is_empty() {
            return Err(CoreError::Invalid(format!("文档 {doc_id} 不存在或没有分块")));
        }
        let texts: Vec<String> = chunks.iter().map(|c| c.text.clone()).collect();
        let (embeddings, err) = self.embed_all(&texts).await;
        if let Some(e) = err {
            // 一条都没成功时不要把全 None 写回去 —— 那会抹掉此前
            // 已经成功嵌入的向量，比不动更糟。
            if embeddings.iter().all(|x| x.is_none()) {
                return Err(CoreError::Embed(e));
            }
            tracing::warn!(doc_id, error = %e, "补嵌部分失败，已成功的块照常写入");
        }

        let mut updated = Vec::with_capacity(chunks.len());
        for (i, c) in chunks.into_iter().enumerate() {
            let emb = embeddings.get(i).cloned().flatten().or(c.embedding);
            updated.push(KbChunk { embedding: emb, ..c });
        }
        let n = updated.iter().filter(|c| c.embedding.is_some()).count();
        self.backend.put_chunks(&updated)?;
        Ok(n)
    }

    /// 批量嵌入，返回「与入参等长、按序对齐」的槽位 + 整体错误描述。
    ///
    /// 用 `embed_partial` 而不是 `embed`：后者只要有一条失败就整体报错，
    /// 而这里需要「12 块里成功 11 块也照写」的语义。
    async fn embed_all(&self, texts: &[String]) -> (Vec<Option<Vec<f32>>>, Option<String>) {
        let Some(embedder) = self.embedder.as_ref() else {
            // 没配嵌入：全部留空，且**不报错** —— 这是配置状态，不是故障。
            return (vec![None; texts.len()], None);
        };

        let results = embedder.embed_partial(texts).await;
        let mut slots = Vec::with_capacity(results.len());
        let mut errors: Vec<String> = Vec::new();
        for r in results {
            match r {
                Ok(mut v) => {
                    // 入库前归一化一次：检索时余弦就退化成点积，
                    // 省掉每块两趟平方和。与 MemoryIndex 同一条做法。
                    jarvis_cvec::normalize(&mut v);
                    slots.push(Some(v));
                }
                Err(e) => {
                    if errors.len() < 3 {
                        errors.push(e.to_string());
                    }
                    slots.push(None);
                }
            }
        }

        let err = if errors.is_empty() {
            None
        } else {
            Some(format!(
                "{} 块嵌入失败：{}",
                slots.iter().filter(|s| s.is_none()).count(),
                errors.join("; ")
            ))
        };
        (slots, err)
    }

    // -----------------------------------------------------------------
    // 检索
    // -----------------------------------------------------------------

    /// 语义检索。
    ///
    /// # 三条会「返回空」的路径，调用方必须能区分
    ///
    /// 1. 没配嵌入 → [`CoreError::Embed`]，**报错**而不是返空。
    ///    静默返空会让「服务没配」表现得像「库里没有」。
    /// 2. 库里没文档 → 空表（正常结果）。
    /// 3. 有文档但一条向量都没有（全是嵌入失败）→ 空表，
    ///    但打一条 warn —— 这是需要人干预的状态。
    pub async fn search(&self, req: SearchRequest) -> Result<Vec<KbHit>> {
        let query = req.query.trim();
        if query.is_empty() {
            return Err(CoreError::Invalid("检索语句为空".into()));
        }
        let Some(embedder) = self.embedder.as_ref() else {
            return Err(CoreError::Embed(
                "知识库检索不可用：未配置嵌入服务（[embedding] base_url/api_key）".into(),
            ));
        };

        let top_k = req.top_k.unwrap_or(self.default_top_k).max(1);
        let mut query_vec = embedder.embed_one(query).await?;
        jarvis_cvec::normalize(&mut query_vec);

        // 限定文档时多取一些再过滤：过滤发生在检索之后，
        // 只取 top_k 条会让「全库前 5 条里只有 1 条属于目标文档」直接空手而归。
        let fetch = if req.doc_id.is_some() {
            top_k.saturating_mul(8)
        } else {
            top_k
        };
        let mut hits = self.backend.search(&query_vec, fetch)?;

        if let Some(doc_id) = req.doc_id.as_deref() {
            hits.retain(|h| h.doc_id == doc_id);
        }
        hits.truncate(top_k);

        if hits.is_empty() && self.backend.stats()?.chunks > 0 {
            tracing::warn!(
                query,
                "知识库有分块但检索为空：可能所有分块都没嵌入成功（见 /v1/kb/stats 的 embedded_chunks）"
            );
        }
        Ok(hits)
    }

    // -----------------------------------------------------------------
    // 只读 / 删除
    // -----------------------------------------------------------------

    /// 列出全部文档。
    pub fn list(&self) -> Result<Vec<KbDocument>> {
        self.backend.list_documents()
    }

    /// 取一份文档。不存在返回 `Ok(None)`。
    pub fn get(&self, id: &str) -> Result<Option<KbDocument>> {
        self.backend.get_document(id)
    }

    /// 某份文档的分块（按序号升序）。供「详情页预览」用。
    pub fn chunks_of(&self, id: &str) -> Result<Vec<KbChunk>> {
        self.backend.chunks_of(id)
    }

    /// 展开命中周围的上下文。
    ///
    /// 命中第 7 块时把第 6、8 块一起带上 —— 「第 3 章说了什么」这类问题
    /// 的答案常常跨在两块的边界上，只给一块会断章取义。
    ///
    /// `radius = 1` 表示前后各一块。
    pub fn expand(&self, doc_id: &str, ordinal: usize, radius: usize) -> Result<Vec<KbChunk>> {
        let all = self.backend.chunks_of(doc_id)?;
        let lo = ordinal.saturating_sub(radius);
        let hi = ordinal.saturating_add(radius);
        Ok(all
            .into_iter()
            .filter(|c| c.ordinal >= lo && c.ordinal <= hi)
            .collect())
    }

    /// 删除一份文档及其分块。
    pub fn delete(&self, id: &str) -> Result<bool> {
        self.backend.delete_document(id)
    }

    /// 统计。
    pub fn stats(&self) -> Result<KbStats> {
        self.backend.stats()
    }

    /// 提取正文但不入库 —— 上传前的预览 / 格式自检用。
    pub fn preview(&self, bytes: &[u8], name: &str, format: &str) -> Result<Extracted> {
        extract::extract(bytes, name, format)
    }
}

impl std::fmt::Debug for KbService {
    /// `Arc<dyn KbBackend>` 不是 Debug，只打印能打印的部分。
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("KbService")
            .field("embedder", &self.embedder.is_some())
            .field("chunk_target", &self.chunk_target)
            .field("chunk_overlap", &self.chunk_overlap)
            .field("default_top_k", &self.default_top_k)
            .finish()
    }
}

/// 内容 sha256（小写十六进制）。
///
/// 对**原始字节**算而不是对提取后的文本：同一份文件即使提取逻辑将来改了，
/// 判重仍然成立。这才是「同一份文件」的定义。
pub fn sha256_hex(bytes: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(bytes);
    let out = h.finalize();
    let mut s = String::with_capacity(64);
    for b in out {
        use std::fmt::Write as _;
        let _ = write!(s, "{b:02x}");
    }
    s
}

/// 标题归一：去空白，空则给 `untitled`。
///
/// 空标题要有个占位而不是空串：列表页里空标题的行
/// 看起来像「数据坏了」，而 `untitled` 明确表达「用户没给名字」。
fn normalize_title(raw: &str) -> String {
    let t = raw.trim();
    if t.is_empty() {
        "untitled".to_string()
    } else {
        t.to_string()
    }
}

/// 把一段文本切成块（不落库）—— 供 CLI `kb preview` / 测试直接调。
pub fn preview_chunks(text: &str, target: usize, overlap: usize) -> Vec<String> {
    chunk_text(text, target, overlap)
}

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use crate::store::kb::InMemoryKbBackend;

    fn svc_no_embed() -> KbService {
        KbService::new(Arc::new(InMemoryKbBackend::new()), None, 600, 80, 5)
    }

    fn req(title: &str, body: &str) -> IngestRequest {
        IngestRequest::new(title, body.as_bytes().to_vec())
    }

    #[test]
    fn sha256_is_stable_and_hex() {
        let a = sha256_hex(b"hello");
        assert_eq!(a.len(), 64, "sha256 十六进制必须是 64 个字符");
        assert_eq!(a, sha256_hex(b"hello"), "同一输入必须同一输出");
        assert_ne!(a, sha256_hex(b"hellp"));
        assert!(a.chars().all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()));
    }

    #[tokio::test]
    async fn ingest_without_embedder_stores_chunks_without_vectors() {
        // 没配嵌入服务是**合法部署形态**：文档要能进库、能读回，
        // 只是检索不可用。0 块嵌入 + 无 error 正是这个状态。
        let svc = svc_no_embed();
        let out = svc
            .ingest(req("a.txt", "第一段内容。\n\n第二段内容。"))
            .await
            .unwrap();

        assert!(!out.deduped);
        assert_eq!(out.embedded_chunks, 0);
        assert!(out.embed_error.is_none(), "没配嵌入不算错误");
        assert_eq!(out.document.chunk_count, 1, "短文本应只切一块");
        assert_eq!(out.document.format, "txt");
        assert_eq!(out.document.bytes, "第一段内容。\n\n第二段内容。".len());

        let chunks = svc.chunks_of(&out.document.id).unwrap();
        assert_eq!(chunks.len(), 1);
        assert!(chunks[0].embedding.is_none());
        assert!(chunks[0].text.contains("第一段内容"));
    }

    #[tokio::test]
    async fn duplicate_upload_is_deduped() {
        let svc = svc_no_embed();
        let body = "同一份文件的内容。";
        let a = svc.ingest(req("a.txt", body)).await.unwrap();
        let b = svc.ingest(req("换个标题.txt", body)).await.unwrap();

        assert!(!a.deduped);
        assert!(b.deduped, "同内容再传必须命中判重");
        assert_eq!(b.document.id, a.document.id, "应返回已有文档");
        assert_eq!(svc.list().unwrap().len(), 1, "库里不该有两份");
    }

    #[tokio::test]
    async fn dedupe_is_on_raw_bytes_not_extracted_text() {
        // 两个 HTML 剥完标签后正文相同，但字节不同 —— 不算同一份文件。
        let svc = svc_no_embed();
        let a = svc
            .ingest(IngestRequest::new("a.html", b"<p>x</p>".to_vec()))
            .await
            .unwrap();
        let b = svc
            .ingest(IngestRequest::new("b.html", b"<div>x</div>".to_vec()))
            .await
            .unwrap();
        assert!(!b.deduped, "字节不同就不是同一份文件");
        assert_ne!(a.document.id, b.document.id);
    }

    #[tokio::test]
    async fn search_without_embedder_is_an_error_not_empty() {
        // 静默返空会让「没配服务」看起来像「库里没有」。
        let svc = svc_no_embed();
        svc.ingest(req("a.txt", "内容")).await.unwrap();
        let e = svc.search(SearchRequest::new("查询")).await.unwrap_err();
        let msg = e.to_string();
        assert!(msg.contains("未配置嵌入"), "报错要说清原因: {msg}");
    }

    #[tokio::test]
    async fn empty_query_is_rejected() {
        let svc = svc_no_embed();
        let e = svc.search(SearchRequest::new("   ")).await.unwrap_err();
        assert!(e.to_string().contains("为空"), "{e}");
    }

    #[tokio::test]
    async fn unsupported_format_surfaces_as_error() {
        let svc = svc_no_embed();
        let e = svc
            .ingest(IngestRequest::new("doc.pdf", b"%PDF".to_vec()))
            .await
            .unwrap_err();
        assert!(e.to_string().contains("PDF"), "{e}");
        // 失败的上传不该在库里留下任何东西。
        assert_eq!(svc.stats().unwrap().documents, 0);
    }

    #[tokio::test]
    async fn chunk_params_flow_into_chunk_count() {
        // 目标块长很小 → 同一段文本切出更多块，证明参数真的往下传了。
        //
        // 两份内容必须**字节不同**，否则第二份会被 sha256 判重拦住
        // （判重不做分块，`chunk_count` 会是第一份的）——
        // 这正是本测试第一次跑时踩到的坑。
        let base = "这是一个句子。".repeat(50);
        let a = format!("{base}\n\n甲标记");
        let b = format!("{base}\n\n乙标记");
        let svc = svc_no_embed();

        let big = svc.ingest(req("big.txt", &a)).await.unwrap();
        let small = svc
            .ingest(IngestRequest::new("small.txt", b.into_bytes()).with_chunking(100, 10))
            .await
            .unwrap();

        assert!(!small.deduped, "前提：两份字节不同，不该判重");
        assert!(
            small.document.chunk_count > big.document.chunk_count,
            "小块长应切出更多块：small={} big={}",
            small.document.chunk_count,
            big.document.chunk_count
        );
    }

    #[tokio::test]
    async fn expand_returns_neighbours() {
        let svc = svc_no_embed();
        // 造一份多块文档
        let body = "这是一个足够长的句子用于填充。".repeat(200);
        let out = svc
            .ingest(IngestRequest::new("a.txt", body.into_bytes()).with_chunking(200, 20))
            .await
            .unwrap();
        assert!(out.document.chunk_count >= 3, "前提：至少三块");

        let win = svc.expand(&out.document.id, 1, 1).unwrap();
        assert_eq!(
            win.iter().map(|c| c.ordinal).collect::<Vec<_>>(),
            vec![0, 1, 2],
            "radius=1 应取前后各一块"
        );

        // 边界不能越界 panic
        let first = svc.expand(&out.document.id, 0, 1).unwrap();
        assert_eq!(first.len(), 2, "第 0 块只有后邻居");
    }

    #[tokio::test]
    async fn expand_on_missing_doc_is_empty() {
        let svc = svc_no_embed();
        assert!(svc.expand("ghost", 0, 1).unwrap().is_empty());
    }

    #[tokio::test]
    async fn delete_removes_document() {
        let svc = svc_no_embed();
        let out = svc.ingest(req("a.txt", "内容")).await.unwrap();
        assert!(svc.delete(&out.document.id).unwrap());
        assert!(svc.get(&out.document.id).unwrap().is_none());
        assert_eq!(svc.stats().unwrap().chunks, 0);
    }

    #[tokio::test]
    async fn title_defaults_to_untitled() {
        let svc = svc_no_embed();
        let out = svc
            .ingest(IngestRequest::new("   ", b"body".to_vec()))
            .await
            .unwrap();
        assert_eq!(out.document.title, "untitled");
    }

    #[tokio::test]
    async fn preview_does_not_write() {
        let svc = svc_no_embed();
        let got = svc.preview("<p>正文</p>".as_bytes(), "a.html", "").unwrap();
        assert_eq!(got.text, "正文");
        assert_eq!(svc.stats().unwrap().documents, 0, "预览不该落库");
    }

    #[test]
    fn defaults_are_applied_for_zero_params() {
        let svc = KbService::new(Arc::new(InMemoryKbBackend::new()), None, 0, 0, 0);
        assert_eq!(svc.chunk_target, DEFAULT_CHUNK_TARGET);
        assert_eq!(svc.chunk_overlap, DEFAULT_CHUNK_OVERLAP);
        assert_eq!(svc.default_top_k, 1, "0 会被夹到 1");
    }
}
