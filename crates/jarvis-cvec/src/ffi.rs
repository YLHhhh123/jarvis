//! C 后端 FFI 绑定 —— 仅在 `feature = "c-native"` 时编译。
//!
//! 这个模块是整个 crate 里**唯一**允许出现 `unsafe` 的地方，所以它在自己身上
//! 打 `#![allow(unsafe_code)]`，把危险代码圈在一个文件里。crate 根不写
//! `#![forbid(unsafe_code)]`（那样 FFI 根本编不过），而是改成
//! `#![deny(unsafe_op_in_unsafe_fn)]`：unsafe fn 里的操作也必须显式写 unsafe 块，
//! 不允许「整个函数体默认不安全」的糊涂写法。
//!
//! ## 安全边界的约定
//!
//! 每个包装函数都只暴露安全签名，且在调用 C 之前自己做完所有边界检查：
//!
//! - 长度一律取 `min`，C 侧永远不会读到切片之外；
//! - 空切片直接短路返回，不会把悬垂的 `as_ptr()` 交给 C；
//! - 输出缓冲用 `Vec` 预分配成 C 会写入的**精确长度**，不存在「C 写多了」；
//! - C 侧不保留任何指针（没有回调、没有缓存），返回后 Rust 立刻回收缓冲。
//!
//! 换句话说：C 函数被当作「只读写本次传入缓冲区的纯函数」来使用，
//! 这几条前提一旦被破坏（比如改了 vec.c 让它存指针），这里的 unsafe 就不再成立。
#![allow(unsafe_code)]

// C 侧由 build.rs 的 cc::Build 编成静态库 jarvis_cvec_native。
// kind = "static" 是刻意的：静态链接避免部署时还要带上一个 .dll。
#[link(name = "jarvis_cvec_native", kind = "static")]
extern "C" {
    /// 点积：`sum(a[i] * b[i])`。
    fn JARVIS_dot(a: *const f32, b: *const f32, len: usize) -> f32;

    /// 余弦相似度，零范数返回 0。
    fn JARVIS_cosine(a: *const f32, b: *const f32, len: usize) -> f32;

    /// 批量余弦，结果写入调用方提供的 `out`。
    fn JARVIS_batch_cosine(
        query: *const f32,
        matrix: *const f32,
        n: usize,
        dim: usize,
        out: *mut f32,
    );

    /// 原地 L2 归一化，零范数时原样保留。
    fn JARVIS_normalize(v: *mut f32, len: usize);

    /// top-k，按下标/分数两个数组输出。
    fn JARVIS_topk(
        scores: *const f32,
        n: usize,
        k: usize,
        out_idx: *mut usize,
        out_score: *mut f32,
    );
}

// ---------------------------------------------------------------------------
// 安全包装
// ---------------------------------------------------------------------------

/// 点积（C 后端）。
///
/// 长度取较短一方；任一切片为空时返回 0，不进入 FFI。
pub(crate) fn dot(a: &[f32], b: &[f32]) -> f32 {
    let len = a.len().min(b.len());
    if len == 0 {
        return 0.0;
    }
    // SAFETY: 两个指针都来自长度 >= len 的有效切片，C 侧只按 len 顺序读取。
    unsafe { JARVIS_dot(a.as_ptr(), b.as_ptr(), len) }
}

/// 余弦相似度（C 后端）。
///
/// 长度取较短一方；任一切片为空时返回 0，不进入 FFI。
pub(crate) fn cosine(a: &[f32], b: &[f32]) -> f32 {
    let len = a.len().min(b.len());
    if len == 0 {
        return 0.0;
    }
    // SAFETY: 见 dot。C 侧对 NULL / len == 0 另有兜底，但这里已经提前排除。
    unsafe { JARVIS_cosine(a.as_ptr(), b.as_ptr(), len) }
}

/// 批量余弦（C 后端）。
///
/// ## 为什么 `query.len() < dim` 时走回退
///
/// C 的 `JARVIS_batch_cosine` 只有一个 `dim` 参数，它同时充当「行跨度」和
/// 「比较长度」：内层循环按 `dim` 读 query，也按 `dim` 读每一行。
/// 如果 Rust 侧的 query 比 dim 短，直接传进去 C 就会越界读 query。
///
/// 补零到 dim 也不行 —— 那样 row 在 `query.len()..dim` 的尾巴会参与 |row|²，
/// 而纯 Rust 版按 `min(query.len(), dim)` 截断，两边结果会对不上。
///
/// 所以这里不做任何自作聪明的填充，直接交给参考实现：
/// 「长度不等」本来就是 Rust 语义的一部分，交给按同样语义写的函数最稳。
pub(crate) fn batch_cosine(query: &[f32], matrix: &[f32], n: usize, dim: usize) -> Vec<f32> {
    // dim == 0 或 query 为空：每行余弦按定义都是 0，无需进 C。
    if n == 0 {
        return Vec::new();
    }
    if dim == 0 || query.is_empty() {
        return vec![0.0; n];
    }

    // 与参考实现保持同一套截断规则，两条路径的输出长度才一致。
    let rows = n.min(matrix.len() / dim);
    if rows == 0 {
        return Vec::new();
    }

    // 语义分歧点：query 长度不足 dim 时，C 与 Rust 的「比较长度」会不同。
    // 交回 rust_impl，保证公开 API 的行为与后端无关。
    if query.len() < dim {
        return super::rust_impl::batch_cosine(query, matrix, rows, dim);
    }

    // 输出缓冲按 C 实际会写入的行数分配，C 只会写 rows 个元素。
    let mut out = vec![0.0f32; rows];

    // SAFETY:
    //   - query 长度 >= dim（上面已排除 < dim 的情况），C 读取 query[0..dim] 合法；
    //   - matrix 至少有 rows * dim 个元素（rows 由 matrix.len() / dim 截断而来）；
    //   - out 长度为 rows，C 按下标 r in 0..rows 写入，不越界；
    //   - 三个缓冲区互不重叠（query/matrix 是共享借用，out 是本地 Vec）。
    unsafe {
        JARVIS_batch_cosine(
            query.as_ptr(),
            matrix.as_ptr(),
            rows,
            dim,
            out.as_mut_ptr(),
        );
    }
    out
}

/// 原地 L2 归一化（C 后端）。
///
/// 空切片直接返回，不把悬垂指针交给 C。
pub(crate) fn normalize(v: &mut [f32]) {
    if v.is_empty() {
        return;
    }
    // SAFETY: v.as_mut_ptr() 指向 len 个可写 f32，C 侧只按 len 原地读改写。
    // 独占借用保证没有其他引用同时指向这块内存。
    unsafe { JARVIS_normalize(v.as_mut_ptr(), v.len()) }
}

/// top-k（C 后端）。
///
/// C 侧把结果写进两个平行数组，这里再 zip 成 `Vec<(下标, 分数)>`。
///
/// ## 输出长度
///
/// 恒为 `min(k, n)`：C 实现在堆满后只替换不扩容，`filled` 恰好等于这个值。
/// 因此按该长度预分配缓冲是精确的，不会出现「部分未初始化」的读取。
pub(crate) fn topk(scores: &[f32], k: usize) -> Vec<(usize, f32)> {
    if k == 0 || scores.is_empty() {
        return Vec::new();
    }
    let cap = k.min(scores.len());

    // 预置 0 而不是留未初始化内存：Vec::with_capacity + set_len 会引入 UB 面，
    // 全部初始化成 0 后再交给 C 覆盖，代价是 cap 次写，可以忽略。
    let mut out_idx = vec![0usize; cap];
    let mut out_score = vec![0.0f32; cap];

    // SAFETY:
    //   - scores.as_ptr() 指向 n = scores.len() 个只读 f32；
    //   - out_idx 长度 cap，out_score 长度 cap，C 最多写 cap 个元素；
    //   - 三个缓冲区互不重叠。
    //   C 侧在 cap > 256（栈阈值）且 malloc 失败时会不写任何结果，此情形下返回
    //   的是预置的 0 —— 属于极端 OOM 下的降级，不是正常路径。
    unsafe {
        JARVIS_topk(
            scores.as_ptr(),
            scores.len(),
            k,
            out_idx.as_mut_ptr(),
            out_score.as_mut_ptr(),
        );
    }

    out_idx.into_iter().zip(out_score).collect()
}
