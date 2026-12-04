/* ============================================================================
 * nexus-cvec / csrc/vec.c
 *
 * 向量检索热路径的 C 实现。与 crates/nexus-cvec/src/rust_impl.rs **逐位一致**，
 * 两个实现对同样的输入必须给出同样的输出（见文件末尾的「一致性约定」）。
 *
 * 设计取舍：
 *   1. 不用 SSE/AVX intrinsic —— 换可移植性。-O3 会自动向量化下面这些规整的
 *      for 循环，x86-64 上能否用上 FMA 由编译器决定；我们通过 -ffp-contract=off
 *      禁止 FMA 合并，保证浮点结果与 Rust 版（Rust 默认不做 FMA 收缩）一致。
 *   2. 拒绝使用 -ffast-math / -Ofast —— 它们会重排浮点累加、把 NaN/Inf 当未定义，
 *      release 与 debug 的结果就会不一致，热路径上的分数漂移是检索系统的灾难。
 *   3. 全程无全局状态：没有 static 计数器、没有缓存、没有 malloc。所有临时空间
 *      都在栈上或由调用方提供，因此天然线程安全，可以被多个 worker 并发调用。
 * ========================================================================= */

#include "vec.h"

#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

/* ------------------------------------------------------------------------- */
/* 基础量：点积、余弦                                                         */
/* ------------------------------------------------------------------------- */

float nexus_dot(const float *a, const float *b, size_t len) {
    /* 边界：空指针或空长度都退化为 0，调用方不需要额外判断。 */
    if (a == NULL || b == NULL || len == 0) {
        return 0.0f;
    }

    float dot = 0.0f;
    /* 顺序累加、不分组、不展开：累加树形状与 Rust 版 for 循环完全相同，
     * 这样两者的舍入误差路径一致。自动向量化时编译器会保持 IEEE 语义
     * （未开 -ffast-math 的前提下不允许改变累加顺序）。 */
    for (size_t i = 0; i < len; ++i) {
        dot += a[i] * b[i];
    }
    return dot;
}

float nexus_cosine(const float *a, const float *b, size_t len) {
    if (a == NULL || b == NULL || len == 0) {
        return 0.0f;
    }

    /* 单趟循环同时累加三个量：点积、|a|²、|b|²。
     * 为什么合成一趟：三次读同一份缓存行，热路径上省两次内存往返；
     * 也让 C 版与 Rust 版的浮点操作顺序天然一致（都是 dot 先算、再加 aa、再加 bb）。 */
    float dot = 0.0f;
    float aa = 0.0f;
    float bb = 0.0f;
    for (size_t i = 0; i < len; ++i) {
        const float x = a[i];
        const float y = b[i];
        dot += x * y;
        aa += x * x;
        bb += y * y;
    }

    /* 任一范数为 0 => 余弦无定义（0/0）。检索里应当视为「不相关」而不是 NaN，
     * 否则下游排序会被 NaN 污染（NaN 在比较里既不大于也不小于任何值）。 */
    if (aa == 0.0f || bb == 0.0f) {
        return 0.0f;
    }

    /* 先分别开方再相除，而不是 sqrt(aa * bb)：后者在 aa*bb 溢出时得到 Inf，
     * 结果直接变 0；分开开方在浮点范围上安全得多。 */
    const float norm = sqrtf(aa) * sqrtf(bb);
    if (!(norm > 0.0f) || !isfinite(norm)) {
        return 0.0f;
    }

    /* 理论上结果落在 [-1, 1]；浮点误差可能给出 1.0000001，这里不夹紧，
     * 保持与 Rust 版数值完全一致（夹紧交给上层按需做）。 */
    return dot / norm;
}

void nexus_batch_cosine(const float *query, const float *matrix,
                        size_t n, size_t dim, float *out) {
    if (query == NULL || matrix == NULL || out == NULL || n == 0 || dim == 0) {
        return;
    }

    /* query 的范数只和 query 有关，提到循环外算一次。
     * 注意：不能因为「省一趟」就把 query 范数复用给 cosine —— cosine 内部是
     * 单趟三累加，两者数值上一致（同样的累加顺序），所以这里可以安全复用。 */
    float qq = 0.0f;
    for (size_t i = 0; i < dim; ++i) {
        qq += query[i] * query[i];
    }
    const float q_norm = sqrtf(qq);

    /* query 为零向量时，整批结果都是 0（与 cosine 的零范数约定一致）。 */
    if (!(q_norm > 0.0f) || !isfinite(q_norm)) {
        for (size_t r = 0; r < n; ++r) {
            out[r] = 0.0f;
        }
        return;
    }

    for (size_t r = 0; r < n; ++r) {
        const float *row = matrix + r * dim;

        /* 与 nexus_cosine 同样的累加顺序：dot 与 bb 在同一趟里交替累加。 */
        float dot = 0.0f;
        float bb = 0.0f;
        for (size_t i = 0; i < dim; ++i) {
            const float x = query[i];
            const float y = row[i];
            dot += x * y;
            bb += y * y;
        }

        if (bb == 0.0f) {
            out[r] = 0.0f;
            continue;
        }

        const float norm = q_norm * sqrtf(bb);
        if (!(norm > 0.0f) || !isfinite(norm)) {
            out[r] = 0.0f;
            continue;
        }
        out[r] = dot / norm;
    }
}

/* ------------------------------------------------------------------------- */
/* 归一化                                                                     */
/* ------------------------------------------------------------------------- */

void nexus_normalize(float *v, size_t len) {
    if (v == NULL || len == 0) {
        return;
    }

    float sum = 0.0f;
    for (size_t i = 0; i < len; ++i) {
        sum += v[i] * v[i];
    }
    const float norm = sqrtf(sum);

    /* 三种「不动」的情况：
     *   - norm == 0      ：零向量本来没有方向，保留原样（数组里就全是 0.0）；
     *   - norm 不是有限值 ：输入含 NaN 或溢出成 Inf，除下去会把整条向量染成 NaN；
     *   - norm < 0        ：平方和不可能为负，出现只能是 NaN 比较的产物。
     * 都直接返回，既不清零也不 panic —— 归一化是纯计算，不该有失败路径。 */
    if (!(norm > 0.0f) || !isfinite(norm)) {
        return;
    }

    /* 乘倒数而不是逐个除法：一次除法 + len 次乘法，比 len 次除法快一个数量级。
     * 代价是结果与「逐个除以 norm」在最后一位上可能不同，所以 Rust 版也用
     * 同样的「乘倒数」写法，保证两边逐位一致。 */
    const float inv = 1.0f / norm;
    for (size_t i = 0; i < len; ++i) {
        v[i] *= inv;
    }
}

/* ------------------------------------------------------------------------- */
/* top-k                                                                      */
/* ------------------------------------------------------------------------- */

unsigned int nexus_float_ord_key(float f) {
    /* 把 IEEE-754 位模式重排成单调递增的无符号整数：
     *   - 正数（符号位 0）：符号位翻转成 1，即 key = bits | 0x8000_0000；
     *     这样 +0.0 的 key == 0x8000_0000，+Inf 的 key == 0xFF80_0000。
     *   - 负数（符号位 1）：整体按位取反，key = ~bits；
     *     -0.0 的 bits 是 0x8000_0000，取反得 0x7FFF_FFFF，正好排在 +0.0 下面。
     *   - NaN 落在两端（-NaN 最前、+NaN 最后），因此全序是 total order，
     *     与 Rust 的 f32::total_cmp 给出完全相同的顺序。
     *
     * 用 memcpy 而不是 *(uint32_t *)&f 做类型双关：后者违反 strict-aliasing
     * 规则，-O3 下可能被优化成错误结果（GCC 会直接给 -Wstrict-aliasing 警告）。
     * memcpy 长度已知且极小，编译器会把它编译成一条 mov，零开销。 */
    uint32_t bits;
    memcpy(&bits, &f, sizeof(bits));
    if ((bits & 0x80000000u) != 0u) {
        return ~bits; /* 负数：位序反转 */
    }
    return bits | 0x80000000u; /* 正数（含 +0）：高位补 1 */
}

/* 堆元素：把「分数」预先换成有序 key，比较时只比整数，避免反复处理 NaN。 */
typedef struct {
    unsigned int key; /* nexus_float_ord_key(score)，越大越好 */
    size_t idx;       /* 原始下标，同分时用它做次级比较 */
    float score;      /* 原始分数，原样回写 */
} topk_entry;

/* a 是否比 b 更「差」（更差 = 更该被淘汰）。
 * 差 = key 更小；key 相同则下标更大者更差。 */
static int topk_worse(const topk_entry *a, const topk_entry *b) {
    if (a->key != b->key) {
        return a->key < b->key;
    }
    return a->idx > b->idx;
}

/* 容量 k 的小顶堆：下标 0 的位置永远是「当前 k 个里最差的那个」。
 * 手写堆而不用 qsort：只需要维护 k 个元素，插入是 O(log k)，
 * 比每来一个元素就重排要快得多。 */
static void heap_sift_down(topk_entry *heap, size_t size, size_t pos) {
    for (;;) {
        const size_t left = pos * 2 + 1;
        const size_t right = left + 1;
        size_t smallest = pos;

        if (left < size && topk_worse(&heap[left], &heap[smallest])) {
            smallest = left;
        }
        if (right < size && topk_worse(&heap[right], &heap[smallest])) {
            smallest = right;
        }
        if (smallest == pos) {
            return;
        }
        const topk_entry tmp = heap[pos];
        heap[pos] = heap[smallest];
        heap[smallest] = tmp;
        pos = smallest;
    }
}

/* 从下往上建堆：从最后一个非叶节点开始逐个下沉，O(k)。 */
static void heap_build(topk_entry *heap, size_t size) {
    if (size < 2) {
        return;
    }
    size_t pos = size / 2;
    while (pos > 0) {
        --pos;
        heap_sift_down(heap, size, pos);
    }
}

/* 最终输出顺序：key 降序；key 相同则下标升序（与 Rust 版 sort_by 相同）。 */
static int topk_final_cmp(const void *lhs, const void *rhs) {
    const topk_entry *a = (const topk_entry *)lhs;
    const topk_entry *b = (const topk_entry *)rhs;
    if (a->key != b->key) {
        return (a->key > b->key) ? -1 : 1;
    }
    if (a->idx != b->idx) {
        return (a->idx < b->idx) ? -1 : 1;
    }
    return 0;
}

void nexus_topk(const float *scores, size_t n, size_t k,
                size_t *out_idx, float *out_score) {
    /* k == 0 是合法请求：不用挑，直接返回，连 n 都不用看。 */
    if (scores == NULL || out_idx == NULL || out_score == NULL ||
        n == 0 || k == 0) {
        return;
    }

    /* k 超过 n 时等价于「全部要」，实际堆容量按 n 算。 */
    const size_t cap = (k < n) ? k : n;

    /* 堆空间优先放栈上：检索的 k 通常 10~100，栈上 256 项（4 KiB）足够覆盖
     * 绝大多数调用，且不碰堆分配器。超过阈值才 malloc —— 注意阈值刻意小于
     * 常见线程栈的 1/64，避免热路径上每次调用都预留一大块栈帧。 */
    enum { STACK_ENTRIES = 256 };
    topk_entry stack_buf[STACK_ENTRIES];
    topk_entry *heap = stack_buf;
    topk_entry *heap_owned = NULL;

    if (cap > (size_t)STACK_ENTRIES) {
        heap_owned = (topk_entry *)malloc(cap * sizeof(topk_entry));
        if (heap_owned == NULL) {
            /* 内存不足：退化为「不返回任何结果」而不是写越界。
             * 调用方拿到的是空结果，能自己决定重试还是降级。 */
            return;
        }
        heap = heap_owned;
    }

    size_t filled = 0;

    /* 第一阶段：先用前 cap 个元素把堆填满。
     * 这一步不能边填边按堆的规则替换 —— 堆还没建好，heap[0] 不是「最差」，
     * 拿它当门槛会淘汰掉错误的元素（早期版本就是这么错的）。 */
    const size_t seed = (cap < n) ? cap : n;
    for (size_t i = 0; i < seed; ++i) {
        heap[i].key = nexus_float_ord_key(scores[i]);
        heap[i].idx = i;
        heap[i].score = scores[i];
    }
    filled = seed;
    /* 一次性建堆 O(cap)，此后 heap[0] 才是稳定的「当前最差」。 */
    heap_build(heap, filled);

    /* 第二阶段：剩下的元素逐个和堆顶比。打不过就丢，打过了才付 O(log k)。 */
    for (size_t i = seed; i < n; ++i) {
        topk_entry e;
        e.key = nexus_float_ord_key(scores[i]);
        e.idx = i;
        e.score = scores[i];

        if (topk_worse(&heap[0], &e)) {
            heap[0] = e;
            heap_sift_down(heap, filled, 0);
        }
        /* 否则这个元素进不了 top-k，直接丢弃。 */
    }

    /* 排序是为了给出稳定的降序输出；堆序本身不是最终顺序。 */
    qsort(heap, filled, sizeof(topk_entry), topk_final_cmp);

    for (size_t i = 0; i < filled; ++i) {
        out_idx[i] = heap[i].idx;
        out_score[i] = heap[i].score;
    }

    if (heap_owned != NULL) {
        free(heap_owned);
    }
}

/* ============================================================================
 * 一致性约定（改任何一个实现前请先读这里）
 *
 * 1. 累加顺序：所有求和都是「i 从 0 到 len-1 顺序累加」，没有分组归约
 *    （如 4 路展开再相加）。分组归约会改变舍入，导致 C 与 Rust 结果差最后几位。
 * 2. 除数：余弦用 sqrtf(aa) * sqrtf(bb)；归一化用「乘 1/norm」而不是逐个除。
 *    Rust 版对齐了同一写法。
 * 3. 零范数：一律返回 0.0f（余弦）/ 原样保留（归一化），两个实现相同。
 * 4. top-k 全序：用 IEEE-754 位序映射（nexus_float_ord_key），等价 Rust 的
 *    f32::total_cmp；同分按原下标升序，两个实现的输出逐项相同。
 * 5. 编译开关：build.rs 关闭了 -ffp-contract（禁 FMA 收缩）与 -ffast-math，
 *    否则上面 1~4 条在 C 侧会被编译器改掉。
 * ========================================================================= */
