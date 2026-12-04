/* ============================================================================
 * nexus-cvec / csrc/vec.h
 *
 * 向量检索热路径的 C 接口。所有函数都是无状态、纯计算、线程安全的：
 * 只读写调用方传入的缓冲区，不持有任何全局变量，也没有 static 可变状态。
 *
 * 约定：
 *   - 所有指针都由调用方保证非空、按 4 字节对齐、长度足够；C 侧仍做 NULL 与
 *     长度边界检查，越界一律退化为「空操作 / 返回 0」而不是崩溃。
 *   - 不做任何平台特定指令（无 SSE/AVX intrinsic），保证任意编译器可编译。
 *     真正的向量化交给 -O3 的自动向量化。
 *   - 浮点累加顺序固定为「按下标从 0 到 len 顺序累加」，不做重排、不做 FMA
 *     合并，因此与 Rust 版的累加顺序逐位相同（详见 build.rs 的 -ffp-contract）。
 * ========================================================================= */
#ifndef NEXUS_CVEC_VEC_H
#define NEXUS_CVEC_VEC_H

#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

/**
 * 点积：sum(a[i] * b[i])。
 *
 * 为什么单独暴露：向量一旦经 nexus_normalize 归一化，余弦相似度在数学上就等于
 * 点积；检索系统通常只在入库时归一化一次，查询时就只需要点积。这条路径比
 * nexus_cosine 少两趟平方和，是热路径里最常用的。
 *
 * @param a   向量 a
 * @param b   向量 b
 * @param len 比较长度（调用方保证 <= min(a_len, b_len)）
 * @return 点积；len == 0 或指针为空时返回 0.0f
 */
float nexus_dot(const float *a, const float *b, size_t len);

/**
 * 余弦相似度：dot(a,b) / (|a| * |b|)。
 *
 * 与 Rust 版 rust_impl::cosine 完全同构：同一个循环里同时累加 dot / |a|² / |b|²，
 * 任一范数为 0（零向量）时返回 0.0f，而不是 NaN。
 *
 * @param a   向量 a
 * @param b   向量 b
 * @param len 比较长度（调用方保证 <= min(a_len, b_len)）
 * @return [-1, 1] 内的相似度；len == 0 / 指针为空 / 任一范数为 0 时返回 0.0f
 */
float nexus_cosine(const float *a, const float *b, size_t len);

/**
 * 批量余弦：一次性算 query 与 matrix 中 n 个行向量的相似度。
 *
 * matrix 为行主序（row-major），第 r 行是 matrix + r*dim，长度 dim。
 * query 的范数在循环外只算一次（重复计算不改变数值，只是省一趟）。
 *
 * @param query  查询向量，长度 dim
 * @param matrix 行主序矩阵，n * dim 个 float
 * @param n      行数
 * @param dim    每行维度（同时是行跨度）
 * @param out    输出数组，长度 n，按行序写入
 */
void nexus_batch_cosine(const float *query, const float *matrix,
                        size_t n, size_t dim, float *out);

/**
 * L2 归一化（原地）：v[i] /= |v|。
 *
 * 范数为 0 时**原样保留**（不清零、不 panic、不产生 NaN）——零向量本来就没有
 * 方向，清零和保留在检索里等价，但保留能让调用方察觉上游数据异常。
 * 范数为 NaN/Inf（输入含 NaN 或溢出）时同样原样保留，避免把整条向量染成 NaN。
 *
 * @param v   待归一化向量
 * @param len 长度
 */
void nexus_normalize(float *v, size_t len);

/**
 * top-k：从 scores 中挑出最大的 k 个，按下标写入 out_idx、按分数写入 out_score。
 *
 * 算法：容量为 k 的**小顶堆**（堆顶是当前 k 个里最差的那个）。
 * 遍历一遍 scores，比堆顶好就替换堆顶，单次 O(log k)，总体 O(n log k)。
 * 相比「整体排序后取前 k」的 O(n log n)，k << n 时（检索场景 k 通常 10~100）
 * 省掉大量无用的排序工作。
 *
 * 排序口径（为与 Rust 版逐位一致而显式定义）：
 *   - 分数降序；
 *   - 同分时下标升序（保证结果确定，不依赖堆的内部顺序）。
 *   - 分数的全序用 IEEE-754 位序映射（等价 Rust f32::total_cmp）：
 *     -NaN < -Inf < ... < -0.0 < +0.0 < ... < +Inf < +NaN。
 *
 * @param scores    输入分数数组，长度 n
 * @param n         输入长度
 * @param k         需要的个数；k >= n 时输出全部 n 个
 * @param out_idx   输出下标数组，容量 >= min(k, n)
 * @param out_score 输出分数数组，容量 >= min(k, n)
 */
void nexus_topk(const float *scores, size_t n, size_t k,
                size_t *out_idx, float *out_score);

/**
 * 把一个 float 映射成单调递增的无符号整数序（与 Rust f32::total_cmp 等价）。
 *
 * 用途：top-k 需要给 float 一个**全序**（float 本身只有偏序，NaN 不可比），
 * 否则同分/NaN 场景下 C 与 Rust 的选取结果会不一致。
 * 映射只做位运算，不改动数值，也没有分支预测惩罚。
 */
unsigned int nexus_float_ord_key(float f);

#ifdef __cplusplus
} /* extern "C" */
#endif

#endif /* NEXUS_CVEC_VEC_H */
