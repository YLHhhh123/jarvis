//! # jarvis-cvec
//!
//! 向量检索的数值内核：余弦相似度、批量余弦、L2 归一化、top-k。
//!
//! ## 双后端
//!
//! 这个 crate 有两条等价实现路径，由 feature 决定用哪条：
//!
//! | 配置 | 后端 | 是否需要 C 编译器 |
//! |------|------|------------------|
//! | 默认（`default`） | 纯 Rust：[`rust_impl`] | 不需要 |
//! | `--features c-native` | C：[`csrc/vec.c`] + [`ffi`] | 需要 cc 工具链 |
//!
//! 默认走纯 Rust 是刻意的设计，不是权宜之计：本机没有 gcc/clang，而
//! `cargo test -p jarvis-cvec` 必须能在裸工具链上跑通。C 是**可选加速**，
//! 不该成为编译前置条件。装了编译器之后开一个 feature 就能换过去，公开 API
//! 一个字都不用改。
//!
//! ## 两个后端为什么能互换
//!
//! `rust_impl` 同时是 C 版的**参考实现**。两者刻意对齐了四件事：
//!
//! 1. **累加顺序**：都是「下标 0 到 len 顺序累加」，不做 4 路展开式的分组归约。
//!    分组归约会改变舍入，让两边差最后几位。
//! 2. **除法写法**：余弦用 `sqrt(aa) * sqrt(bb)`；归一化用「乘 1/norm」而不是
//!    逐个除。写法一致，末位才一致。
//! 3. **零范数语义**：余弦返回 `0.0`（绝不返回 NaN），归一化原样保留。
//! 4. **top-k 全序**：把 `f32` 位模式映射成单调 `u32` 键（等价 `f32::total_cmp`），
//!    同分按下标升序。否则 NaN 和同分场景下两边会选出不同元素。
//!
//! 换句话说：`c-native` 只该带来速度差异，不该带来任何数值差异。
//!
//! ## 关于 `unsafe`
//!
//! 这里不写 `#![forbid(unsafe_code)]` —— FFI 调用本身就是 unsafe，`forbid` 会让
//! `c-native` 编不过。折中方案：
//!
//! - crate 根用 `#![deny(unsafe_op_in_unsafe_fn)]`，禁止「unsafe fn 里默认全不安全」
//!   的糊涂写法；
//! - `unsafe` 只在 [`ffi`] 一个模块里出现，模块自己打 `#![allow(unsafe_code)]`；
//! - [`ffi`] 对外的每个函数都是**安全签名**，边界检查在进 C 之前全部做完。
//!
//! 结果：crate 其余部分（`rust_impl`、本文件的公开 API、全部测试）完全没有 unsafe。

#![deny(unsafe_op_in_unsafe_fn)]
#![deny(rust_2018_idioms)]
#![warn(missing_docs)]
#![warn(clippy::all)]

pub mod rust_impl;

#[cfg(feature = "c-native")]
pub mod ffi;

// ---------------------------------------------------------------------------
// 后端选择
// ---------------------------------------------------------------------------

/// 当前编译期实际使用的后端名称，可用于日志与自检。
///
/// 把「用了哪条实现」变成可观测事实，比在文档里写「默认 Rust」可靠得多：
/// 排查数值差异时第一件事就是确认两侧跑的是不是同一个后端。
#[inline]
pub fn backend() -> &'static str {
    #[cfg(feature = "c-native")]
    {
        "c"
    }
    #[cfg(not(feature = "c-native"))]
    {
        "rust"
    }
}

// ---------------------------------------------------------------------------
// 公开 API
// ---------------------------------------------------------------------------

/// 余弦相似度：`dot(a, b) / (|a| * |b|)`，取值 `[-1, 1]`。
///
/// 长度不等时按**较短**的一方比较（`min(a.len(), b.len())`），不 panic。
/// 语义选择：检索里长度不一致通常是上游数据瑕疵，按能比的部分比、
/// 让调用方拿到一个可用的分数，比直接崩掉更合适。
///
/// 任一向量为零向量时返回 `0.0` —— 零向量没有方向，`0/0` 在数学上无定义，
/// 但检索里应当视为「不相关」。**绝不返回 NaN**：NaN 参与比较时既不大于也不
/// 小于任何值，会静默污染下游的排序与阈值判断。
///
/// # 示例
///
/// ```
/// # use jarvis_cvec::cosine;
/// assert_eq!(cosine(&[3.0, 4.0], &[3.0, 4.0]), 1.0);   // 同向
/// assert_eq!(cosine(&[1.0, 0.0], &[0.0, 1.0]), 0.0);   // 正交
/// assert_eq!(cosine(&[3.0, 4.0], &[-3.0, -4.0]), -1.0); // 反向
/// assert_eq!(cosine(&[0.0, 0.0], &[1.0, 1.0]), 0.0);   // 零向量
/// ```
#[inline]
pub fn cosine(a: &[f32], b: &[f32]) -> f32 {
    #[cfg(feature = "c-native")]
    {
        ffi::cosine(a, b)
    }
    #[cfg(not(feature = "c-native"))]
    {
        rust_impl::cosine(a, b)
    }
}

/// 点积：`sum(a[i] * b[i])`，长度取较短一方。
///
/// 归一化过的向量做检索时，余弦在数学上等于点积。这时直接调点积能省掉两趟
/// 平方和 —— 入库时归一化一次，查询时就只付点积的成本。这是热路径里最常用的。
///
/// # 示例
///
/// ```
/// # use jarvis_cvec::dot;
/// assert_eq!(dot(&[1.0, 2.0, 3.0], &[4.0, 5.0, 6.0]), 32.0);
/// assert_eq!(dot(&[], &[]), 0.0);
/// ```
#[inline]
pub fn dot(a: &[f32], b: &[f32]) -> f32 {
    #[cfg(feature = "c-native")]
    {
        ffi::dot(a, b)
    }
    #[cfg(not(feature = "c-native"))]
    {
        // 与 ffi::dot 等价的短路逻辑：空切片不进入计算。
        let len = a.len().min(b.len());
        if len == 0 {
            return 0.0;
        }
        let mut sum = 0.0f32;
        for i in 0..len {
            sum += a[i] * b[i];
        }
        sum
    }
}

/// 批量余弦：`query` 与 `matrix` 中 `n` 个行向量逐一比较。
///
/// `matrix` 是**行主序**（row-major）：第 `r` 行占 `matrix[r*dim .. r*dim+dim]`。
///
/// 返回长度：
/// - 正常情况为 `n`；
/// - `matrix` 实际长度不足以切出 `n` 整行时，按能切出的行数截断（不 panic）；
/// - `n == 0` 或 `dim == 0` 时按定义返回全 0。
///
/// 第 `r` 个结果与 `cosine(query, &matrix[r*dim..r*dim+dim])` 逐位相同 ——
/// query 的范数在循环外只算一次，但累加顺序与内联版本一致，浮点结果不变。
///
/// # 示例
///
/// ```
/// # use jarvis_cvec::{batch_cosine, cosine};
/// let query = [0.6f32, 0.8];
/// let matrix = [1.0f32, 0.0, 0.0, 1.0]; // 两行：[1,0] 与 [0,1]
/// let scores = batch_cosine(&query, &matrix, 2, 2);
/// assert_eq!(scores.len(), 2);
/// assert_eq!(scores[0], cosine(&query, &matrix[0..2]));
/// assert_eq!(scores[1], cosine(&query, &matrix[2..4]));
/// ```
pub fn batch_cosine(query: &[f32], matrix: &[f32], n: usize, dim: usize) -> Vec<f32> {
    #[cfg(feature = "c-native")]
    {
        ffi::batch_cosine(query, matrix, n, dim)
    }
    #[cfg(not(feature = "c-native"))]
    {
        rust_impl::batch_cosine(query, matrix, n, dim)
    }
}

/// L2 归一化（原地）：把 `v` 缩放成长度 1。
///
/// 范数为 0 时**原样保留** —— 不清零、不 panic。零向量本来就没有方向，
/// 清零和保留在检索里等价，但保留能让调用方察觉上游数据异常。
/// 含 NaN/Inf 时同样原样保留，避免一次除把整条向量染成 NaN。
///
/// 实现上乘倒数而不是逐个除法：一次除法 + `len` 次乘法，比 `len` 次除法
/// 快约一个量级（除法延迟通常是乘法的 10 倍以上）。
///
/// # 示例
///
/// ```
/// # use jarvis_cvec::normalize;
/// let mut v = [3.0f32, 4.0];
/// normalize(&mut v);
/// assert!((v[0] - 0.6).abs() < 1e-6);
/// assert!((v[1] - 0.8).abs() < 1e-6);
///
/// let mut zero = [0.0f32, 0.0, 0.0];
/// normalize(&mut zero); // 不 panic，不清零
/// assert_eq!(zero, [0.0, 0.0, 0.0]);
/// ```
pub fn normalize(v: &mut [f32]) {
    #[cfg(feature = "c-native")]
    {
        ffi::normalize(v)
    }
    #[cfg(not(feature = "c-native"))]
    {
        rust_impl::normalize(v)
    }
}

/// top-k：从 `scores` 里挑出最大的 `k` 个，返回 `Vec<(下标, 分数)>`。
///
/// ## 复杂度
///
/// `O(n log k)`，**不是**全排序后取前 k 的 `O(n log n)`。
///
/// 检索里 `k` 通常 10~100，而 `n` 是百万级。全排序会在「第 k 名之后永远用不到
/// 的元素」上白花大量比较。这里用容量为 `k` 的**小顶堆**：堆顶是当前 k 个候选里
/// 最差的那个，新元素只跟堆顶比一次 —— 打不过就丢，打过了才付 `O(log k)` 修堆。
/// 绝大多数元素只付一次比较成本。
///
/// ## 输出顺序
///
/// 分数**降序**；同分时下标**升序**（确定性排序，不依赖堆的内部布局）。
///
/// ## 边界
///
/// - `k == 0` → 空 `Vec`（合法请求，不是错误）；
/// - `k >= n` → 返回全部 n 个，已降序；
/// - `scores` 为空 → 空 `Vec`。
///
/// # 示例
///
/// ```
/// # use jarvis_cvec::topk;
/// let scores = [0.1f32, 0.9, 0.5, 0.7];
/// let top = topk(&scores, 2);
/// assert_eq!(top, vec![(1, 0.9), (3, 0.7)]);
/// assert!(topk(&scores, 0).is_empty());
/// ```
pub fn topk(scores: &[f32], k: usize) -> Vec<(usize, f32)> {
    #[cfg(feature = "c-native")]
    {
        ffi::topk(scores, k)
    }
    #[cfg(not(feature = "c-native"))]
    {
        rust_impl::topk(scores, k)
    }
}

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Instant;

    /// 浮点近似比较。余弦/归一化的结果末位可能受实现细节影响，
    /// 用 1e-6 的容差而不是 `==`。
    fn approx(a: f32, b: f32, eps: f32) -> bool {
        (a - b).abs() <= eps
    }

    macro_rules! assert_approx {
        ($a:expr, $b:expr, $eps:expr) => {
            assert!(
                approx($a, $b, $eps),
                "期望 {} ≈ {}（容差 {}），实际差 {}",
                stringify!($a),
                $b,
                $eps,
                ($a - $b).abs()
            )
        };
    }

    // -----------------------------------------------------------------
    // 1. cosine：同向 / 正交 / 反向
    // -----------------------------------------------------------------

    #[test]
    fn cosine_same_direction_is_one() {
        // [3,4] 与自身：dot=25，|a|=|b|=5，25/25 恰好是 1.0（无舍入误差）
        assert_eq!(cosine(&[3.0, 4.0], &[3.0, 4.0]), 1.0);
        // 同方向不同长度也必须给 1.0
        assert_eq!(cosine(&[1.0, 2.0], &[2.0, 4.0]), 1.0);
        // 一维也成立
        assert_eq!(cosine(&[7.0], &[0.5]), 1.0);
    }

    #[test]
    fn cosine_orthogonal_is_zero() {
        assert_eq!(cosine(&[1.0, 0.0], &[0.0, 1.0]), 0.0);
        // 三维坐标轴两两正交
        assert_eq!(cosine(&[1.0, 0.0, 0.0], &[0.0, 0.0, 1.0]), 0.0);
        // 点积为 0 但非坐标轴：|dot| 为 0，结果必须是正的 0.0
        let c = cosine(&[1.0, 1.0], &[1.0, -1.0]);
        assert_eq!(c, 0.0);
        assert!(!c.is_sign_negative(), "正交应当得到 +0.0，不能是 -0.0");
    }

    #[test]
    fn cosine_opposite_is_minus_one() {
        // 范数平方是「完全平方数」时，sqrt 精确、结果恰好是 -1.0。
        // [3,4] → |v|² = 25，sqrt(25) = 5 精确，-25/25 = -1.0 逐位精确。
        assert_eq!(cosine(&[3.0, 4.0], &[-3.0, -4.0]), -1.0);
        assert_eq!(cosine(&[1.0], &[-1.0]), -1.0);

        // 范数平方不是完全平方数时必须用容差：[1,2,3] → |v|² = 14，
        // 而 sqrtf(14)² 在 f32 下回不到 14（末位舍入），于是得到
        // -0.99999994 而不是 -1.0。这是 IEEE-754 的正确行为，不是实现错误。
        let c = cosine(&[1.0, 2.0, 3.0], &[-1.0, -2.0, -3.0]);
        assert_approx!(c, -1.0, 1e-6);
        assert!(c > -1.0 && c <= 1.0, "反向余弦应当在 (-1, 1] 内，实际 {c}");
        // 方向必须正确：严格为负
        assert!(c.is_sign_negative(), "反向向量必须得到负数");
    }

    #[test]
    fn cosine_is_bounded_and_symmetric() {
        let a = [0.3f32, -0.7, 1.1, 0.0, 2.5];
        let b = [-1.2f32, 0.4, 0.9, 3.3, -0.1];
        let ab = cosine(&a, &b);
        let ba = cosine(&b, &a);
        assert_eq!(ab.to_bits(), ba.to_bits(), "余弦必须严格对称");
        assert!(ab >= -1.0 && ab <= 1.0, "余弦越界: {ab}");
    }

    // -----------------------------------------------------------------
    // 2. 零向量
    // -----------------------------------------------------------------

    #[test]
    fn cosine_zero_vector_returns_zero() {
        // 左零、右零、双零、以及零向量 vs 非零向量
        assert_eq!(cosine(&[0.0, 0.0, 0.0], &[1.0, 2.0, 3.0]), 0.0);
        assert_eq!(cosine(&[1.0, 2.0, 3.0], &[0.0, 0.0, 0.0]), 0.0);
        assert_eq!(cosine(&[0.0, 0.0], &[0.0, 0.0]), 0.0);
        // 关键：绝不能是 NaN —— NaN 会让下游排序静默失效
        assert!(!cosine(&[0.0], &[1.0]).is_nan());
    }

    #[test]
    fn cosine_empty_is_zero_and_does_not_panic() {
        assert_eq!(cosine(&[], &[]), 0.0);
        assert_eq!(cosine(&[], &[1.0, 2.0]), 0.0);
        assert_eq!(cosine(&[1.0, 2.0], &[]), 0.0);
        assert_eq!(dot(&[], &[]), 0.0);
    }

    // -----------------------------------------------------------------
    // 3. 长度不等时按较短算
    // -----------------------------------------------------------------

    #[test]
    fn cosine_uses_shorter_length() {
        // 前两维同向、第三维是噪声：按 min(len)=2 比较，结果应为 1.0
        let a = [1.0f32, 2.0, 999.0];
        let b = [2.0f32, 4.0];
        assert_eq!(cosine(&a, &b), 1.0, "应按 2 维比较而非 3 维");

        // 反过来也一样：多的那截被忽略
        let c = [-1.0f32, -2.0];
        let d = [-1.0f32, -2.0, 123.0, 456.0];
        assert_eq!(cosine(&c, &d), 1.0);

        // 与手工按前 2 维算的结果完全一致
        assert_eq!(
            cosine(&a, &b).to_bits(),
            cosine(&a[..2], &b[..2]).to_bits()
        );
    }

    #[test]
    fn dot_uses_shorter_length() {
        assert_eq!(dot(&[1.0, 1.0, 1.0], &[1.0, 1.0]), 2.0);
        assert_eq!(dot(&[1.0, 2.0], &[3.0, 4.0, 5.0]), 11.0);
    }

    // -----------------------------------------------------------------
    // 4. normalize
    // -----------------------------------------------------------------

    #[test]
    fn normalize_gives_unit_norm() {
        let mut v = [3.0f32, 4.0];
        normalize(&mut v);
        assert_approx!(v[0], 0.6, 1e-6);
        assert_approx!(v[1], 0.8, 1e-6);
        // 结果范数必须是 1
        let norm = (v[0] * v[0] + v[1] * v[1]).sqrt();
        assert_approx!(norm, 1.0, 1e-6);

        // 高维、混合符号
        let mut w = [0.3f32, -0.7, 1.1, 0.0, 2.5, -3.3];
        normalize(&mut w);
        let n: f32 = w.iter().map(|x| x * x).sum::<f32>().sqrt();
        assert_approx!(n, 1.0, 1e-6);

        // 幂等性：归一化两次结果不变（第二次 norm 已是 1）
        let first = w;
        normalize(&mut w);
        for i in 0..w.len() {
            assert_approx!(w[i], first[i], 1e-6);
        }
    }

    #[test]
    fn normalize_zero_vector_is_unchanged() {
        // 关键语义：零向量【原样保留】，既不清零成 NaN 也不 panic
        let mut zero = [0.0f32, 0.0, 0.0];
        normalize(&mut zero);
        assert_eq!(zero, [0.0, 0.0, 0.0]);
        for x in zero.iter() {
            assert!(!x.is_nan(), "零向量归一化后不能出现 NaN");
        }
        // 空切片也不 panic
        let mut empty: [f32; 0] = [];
        normalize(&mut empty);
    }

    #[test]
    fn normalize_does_not_poison_nan_input() {
        // 含 NaN 的向量：范数是 NaN，此时应原样返回而不是把整条刷成 NaN
        let mut v = [1.0f32, f32::NAN, 2.0];
        normalize(&mut v);
        // 唯一的 NaN 还在原位；其余元素没有被 NaN 乘成 NaN
        assert!(v[1].is_nan());
        assert!(!v[0].is_nan());
        assert!(!v[2].is_nan());
    }

    // -----------------------------------------------------------------
    // 5. topk 边界与顺序
    // -----------------------------------------------------------------

    #[test]
    fn topk_k_zero_returns_empty() {
        assert!(topk(&[1.0, 2.0, 3.0], 0).is_empty());
        assert!(topk(&[], 0).is_empty());
    }

    #[test]
    fn topk_k_greater_than_n_returns_all() {
        let scores = [0.5f32, 0.1, 0.9];
        let got = topk(&scores, 10);
        assert_eq!(got.len(), 3, "k > n 时应返回全部 n 个");
        assert_eq!(got, vec![(2, 0.9), (0, 0.5), (1, 0.1)]);
        // k 恰好等于 n
        assert_eq!(topk(&scores, 3).len(), 3);
    }

    #[test]
    fn topk_k_exactly_n_and_one() {
        let scores = [3.0f32, 1.0, 4.0, 1.5, 9.0, 2.6];
        assert_eq!(topk(&scores, 1), vec![(4, 9.0)]);
        // 全取时必须是完整降序
        let all = topk(&scores, scores.len());
        assert_eq!(all, vec![(4, 9.0), (2, 4.0), (0, 3.0), (5, 2.6), (3, 1.5), (1, 1.0)]);
    }

    #[test]
    fn topk_order_is_descending() {
        let scores = [0.1f32, 0.9, 0.5, 0.7, 0.3, 0.8];
        let got = topk(&scores, 4);
        assert_eq!(got, vec![(1, 0.9), (5, 0.8), (3, 0.7), (2, 0.5)]);
        // 单调不增
        for w in got.windows(2) {
            assert!(w[0].1 >= w[1].1, "topk 结果必须降序: {:?}", got);
        }
    }

    #[test]
    fn topk_ties_break_by_index_ascending() {
        // 全部同分：必须按下标升序，保证结果确定
        let scores = [1.0f32; 6];
        let got = topk(&scores, 3);
        assert_eq!(got, vec![(0, 1.0), (1, 1.0), (2, 1.0)]);

        // 混合同分
        let s = [5.0f32, 9.0, 5.0, 9.0, 5.0];
        assert_eq!(topk(&s, 2), vec![(1, 9.0), (3, 9.0)]);
        assert_eq!(topk(&s, 4), vec![(1, 9.0), (3, 9.0), (0, 5.0), (2, 5.0)]);
    }

    #[test]
    fn topk_handles_negative_and_special_values() {
        // 负数场景：最「大」的是 -1.0
        let scores = [-5.0f32, -1.0, -3.0, -2.0];
        assert_eq!(topk(&scores, 2), vec![(1, -1.0), (3, -2.0)]);

        // NaN 按全序排在最后（total_cmp 语义：+NaN 最大），不会被淘汰出局；
        // 这里只断言不 panic、长度正确，具体位序由 ord_key 的单测保证。
        let with_nan = [1.0f32, f32::NAN, 2.0];
        let got = topk(&with_nan, 2);
        assert_eq!(got.len(), 2);
    }

    #[test]
    fn topk_matches_full_sort_reference() {
        // 确定性伪随机数据：与「全排序取前 k」的结果逐项对比，
        // 这是验证堆实现正确性最直接的办法。
        let mut x: u32 = 0x1234_5678;
        let mut scores = Vec::with_capacity(500);
        for _ in 0..500 {
            // xorshift32：无外部 crate，序列可复现
            x ^= x << 13;
            x ^= x >> 17;
            x ^= x << 5;
            // 映射到 [-1, 1)，制造大量重复值以覆盖同分分支
            scores.push((x as f32 / u32::MAX as f32) * 2.0 - 1.0);
        }

        for k in [1usize, 5, 17, 100, 499, 500, 1000] {
            let got = topk(&scores, k);

            let mut want: Vec<(usize, f32)> =
                scores.iter().copied().enumerate().collect();
            want.sort_by(|a, b| {
                b.1.total_cmp(&a.1).then_with(|| a.0.cmp(&b.0))
            });
            want.truncate(k);

            assert_eq!(got.len(), want.len(), "k={k} 长度不符");
            for (i, (g, w)) in got.iter().zip(want.iter()).enumerate() {
                assert_eq!(g.0, w.0, "k={k} 第 {i} 项下标不符");
                assert_eq!(
                    g.1.to_bits(),
                    w.1.to_bits(),
                    "k={k} 第 {i} 项分数不符"
                );
            }
        }
    }

    #[test]
    fn topk_empty_scores() {
        assert!(topk(&[], 5).is_empty());
    }

    // -----------------------------------------------------------------
    // 6. topk 性能
    // -----------------------------------------------------------------

    #[test]
    fn topk_1000_entries_is_fast() {
        // 1000 条数据、k=10。O(n log k) 实现应当在微秒级完成；
        // 这里给 1 秒的极宽松上限，只为排除「全排序 + 算法退化」这类结构性错误，
        // 不在 CI 上制造时间抖动导致的假失败。
        let mut scores = Vec::with_capacity(1000);
        for i in 0..1000u32 {
            // 打散顺序，避免堆在「已降序」输入上的最好情况掩盖问题
            scores.push(((i.wrapping_mul(2654435761) % 10000) as f32) / 10.0 - 500.0);
        }

        let start = Instant::now();
        let got = topk(&scores, 10);
        let elapsed = start.elapsed();

        assert_eq!(got.len(), 10);
        assert!(
            elapsed.as_secs_f64() < 1.0,
            "topk(1000, 10) 耗时 {elapsed:?}，超出合理范围"
        );

        // 正确性顺带验一遍
        let max_score = scores.iter().copied().fold(f32::NEG_INFINITY, f32::max);
        assert_eq!(got[0].1, max_score, "第一名必须等于全局最大值");
        for w in got.windows(2) {
            assert!(w[0].1 >= w[1].1);
        }
    }

    #[test]
    fn topk_large_k_scales_linearly() {
        // k = n/2：堆容量很大，仍然必须能跑完（这条主要防 O(n²) 的实现）。
        let mut scores = Vec::with_capacity(2000);
        for i in 0..2000u32 {
            scores.push((i as f32) * 0.5);
        }
        let start = Instant::now();
        let got = topk(&scores, 1000);
        let elapsed = start.elapsed();
        assert_eq!(got.len(), 1000);
        assert!(elapsed.as_secs_f64() < 1.0, "耗时 {elapsed:?} 异常");
        // 最大的 1000 个就是 [1000, 1999]
        assert_eq!(got[0].0, 1999);
        assert_eq!(got[999].0, 1000);
    }

    // -----------------------------------------------------------------
    // 7. batch_cosine 与 cosine 一致
    // -----------------------------------------------------------------

    #[test]
    fn batch_matches_single_cosine() {
        let query = [0.6f32, 0.8];
        let matrix = [
            1.0f32, 0.0, // 与 query 夹角 acos(0.6)
            0.0, 1.0, // acos(0.8)
            -1.0, 0.0, // -0.6
            0.6, 0.8, // 完全同向 = 1.0
            0.0, 0.0, // 零向量 = 0.0
        ];
        let n = 5;
        let dim = 2;
        let got = batch_cosine(&query, &matrix, n, dim);
        assert_eq!(got.len(), n);

        for r in 0..n {
            let want = cosine(&query, &matrix[r * dim..r * dim + dim]);
            assert_eq!(
                got[r].to_bits(),
                want.to_bits(),
                "第 {r} 行：batch={} 与 cosine={} 不一致",
                got[r],
                want
            );
        }

        // 具体值再核一遍（防止两边错得一样）
        assert_approx!(got[3], 1.0, 1e-6);
        assert_approx!(got[0], 0.6, 1e-6);
        assert_approx!(got[1], 0.8, 1e-6);
        assert_eq!(got[4], 0.0);
    }

    #[test]
    fn batch_consistency_over_random_data() {
        // 100 行 × 32 维，逐行与单条 cosine 对比，用 to_bits 判等（要求逐位一致）
        let mut x: u32 = 0xDEAD_BEEF;
        let mut next = || {
            x ^= x << 13;
            x ^= x >> 17;
            x ^= x << 5;
            (x as f32 / u32::MAX as f32) * 2.0 - 1.0
        };

        let dim = 32;
        let n = 100;
        let query: Vec<f32> = (0..dim).map(|_| next()).collect();
        let mut matrix = Vec::with_capacity(n * dim);
        for _ in 0..n {
            for _ in 0..dim {
                matrix.push(next());
            }
        }

        let got = batch_cosine(&query, &matrix, n, dim);
        assert_eq!(got.len(), n);
        for r in 0..n {
            let want = cosine(&query, &matrix[r * dim..r * dim + dim]);
            assert_eq!(
                got[r].to_bits(),
                want.to_bits(),
                "第 {r} 行逐位不一致：{} vs {}",
                got[r],
                want
            );
        }
    }

    #[test]
    fn batch_edge_cases() {
        let q = [1.0f32, 2.0];
        // n == 0
        assert!(batch_cosine(&q, &[1.0, 2.0], 0, 2).is_empty());
        // dim == 0：每行都是空向量，按定义全 0
        let zeros = batch_cosine(&q, &[1.0, 2.0], 3, 0);
        assert_eq!(zeros, vec![0.0, 0.0, 0.0]);
        // query 为零向量：整批 0
        let z = batch_cosine(&[0.0, 0.0], &[1.0, 2.0, 3.0, 4.0], 2, 2);
        assert_eq!(z, vec![0.0, 0.0]);
        // 矩阵行数不足：按实际可切出的行数截断，不 panic
        let short = batch_cosine(&q, &[1.0, 2.0, 3.0, 4.0], 10, 2);
        assert_eq!(short.len(), 2);
    }

    // -----------------------------------------------------------------
    // 杂项：后端自报、dot 与 cosine 的关系
    // -----------------------------------------------------------------

    #[test]
    fn backend_name_is_known() {
        let b = backend();
        assert!(
            b == "rust" || b == "c",
            "未知后端标识: {b}（只可能是 rust / c）"
        );
        #[cfg(feature = "c-native")]
        assert_eq!(b, "c");
        #[cfg(not(feature = "c-native"))]
        assert_eq!(b, "rust");
    }

    #[test]
    fn dot_equals_cosine_for_unit_vectors() {
        // 归一化后，余弦在数学上等于点积 —— 这是「检索时用点积省两趟平方和」的依据
        let mut a = [0.3f32, -0.7, 1.1, 0.0, 2.5];
        let mut b = [-1.2f32, 0.4, 0.9, 3.3, -0.1];
        normalize(&mut a);
        normalize(&mut b);
        let c = cosine(&a, &b);
        let d = dot(&a, &b);
        assert_approx!(c, d, 1e-6);
    }
}

// ---------------------------------------------------------------------------
// 交叉验证：C 后端 vs Rust 参考实现
// ---------------------------------------------------------------------------
//
// 这是整个 crate 最重要的一组测试。`c-native` 的全部价值在于「更快的同一些
// 计算」，一旦两个后端给出不同的数，换后端就会让召回结果变化 —— 那比慢更糟。
//
// 判等一律用 `to_bits()` 而不是 `==` 或容差：
//   - `==` 放过 -0.0/+0.0 与 NaN 的差异；
//   - 容差会掩盖「末位系统性偏移」这类真问题。
// 要的是逐位相同，就按逐位相同来断言。
#[cfg(all(test, feature = "c-native"))]
mod cross_check {
    use super::rust_impl;
    use crate::ffi;

    /// 确定性伪随机源（xorshift32），不引入任何外部 crate。
    struct Rng(u32);

    impl Rng {
        fn new(seed: u32) -> Self {
            Self(seed)
        }

        fn next_f32(&mut self) -> f32 {
            self.0 ^= self.0 << 13;
            self.0 ^= self.0 >> 17;
            self.0 ^= self.0 << 5;
            // 映射到 [-1, 1)
            (self.0 as f32 / u32::MAX as f32) * 2.0 - 1.0
        }

        fn vec(&mut self, len: usize) -> Vec<f32> {
            (0..len).map(|_| self.next_f32()).collect()
        }
    }

    #[test]
    fn cosine_matches_bitwise() {
        let mut rng = Rng::new(0x5EED_1234);
        // 覆盖多种维度：1 / 2 / 3 / 7 / 8 / 16 / 31 / 32 / 64 / 127 / 128 / 256 / 768
        // （768 是常见 embedding 维度；16/32 是 SIMD 宽度附近，最容易暴露
        //   自动向量化引入的累加顺序差异）
        for &dim in &[1usize, 2, 3, 7, 8, 16, 31, 32, 64, 127, 128, 256, 768] {
            for _ in 0..20 {
                let a = rng.vec(dim);
                let b = rng.vec(dim);
                let c = ffi::cosine(&a, &b);
                let r = rust_impl::cosine(&a, &b);
                assert_eq!(
                    c.to_bits(),
                    r.to_bits(),
                    "dim={dim} 余弦不一致：C={c:?} Rust={r:?}"
                );
            }
        }
    }

    #[test]
    fn cosine_matches_on_edge_values() {
        // 零向量、单元素、极大/极小值、NaN、Inf、-0.0 —— 这些是数值边界，
        // 两个实现必须给出同样的结论（尤其是「零范数返回 0 而不是 NaN」）。
        let cases: &[(&[f32], &[f32])] = &[
            (&[0.0, 0.0, 0.0], &[1.0, 2.0, 3.0]),
            (&[1.0, 2.0, 3.0], &[0.0, 0.0, 0.0]),
            (&[0.0], &[0.0]),
            (&[1.0], &[-1.0]),
            (&[3.0, 4.0], &[-3.0, -4.0]),
            (&[1e30, 1e30], &[1e30, 1e30]),
            (&[1e-30, 1e-30], &[1e-30, 1e-30]),
            (&[f32::INFINITY, 1.0], &[1.0, 1.0]),
            (&[f32::NAN, 1.0], &[1.0, 1.0]),
            (&[-0.0, -0.0], &[0.0, 0.0]),
            (&[], &[]),
        ];
        for (i, (a, b)) in cases.iter().enumerate() {
            let c = ffi::cosine(a, b);
            let r = rust_impl::cosine(a, b);
            assert_eq!(c.to_bits(), r.to_bits(), "边界用例 {i} 不一致：C={c:?} Rust={r:?}");
        }
    }

    #[test]
    fn dot_matches_bitwise() {
        let mut rng = Rng::new(0xD07_0001);
        for &dim in &[1usize, 7, 16, 32, 64, 256] {
            let a = rng.vec(dim);
            let b = rng.vec(dim);
            // 参考点积：与 ffi::dot 的累加顺序相同
            let mut expect: f32 = 0.0;
            for i in 0..dim {
                expect += a[i] * b[i];
            }
            let c = ffi::dot(&a, &b);
            assert_eq!(c.to_bits(), expect.to_bits(), "dim={dim} 点积不一致");
        }
    }

    #[test]
    fn normalize_matches_bitwise() {
        let mut rng = Rng::new(0x0FA5_0001);
        for &dim in &[1usize, 2, 3, 8, 16, 32, 128, 768] {
            for _ in 0..10 {
                let original = rng.vec(dim);
                let mut a = original.clone();
                let mut b = original.clone();
                ffi::normalize(&mut a);
                rust_impl::normalize(&mut b);
                for i in 0..dim {
                    assert_eq!(
                        a[i].to_bits(),
                        b[i].to_bits(),
                        "dim={dim} 第 {i} 项归一化不一致：C={} Rust={}",
                        a[i],
                        b[i]
                    );
                }
            }
        }
    }

    #[test]
    fn normalize_matches_on_zero_and_special() {
        // 零向量：两边都必须原样保留
        let mut a = vec![0.0f32; 5];
        let mut b = vec![0.0f32; 5];
        ffi::normalize(&mut a);
        rust_impl::normalize(&mut b);
        assert_eq!(a, b);

        // 含 NaN：两边都必须原样保留（不把整条刷成 NaN）
        let mut a = vec![1.0f32, f32::NAN, 2.0];
        let mut b = vec![1.0f32, f32::NAN, 2.0];
        ffi::normalize(&mut a);
        rust_impl::normalize(&mut b);
        for i in 0..3 {
            assert_eq!(a[i].to_bits(), b[i].to_bits(), "第 {i} 项不一致");
        }
    }

    #[test]
    fn batch_cosine_matches_bitwise() {
        let mut rng = Rng::new(0xBA7C_0001);
        let cases = [(10usize, 4usize), (50, 8), (100, 32), (200, 128), (13, 768)];
        for &(n, dim) in &cases {
            let query = rng.vec(dim);
            let mut matrix = Vec::with_capacity(n * dim);
            for _ in 0..n {
                for _ in 0..dim {
                    matrix.push(rng.next_f32());
                }
            }
            // 掺几行零向量与常量行，覆盖退化分支
            for d in 0..dim {
                matrix[d] = 0.0;
            }

            let c = ffi::batch_cosine(&query, &matrix, n, dim);
            let r = rust_impl::batch_cosine(&query, &matrix, n, dim);
            assert_eq!(c.len(), r.len(), "n={n} dim={dim} 长度不一致");
            for i in 0..c.len() {
                assert_eq!(
                    c[i].to_bits(),
                    r[i].to_bits(),
                    "n={n} dim={dim} 第 {i} 行不一致：C={} Rust={}",
                    c[i],
                    r[i]
                );
            }
        }
    }

    #[test]
    fn batch_cosine_matches_when_query_shorter_than_dim() {
        // query 比 dim 短：ffi 层会回退到 rust_impl，这里验证回退路径的结果
        // 与直接用 rust_impl 一致（即「回退」这个决定本身没有引入偏差）。
        let query = [0.6f32, 0.8];
        let matrix = [1.0f32, 0.0, 0.0, 1.0, 0.5, 0.5];
        let c = ffi::batch_cosine(&query, &matrix, 3, 2);
        let r = rust_impl::batch_cosine(&query, &matrix, 3, 2);
        assert_eq!(c, r);
    }

    #[test]
    fn topk_matches_bitwise() {
        let mut rng = Rng::new(0x709C_0001);

        // 三个场景：随机浮点、大量同分、含特殊值
        let mut random = Vec::new();
        for _ in 0..300 {
            random.push(rng.next_f32());
        }

        // 只有 5 个不同取值 —— 制造大量同分，专门压 tie-break 逻辑
        let ties: Vec<f32> = (0..300)
            .map(|i| {
                let bucket = ((i * 7919) % 5) as f32;
                bucket * 0.25
            })
            .collect();

        let specials = vec![
            0.0f32,
            -0.0,
            1.0,
            -1.0,
            f32::INFINITY,
            f32::NEG_INFINITY,
            f32::NAN,
            -f32::NAN,
            2.5,
            -2.5,
            f32::MIN_POSITIVE,
            -f32::MIN_POSITIVE,
        ];

        for (label, scores) in [
            ("random", &random),
            ("ties", &ties),
            ("specials", &specials),
        ] {
            for &k in &[1usize, 2, 5, 10, 100, 299, 300, 1000] {
                let c = ffi::topk(scores, k);
                let r = rust_impl::topk(scores, k);
                assert_eq!(c.len(), r.len(), "{label} k={k} 长度不一致");
                for (i, (a, b)) in c.iter().zip(r.iter()).enumerate() {
                    assert_eq!(a.0, b.0, "{label} k={k} 第 {i} 项下标不一致");
                    assert_eq!(
                        a.1.to_bits(),
                        b.1.to_bits(),
                        "{label} k={k} 第 {i} 项分数不一致"
                    );
                }
            }
        }
    }

    #[test]
    fn topk_large_k_uses_heap_alloc_and_matches() {
        // cap > 256 时 C 侧走 malloc 分支，专门验证那条路径。
        let mut rng = Rng::new(0xB166_0001);
        let scores = rng.vec(9000);
        for &k in &[256usize, 257, 1024, 5000, 9000] {
            let c = ffi::topk(&scores, k);
            let r = rust_impl::topk(&scores, k);
            assert_eq!(c.len(), r.len(), "k={k} 长度不一致");
            for (i, (a, b)) in c.iter().zip(r.iter()).enumerate() {
                assert_eq!(a.0, b.0, "k={k} 第 {i} 项下标不一致");
                assert_eq!(a.1.to_bits(), b.1.to_bits(), "k={k} 第 {i} 项分数不一致");
            }
        }
    }
}
