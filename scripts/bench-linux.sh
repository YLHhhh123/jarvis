#!/usr/bin/env bash
# =============================================================================
# bench-linux.sh — Jarvis 的 Linux 性能基准
#
# 测什么：
#   1. 启动时间      ./jarvis --version        x5 取中位数
#   2. doctor 耗时    ./jarvis doctor           x5 取中位数
#   3. 向量运算       batch_cosine 1k×768 / 10k×768
#   4. 执行部吞吐     连发 10 个 echo 任务，测总耗时与每任务均摊
#
# 用法：
#   ./scripts/bench-linux.sh                 # 全跑
#   ./scripts/bench-linux.sh --quick         # 跳过向量（不编 bench crate）
#   ./scripts/bench-linux.sh --bin PATH      # 指定被测二进制
#   ./scripts/bench-linux.sh --repeat N      # 改启动/doctor 的采样次数（默认 5）
#
# 设计要点（为什么这么做）：
#
#   * 中位数而不是平均：单次冷启动受页缓存、CPU 调频、WSL 调度抖动影响，
#     偶尔会冒出 3~5 倍离群值。平均值被一个离群值拉偏，中位数更抗噪。
#
#   * 向量基准不写进项目源码，而是临时造一个 crate 用 path 依赖引 jarvis-cvec。
#     因为本脚本的约束是「不动 ~/jarvis 的 Rust 源码」。
#     用 path 依赖而不是复制一份实现 —— 测的必须是部署产物里那份真实的代码，
#     复制出去改两行就失去意义了。
#
#   * 吞吐一次起进程跑 10 个任务，而不是起 10 次进程：
#     前者测「调度 + 子进程 spawn」的开销；后者会把 10 次进程冷启动算进去，
#     那样测出来其实是启动时间，不是吞吐。
#
# 退出码：0 全部有数；1 有某项测不出来（会打印哪项）。
# =============================================================================
set -uo pipefail

# 清代理：基准里有本地 HTTP 交互（doctor 探活），NO_PROXY 的 `127.*` glob
# 写法 reqwest 不认（按 host 字面比较），会把 127.0.0.1 的请求塞进代理，
# 结果是测到的耗时里混进了代理超时。详见 verify-linux.sh 的同类注释。
unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy ALL_PROXY all_proxy
export NO_PROXY="localhost,127.0.0.1,::1"
export no_proxy="localhost,127.0.0.1,::1"

readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly ROOT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
readonly BIN_NAME="jarvis"
REPEAT=5
VEC_DIM=768

# PATH 里补 cargo/bin。用 ${HOME:-} 而不是 $HOME：
# 脚本要能在 `env -i` 这种连 HOME 都没有的干净环境里跑起来（CI/容器），
# 裸 $HOME 配 set -u 会直接 "HOME: unbound variable" 退出。
if [ -n "${HOME:-}" ] && [ -d "$HOME/.cargo/bin" ]; then
    export PATH="$HOME/.cargo/bin:$PATH"
fi

QUICK=0
BIN=""
# env -i 下没有 PATH，补齐最基本的几个目录，否则 numfmt/stat/file/awk 全找不到。
: "${PATH:=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin}"
export PATH
while [ $# -gt 0 ]; do
    case "$1" in
        --quick)  QUICK=1; shift ;;
        --bin)    BIN="${2:-}"; shift 2 ;;
        --repeat) REPEAT="${2:-5}"; shift 2 ;;
        -h|--help) sed -n '2,30p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "未知参数：$1" >&2; exit 2 ;;
    esac
done

# --- 找二进制 ---------------------------------------------------------------
if [ -z "$BIN" ]; then
    for cand in \
        "$ROOT_DIR/target/release/$BIN_NAME" \
        "$ROOT_DIR/target/x86_64-unknown-linux-musl/release/$BIN_NAME" \
        "$ROOT_DIR/target/x86_64-unknown-linux-gnu/release/$BIN_NAME" \
        "$ROOT_DIR/dist/jarvis-linux-musl-x86_64" \
        "$ROOT_DIR/dist/jarvis-linux-gnu-x86_64" \
        "$ROOT_DIR/target/debug/$BIN_NAME"
    do
        [ -x "$cand" ] && BIN="$cand" && break
    done
fi

if [ -z "$BIN" ] || [ ! -x "$BIN" ]; then
    echo "找不到可执行的 jarvis 产物。先跑 ./scripts/build-linux.sh --both" >&2
    exit 1
fi

# --- 工具函数 ---------------------------------------------------------------
now_ms() { date +%s%N | cut -b1-13; }

median() {
    [ "$#" -eq 0 ] && { echo 0; return; }
    printf '%s\n' "$@" | sort -n | awk '{a[NR]=$1} END{ print a[int((NR+1)/2)] }'
}

FAILED=0
declare -a FAIL_ITEMS=()
mark_fail() { FAILED=1; FAIL_ITEMS+=("$1"); }

echo "=== jarvis Linux 性能基准 ==="
echo "  二进制 : $BIN"
echo "  大小   : $(numfmt --to=iec --suffix=B "$(stat -c '%s' "$BIN")" 2>/dev/null || stat -c '%s B' "$BIN")"
echo "  类型   : $(file -b "$BIN" | cut -c1-70)"
echo "  内核   : $(uname -sr)"
echo "  CPU    : $(nproc) 核 / $(awk -F: '/model name/{print $2; exit}' /proc/cpuinfo | sed 's/^ *//')"
echo ""

# --- 1. 启动时间 ------------------------------------------------------------
# 用 --version：走完整 main 入口（clap 解析 + 日志初始化 + 配置加载），
# 又不碰数据库，是最干净的「进程起来要多久」指标。
startup_samples=()
for _ in $(seq 1 "$REPEAT"); do
    t0=$(now_ms); "$BIN" --version >/dev/null 2>&1; t1=$(now_ms)
    startup_samples+=($(( t1 - t0 )))
done
STARTUP_MS=$(median "${startup_samples[@]}")
STARTUP_ALL=$(IFS=,; echo "${startup_samples[*]}")

# --- 2. doctor --------------------------------------------------------------
# 每次全新临时目录：第二次跑若命中已建好的库会偏快，那样测的不是同一件事。
doctor_samples=()
for _ in $(seq 1 "$REPEAT"); do
    d=$(mktemp -d)
    t0=$(now_ms); "$BIN" doctor --data-dir "$d" >/dev/null 2>&1; t1=$(now_ms)
    doctor_samples+=($(( t1 - t0 )))
    rm -rf "$d"
done
DOCTOR_MS=$(median "${doctor_samples[@]}")
DOCTOR_ALL=$(IFS=,; echo "${doctor_samples[*]}")

# --- 3. 向量运算 ------------------------------------------------------------
VEC_1K="?"
VEC_10K="?"
VEC_BACKEND="?"

if [ "$QUICK" -eq 1 ]; then
    echo "  [跳过] --quick：不跑向量基准" >&2
else
    BENCH_DIR=$(mktemp -d)
    mkdir -p "$BENCH_DIR/src"

    # 最小 crate：只依赖项目里的 jarvis-cvec（path 引用，零拷贝、零改写）。
    cat > "$BENCH_DIR/Cargo.toml" <<TOML
[package]
name = "jarvis-cvec-bench"
version = "0.0.0"
edition = "2021"

[dependencies]
jarvis-cvec = { path = "$ROOT_DIR/crates/jarvis-cvec" }

[profile.release]
opt-level = 3
lto = "thin"
codegen-units = 1
TOML

    cat > "$BENCH_DIR/src/main.rs" <<'RUST'
//! 向量热路径基准。只调 jarvis-cvec 的公开 API，不复制实现。
//!
//! 为什么用 batch_cosine 而不是逐对 cosine：
//! 检索的真实调用形态是「一个 query 打一整个矩阵」，逐对调用会把
//! 函数调用与边界检查的开销放大，测出来的数字不代表实际路径。

use std::hint::black_box;
use std::time::Instant;

use jarvis_cvec::batch_cosine;

/// 确定性伪随机：不引入 rand 依赖，也让每次跑的数字可比。
fn fill(buf: &mut [f32], seed: u64) {
    let mut s = seed;
    for x in buf.iter_mut() {
        s = s.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
        // 取高 24 位映射到 [-1, 1)
        let v = ((s >> 40) as f32 / 8_388_608.0) - 1.0;
        *x = v;
    }
}

/// 跑 batch_cosine 取中位数（毫秒）。重复 5 次足以压掉首次分配的噪声。
fn bench(n: usize, dim: usize) -> f64 {
    let mut query = vec![0.0f32; dim];
    let mut matrix = vec![0.0f32; n * dim];
    fill(&mut query, 0x1234_5678);
    fill(&mut matrix, 0x9abc_def0);

    // 预热：让分配器把这块内存拿到手，避免把 mmap 的首次缺页算进测量。
    black_box(batch_cosine(&query, &matrix, n, dim));

    let mut samples = Vec::with_capacity(5);
    for _ in 0..5 {
        let t0 = Instant::now();
        let out = batch_cosine(black_box(&query), black_box(&matrix), n, dim);
        samples.push(t0.elapsed().as_secs_f64() * 1000.0);
        black_box(out);
    }
    samples.sort_by(|a, b| a.partial_cmp(b).unwrap());
    samples[samples.len() / 2]
}

fn main() {
    println!("[bench] backend={}", jarvis_cvec::backend());
    for n in [1_000usize, 10_000usize] {
        let ms = bench(n, 768);
        // 同时给均摊：单条向量的耗时更能反映「召回一条要多少时间」。
        println!(
            "[bench] n={} dim=768 total={:.3} ms per_vec={:.4} ms",
            n, ms, ms / n as f64
        );
    }
}
RUST

    VEC_LOG=$(mktemp)
    if cargo run --release --quiet --manifest-path "$BENCH_DIR/Cargo.toml" >"$VEC_LOG" 2>&1; then
        VEC_BACKEND=$(grep -oE '\[bench\] backend=[a-z]+' "$VEC_LOG" | head -1 | sed 's/.*backend=//')
        VEC_1K=$(grep -E '^\[bench\] n=1000 ' "$VEC_LOG" | grep -oE 'total=[0-9.]+' | cut -d= -f2)
        VEC_10K=$(grep -E '^\[bench\] n=10000 ' "$VEC_LOG" | grep -oE 'total=[0-9.]+' | cut -d= -f2)
        # 数字没抓到就明确标「未测得」，绝不留空让报告看起来像 0ms。
        [ -z "${VEC_1K:-}" ] && { VEC_1K="?"; mark_fail "向量运算 1k（无输出）"; }
        [ -z "${VEC_10K:-}" ] && { VEC_10K="?"; mark_fail "向量运算 10k（无输出）"; }
    else
        echo "  [警告] 向量基准编译/运行失败，该项记「未测得」" >&2
        tail -5 "$VEC_LOG" | sed 's/^/          /' >&2
        mark_fail "向量运算（bench crate 失败）"
    fi
    rm -f "$VEC_LOG"
    rm -rf "$BENCH_DIR"
fi

# --- 4. 执行部吞吐 ----------------------------------------------------------
# 这一项要量的是「调度 + 子进程 spawn」的真实吞吐，不是进程收尾的等待。
#
# 为什么不能直接量「进程退出总耗时」：
#   exec 读到 stdin EOF 后不是立刻退出，而是进 drain_until_quiet，
#   要连续 3 轮（每轮 100ms）收不到帧才走 —— 固定 300ms 空等。
#   把这 300ms 算进吞吐，10 个小任务会得出 ~325ms、32.5ms/任务 的假数字，
#   而真值其实是几十毫秒。这类「把静默期当性能」的测法必须拆开。
#
# 所以分两个数：
#   * 吞吐（首个→末个 done 帧之间）：任务本身花的时间 → 用于 ms/任务
#   * 进程总耗时：含启动与 drain 收尾 → 单独列出，不掺进吞吐
THROUGHPUT_MS="?"
PER_TASK_MS="?"
PROC_TOTAL_MS="?"
TASKS=10

TMPD=$(mktemp -d)
FRAMES=$(mktemp)
{
    printf '%s\n' '{"type":"hello","protocol_version":1,"brain_version":"bench","report_level":"summary"}'
    for i in $(seq 1 "$TASKS"); do
        printf '{"type":"task","task_id":"t%d","objective":"echo %d","annotation":"echo bench-%d","constraints":[],"context":"","deadline_seconds":60}\n' "$i" "$i" "$i"
    done
} > "$FRAMES"

# 单次运行，边读边给 done 帧盖毫秒时间戳。
# 用临时文件接时间戳而不是 pipeline 里的变量：`cmd | while` 的 while 跑在子 shell，
# 变量在管道结束后就没了，计数会永远读到 0。
STAMPS=$(mktemp)
T0=$(now_ms)
"$BIN" exec --data-dir "$TMPD" < "$FRAMES" 2>/dev/null | while IFS= read -r line; do
    case "$line" in
        *'"type":"done"'*)  printf 'D %s\n' "$(now_ms)" ;;
        *'"ok":true'*)      printf 'K\n' ;;
    esac
done > "$STAMPS"
T1=$(now_ms)
PROC_TOTAL_MS=$(( T1 - T0 ))

DONE_COUNT=$(grep -c '^D ' "$STAMPS" || true)
OK_COUNT=$(grep -c '^K' "$STAMPS" || true)
rm -rf "$TMPD" "$FRAMES"

if [ "$DONE_COUNT" -eq "$TASKS" ]; then
    FIRST=$(grep '^D ' "$STAMPS" | head -1 | awk '{print $2}')
    LAST=$(grep '^D ' "$STAMPS" | tail -1 | awk '{print $2}')
    THROUGHPUT_MS=$(( LAST - FIRST ))
    # 均摊用 N-1 个间隔：10 个任务之间有 9 段，首帧到末帧的跨度对应 9 次推进。
    PER_TASK_MS=$(awk -v t="$THROUGHPUT_MS" -v n="$(( TASKS - 1 ))" 'BEGIN{printf "%.1f", t/n}')
else
    echo "  [警告] 期望 $TASKS 个 done 帧，实际 $DONE_COUNT（ok=$OK_COUNT）" >&2
    mark_fail "执行部吞吐（done $DONE_COUNT/$TASKS）"
    THROUGHPUT_MS="?"
    PER_TASK_MS="?"
fi
rm -f "$STAMPS"

# --- 输出 -------------------------------------------------------------------
echo "=== jarvis Linux 性能基准 ==="
printf '启动时间            : %s ms (中位数，样本 %s ms)\n' "$STARTUP_MS" "$STARTUP_ALL"
printf 'doctor              : %s ms (中位数，样本 %s ms)\n' "$DOCTOR_MS" "$DOCTOR_ALL"
printf '向量运算 (1k×768)   : %s ms%s\n' "$VEC_1K" "${VEC_BACKEND:+ (backend=$VEC_BACKEND)}"
printf '向量运算 (10k×768)  : %s ms%s\n' "$VEC_10K" "${VEC_BACKEND:+ (backend=$VEC_BACKEND)}"
printf '执行部吞吐 (10 任务): %s ms (%s ms/任务，进程总耗时 %s ms 含 drain 收尾)\n' \
    "$THROUGHPUT_MS" "$PER_TASK_MS" "$PROC_TOTAL_MS"
echo ""

if [ "$FAILED" -ne 0 ]; then
    printf '未完成项：%s\n' "${FAIL_ITEMS[*]}"
    exit 1
fi
exit 0

