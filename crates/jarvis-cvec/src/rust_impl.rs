//! 纯 Rust 实现的向量运算内核 —— 默认后端。
//!
//! 这个模块是 `c-native` 未启用时唯一的实现，同时也是 C 版 `csrc/vec.c` 的
//! **参考实现**：两者的浮点操作顺序、除法/开方写法、零范数处理、top-k 全序
//! 都刻意对齐，同一输入必须给出逐位相同的输出。
//!
//! 为什么默认用 Rust 而不是强制 C：本机没有 gcc/clang，`cargo test` 必须能在
//! 裸工具链上跑通。C 是可选加速，不是编译前置条件。

use std::cmp::{Ordering, Reverse};
use std::collections::BinaryHeap;

// ---------------------------------------------------------------------------
// 余弦相似度
// ---------------------------------------------------------------------------

/// 余弦相似度：`dot(a,b) / (|a| * |b|)`。
///
/// 长度不等时按较短的一方比较（`len = min(a.len(), b.len())`），这是检索里
/// 最不容易出事的语义：与其 panic，不如按能比的部分比。
///
/// 单趟循环同时累加点积与两个平方和 —— 三次读同一份缓存行，省两次内存往返。
/// 这与 C 版 `JARVIS_cosine` 的循环完全同构，累加顺序一致。
///
/// 任一范数为 0（零向量）时返回 `0.0`：`0/0` 在数学上无定义，但检索里应该
/// 视为「不相关」。绝不能返回 NaN —— NaN 参与比较时既不大于也不小于任何值，
/// 会静默污染下游排序。
pub fn cosine(a: &[f32], b: &[f32]) -> f32 {
    let len = a.len().min(b.len());
    if len == 0 {
        return 0.0;
    }

    // 顺序累加、不分组、不展开：累加树形状与 C 版相同，舍入误差路径一致。
    let mut dot: f32 = 0.0;
    let mut aa: f32 = 0.0;
    let mut bb: f32 = 0.0;
    for i in 0..len {
        let x = a[i];
        let y = b[i];
        dot += x * y;
        aa += x * x;
        bb += y * y;
    }

    if aa == 0.0 || bb == 0.0 {
        return 0.0;
    }

    // 分开开方再相乘，不用 sqrt(aa * bb)：后者在 aa*bb 溢出时得到 Inf，
    // 结果会被静默压成 0。分开算在浮点动态范围上安全得多。
    let norm = aa.sqrt() * bb.sqrt();
    if !(norm > 0.0) || !norm.is_finite() {
        return 0.0;
    }

    dot / norm
}

/// 批量余弦：`query` 与 `matrix` 中 `n` 个行向量逐一比较。
///
/// `matrix` 为行主序，第 `r` 行是 `matrix[r*dim .. r*dim+dim]`。
/// 比较长度取 `min(query.len(), dim)`；`matrix` 不够长时按能切出的完整行数截断，
/// 不 panic。
///
/// 与逐条调用 [`cosine`] 逐位等价：query 的范数在循环外只算一次，但累加顺序
/// 与内联版本相同，浮点结果完全一致。
pub fn batch_cosine(query: &[f32], matrix: &[f32], n: usize, dim: usize) -> Vec<f32> {
    if n == 0 {
        return Vec::new();
    }
    // dim == 0 时每行都是空向量，余弦按定义返回 0。
    if dim == 0 || query.is_empty() {
        return vec![0.0; n];
    }

    // 防御性截断：矩阵实际能切出的完整行数可能少于调用方声明的 n。
    let rows = n.min(matrix.len() / dim);
    let mut out = vec![0.0f32; rows];
    if rows == 0 {
        return out;
    }

    let len = query.len().min(dim);

    // query 范数只算一次：它和行向量无关，重复计算纯属浪费。
    let mut qq: f32 = 0.0;
    for i in 0..len {
        qq += query[i] * query[i];
    }
    let q_norm = qq.sqrt();

    // query 是零向量（或含 NaN/Inf）时整批都是 0，与 cosine 的零范数约定一致。
    if !(q_norm > 0.0) || !q_norm.is_finite() {
        return out;
    }

    for r in 0..rows {
        let row = &matrix[r * dim..r * dim + len];

        // 累加顺序与 cosine 相同：dot 与 bb 在同一趟里交替累加。
        let mut dot: f32 = 0.0;
        let mut bb: f32 = 0.0;
        for i in 0..len {
            let x = query[i];
            let y = row[i];
            dot += x * y;
            bb += y * y;
        }

        if bb == 0.0 {
            out[r] = 0.0;
            continue;
        }

        let norm = q_norm * bb.sqrt();
        out[r] = if !(norm > 0.0) || !norm.is_finite() {
            0.0
        } else {
            dot / norm
        };
    }

    out
}

// ---------------------------------------------------------------------------
// 归一化
// ---------------------------------------------------------------------------

/// L2 归一化（原地）：`v[i] /= |v|`。
///
/// 范数为 0 时**原样保留**：零向量本来就没有方向，清零与保留在检索里等价，
/// 但保留能让调用方察觉上游数据异常。含 NaN/Inf 时同样原样保留，避免把整条
/// 向量染成 NaN。
///
/// 乘倒数而不是逐个除法：一次除法 + `len` 次乘法，比 `len` 次除法快一个量级。
/// 代价是末位可能与逐个除法不同，所以 C 版也用同一写法。
pub fn normalize(v: &mut [f32]) {
    if v.is_empty() {
        return;
    }

    let mut sum: f32 = 0.0;
    for x in v.iter() {
        sum += x * x;
    }
    let norm = sum.sqrt();

    if !(norm > 0.0) || !norm.is_finite() {
        return;
    }

    let inv = 1.0f32 / norm;
    for x in v.iter_mut() {
        *x *= inv;
    }
}

// ---------------------------------------------------------------------------
// top-k
// ---------------------------------------------------------------------------

/// 把一个 `f32` 映射成单调递增的 `u32` 全序键（等价 `f32::total_cmp` 的排序）。
///
/// `float` 本身只有偏序：NaN 与任何值都不可比，`-0.0 == +0.0`。top-k 需要一个
/// 真正的全序，否则同分/NaN 场景下选取结果不确定，C 与 Rust 也会选出不同的元素。
///
/// 映射方式（纯位运算，无分支）：
/// - 正数（符号位 0）：`bits | 0x8000_0000`，把正半轴抬到无符号高半区；
/// - 负数（符号位 1）：`!bits`，按位取反让负数按绝对值倒序排列。
///
/// 结果：`-NaN < -Inf < ... < -0.0 < +0.0 < ... < +Inf < +NaN`。
#[inline]
pub fn ord_key(f: f32) -> u32 {
    let bits = f.to_bits();
    if bits & 0x8000_0000 != 0 {
        !bits
    } else {
        bits | 0x8000_0000
    }
}

/// top-k 的堆元素。
///
/// `Ord` 的语义是「质量」：分数越高越好，同分时下标越小越好。
/// 配合 `BinaryHeap<Reverse<Cand>>` 使用 —— 堆顶于是是「当前 k 个里最差的那个」。
#[derive(Clone, Copy, Debug)]
struct Cand {
    /// 分数换成的全序键，比较只做整数运算。
    key: u32,
    /// 原始下标，同分时的次级排序依据，也是最终输出的值。
    idx: usize,
    /// 原始分数，原样回写（不重新计算，避免 key 映射丢失信息）。
    score: f32,
}

impl Cand {
    #[inline]
    fn new(idx: usize, score: f32) -> Self {
        Self {
            key: ord_key(score),
            idx,
            score,
        }
    }
}

impl PartialEq for Cand {
    fn eq(&self, other: &Self) -> bool {
        self.cmp(other) == Ordering::Equal
    }
}

impl Eq for Cand {}

impl PartialOrd for Cand {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for Cand {
    fn cmp(&self, other: &Self) -> Ordering {
        // 先比分数键；同分时下标**小的更大**（更好），保证结果与遍历顺序无关。
        self.key
            .cmp(&other.key)
            .then_with(|| other.idx.cmp(&self.idx))
    }
}

/// top-k：从 `scores` 里挑出最大的 `k` 个，返回 `Vec<(下标, 分数)>`。
///
/// ## 为什么不是「排序后取前 k」
///
/// 检索场景 `k` 通常 10~100，而 `n` 是百万级。全排序 `O(n log n)` 里有大量
/// 工作花在「第 k 名之后永远用不到的元素」上。这里用**容量为 k 的小顶堆**：
///
/// 1. 前 k 个元素直接入堆；
/// 2. 之后每来一个元素，只和堆顶（当前 k 个里最差的那个）比较 —— 打不过就丢弃，
///    打得过就弹出堆顶、压入新元素；
/// 3. 单次比较 `O(1)`，命中后的堆修复 `O(log k)`，总体 `O(n log k)`。
///
/// 换句话说，绝大多数元素只付一次比较的成本，只有真正的候选才付 log k。
///
/// ## 输出顺序
///
/// 分数降序；同分时下标升序（确定性排序，不依赖堆的内部布局）。
pub fn topk(scores: &[f32], k: usize) -> Vec<(usize, f32)> {
    // k == 0 是合法请求：不挑，直接返回空。
    if k == 0 || scores.is_empty() {
        return Vec::new();
    }

    // k 超过 n 时等价于「全要」，堆容量按 n 算。
    let cap = k.min(scores.len());

    // BinaryHeap 是最大堆；包一层 Reverse 之后堆顶变成最小值 = 最差的候选。
    let mut heap: BinaryHeap<Reverse<Cand>> = BinaryHeap::with_capacity(cap + 1);

    for (idx, &score) in scores.iter().enumerate() {
        let cand = Cand::new(idx, score);
        if heap.len() < cap {
            heap.push(Reverse(cand));
            continue;
        }
        // 堆已满：只有严格优于堆顶才替换。先 peek 再决定，避免无谓的 pop/push。
        match heap.peek() {
            Some(&Reverse(worst)) if cand > worst => {
                heap.pop();
                heap.push(Reverse(cand));
            }
            _ => {}
        }
    }

    // 堆里是 k 个获胜者，但顺序是堆序，需要按输出口径重新排一次。
    // 只对 k 个元素排序，成本 O(k log k)，与 n 无关。
    let mut winners: Vec<Cand> = heap.into_iter().map(|Reverse(c)| c).collect();
    winners.sort_by(|a, b| b.key.cmp(&a.key).then_with(|| a.idx.cmp(&b.idx)));

    winners.into_iter().map(|c| (c.idx, c.score)).collect()
}

// ---------------------------------------------------------------------------
// 测试：纯 Rust 后端的单元测试（与 lib.rs 顶层的公开 API 测试互补）
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    /// 两个实现（C / Rust）的 top-k 必须对同一输入给出同样的下标序列。
    #[test]
    fn ord_key_is_total_order() {
        // 全序：-NaN < -Inf < -1 < -0.0 < +0.0 < 1 < +Inf < +NaN
        let ordered = [
            f32::NEG_INFINITY,
            -1.0,
            -0.0,
            0.0,
            1.0,
            f32::INFINITY,
        ];
        for w in ordered.windows(2) {
            assert!(
                ord_key(w[0]) < ord_key(w[1]),
                "key({}) 应当小于 key({})",
                w[0],
                w[1]
            );
        }
        // -0.0 与 +0.0 位模式不同，键也必须不同（total_cmp 语义）。
        assert_ne!(ord_key(-0.0), ord_key(0.0));
        // NaN 落在两端：负 NaN 最小，正 NaN 最大。
        assert!(ord_key(-f32::NAN) < ord_key(f32::NEG_INFINITY));
        assert!(ord_key(f32::NAN) > ord_key(f32::INFINITY));
    }

    #[test]
    fn ord_key_matches_total_cmp() {
        let samples = [
            f32::NEG_INFINITY,
            -1e30,
            -1.0,
            -1e-30,
            -0.0,
            0.0,
            1e-30,
            1.0,
            1e30,
            f32::INFINITY,
            f32::NAN,
            -f32::NAN,
        ];
        for &x in &samples {
            for &y in &samples {
                // total_cmp 与 ord_key 的比较必须给出同一个结论。
                assert_eq!(
                    x.total_cmp(&y),
                    ord_key(x).cmp(&ord_key(y)),
                    "total_cmp 与 ord_key 在 ({x}, {y}) 上不一致"
                );
            }
        }
    }

    #[test]
    fn batch_matches_per_row_cosine() {
        let query = [0.3f32, -0.7, 1.1, 0.0];
        let matrix = [
            1.0f32, 0.0, 0.0, 0.0, //
            0.0, 1.0, 0.0, 0.0, //
            0.5, 0.5, 0.5, 0.5, //
            0.0, 0.0, 0.0, 0.0, // 零向量
        ];
        let got = batch_cosine(&query, &matrix, 4, 4);
        for r in 0..4 {
            let want = cosine(&query, &matrix[r * 4..r * 4 + 4]);
            assert_eq!(got[r].to_bits(), want.to_bits(), "第 {r} 行不一致");
        }
    }

    #[test]
    fn batch_handles_short_matrix_without_panic() {
        // 声明 10 行，实际只有 2 行 —— 应当按能切出的行数返回，而不是越界。
        let query = [1.0f32, 0.0];
        let matrix = [1.0f32, 0.0, 0.0, 1.0];
        let got = batch_cosine(&query, &matrix, 10, 2);
        assert_eq!(got.len(), 2);
    }
}
