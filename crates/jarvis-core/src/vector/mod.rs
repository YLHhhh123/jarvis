//! 向量索引层：把「记忆正文 → 向量 → 相似检索」这条链补齐。
//!
//! # 这一层为什么存在
//!
//! 在这之前，记忆检索的链路是断的：SQLite 里躺着 `Memory`，但没有任何东西
//! 能回答「哪几条记忆跟这句话相关」。关键词匹配做不到 —— 用户问「主板是什么」，
//! 库里写的是「X570」，一个字都不重合。必须靠语义向量。
//!
//! 三个子模块各管一件事，边界刻意画得很硬：
//!
//! | 模块 | 职责 | 不做什么 |
//! |------|------|----------|
//! | [`embed`] | 文本 → 归一化向量（HTTP） | 不管存哪儿、不管检索 |
//! | [`index`] | id + 向量的内存矩阵、top-k | 不管网络、不管正文 |
//! | [`persist`] | 索引 ↔ 单文件快照 | 不管业务语义 |
//!
//! 最上层 [`MemoryIndex`] 才把三者与 [`MemoryStore`] 缝起来。
//!
//! # 三个设计权衡（都是踩过的坑换来的）
//!
//! **1. 正文只存一份（在 SQLite）。** 索引里只留 `id -> 向量`。
//! 两处都存正文就是两个真相源：改库忘改索引，检索出的正文是旧的。
//!
//! **2. 维度由实测决定，不由配置决定。** 同一模型名在不同聚合层可能被映射到
//! 不同维度。维度错了不会报错，只会让余弦算出一堆「看起来正常」的乱数。
//! 所以 [`Embedder::probe_dim`] 真调一次，之后每条都复核。
//!
//! **3. 写入顺序是「先向量、后落库」。** 见 [`MemoryIndex::add`]。
//!
//! # 快速上手
//!
//! ```no_run
//! use jarvis_core::model::{Memory, MemoryKind};
//! use jarvis_core::vector::{EmbedConfig, MemoryIndex};
//!
//! # async fn demo() -> jarvis_core::error::Result<()> {
//! let cfg = EmbedConfig::new("http://api.example.com:3000/v1", "sk-xxx")
//!     .with_model("nvidia/nemotron-3.5-embed-8b");
//!
//! let mut mi = MemoryIndex::open("./data/memories.db", "./data/mem.idx", cfg).await?;
//!
//! // 首次启动：全量重建（之后就不用了）
//! mi.rebuild(|done, total| println!("{done}/{total}")).await?;
//!
//! mi.add(&Memory::new("用户主力机是 5600X + X570", MemoryKind::Fact)).await?;
//! let hits = mi.search("主板型号", 5).await?;
//! for (m, score) in hits {
//!     println!("{:.3} {}", score, m.content);
//! }
//!
//! mi.save()?;
//! # Ok(())
//! # }
//! ```

pub mod embed;
pub mod index;
pub mod persist;

use std::path::{Path, PathBuf};

use crate::error::{CoreError, Result};
use crate::model::{Memory, MemoryKind};
use crate::store::MemoryStore;

pub use embed::{EmbedConfig, Embedder, DEFAULT_BATCH_SIZE, DEFAULT_MODEL};
pub use index::VectorIndex;

/// 记忆检索门面：SQLite 元数据 + 内存向量索引 + 嵌入客户端。
///
/// 三者必须**同寿命**：索引里的 id 必须能在库里查到，库里的向量也必须与
/// 索引维度一致。所以它们被封在同一个结构里，禁止外部单独替换其中一个。
pub struct MemoryIndex {
    /// 真相源：记忆正文与元数据。
    store: MemoryStore,
    /// 派生数据：id -> 归一化向量。可从 `store` 全量重建。
    index: VectorIndex,
    /// 文本 → 向量。
    embedder: Embedder,
    /// 索引快照路径（`save` 用）。
    index_path: PathBuf,
}

impl MemoryIndex {
    /// 打开（必要时创建）记忆库与索引。
    ///
    /// 步骤与理由：
    /// 1. 打开 SQLite —— 这是真相源，它失败就没得谈。
    /// 2. **实测维度**。不信任任何配置里的 dim。
    /// 3. 有快照就加载；维度对不上则丢弃重建用的空索引
    ///    （旧向量与新模型不同空间，混算出来的分数是垃圾）。
    /// 4. 快照损坏时**不阻断启动**：改名留档（`.corrupt`）后以空索引继续，
    ///    由调用方决定何时 `rebuild()`。理由：索引是派生数据，
    ///    让一个可重建的缓存文件把整个内核卡在启动阶段，代价不对等。
    pub async fn open(
        db_path: impl AsRef<Path>,
        index_path: impl AsRef<Path>,
        embed_config: EmbedConfig,
    ) -> Result<Self> {
        let store = MemoryStore::open(db_path)?;
        let embedder = Embedder::new(embed_config)?;

        // 先探维度：没有它，加载快照时无法判断「这份向量还能不能用」。
        let dim = embedder.probe_dim().await?;

        let index_path = index_path.as_ref().to_path_buf();
        let index = Self::load_or_fresh(&index_path, dim)?;

        let mi = Self {
            store,
            index,
            embedder,
            index_path,
        };

        // 索引空但库里有记忆：多半是首次启动或换过模型。提示而不擅自重建 ——
        // 重建是重活（全量 embed），不该藏在 open 里悄悄发生。
        let db_count = mi.store.count()?;
        if mi.index.is_empty() && db_count > 0 {
            tracing::warn!(
                db_count,
                index_path = %mi.index_path.display(),
                "向量索引为空但记忆库非空，需要调用 rebuild() 建立索引"
            );
        }
        Ok(mi)
    }

    /// 加载快照，失败/维度不符时回退到空索引。
    fn load_or_fresh(path: &Path, dim: usize) -> Result<VectorIndex> {
        if !persist::exists(path) {
            return Ok(VectorIndex::new(dim));
        }
        match persist::load(path) {
            Ok(idx) if idx.dim() == dim => Ok(idx),
            Ok(idx) => {
                tracing::warn!(
                    snapshot_dim = idx.dim(),
                    embed_dim = dim,
                    "索引快照维度与嵌入模型不符（换过模型？），丢弃快照并等待重建"
                );
                let _ = Self::set_aside(path);
                Ok(VectorIndex::new(dim))
            }
            Err(e) => {
                // 损坏的快照不删除而是改名：留证据，方便事后查「为什么坏了」。
                tracing::error!(
                    error = %e,
                    path = %path.display(),
                    "索引快照无法加载，已改为 .corrupt 留档，以空索引启动"
                );
                let _ = Self::set_aside(path);
                Ok(VectorIndex::new(dim))
            }
        }
    }

    /// 把坏文件改名留档。失败也不阻断（顶多是下次启动再报一次同样的错）。
    fn set_aside(path: &Path) -> Option<PathBuf> {
        let mut name = path.file_name()?.to_string_lossy().into_owned();
        name.push_str(".corrupt");
        let target = path.with_file_name(name);
        match std::fs::rename(path, &target) {
            Ok(()) => Some(target),
            Err(e) => {
                tracing::warn!(error = %e, "索引快照改名失败（继续启动）");
                None
            }
        }
    }

    /// 记忆库（只读访问，给面板/测试用）。
    ///
    /// 返回 `&MemoryStore`：它的方法都是 `&self` + 内部加锁，不构成可变别名。
    pub fn store(&self) -> &MemoryStore {
        &self.store
    }

    /// 向量索引（只读访问）。
    pub fn index(&self) -> &VectorIndex {
        &self.index
    }

    /// 嵌入客户端（只读访问，可用于自检维度）。
    pub fn embedder(&self) -> &Embedder {
        &self.embedder
    }

    /// 索引条数。
    pub fn len(&self) -> usize {
        self.index.len()
    }

    /// 索引是否为空。
    pub fn is_empty(&self) -> bool {
        self.index.is_empty()
    }

    /// 向量维度。
    pub fn dim(&self) -> usize {
        self.index.dim()
    }

    /// 从 store 全量重建索引。
    ///
    /// 用于：首次启动、换嵌入模型、快照损坏。
    ///
    /// `progress(已完成, 总数)` 每处理完一批调用一次 —— 重建 10 万条要几分钟，
    /// 没有进度的话上层只能干等，日志里一片空白，分不清「在跑」还是「卡死」。
    ///
    /// 返回成功写入向量的条数。
    ///
    /// **坏数据不阻断重建**：某条内容超长被服务端拒绝，只跳过那一条并记日志，
    /// 其余照常建索引。重建是运维动作，不该因为一条脏数据整批失败。
    pub async fn rebuild(&mut self, progress: impl Fn(usize, usize)) -> Result<usize> {
        let memories = self.store.list_all()?;
        let total = memories.len();

        // 维度已由 open/upsert 锁定；这里再探一次是为了覆盖「服务端换模型后
        // 直接调 rebuild」的场景 —— 此时旧索引维度已过期，必须整份换掉。
        let dim = self.embedder.probe_dim().await?;
        if self.index.dim() != dim {
            tracing::warn!(
                old_dim = self.index.dim(),
                new_dim = dim,
                "重建：维度变化，整份索引作废"
            );
            self.index = VectorIndex::new(dim);
        } else {
            self.index.clear();
        }

        let mut ok_count = 0usize;
        let mut done = 0usize;
        let mut failed = 0usize;
        let batch = self.embedder.batch_size();

        for chunk in memories.chunks(batch) {
            let texts: Vec<String> = chunk.iter().map(|m| m.content.clone()).collect();
            let results = self.embedder.embed_partial(&texts).await;

            let mut written: Vec<String> = Vec::with_capacity(chunk.len());
            for (m, r) in chunk.iter().zip(results.into_iter()) {
                match r {
                    Ok(v) => match self.index.upsert(m.id.clone(), &v) {
                        Ok(()) => {
                            written.push(m.id.clone());
                            ok_count += 1;
                        }
                        Err(e) => {
                            failed += 1;
                            tracing::warn!(id = %m.id, error = %e, "重建：向量写入失败");
                        }
                    },
                    Err(e) => {
                        failed += 1;
                        tracing::warn!(id = %m.id, error = %e, "重建：该条嵌入失败，跳过");
                    }
                }
            }

            // doc_id 标记「这条有向量」：一条 UPDATE 写完整批，避免 n 次独立事务
            // （WAL 下每次提交都要 fsync 元数据）。
            self.store.with_tx(|tx| {
                let payload = serde_json::to_string(&written)?;
                tx.execute(
                    "UPDATE memories SET doc_id = id \
                     WHERE id IN (SELECT value FROM json_each(?1))",
                    rusqlite::params![payload],
                )?;
                Ok(())
            })?;

            done += chunk.len();
            progress(done, total);
        }

        if failed > 0 {
            tracing::warn!(failed, ok = ok_count, "重建完成，但有条目失败（可用 rebuild 重试）");
        }

        // **必须落盘**。
        //
        // 踩过的坑：原来这里直接 `Ok(ok_count)` 就返回，索引只改了内存。
        // 表现是 `jarvis index rebuild` 打印「7 条已嵌入，耗时 1.4s」，
        // 但索引文件根本没生成 —— 下次启动还是「未建索引」，
        // 而用户会以为是嵌入服务的问题，查错方向完全跑偏。
        //
        // `save()` 内部是原子写（临时文件 + rename），失败会留下旧快照，
        // 所以失败时报错比静默返回好：调用方至少知道磁盘上没更新。
        self.save()?;

        Ok(ok_count)
    }

    /// 写入一条记忆并建立向量。
    ///
    /// # 为什么先向量、后落库
    ///
    /// 两种顺序各有代价：
    /// - 先落库后嵌入：嵌入失败时库里多了一条**没有向量**的记忆 ——
    ///   它能被 `list` 看到，却在检索里永远不出现，是「部分成功」的隐性状态，
    ///   调用方很难发现。
    /// - 先嵌入后落库：嵌入失败就什么都不写，调用方拿到一个干净的 `Err`；
    ///   代价是嵌入成功但落库失败时白花一次调用（罕见，且只是钱）。
    ///
    /// 这里选后者：**要么这条记忆完整可用，要么完全没发生**。
    ///
    /// 已存在同 id 时覆盖：库里 upsert、索引里原地覆盖，两边都不会出现重复。
    pub async fn add(&mut self, memory: &Memory) -> Result<()> {
        memory.validate()?;

        // 1) 先拿向量：失败即中止，库里不留半条。
        let vector = self.embedder.embed_one(&memory.content).await?;

        // 2) 写真相源。
        self.store.upsert(memory)?;

        // 3) 写派生数据。维度不符会在这里报错 —— 但库已经写进去了，
        //    所以要把索引回滚到写之前的样子，保持两边一致。
        if let Err(e) = self.index.upsert(memory.id.clone(), &vector) {
            let _ = self.store.delete(&memory.id);
            return Err(e);
        }

        // 4) 打上 doc_id 标记。
        self.store.set_doc_id(&memory.id, Some(&memory.id))?;
        Ok(())
    }

    /// 删除一条记忆及其向量。
    ///
    /// 两边都动；任一侧「本来就没有」都不算错（幂等）。
    pub fn remove(&mut self, id: &str) -> Result<bool> {
        let existed = self.store.delete(id)?;
        self.index.remove(id);
        Ok(existed)
    }

    /// 语义检索。
    ///
    /// 返回 `(记忆, 相似度)`，得分降序。相似度是余弦（向量已归一化，等价于内积），
    /// 取值 `[-1, 1]`，实际业务里几乎总落在 `[0, 1]`。
    ///
    /// # 为什么先过取候选
    ///
    /// 被取代（`superseded_by` 非空）的记忆在库里仍在，但不该被召回 ——
    /// 把「旧结论」连同「新结论」一起塞进提示词，模型会随机挑一个信。
    /// 过滤发生在取回之后，所以要先多取一些，否则 `k=5` 可能只剩 2 条。
    pub async fn search(&self, query: &str, k: usize) -> Result<Vec<(Memory, f32)>> {
        if k == 0 || self.index.is_empty() {
            return Ok(Vec::new());
        }
        let q = query.trim();
        if q.is_empty() {
            // 空查询不该发一次网络请求去换一个零向量。
            return Ok(Vec::new());
        }

        let qv = self.embedder.embed_one(q).await?;

        // 过取：被取代/已被删库的条目会被过滤掉。
        let over = k.saturating_mul(2).saturating_add(8).min(self.index.len());
        let candidates = self.index.search(&qv, over);

        let mut out = Vec::with_capacity(k.min(candidates.len()));
        for (id, score) in candidates {
            match self.store.get(&id) {
                Ok(Some(m)) => {
                    if m.is_superseded() {
                        continue;
                    }
                    out.push((m, score));
                }
                // 索引里有、库里没有：说明两边短暂不一致（比如外部直接删了库）。
                // 跳过并提示，不能让单条残影把整次检索拖失败。
                Ok(None) => {
                    tracing::debug!(id = %id, "索引中的条目在库里已不存在，跳过");
                }
                Err(e) => return Err(e),
            }
            if out.len() >= k {
                break;
            }
        }
        Ok(out)
    }

    /// 语义检索（带归属过滤）。
    ///
    /// 与 [`Self::search`] 的唯一区别：在**过取之后、截断之前**丢掉
    /// `owner` 看不见的条目。
    ///
    /// # 为什么必须在这里过滤，而不能在调用方过滤
    ///
    /// 调用方拿到的是「已经截断到 k 条」的结果。如果先截断再过滤，
    /// 一个索引里 90% 是别人的私聊记忆时，`k=8` 会返回 8 条然后被滤成 0 条
    /// —— 表现是「语义检索时好时坏、私聊越多越查不到东西」。
    ///
    /// 所以过取比例也要放大：过滤比例未知，取 `k*4+16` 而不是 `k*2+8`。
    /// 这是**猜测**，不是保证 —— 真实部署里应当监控
    /// 「过滤后不足 k 条」的比例，据此调这个系数。
    pub async fn search_scoped(
        &self,
        query: &str,
        k: usize,
        owner: Option<&crate::store::backend::OwnerFilter>,
    ) -> Result<Vec<(Memory, f32)>> {
        let Some(owner) = owner else {
            // 没有过滤条件：逐字走原路径，行为与改造前完全一致。
            return self.search(query, k).await;
        };
        if k == 0 || self.index.is_empty() {
            return Ok(Vec::new());
        }
        let q = query.trim();
        if q.is_empty() {
            return Ok(Vec::new());
        }

        let qv = self.embedder.embed_one(q).await?;

        // 过取放大：归属过滤会丢掉一部分候选，比例未知。
        let over = k
            .saturating_mul(4)
            .saturating_add(16)
            .min(self.index.len());
        let candidates = self.index.search(&qv, over);

        let mut out = Vec::with_capacity(k.min(candidates.len()));
        for (id, score) in candidates {
            match self.store.get(&id) {
                Ok(Some(m)) => {
                    if m.is_superseded() {
                        continue;
                    }
                    if owner.tier_of(&m).is_none() {
                        continue; // 看不见的记忆不该进候选
                    }
                    out.push((m, score));
                }
                Ok(None) => {
                    tracing::debug!(id = %id, "索引中的条目在库里已不存在，跳过");
                }
                Err(e) => return Err(e),
            }
            if out.len() >= k {
                break;
            }
        }
        Ok(out)
    }

    /// 按类型检索（先粗筛再语义排序）。
    ///
    /// 用途：只想召回「偏好」而不想要「事件」时。做法是先取同类型的全部候选，
    /// 再用向量打分。类型数量不大（单类型通常几百条），排序成本可接受。
    pub async fn search_kind(
        &self,
        query: &str,
        kind: MemoryKind,
        k: usize,
    ) -> Result<Vec<(Memory, f32)>> {
        if k == 0 || self.index.is_empty() {
            return Ok(Vec::new());
        }
        let q = query.trim();
        if q.is_empty() {
            return Ok(Vec::new());
        }

        let qv = self.embedder.embed_one(q).await?;
        // 不做过取限制：先拿全量排序，再按类型过滤 —— 反过来做会漏掉
        // 「全库排前 20 里只有 1 条是 pref」的情况。
        let candidates = self.index.search(&qv, self.index.len());

        let mut out = Vec::with_capacity(k);
        for (id, score) in candidates {
            let Some(m) = self.store.get(&id)? else {
                continue;
            };
            if m.kind != kind || m.is_superseded() {
                continue;
            }
            out.push((m, score));
            if out.len() >= k {
                break;
            }
        }
        Ok(out)
    }

    /// 把索引落到 `index_path`。
    ///
    /// 不自动 save：写盘是 IO，不该藏在 `add`/`search` 里。谁来定时机？
    /// 上层 —— 它可以攒一批再落，也可以在每次写入后落。
    pub fn save(&self) -> Result<()> {
        if let Some(parent) = self.index_path.parent() {
            // 父目录不存在时给出**可操作**的错误，而不是笼统的 NotFound。
            if !parent.as_os_str().is_empty() && !parent.exists() {
                return Err(CoreError::Invalid(format!(
                    "索引快照的父目录不存在: {}",
                    parent.display()
                )));
            }
        }
        persist::save(&self.index, &self.index_path)
    }

    /// 索引快照路径。
    pub fn index_path(&self) -> &Path {
        &self.index_path
    }
}

impl std::fmt::Debug for MemoryIndex {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("MemoryIndex")
            .field("index_path", &self.index_path)
            .field("len", &self.index.len())
            .field("dim", &self.index.dim())
            .field("embedder", &self.embedder)
            .finish()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::vector::embed::test_support::MockEmbedServer;
    use std::time::Duration;

    /// 临时目录 + 一个 mock 嵌入服务，Drop 时一起清掉。
    struct Fixture {
        dir: PathBuf,
        srv: MockEmbedServer,
    }

    impl Fixture {
        fn new(dim: usize) -> Self {
            let dir = std::env::temp_dir().join(format!("jarvis-mi-{}", uuid::Uuid::new_v4()));
            std::fs::create_dir_all(&dir).unwrap();
            Self {
                dir,
                srv: MockEmbedServer::start(dim),
            }
        }

        fn db(&self) -> PathBuf {
            self.dir.join("memories.db")
        }

        fn idx(&self) -> PathBuf {
            self.dir.join("mem.idx")
        }

        fn config(&self) -> EmbedConfig {
            EmbedConfig {
                base_url: self.srv.base_url(),
                api_key: "k".into(),
                model: "mock".into(),
                batch_size: 2,
                timeout: Duration::from_secs(5),
            }
        }
    }

    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    #[tokio::test]
    async fn open_creates_db_and_probes_dim() {
        let fx = Fixture::new(6);
        let mi = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();
        assert_eq!(mi.dim(), 6, "维度必须来自实测");
        assert!(mi.is_empty());
        assert!(fx.db().exists(), "SQLite 库应被创建");
        assert!(!fx.idx().exists(), "还没 save，不该有快照");
    }

    #[tokio::test]
    async fn add_then_search_finds_exact_text() {
        let fx = Fixture::new(8);
        let mut mi = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();

        let a = Memory::new("用户主力机是 5600X + X570", MemoryKind::Fact);
        let b = Memory::new("用户偏好简洁回答，不要客套", MemoryKind::Pref);
        let c = Memory::new("上周部署了 CS2 专服", MemoryKind::Event);
        for m in [&a, &b, &c] {
            mi.add(m).await.unwrap();
        }

        assert_eq!(mi.len(), 3);
        assert_eq!(mi.store().count().unwrap(), 3);

        // mock 嵌入按文本哈希：同一文本 → 同一向量 → 余弦 1.0。
        // 这条闭环验证的是「写入路径」和「检索路径」用的是同一套坐标。
        let hits = mi.search("用户偏好简洁回答，不要客套", 3).await.unwrap();
        assert!(!hits.is_empty());
        assert_eq!(hits[0].0.id, b.id, "同文本必须排第一");
        assert!((hits[0].1 - 1.0).abs() < 1e-4, "自相似度应接近 1: {}", hits[0].1);
        // 得分降序
        for w in hits.windows(2) {
            assert!(w[0].1 >= w[1].1);
        }
    }

    #[tokio::test]
    async fn add_marks_doc_id() {
        let fx = Fixture::new(4);
        let mut mi = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();
        let m = Memory::new("有向量的记忆", MemoryKind::Fact);
        mi.add(&m).await.unwrap();

        let back = mi.store().get(&m.id).unwrap().unwrap();
        assert_eq!(back.doc_id.as_deref(), Some(m.id.as_str()), "doc_id 应标记已嵌入");
    }

    #[tokio::test]
    async fn add_overwrites_existing_without_duplicating() {
        let fx = Fixture::new(4);
        let mut mi = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();

        let mut m = Memory::new("原始内容", MemoryKind::Fact);
        mi.add(&m).await.unwrap();
        m.content = "改过的内容".into();
        mi.add(&m).await.unwrap();

        assert_eq!(mi.len(), 1);
        assert_eq!(mi.store().count().unwrap(), 1);
        let hits = mi.search("改过的内容", 1).await.unwrap();
        assert_eq!(hits[0].0.content, "改过的内容");
    }

    #[tokio::test]
    async fn add_failure_leaves_no_partial_state() {
        let fx = Fixture::new(4);
        let mut mi = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();
        fx.srv.fail_on("毒");

        let bad = Memory::new("这条有毒，服务端会拒绝", MemoryKind::Fact);
        let err = mi.add(&bad).await;
        assert!(err.is_err(), "嵌入失败必须冒泡");
        assert_eq!(mi.store().count().unwrap(), 0, "库里不该留下半条");
        assert_eq!(mi.len(), 0, "索引里也不该有");

        // 服务端恢复后同一条能写进去 —— 证明失败没有污染状态机
        fx.srv.fail_on("不会命中的串");
        mi.add(&bad).await.unwrap();
        assert_eq!(mi.store().count().unwrap(), 1);
    }

    #[tokio::test]
    async fn search_filters_superseded() {
        let fx = Fixture::new(4);
        let mut mi = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();

        let old = Memory::new("旧结论：用 Python", MemoryKind::Fact);
        let new = Memory::new("新结论：用 Rust", MemoryKind::Fact);
        mi.add(&old).await.unwrap();
        mi.add(&new).await.unwrap();
        mi.store().mark_superseded(&old.id, &new.id).unwrap();

        // 搜旧结论的原文：它已被取代，不该出现在结果里
        let hits = mi.search("旧结论：用 Python", 5).await.unwrap();
        assert_eq!(hits.len(), 1, "被取代的条目必须过滤: {hits:?}");
        assert_eq!(hits[0].0.id, new.id);
    }

    #[tokio::test]
    async fn search_kind_filters_by_kind() {
        let fx = Fixture::new(4);
        let mut mi = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();
        mi.add(&Memory::new("事实甲", MemoryKind::Fact)).await.unwrap();
        mi.add(&Memory::new("偏好乙", MemoryKind::Pref)).await.unwrap();
        mi.add(&Memory::new("偏好丙", MemoryKind::Pref)).await.unwrap();

        let hits = mi.search_kind("偏好", MemoryKind::Pref, 10).await.unwrap();
        assert_eq!(hits.len(), 2);
        assert!(hits.iter().all(|(m, _)| m.kind == MemoryKind::Pref));
    }

    #[tokio::test]
    async fn search_edge_cases() {
        let fx = Fixture::new(4);
        let mut mi = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();

        // 空索引
        assert!(mi.search("x", 5).await.unwrap().is_empty());
        assert!(mi.search_kind("x", MemoryKind::Fact, 5).await.unwrap().is_empty());

        mi.add(&Memory::new("有内容", MemoryKind::Fact)).await.unwrap();

        // k=0 与空查询都不该发请求
        let before = fx.srv.requests();
        assert!(mi.search("x", 0).await.unwrap().is_empty());
        assert!(mi.search("   ", 5).await.unwrap().is_empty());
        assert_eq!(fx.srv.requests(), before, "边缘输入不该打服务端");
    }

    #[tokio::test]
    async fn remove_deletes_from_both_sides() {
        let fx = Fixture::new(4);
        let mut mi = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();
        let m = Memory::new("待删除", MemoryKind::Fact);
        mi.add(&m).await.unwrap();

        assert!(mi.remove(&m.id).unwrap());
        assert_eq!(mi.store().count().unwrap(), 0);
        assert_eq!(mi.len(), 0);
        // 幂等
        assert!(!mi.remove(&m.id).unwrap());
        assert!(mi.search("待删除", 5).await.unwrap().is_empty());
    }

    #[tokio::test]
    async fn save_then_reopen_keeps_search_working() {
        let fx = Fixture::new(4);
        let m = Memory::new("持久化验证：X570 主板", MemoryKind::Fact);

        {
            let mut mi = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();
            mi.add(&m).await.unwrap();
            mi.save().unwrap();
            assert!(fx.idx().exists());
        }

        // 重开：不应再需要重建
        let mi2 = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();
        assert_eq!(mi2.len(), 1, "快照应被加载");
        assert_eq!(mi2.dim(), 4);

        let hits = mi2.search("持久化验证：X570 主板", 3).await.unwrap();
        assert_eq!(hits[0].0.id, m.id);
        assert!((hits[0].1 - 1.0).abs() < 1e-4);
    }

    #[tokio::test]
    async fn reopen_with_changed_dim_discards_snapshot() {
        let fx = Fixture::new(4);
        {
            let mut mi = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();
            mi.add(&Memory::new("x", MemoryKind::Fact)).await.unwrap();
            mi.save().unwrap();
        }

        // 服务端换模型 → 维度变了
        fx.srv.set_dim(7);
        let mi2 = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();
        assert_eq!(mi2.dim(), 7);
        assert!(mi2.is_empty(), "旧维度的向量必须整体作废，不能混算");
    }

    #[tokio::test]
    async fn corrupt_snapshot_does_not_block_startup() {
        let fx = Fixture::new(4);
        std::fs::write(fx.idx(), b"totally not an index").unwrap();

        let mi = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();
        assert!(mi.is_empty(), "应以空索引启动");
        assert_eq!(mi.dim(), 4);
        assert!(!fx.idx().exists(), "坏文件应被改名移走");
        assert!(fx.dir.join("mem.idx.corrupt").exists(), "坏文件要留档");
    }

    #[tokio::test]
    async fn rebuild_populates_from_store_and_reports_progress() {
        let fx = Fixture::new(5);

        // 先只写库（模拟「在没有索引的旧库里已有数据」）
        let store = MemoryStore::open(fx.db()).unwrap();
        let mut mems = Vec::new();
        for i in 0..5 {
            let m = Memory::new(format!("历史记忆 {i}"), MemoryKind::Fact);
            store.upsert(&m).unwrap();
            mems.push(m);
        }
        drop(store);

        let mut mi = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();
        assert!(mi.is_empty());

        let seen = std::sync::Arc::new(std::sync::Mutex::new(Vec::<(usize, usize)>::new()));
        let seen2 = seen.clone();
        let n = mi
            .rebuild(move |done, total| {
                seen2.lock().unwrap().push((done, total));
            })
            .await
            .unwrap();

        assert_eq!(n, 5);
        assert_eq!(mi.len(), 5);
        // 进度必须单调递增并最终到 total
        let log = seen.lock().unwrap().clone();
        assert!(!log.is_empty(), "必须报告进度");
        assert_eq!(log.last().unwrap(), &(5, 5));
        for w in log.windows(2) {
            assert!(w[0].0 <= w[1].0, "进度不能倒退: {log:?}");
        }

        // doc_id 也该被回填
        for m in &mems {
            let back = mi.store().get(&m.id).unwrap().unwrap();
            assert_eq!(back.doc_id.as_deref(), Some(m.id.as_str()));
        }

        // 重建后检索可用
        let hits = mi.search("历史记忆 2", 5).await.unwrap();
        assert_eq!(hits[0].0.content, "历史记忆 2");
    }

    #[tokio::test]
    async fn rebuild_is_idempotent() {
        let fx = Fixture::new(4);
        let mut mi = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();
        mi.add(&Memory::new("a", MemoryKind::Fact)).await.unwrap();
        mi.add(&Memory::new("b", MemoryKind::Fact)).await.unwrap();

        let n1 = mi.rebuild(|_, _| {}).await.unwrap();
        let n2 = mi.rebuild(|_, _| {}).await.unwrap();
        assert_eq!(n1, 2);
        assert_eq!(n2, 2);
        assert_eq!(mi.len(), 2, "重复重建不该产生重复行");
    }

    #[tokio::test]
    async fn rebuild_skips_bad_items_but_keeps_going() {
        let fx = Fixture::new(4);
        let store = MemoryStore::open(fx.db()).unwrap();
        for t in ["好的甲", "坏的毒", "好的乙"] {
            store.upsert(&Memory::new(t, MemoryKind::Fact)).unwrap();
        }
        drop(store);

        let mut mi = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();
        fx.srv.fail_on("毒");

        let n = mi.rebuild(|_, _| {}).await.unwrap();
        assert_eq!(n, 2, "坏数据只跳过自己不阻断整批");
        assert_eq!(mi.len(), 2);
        assert_eq!(mi.store().count().unwrap(), 3, "库里的数据不受重建影响");
    }

    #[tokio::test]
    async fn save_reports_missing_parent_dir() {
        let fx = Fixture::new(4);
        let mut mi = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();
        mi.add(&Memory::new("x", MemoryKind::Fact)).await.unwrap();

        // 把路径指到一个不存在的子目录
        let bad = fx.dir.join("no-such-dir").join("x.idx");
        let mi2 = MemoryIndex {
            store: MemoryStore::open(fx.db()).unwrap(),
            index: mi.index.clone(),
            embedder: mi.embedder,
            index_path: bad,
        };
        let err = mi2.save().unwrap_err();
        assert!(err.to_string().contains("父目录不存在"), "{err}");
    }

    #[tokio::test]
    async fn dim_mismatch_rolls_back_store_on_add() {
        // 构造「索引维度被外部改成别的」的情形：add 必须回滚库写入。
        let fx = Fixture::new(4);
        let mut mi = MemoryIndex::open(fx.db(), fx.idx(), fx.config()).await.unwrap();
        mi.index = VectorIndex::new(3); // 人为制造不一致

        let m = Memory::new("会失败的写入", MemoryKind::Fact);
        let err = mi.add(&m).await.unwrap_err();
        assert!(err.to_string().contains("维度"), "{err}");
        assert_eq!(mi.store().count().unwrap(), 0, "索引写入失败必须回滚库");
    }
}
