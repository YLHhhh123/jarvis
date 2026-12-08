//! 知识库存储：文档原文 + 分块 + 向量。
//!
//! # 为什么不复用 [`MemoryBackend`](crate::store::MemoryBackend)
//!
//! 两者看起来都是「存一段文字、按相似度取回来」，但语义是**相反的**：
//!
//! | | 对话记忆 | 知识库 |
//! |---|---|---|
//! | 来源 | 对话中自动产生 | 用户主动上传 |
//! | 结构 | 一条条短记忆 | 文档分块 + 原文 |
//! | 检索 | 时效衰减 + 置信度 | 纯相似度，不衰减 |
//! | 用途 | 「我上次说的端口是多少」 | 「这份手册第 3 章讲了什么」 |
//!
//! 记忆的时效衰减是它的核心特性（旧结论该让位给新结论）。把它套到文档上
//! 就是错的：一份三年前的手册不会因为「老」而变得不相关，用户上传它就是要
//! 查它。所以这里另起一个 trait，而不是给 `MemoryBackend` 加一堆「要不要衰减」
//! 的开关 —— 那会让两个语义互相污染，且每个调用点都要选择。
//!
//! # 为什么检索是纯函数
//!
//! [`rank_candidates`] 是两个后端共用的打分/排序实现。这不是为了少写代码：
//! 「同一组文档在不同后端上给出相同的检索顺序」必须能被断言，
//! 否则内存后端只能证明 trait 编得过。契约测试（[`kb_contract`]）把同一组
//! 操作在两个实现上各跑一遍并逐条比对。
//!
//! # 已知限制
//!
//! 1. **检索是 O(n) 全表扫描**。分块向量全部读进内存再算余弦。
//!    万级分块（约几百份文档）可接受；再大应当由实现换成 ANN 索引 ——
//!    那属于实现细节，trait 不需要改。
//! 2. **维度不一致的分块被跳过**，不会被算成「相似度 0」。
//!    换过嵌入模型后旧向量还在库里时，宁可少召回，也不要拿一堆
//!    跨空间的乱数排名。
//! 3. **`put_document` 不校验 sha256 唯一性**。判重是调用方的事
//!    （先 [`KbBackend::find_by_sha`] 再决定要不要入库）。存储层不制造
//!    「插入即失败」的隐藏约束 —— 那会让「同一份文件换个标题重传」
//!    从一次幂等覆盖变成一个 500。

use std::collections::HashMap;
use std::sync::{Mutex, MutexGuard, RwLock, RwLockReadGuard, RwLockWriteGuard};

use rusqlite::{params, Connection, OptionalExtension, Row};

use crate::error::{CoreError, Result};
use crate::store::{init_connection, sqlite_target};

// ---------------------------------------------------------------------------
// 数据模型
// ---------------------------------------------------------------------------

/// 一份上传的文档。
///
/// `content` 存全文而不是只存分块：分块是**派生数据**（切法会随
/// `chunk_target` 调整而变），原文是唯一真相源。只存分块的话，
/// 改一次分块参数就要用户重传所有文件。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct KbDocument {
    /// 文档 id（uuid v4）。
    pub id: String,
    /// 文件名或用户给的标题。
    pub title: String,
    /// 原始格式：`txt` / `md` / `pdf` / `docx` / `html`。
    pub format: String,
    /// 全文。分块后可从这里重建。
    pub content: String,
    /// 内容 sha256。同一份文件重复上传时用它判重。
    pub sha256: String,
    /// 上传时间（unix 毫秒）。
    pub created_at_ms: i64,
    /// 分块数量。写入时就定下来，避免每次都 `count(*)`。
    pub chunk_count: usize,
    /// 字节数（原始上传大小）。
    pub bytes: usize,
}

/// 一个分块。
///
/// `ordinal` 是**在文档里的序号**，从 0 开始连续。它存在的意义是
/// 「展开上下文」：命中第 7 块时，把第 6、8 块一起给模型，答案才连贯。
/// 只存文本不存序号的话，取回来的块是无序的，拼出来的上下文是乱的。
#[derive(Debug, Clone, PartialEq)]
pub struct KbChunk {
    /// 分块 id（`<doc_id>-<ordinal>`，确定性生成，便于幂等覆盖）。
    pub id: String,
    /// 所属文档。
    pub doc_id: String,
    /// 在文档里的序号。用于按顺序取回上下文。
    pub ordinal: usize,
    /// 分块正文。
    pub text: String,
    /// 向量。`None` = 还没嵌入（上传后异步嵌入时会出现）。
    pub embedding: Option<Vec<f32>>,
}

impl KbChunk {
    /// 按文档 id 与序号生成确定性 id。
    ///
    /// 为什么不是 uuid：同一份文档重新分块时，序号与位置一一对应，
    /// 用确定性 id 让 `put_chunks` 天然幂等（覆盖而不是堆积）。
    pub fn make_id(doc_id: &str, ordinal: usize) -> String {
        format!("{doc_id}-{ordinal}")
    }
}

/// 一次检索命中。
///
/// 带上 `doc_title` 与 `chunk_ordinal` 是为了让**模型**能引用出处
/// （「《运维手册》第 12 段」），而不是只拿到一段没有来源的文本。
#[derive(Debug, Clone, PartialEq)]
pub struct KbHit {
    /// 命中的文档。
    pub doc_id: String,
    /// 文档标题（冗余存一份，避免调用方再查一次库）。
    pub doc_title: String,
    /// 命中的分块序号。
    pub chunk_ordinal: usize,
    /// 分块正文。
    pub text: String,
    /// 相关度 `0..=1`（余弦相似度，负值截到 0）。
    pub score: f32,
}

/// 知识库统计。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct KbStats {
    /// 文档数。
    pub documents: usize,
    /// 分块总数。
    pub chunks: usize,
    /// 已嵌入的分块数。小于 `chunks` 说明有分块没嵌入成功。
    pub embedded_chunks: usize,
    /// 全部原始上传字节数。
    pub bytes: usize,
}

// ---------------------------------------------------------------------------
// 后端 trait
// ---------------------------------------------------------------------------

/// 知识库存储后端。
///
/// 方法收 `&self`（而非 `&mut self`）的理由与 [`MemoryBackend`] 相同：
/// 并发策略是实现自己的事，不该由调用方用 `Arc<Mutex<..>>` 替它决定。
///
/// [`MemoryBackend`]: crate::store::MemoryBackend
pub trait KbBackend: Send + Sync {
    /// 写入或更新一份文档（同 id 覆盖）。
    fn put_document(&self, doc: &KbDocument) -> Result<()>;

    /// 批量写入分块（同 id 覆盖）。
    ///
    /// 实现可以是「逐条提交」也可以是「一个事务」，但**不得**在成功返回后
    /// 只写进去一部分。内存实现没有跨条事务入口，它靠「单线程写锁内一次写完」
    /// 保证同样的语义。
    fn put_chunks(&self, chunks: &[KbChunk]) -> Result<()>;

    /// 按 id 取一份文档。不存在返回 `Ok(None)`。
    fn get_document(&self, id: &str) -> Result<Option<KbDocument>>;

    /// 按 sha256 查重。不存在返回 `Ok(None)`。
    fn find_by_sha(&self, sha256: &str) -> Result<Option<KbDocument>>;

    /// 全量列举，按 `created_at_ms` 降序、`id` 升序。
    fn list_documents(&self) -> Result<Vec<KbDocument>>;

    /// 删除一份文档及其全部分块。返回是否真的删掉了（`false` = 本来就没有）。
    fn delete_document(&self, id: &str) -> Result<bool>;

    /// 向量检索。`query_vec` 已归一化。
    ///
    /// `top_k == 0` 返回空表（不做「0 表示全部」的隐式解释）。
    fn search(&self, query_vec: &[f32], top_k: usize) -> Result<Vec<KbHit>>;

    /// 某个文档的全部块，按 `ordinal` 升序。用于「展开上下文」。
    fn chunks_of(&self, doc_id: &str) -> Result<Vec<KbChunk>>;

    /// 统计。
    fn stats(&self) -> Result<KbStats>;
}

// ---------------------------------------------------------------------------
// 共享打分（两个后端必须给出同一答案）
// ---------------------------------------------------------------------------

/// 一条待打分的候选。两个后端各自把行读成这个形状，再交给
/// [`rank_candidates`] —— 打分逻辑只写一份。
#[derive(Debug, Clone)]
pub(crate) struct ChunkCandidate {
    pub doc_id: String,
    pub doc_title: String,
    pub ordinal: usize,
    pub text: String,
    pub embedding: Vec<f32>,
}

/// 候选打分 + 排序 + 截断。
///
/// # 三处刻意的决定
///
/// 1. **维度不一致直接跳过**。不同嵌入模型的空间没有可比性，
///    硬算出来的分数「看起来正常」但是垃圾 —— 那比召回为空更难排查。
/// 2. **负相似度截到 0**。余弦可以是负的，但「相关度 -0.3」对模型
///    没有意义（它只会拿绝对值乱猜）；截到 0 表达的是「这一段无关」。
/// 3. **同分按 `(doc_id, ordinal)` 排序**。否则两个后端在同分时
///    可能给出不同顺序，契约测试就没法断言。
pub(crate) fn rank_candidates(
    query: &[f32],
    candidates: &[ChunkCandidate],
    top_k: usize,
) -> Vec<KbHit> {
    if top_k == 0 || query.is_empty() {
        return Vec::new();
    }

    let mut scored: Vec<KbHit> = Vec::new();
    for c in candidates {
        if c.embedding.len() != query.len() {
            continue;
        }
        let raw = jarvis_cvec::cosine(query, &c.embedding);
        if !raw.is_finite() {
            continue;
        }
        scored.push(KbHit {
            doc_id: c.doc_id.clone(),
            doc_title: c.doc_title.clone(),
            chunk_ordinal: c.ordinal,
            text: c.text.clone(),
            score: raw.clamp(0.0, 1.0),
        });
    }

    scored.sort_by(|a, b| {
        b.score
            .total_cmp(&a.score)
            .then_with(|| a.doc_id.cmp(&b.doc_id))
            .then_with(|| a.chunk_ordinal.cmp(&b.chunk_ordinal))
    });
    scored.truncate(top_k);
    scored
}

// ---------------------------------------------------------------------------
// 向量 ↔ BLOB
// ---------------------------------------------------------------------------

/// `f32` 切片 → 小端字节流。长度必须是 4 的倍数才能读回来。
pub(crate) fn embedding_to_blob(v: &[f32]) -> Vec<u8> {
    let mut out = Vec::with_capacity(v.len() * 4);
    for f in v {
        out.extend_from_slice(&f.to_le_bytes());
    }
    out
}

/// 小端字节流 → `f32` 向量。长度不是 4 的倍数时返回 `None`
/// （截断的行意味着写入时出了事，当成「没有向量」比当成随机数好）。
pub(crate) fn blob_to_embedding(b: &[u8]) -> Option<Vec<f32>> {
    if b.len() % 4 != 0 {
        return None;
    }
    let mut out = Vec::with_capacity(b.len() / 4);
    for chunk in b.chunks_exact(4) {
        out.push(f32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]));
    }
    Some(out)
}

// ---------------------------------------------------------------------------
// SQLite 实现
// ---------------------------------------------------------------------------

/// `kb_documents` 的列。读行与写行的顺序必须一致，所以集中在这里。
const DOC_COLS: &str =
    "id, title, format, content, sha256, created_at_ms, chunk_count, bytes";

/// `kb_chunks` 的列。
const CHUNK_COLS: &str = "id, doc_id, ordinal, text, embedding";

/// 知识库表结构。
///
/// `sha256` 上**不是**唯一索引：见模块文档的「已知限制 3」。
/// 但建普通索引让 `find_by_sha` 不必全表扫。
const SCHEMA: &str = r#"
CREATE TABLE IF NOT EXISTS kb_documents (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    format TEXT NOT NULL,
    content TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    chunk_count INTEGER NOT NULL,
    bytes INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_kb_doc_sha ON kb_documents(sha256);
CREATE INDEX IF NOT EXISTS idx_kb_doc_created ON kb_documents(created_at_ms);
CREATE TABLE IF NOT EXISTS kb_chunks (
    id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    text TEXT NOT NULL,
    embedding BLOB,
    FOREIGN KEY(doc_id) REFERENCES kb_documents(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_kb_chunk_doc ON kb_chunks(doc_id, ordinal);
"#;

/// SQLite 知识库后端。
///
/// 与 `SqliteMemoryBackend` 用同一套连接初始化（WAL / 外键 / 同步级别），
/// 见 [`init_connection`]。单进程内核的写入频率是「每次上传几块」，
/// 不需要连接池。
pub struct SqliteKbBackend {
    conn: Mutex<Connection>,
}

impl SqliteKbBackend {
    /// 打开（必要时创建）数据库文件并建表。
    ///
    /// 父目录不自动创建：静默建目录会把「路径写错」变成
    /// 「在奇怪的地方生成了一个空库」。
    pub fn open(path: impl AsRef<std::path::Path>) -> Result<Self> {
        let target = sqlite_target(path.as_ref());
        let conn = Connection::open(&target)?;
        init_connection(&conn)?;
        conn.execute_batch(SCHEMA)?;
        Ok(Self {
            conn: Mutex::new(conn),
        })
    }

    /// 内存库。供测试与「临时会话」使用。
    pub fn open_in_memory() -> Result<Self> {
        let conn = Connection::open_in_memory()?;
        init_connection(&conn)?;
        conn.execute_batch(SCHEMA)?;
        Ok(Self {
            conn: Mutex::new(conn),
        })
    }

    /// 拿锁。锁中毒说明之前有线程在持锁时 panic，此时状态未知 ——
    /// 转成错误而不是再 panic 一次。
    fn lock(&self) -> Result<MutexGuard<'_, Connection>> {
        self.conn
            .lock()
            .map_err(|_| CoreError::Invalid("知识库锁已中毒（先前有线程 panic）".into()))
    }

    /// 把一行读成 [`KbDocument`]。
    fn row_to_doc(row: &Row<'_>) -> rusqlite::Result<KbDocument> {
        Ok(KbDocument {
            id: row.get(0)?,
            title: row.get(1)?,
            format: row.get(2)?,
            content: row.get(3)?,
            sha256: row.get(4)?,
            created_at_ms: row.get(5)?,
            // SQLite 的 INTEGER 是 i64；负数只可能来自手改库，夹成 0。
            chunk_count: row.get::<_, i64>(6)?.max(0) as usize,
            bytes: row.get::<_, i64>(7)?.max(0) as usize,
        })
    }

    /// 把一行读成 [`KbChunk`]。
    fn row_to_chunk(row: &Row<'_>) -> rusqlite::Result<KbChunk> {
        let blob: Option<Vec<u8>> = row.get(4)?;
        Ok(KbChunk {
            id: row.get(0)?,
            doc_id: row.get(1)?,
            ordinal: row.get::<_, i64>(2)?.max(0) as usize,
            text: row.get(3)?,
            embedding: blob.as_deref().and_then(blob_to_embedding),
        })
    }
}

impl KbBackend for SqliteKbBackend {
    fn put_document(&self, doc: &KbDocument) -> Result<()> {
        if doc.id.trim().is_empty() {
            return Err(CoreError::Invalid("知识库文档 id 为空".into()));
        }
        let guard = self.lock()?;
        guard.execute(
            r#"
            INSERT INTO kb_documents
                (id, title, format, content, sha256, created_at_ms, chunk_count, bytes)
            VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)
            ON CONFLICT(id) DO UPDATE SET
                title         = excluded.title,
                format        = excluded.format,
                content       = excluded.content,
                sha256        = excluded.sha256,
                created_at_ms = excluded.created_at_ms,
                chunk_count   = excluded.chunk_count,
                bytes         = excluded.bytes
            "#,
            params![
                doc.id,
                doc.title,
                doc.format,
                doc.content,
                doc.sha256,
                doc.created_at_ms,
                doc.chunk_count as i64,
                doc.bytes as i64,
            ],
        )?;
        Ok(())
    }

    fn put_chunks(&self, chunks: &[KbChunk]) -> Result<()> {
        if chunks.is_empty() {
            return Ok(());
        }
        let mut guard = self.lock()?;
        // 一个事务：契约要求「成功返回 = 全部写进去了」。
        // 内存实现靠写锁内一次写完达到同样的可见性。
        let tx = guard.transaction()?;
        {
            let mut stmt = tx.prepare(
                r#"
                INSERT INTO kb_chunks (id, doc_id, ordinal, text, embedding)
                VALUES (?1, ?2, ?3, ?4, ?5)
                ON CONFLICT(id) DO UPDATE SET
                    doc_id    = excluded.doc_id,
                    ordinal   = excluded.ordinal,
                    text      = excluded.text,
                    embedding = excluded.embedding
                "#,
            )?;
            for c in chunks {
                if c.id.trim().is_empty() {
                    return Err(CoreError::Invalid("知识库分块 id 为空".into()));
                }
                let blob = c.embedding.as_deref().map(embedding_to_blob);
                stmt.execute(params![
                    c.id,
                    c.doc_id,
                    c.ordinal as i64,
                    c.text,
                    blob,
                ])?;
            }
        }
        tx.commit()?;
        Ok(())
    }

    fn get_document(&self, id: &str) -> Result<Option<KbDocument>> {
        let guard = self.lock()?;
        let sql = format!("SELECT {DOC_COLS} FROM kb_documents WHERE id = ?1");
        let out = guard
            .query_row(&sql, params![id], Self::row_to_doc)
            .optional()?;
        Ok(out)
    }

    fn find_by_sha(&self, sha256: &str) -> Result<Option<KbDocument>> {
        let guard = self.lock()?;
        // 同一份内容被传过两次时可能有多行（存储层不禁止），
        // 按上传时间取最新那份 —— 用户重传的意图是「用新的」。
        let sql = format!(
            "SELECT {DOC_COLS} FROM kb_documents WHERE sha256 = ?1 \
             ORDER BY created_at_ms DESC, id ASC LIMIT 1"
        );
        let out = guard
            .query_row(&sql, params![sha256], Self::row_to_doc)
            .optional()?;
        Ok(out)
    }

    fn list_documents(&self) -> Result<Vec<KbDocument>> {
        let guard = self.lock()?;
        let sql = format!(
            "SELECT {DOC_COLS} FROM kb_documents ORDER BY created_at_ms DESC, id ASC"
        );
        let mut stmt = guard.prepare(&sql)?;
        let rows = stmt.query_map([], Self::row_to_doc)?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r?);
        }
        Ok(out)
    }

    fn delete_document(&self, id: &str) -> Result<bool> {
        let mut guard = self.lock()?;
        let tx = guard.transaction()?;
        // 显式删分块，不依赖 `ON DELETE CASCADE`：
        // 那条路要求连接上 `PRAGMA foreign_keys=ON`，而这条 pragma 是
        // **每连接**的设置。备份脚本或将来另一个服务用别的连接删文档时，
        // 就会留下孤儿分块 —— 它们还能被检索到，指向一份不存在的文档。
        tx.execute("DELETE FROM kb_chunks WHERE doc_id = ?1", params![id])?;
        let removed = tx.execute("DELETE FROM kb_documents WHERE id = ?1", params![id])?;
        tx.commit()?;
        Ok(removed > 0)
    }

    fn search(&self, query_vec: &[f32], top_k: usize) -> Result<Vec<KbHit>> {
        if top_k == 0 || query_vec.is_empty() {
            return Ok(Vec::new());
        }
        let guard = self.lock()?;
        // 只取有向量的块：`embedding IS NOT NULL` 直接把未嵌入的挡在
        // 全表读之外（它们既不能打分，也不该被当成 0 分参与排序）。
        let sql = format!(
            "SELECT c.doc_id, d.title, c.ordinal, c.text, c.embedding \
             FROM kb_chunks c JOIN kb_documents d ON d.id = c.doc_id \
             WHERE c.embedding IS NOT NULL"
        );
        let mut stmt = guard.prepare(&sql)?;
        let rows = stmt.query_map([], |row| {
            let blob: Option<Vec<u8>> = row.get(4)?;
            Ok(ChunkCandidate {
                doc_id: row.get(0)?,
                doc_title: row.get(1)?,
                ordinal: row.get::<_, i64>(2)?.max(0) as usize,
                text: row.get(3)?,
                embedding: blob.as_deref().and_then(blob_to_embedding).unwrap_or_default(),
            })
        })?;
        let mut cands = Vec::new();
        for r in rows {
            cands.push(r?);
        }
        Ok(rank_candidates(query_vec, &cands, top_k))
    }

    fn chunks_of(&self, doc_id: &str) -> Result<Vec<KbChunk>> {
        let guard = self.lock()?;
        let sql = format!(
            "SELECT {CHUNK_COLS} FROM kb_chunks WHERE doc_id = ?1 ORDER BY ordinal ASC"
        );
        let mut stmt = guard.prepare(&sql)?;
        let rows = stmt.query_map(params![doc_id], Self::row_to_chunk)?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r?);
        }
        Ok(out)
    }

    fn stats(&self) -> Result<KbStats> {
        let guard = self.lock()?;
        let documents: i64 =
            guard.query_row("SELECT COUNT(*) FROM kb_documents", [], |r| r.get(0))?;
        let chunks: i64 = guard.query_row("SELECT COUNT(*) FROM kb_chunks", [], |r| r.get(0))?;
        let embedded: i64 = guard.query_row(
            "SELECT COUNT(*) FROM kb_chunks WHERE embedding IS NOT NULL",
            [],
            |r| r.get(0),
        )?;
        // COALESCE：空表时 SUM 返回 NULL。
        let bytes: i64 = guard.query_row(
            "SELECT COALESCE(SUM(bytes), 0) FROM kb_documents",
            [],
            |r| r.get(0),
        )?;
        Ok(KbStats {
            documents: documents.max(0) as usize,
            chunks: chunks.max(0) as usize,
            embedded_chunks: embedded.max(0) as usize,
            bytes: bytes.max(0) as usize,
        })
    }
}

// ---------------------------------------------------------------------------
// 纯内存实现
// ---------------------------------------------------------------------------

/// 内存里的全部状态。
///
/// 文档与分块放同一把锁：`delete_document` 必须「删文档 + 删分块」原子完成，
/// 两把锁会造出「文档没了、分块还在」的中间态，而那些分块正是检索会命中的。
#[derive(Default)]
struct MemInner {
    docs: HashMap<String, KbDocument>,
    chunks: HashMap<String, KbChunk>,
}

/// 纯内存知识库后端。测试用，也可用于「临时会话」。
pub struct InMemoryKbBackend {
    inner: RwLock<MemInner>,
}

impl Default for InMemoryKbBackend {
    fn default() -> Self {
        Self::new()
    }
}

impl InMemoryKbBackend {
    /// 空库。
    pub fn new() -> Self {
        Self {
            inner: RwLock::new(MemInner::default()),
        }
    }

    fn read(&self) -> Result<RwLockReadGuard<'_, MemInner>> {
        self.inner
            .read()
            .map_err(|_| CoreError::Invalid("内存知识库读锁已中毒".into()))
    }

    fn write(&self) -> Result<RwLockWriteGuard<'_, MemInner>> {
        self.inner
            .write()
            .map_err(|_| CoreError::Invalid("内存知识库写锁已中毒".into()))
    }
}

impl KbBackend for InMemoryKbBackend {
    fn put_document(&self, doc: &KbDocument) -> Result<()> {
        if doc.id.trim().is_empty() {
            return Err(CoreError::Invalid("知识库文档 id 为空".into()));
        }
        self.write()?.docs.insert(doc.id.clone(), doc.clone());
        Ok(())
    }

    fn put_chunks(&self, chunks: &[KbChunk]) -> Result<()> {
        let mut guard = self.write()?;
        for c in chunks {
            if c.id.trim().is_empty() {
                return Err(CoreError::Invalid("知识库分块 id 为空".into()));
            }
        }
        // 先全部校验再全部写入：中途报错不能留下半截 ——
        // 那与 SQLite 实现的事务语义不一致。
        for c in chunks {
            guard.chunks.insert(c.id.clone(), c.clone());
        }
        Ok(())
    }

    fn get_document(&self, id: &str) -> Result<Option<KbDocument>> {
        Ok(self.read()?.docs.get(id).cloned())
    }

    fn find_by_sha(&self, sha256: &str) -> Result<Option<KbDocument>> {
        let guard = self.read()?;
        let mut hits: Vec<&KbDocument> = guard
            .docs
            .values()
            .filter(|d| d.sha256 == sha256)
            .collect();
        // 与 SQLite 同一条口径：最新的那份。
        hits.sort_by(|a, b| {
            b.created_at_ms
                .cmp(&a.created_at_ms)
                .then_with(|| a.id.cmp(&b.id))
        });
        Ok(hits.first().map(|d| (*d).clone()))
    }

    fn list_documents(&self) -> Result<Vec<KbDocument>> {
        let guard = self.read()?;
        let mut out: Vec<KbDocument> = guard.docs.values().cloned().collect();
        out.sort_by(|a, b| {
            b.created_at_ms
                .cmp(&a.created_at_ms)
                .then_with(|| a.id.cmp(&b.id))
        });
        Ok(out)
    }

    fn delete_document(&self, id: &str) -> Result<bool> {
        let mut guard = self.write()?;
        let existed = guard.docs.remove(id).is_some();
        guard.chunks.retain(|_, c| c.doc_id != id);
        Ok(existed)
    }

    fn search(&self, query_vec: &[f32], top_k: usize) -> Result<Vec<KbHit>> {
        if top_k == 0 || query_vec.is_empty() {
            return Ok(Vec::new());
        }
        let guard = self.read()?;
        let mut cands = Vec::new();
        for c in guard.chunks.values() {
            let Some(emb) = c.embedding.as_ref() else {
                continue;
            };
            // 分块所属文档被删掉的情况不该出现（删文档时同步清了分块），
            // 但外部构造的库可能不一致 —— 跳过而不是 panic。
            let Some(doc) = guard.docs.get(&c.doc_id) else {
                continue;
            };
            cands.push(ChunkCandidate {
                doc_id: c.doc_id.clone(),
                doc_title: doc.title.clone(),
                ordinal: c.ordinal,
                text: c.text.clone(),
                embedding: emb.clone(),
            });
        }
        Ok(rank_candidates(query_vec, &cands, top_k))
    }

    fn chunks_of(&self, doc_id: &str) -> Result<Vec<KbChunk>> {
        let guard = self.read()?;
        let mut out: Vec<KbChunk> = guard
            .chunks
            .values()
            .filter(|c| c.doc_id == doc_id)
            .cloned()
            .collect();
        out.sort_by(|a, b| a.ordinal.cmp(&b.ordinal).then_with(|| a.id.cmp(&b.id)));
        Ok(out)
    }

    fn stats(&self) -> Result<KbStats> {
        let guard = self.read()?;
        Ok(KbStats {
            documents: guard.docs.len(),
            chunks: guard.chunks.len(),
            embedded_chunks: guard.chunks.values().filter(|c| c.embedding.is_some()).count(),
            bytes: guard.docs.values().map(|d| d.bytes).sum(),
        })
    }
}

// ---------------------------------------------------------------------------
// 单元测试（不依赖契约测试的独立断言）
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    fn doc(id: &str, sha: &str, at: i64) -> KbDocument {
        KbDocument {
            id: id.into(),
            title: format!("标题-{id}"),
            format: "txt".into(),
            content: format!("正文-{id}"),
            sha256: sha.into(),
            created_at_ms: at,
            chunk_count: 1,
            bytes: 10,
        }
    }

    fn chunk(doc_id: &str, ord: usize, emb: Option<Vec<f32>>) -> KbChunk {
        KbChunk {
            id: KbChunk::make_id(doc_id, ord),
            doc_id: doc_id.into(),
            ordinal: ord,
            text: format!("第 {ord} 块"),
            embedding: emb,
        }
    }

    #[test]
    fn chunk_id_is_deterministic() {
        // 幂等覆盖的前提：同一位置必须永远算出同一个 id。
        assert_eq!(KbChunk::make_id("d1", 3), "d1-3");
        assert_eq!(KbChunk::make_id("d1", 3), KbChunk::make_id("d1", 3));
        assert_ne!(KbChunk::make_id("d1", 3), KbChunk::make_id("d1", 4));
    }

    #[test]
    fn embedding_blob_roundtrips() {
        let v = vec![0.25f32, -1.5, 3.0, 0.0];
        let b = embedding_to_blob(&v);
        assert_eq!(b.len(), 16, "每个 f32 占 4 字节");
        assert_eq!(blob_to_embedding(&b), Some(v));
    }

    #[test]
    fn truncated_blob_is_none_not_garbage() {
        // 长度不是 4 的倍数 = 写入时出过事。当成「没有向量」，
        // 绝不能把错位的字节解释成一堆随机浮点。
        assert_eq!(blob_to_embedding(&[1, 2, 3]), None);
        assert_eq!(blob_to_embedding(&[]), Some(Vec::new()));
    }

    #[test]
    fn rank_skips_dimension_mismatch() {
        // 换模型后旧向量还在库里：宁可少召回，也不要跨空间算分。
        let q = vec![1.0f32, 0.0, 0.0];
        let cands = vec![
            ChunkCandidate {
                doc_id: "a".into(),
                doc_title: "甲".into(),
                ordinal: 0,
                text: "同维".into(),
                embedding: vec![1.0, 0.0, 0.0],
            },
            ChunkCandidate {
                doc_id: "b".into(),
                doc_title: "乙".into(),
                ordinal: 0,
                text: "异维".into(),
                embedding: vec![1.0, 0.0],
            },
        ];
        let hits = rank_candidates(&q, &cands, 10);
        assert_eq!(hits.len(), 1, "维度不一致的必须跳过");
        assert_eq!(hits[0].doc_id, "a");
    }

    #[test]
    fn rank_clamps_negative_score_to_zero() {
        let q = vec![1.0f32, 0.0];
        let cands = vec![ChunkCandidate {
            doc_id: "a".into(),
            doc_title: "甲".into(),
            ordinal: 0,
            text: "反向".into(),
            embedding: vec![-1.0, 0.0],
        }];
        let hits = rank_candidates(&q, &cands, 10);
        assert_eq!(hits[0].score, 0.0, "负余弦要截到 0，不能给模型 -1.0");
    }

    #[test]
    fn rank_zero_top_k_is_empty() {
        let q = vec![1.0f32];
        let cands = vec![ChunkCandidate {
            doc_id: "a".into(),
            doc_title: "甲".into(),
            ordinal: 0,
            text: "x".into(),
            embedding: vec![1.0],
        }];
        assert!(rank_candidates(&q, &cands, 0).is_empty());
    }

    #[test]
    fn sqlite_persists_across_reopen() {
        // 契约测试跑在内存库上，「真的落盘了吗」必须单独验一次。
        let dir = std::env::temp_dir().join(format!("jarvis-kb-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("kb.db");
        {
            let b = SqliteKbBackend::open(&path).unwrap();
            b.put_document(&doc("d1", "sha1", 100)).unwrap();
            b.put_chunks(&[chunk("d1", 0, Some(vec![1.0, 0.0]))]).unwrap();
        }
        let b2 = SqliteKbBackend::open(&path).unwrap();
        assert_eq!(b2.get_document("d1").unwrap().unwrap().title, "标题-d1");
        let st = b2.stats().unwrap();
        assert_eq!((st.documents, st.chunks, st.embedded_chunks), (1, 1, 1));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn delete_removes_chunks_too() {
        // 孤儿分块还能被检索到，会指向一份不存在的文档。
        let b = SqliteKbBackend::open_in_memory().unwrap();
        b.put_document(&doc("d1", "sha1", 1)).unwrap();
        b.put_chunks(&[
            chunk("d1", 0, Some(vec![1.0, 0.0])),
            chunk("d1", 1, Some(vec![0.0, 1.0])),
        ])
        .unwrap();
        assert!(b.delete_document("d1").unwrap());
        assert_eq!(b.stats().unwrap().chunks, 0, "分块必须一起删掉");
        assert!(b.chunks_of("d1").unwrap().is_empty());
        assert!(b.search(&[1.0, 0.0], 5).unwrap().is_empty());
    }
}
