//! 内存向量索引：扁平矩阵 + id 映射，支撑「按向量找相似」。
//!
//! # 为什么是扁平 `Vec<f32>` 而不是 `Vec<Vec<f32>>`
//!
//! 检索热路径要对**全部**行做一次批量余弦。`Vec<Vec<f32>>` 每行是一次独立分配，
//! 行首地址互不相邻，`batch_cosine` 只能逐行跳内存 —— 每次跳转都可能是一次
//! cache miss。扁平存储下 n×dim 个 float 连续排布，一趟扫描从头走到尾，
//! 硬件预取器全程有效；而且 [`jarvis_cvec::batch_cosine`] 的签名本来就吃
//! `&[f32] + n + dim`，可以直接传 `&self.vectors`，不需要任何拷贝或临时拼装。
//!
//! # 为什么文本不放在这里
//!
//! 记忆正文已经在 SQLite 里了。索引里再存一份就等于**两个真相源**：
//! 改库忘了改索引，检索出来的正文就是旧的；而且重建索引时还要多传一遍全量文本。
//! 这里只存 `id -> 向量`，正文由上层（[`super::MemoryIndex`]）按 id 回库取。
//!
//! # 删除为什么用「末尾交换」
//!
//! 顺序删除要移动后面所有行（O(n·dim) 次 float 拷贝）。检索本身与行序无关，
//! 所以把最后一行搬到被删位置、再截掉尾巴即可 —— O(dim) 次拷贝，
//! 代价与索引规模无关。代价是行序会变，但行序本来就不是公开契约
//! （对外只承诺「按分数降序」）。

use std::collections::HashMap;

use crate::error::{CoreError, Result};

/// 内存向量索引。
///
/// 不变量（改动时请守住）：
/// 1. `vectors.len() == ids.len() * dim`；
/// 2. `id_to_row` 的键集合与 `ids` 完全一致，且值是对应行号；
/// 3. `dim` 一旦设定不再变化（换模型必须新建索引，见 [`VectorIndex::new`] 说明）。
#[derive(Debug, Clone, Default)]
pub struct VectorIndex {
    /// 维度。0 表示「还没定」—— 只在空索引里出现，第一条 upsert 时被锁定。
    dim: usize,
    /// 行主序矩阵：第 `r` 行是 `vectors[r*dim .. r*dim+dim]`。
    vectors: Vec<f32>,
    /// 与矩阵行对齐的 id。
    ids: Vec<String>,
    /// id → 行号。检索结果要靠它反查，删除要靠它定位。
    id_to_row: HashMap<String, usize>,
}

impl VectorIndex {
    /// 按指定维度建空索引。
    ///
    /// `dim == 0` 也允许：上层往往在 `probe_dim()` 之前就得把结构体装起来，
    /// 此时不知道该用多少维。第一条向量会把它锁死（见 [`VectorIndex::upsert`]）。
    pub fn new(dim: usize) -> Self {
        Self {
            dim,
            vectors: Vec::new(),
            ids: Vec::new(),
            id_to_row: HashMap::new(),
        }
    }

    /// 维度。0 表示尚未确定。
    pub fn dim(&self) -> usize {
        self.dim
    }

    /// 条数。
    pub fn len(&self) -> usize {
        self.ids.len()
    }

    /// 是否为空。
    pub fn is_empty(&self) -> bool {
        self.ids.is_empty()
    }

    /// 是否含某条 id。
    pub fn contains(&self, id: &str) -> bool {
        self.id_to_row.contains_key(id)
    }

    /// 取某条的向量（副本）。
    pub fn get(&self, id: &str) -> Option<&[f32]> {
        self.id_to_row
            .get(id)
            .map(|&row| &self.vectors[row * self.dim..(row + 1) * self.dim])
    }

    /// 全部 id（顺序即当前行序，不保证稳定）。
    pub fn ids(&self) -> &[String] {
        &self.ids
    }

    /// 底层扁平矩阵（只读）。落盘与调试用。
    pub(crate) fn raw_vectors(&self) -> &[f32] {
        &self.vectors
    }

    /// 插入或更新一条。
    ///
    /// - 已存在：**原地覆盖**，不新增行（所以检索结果不会出现重复 id）。
    /// - 不存在：追加到末尾。
    ///
    /// 维度必须与索引一致。不一致直接报错而不是截断/补零：
    /// 截断会让两个不同模型产出的向量混在一起算余弦，结果是**看起来正常但毫无意义**
    /// 的分数，比报错难查一万倍。
    ///
    /// 关于「返回是否需要重建矩阵」：这里不返回该标记 —— 本实现是真正的
    /// 增量插入（原地/追加），不存在延迟重建的窗口；调用方无需据此再做一次全量重建。
    pub fn upsert(&mut self, id: impl Into<String>, vector: &[f32]) -> Result<()> {
        let id = id.into();
        if id.trim().is_empty() {
            return Err(CoreError::Invalid("向量索引 id 不能为空".into()));
        }
        if vector.is_empty() {
            return Err(CoreError::Invalid(format!("向量 {id} 长度为 0")));
        }

        // 空索引的第一条把维度锁死。
        if self.dim == 0 {
            self.dim = vector.len();
        }
        if vector.len() != self.dim {
            return Err(CoreError::Invalid(format!(
                "向量 {id} 维度 {} 与索引维度 {} 不符",
                vector.len(),
                self.dim
            )));
        }

        // 逐元素检查 NaN/Inf：它们会让 batch_cosine 的输出变成 NaN，
        // 而 NaN 参与比较恒为 false，topk 会静默给出任意顺序。
        if let Some(pos) = vector.iter().position(|x| !x.is_finite()) {
            return Err(CoreError::Invalid(format!(
                "向量 {id} 第 {pos} 维不是有限数: {}",
                vector[pos]
            )));
        }

        match self.id_to_row.get(&id) {
            Some(&row) => {
                let start = row * self.dim;
                self.vectors[start..start + self.dim].copy_from_slice(vector);
            }
            None => {
                let row = self.ids.len();
                self.ids.push(id.clone());
                self.vectors.extend_from_slice(vector);
                self.id_to_row.insert(id, row);
            }
        }
        Ok(())
    }

    /// 删除一条。返回是否真的删掉了（`false` = 本来就没有）。
    pub fn remove(&mut self, id: &str) -> bool {
        let Some(row) = self.id_to_row.remove(id) else {
            return false;
        };
        let last = self.ids.len() - 1;

        // swap_remove：把末尾的 id 搬过来。行内容用 copy_within 在同缓冲区搬，
        // 不分配、不碰借用检查器（自引用切片在这里是多余的复杂度）。
        self.ids.swap_remove(row);
        if row != last {
            let (from, to) = (last * self.dim, row * self.dim);
            self.vectors.copy_within(from..from + self.dim, to);
            // 搬过来的那条 id 换了行号，映射必须同步，否则下次检索读到错行。
            if let Some(moved) = self.ids.get(row) {
                self.id_to_row.insert(moved.clone(), row);
            }
        }

        self.vectors.truncate(last * self.dim);
        true
    }

    /// 清空全部向量，保留维度。
    ///
    /// 保留维度是刻意的：重建索引时（换模型除外）维度不会变，
    /// 保留它能让「清空 → 重新灌入」不必再探一次维度。
    pub fn clear(&mut self) {
        self.vectors.clear();
        self.ids.clear();
        self.id_to_row.clear();
    }

    /// 检索 top-k，返回 `(id, score)`，分数降序。
    ///
    /// 边界一律**安全返回空**而不是报错，理由：检索是热路径上的「尽力而为」操作，
    /// 空查询向量、维度对不上、k=0 都属于「这次没有结果」，让上层写 `if empty`
    /// 比写一长串 `match` 更好；而真正的配置错误（比如维度不匹配）会在
    /// `upsert` 那一侧就被挡住。
    ///
    /// 分数语义：query 与库内向量都已 L2 归一化时，余弦 == 内积 == 余弦相似度。
    /// 这里调 `batch_cosine` 而不是 `dot`，是为了在调用方漏了归一化时
    /// 仍然给出正确的**相对**排序（余弦对缩放不敏感）。
    pub fn search(&self, query: &[f32], k: usize) -> Vec<(String, f32)> {
        if k == 0 || self.ids.is_empty() || self.dim == 0 {
            return Vec::new();
        }
        // 维度不符：宁可返回空，也不要让 batch_cosine 按 min(len) 算出一个
        // 「只比了前几维」的假高分。
        if query.len() != self.dim {
            tracing::warn!(
                query_dim = query.len(),
                index_dim = self.dim,
                "检索向量维度与索引不符，返回空结果"
            );
            return Vec::new();
        }
        if query.is_empty() {
            return Vec::new();
        }

        let n = self.ids.len();
        let scores = jarvis_cvec::batch_cosine(query, &self.vectors, n, self.dim);
        let mut out = Vec::with_capacity(k.min(n));
        for (row, score) in jarvis_cvec::topk(&scores, k) {
            if let Some(id) = self.ids.get(row) {
                out.push((id.clone(), score));
            }
        }
        out
    }

    /// 从落盘数据重建（供 [`super::persist::load`] 使用）。
    ///
    /// 内部构造入口，不对外暴露：外部调用方应当走 `upsert`，
    /// 那样每条向量都会被校验一遍。
    pub(crate) fn from_parts(dim: usize, ids: Vec<String>, vectors: Vec<f32>) -> Result<Self> {
        if dim == 0 {
            return Err(CoreError::Invalid("快照维度为 0".into()));
        }
        if vectors.len() != ids.len() * dim {
            return Err(CoreError::Invalid(format!(
                "快照损坏：{} 条 id 需要 {} 个 float，实际 {}",
                ids.len(),
                ids.len() * dim,
                vectors.len()
            )));
        }
        let mut id_to_row = HashMap::with_capacity(ids.len());
        for (row, id) in ids.iter().enumerate() {
            if id.trim().is_empty() {
                return Err(CoreError::Invalid(format!("快照第 {row} 条 id 为空")));
            }
            // 重复 id 说明快照被人拼接过：保留任一条都会让「按 id 删除」行为不定。
            if id_to_row.insert(id.clone(), row).is_some() {
                return Err(CoreError::Invalid(format!("快照含重复 id: {id}")));
            }
        }
        Ok(Self {
            dim,
            vectors,
            ids,
            id_to_row,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 单位向量：第 `i` 维为 1，方便手算余弦。
    fn unit(dim: usize, i: usize) -> Vec<f32> {
        let mut v = vec![0.0f32; dim];
        v[i] = 1.0;
        v
    }

    #[test]
    fn new_is_empty_with_dim() {
        let idx = VectorIndex::new(4);
        assert_eq!(idx.dim(), 4);
        assert_eq!(idx.len(), 0);
        assert!(idx.is_empty());
        assert!(!idx.contains("x"));
        assert!(idx.get("x").is_none());
    }

    #[test]
    fn upsert_inserts_and_reads_back() {
        let mut idx = VectorIndex::new(3);
        idx.upsert("a", &[1.0, 0.0, 0.0]).unwrap();
        idx.upsert("b", &[0.0, 1.0, 0.0]).unwrap();

        assert_eq!(idx.len(), 2);
        assert_eq!(idx.dim(), 3);
        assert!(idx.contains("a"));
        assert_eq!(idx.get("a"), Some(&[1.0f32, 0.0, 0.0][..]));
        // 扁平矩阵必须是行主序
        assert_eq!(idx.raw_vectors(), &[1.0, 0.0, 0.0, 0.0, 1.0, 0.0]);
    }

    #[test]
    fn upsert_updates_in_place() {
        let mut idx = VectorIndex::new(2);
        idx.upsert("a", &[1.0, 0.0]).unwrap();
        idx.upsert("b", &[0.0, 1.0]).unwrap();
        idx.upsert("a", &[0.5, 0.5]).unwrap();

        assert_eq!(idx.len(), 2, "更新不该新增行");
        assert_eq!(idx.get("a"), Some(&[0.5f32, 0.5][..]));
        assert_eq!(idx.ids().len(), 2);
        // 行序不变：a 仍在第 0 行
        assert_eq!(idx.ids()[0], "a");
    }

    #[test]
    fn upsert_rejects_dim_mismatch_and_bad_values() {
        let mut idx = VectorIndex::new(3);
        assert!(matches!(
            idx.upsert("a", &[1.0, 2.0]),
            Err(CoreError::Invalid(_))
        ));
        assert!(matches!(
            idx.upsert("a", &[1.0, 2.0, 3.0, 4.0]),
            Err(CoreError::Invalid(_))
        ));
        assert!(matches!(idx.upsert("", &[1.0, 2.0, 3.0]), Err(CoreError::Invalid(_))));
        assert!(matches!(idx.upsert("a", &[]), Err(CoreError::Invalid(_))));
        // NaN / Inf 必须被挡在索引外
        assert!(matches!(
            idx.upsert("a", &[1.0, f32::NAN, 0.0]),
            Err(CoreError::Invalid(_))
        ));
        assert!(matches!(
            idx.upsert("a", &[1.0, f32::INFINITY, 0.0]),
            Err(CoreError::Invalid(_))
        ));
        assert!(idx.is_empty(), "被拒绝的写入不能留下半条数据");
    }

    #[test]
    fn dim_zero_is_locked_by_first_insert() {
        let mut idx = VectorIndex::new(0);
        assert_eq!(idx.dim(), 0);
        idx.upsert("a", &[1.0, 2.0, 3.0]).unwrap();
        assert_eq!(idx.dim(), 3, "第一条向量应锁定维度");
        assert!(idx.upsert("b", &[1.0]).is_err(), "锁定后维度不可变");
    }

    #[test]
    fn remove_uses_swap_and_keeps_mapping_consistent() {
        let mut idx = VectorIndex::new(2);
        idx.upsert("a", &[1.0, 0.0]).unwrap();
        idx.upsert("b", &[0.0, 1.0]).unwrap();
        idx.upsert("c", &[0.7, 0.7]).unwrap();

        assert!(idx.remove("a"));
        assert_eq!(idx.len(), 2);
        assert!(!idx.contains("a"));
        assert!(idx.get("a").is_none());

        // 末尾的 c 被搬到第 0 行：映射必须同步，否则 get 读到 b 的向量
        assert_eq!(idx.get("c"), Some(&[0.7f32, 0.7][..]));
        assert_eq!(idx.get("b"), Some(&[0.0f32, 1.0][..]));

        // 再删末尾那条（row == last 分支）
        assert!(idx.remove("b"));
        assert_eq!(idx.len(), 1);
        assert_eq!(idx.get("c"), Some(&[0.7f32, 0.7][..]));

        assert!(idx.remove("c"));
        assert!(idx.is_empty());
        assert!(idx.raw_vectors().is_empty(), "删空后矩阵应被截断");

        assert!(!idx.remove("c"), "重复删除应报 false");
    }

    #[test]
    fn search_orders_by_similarity_desc() {
        let mut idx = VectorIndex::new(2);
        idx.upsert("x", &[1.0, 0.0]).unwrap();
        idx.upsert("y", &[0.0, 1.0]).unwrap();
        idx.upsert("diag", &[0.7071, 0.7071]).unwrap();

        let got = idx.search(&[1.0, 0.0], 3);
        assert_eq!(got.len(), 3);
        assert_eq!(got[0].0, "x");
        assert!((got[0].1 - 1.0).abs() < 1e-4);
        assert_eq!(got[1].0, "diag");
        assert!((got[1].1 - 0.7071).abs() < 1e-3);
        assert_eq!(got[2].0, "y");
        assert!(got[2].1.abs() < 1e-5);
        // 降序
        for w in got.windows(2) {
            assert!(w[0].1 >= w[1].1);
        }
    }

    #[test]
    fn search_respects_k() {
        let mut idx = VectorIndex::new(2);
        for i in 0..5 {
            idx.upsert(format!("v{i}"), &[i as f32 + 1.0, 1.0]).unwrap();
        }
        assert_eq!(idx.search(&[1.0, 0.0], 2).len(), 2);
        // k 超过 n：返回全部，不 panic
        assert_eq!(idx.search(&[1.0, 0.0], 99).len(), 5);
        // k = 0
        assert!(idx.search(&[1.0, 0.0], 0).is_empty());
    }

    #[test]
    fn search_edge_cases_return_empty() {
        // 空索引
        let idx = VectorIndex::new(3);
        assert!(idx.search(&[1.0, 0.0, 0.0], 5).is_empty());

        // dim 未定
        let idx = VectorIndex::new(0);
        assert!(idx.search(&[1.0], 5).is_empty());

        // 维度不符
        let mut idx = VectorIndex::new(3);
        idx.upsert("a", &unit(3, 0)).unwrap();
        assert!(idx.search(&[1.0, 0.0], 5).is_empty(), "维度不符应返回空");
        assert!(idx.search(&[], 5).is_empty(), "空查询应返回空");
    }

    #[test]
    fn search_on_unnormalized_data_still_ranks_relative() {
        // 余弦对缩放不敏感：即便调用方忘了归一化，排序也必须正确。
        let mut idx = VectorIndex::new(2);
        idx.upsert("big", &[100.0, 0.0]).unwrap();
        idx.upsert("small", &[0.0, 0.01]).unwrap();

        let got = idx.search(&[10.0, 0.0], 2);
        assert_eq!(got[0].0, "big");
        assert!((got[0].1 - 1.0).abs() < 1e-5);
    }

    #[test]
    fn clear_keeps_dim_but_drops_rows() {
        let mut idx = VectorIndex::new(4);
        idx.upsert("a", &[1.0, 0.0, 0.0, 0.0]).unwrap();
        idx.upsert("b", &[0.0, 1.0, 0.0, 0.0]).unwrap();

        idx.clear();
        assert!(idx.is_empty());
        assert_eq!(idx.dim(), 4, "clear 应保留维度，方便直接重建");
        assert!(!idx.contains("a"));
        assert!(idx.raw_vectors().is_empty());

        // 清空后还能继续用
        idx.upsert("c", &[0.0, 0.0, 1.0, 0.0]).unwrap();
        assert_eq!(idx.len(), 1);
    }

    #[test]
    fn from_parts_validates_snapshot() {
        assert!(VectorIndex::from_parts(0, vec![], vec![]).is_err());
        // 数量对不上
        assert!(VectorIndex::from_parts(2, vec!["a".into()], vec![1.0, 2.0, 3.0]).is_err());
        // 空 id
        assert!(VectorIndex::from_parts(1, vec!["  ".into()], vec![1.0]).is_err());
        // 重复 id
        assert!(
            VectorIndex::from_parts(1, vec!["a".into(), "a".into()], vec![1.0, 2.0]).is_err()
        );

        let ok = VectorIndex::from_parts(2, vec!["a".into(), "b".into()], vec![1.0, 0.0, 0.0, 1.0])
            .unwrap();
        assert_eq!(ok.len(), 2);
        assert_eq!(ok.get("b"), Some(&[0.0f32, 1.0][..]));
    }

    #[test]
    fn search_after_remove_does_not_return_ghost() {
        // 回归：swap-remove 后如果映射没同步，被搬走的行会「消失」或返回错向量。
        let mut idx = VectorIndex::new(2);
        for i in 0..10 {
            idx.upsert(format!("v{i}"), &unit(2, i % 2)).unwrap();
        }
        idx.remove("v3");
        let got = idx.search(&[1.0, 0.0], 10);
        assert_eq!(got.len(), 9);
        assert!(got.iter().all(|(id, _)| id != "v3"));
        // 每个返回的 id 都必须能反查到向量
        for (id, _) in &got {
            assert!(idx.get(id).is_some(), "返回了无法反查的 id: {id}");
        }
    }
}
