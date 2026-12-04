#!/usr/bin/env bash
# =============================================================================
# verify-linux.sh — Jarvis 的 Linux 全量验证脚本
#
# 跑什么（按顺序，任一步失败即整体失败）：
#   1. 构建检查          cargo build --workspace
#   2. 全量单元测试      cargo test --workspace
#   3. c-native 一致性   cargo test -p jarvis-cvec --features c-native
#                        → 核心是 cross_check 那 9 组「C 与 Rust 逐位相同」
#   4. FMA 反向对照      用 -march=x86-64-v3 放开 FMA，确认测试真的会红
#                        （不做这步，你无法区分「逐位一致」和「测试没生效」）
#   5. CLI 冒烟          --version / doctor / wired
#   6. 静态产物检查      若 dist/ 里有 musl 产物，验它零动态依赖
#
# 用法：
#   ./scripts/verify-linux.sh              # 全跑
#   ./scripts/verify-linux.sh --quick      # 跳过 FMA 对照与构建（只跑测试+冒烟）
#   ./scripts/verify-linux.sh --no-control # 跳过 FMA 反向对照
#
# 退出码：0 全绿；1 有失败项。最后会打印汇总表。
# =============================================================================
set -uo pipefail

# =============================================================================
# 清除代理环境变量（**必须，否则测试会随机失败**）
#
# 踩过的坑：在带 HTTP_PROXY 的环境里（很多人的 WSL/CI 都从宿主继承了
# http_proxy=127.0.0.1:7897 这类设置），测试会随机 FAIL，且每次失败的用例
# 都不一样。表现像是「并发时序问题」，实际是：
#
#   NO_PROXY 里通常写 `127.*`，而 reqwest 不认这种 glob ——
#   它按 host 字面比较，`127.0.0.1` 匹配不上 `127.*`。
#   于是 mock LLM 对 `http://127.0.0.1:PORT` 的请求被塞进代理，
#   代理再打回来时被拒，得到 502。
#
# 对照实测（同一份源码）：
#   带代理   → 355 passed; 1 failed  (15.5s，失败项每次不同)
#   无代理   → 356 passed; 0 failed  (1.17s)
#
# 耗时差 13 倍也印证了「在等代理超时」。
# =============================================================================
unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy ALL_PROXY all_proxy
# 显式用字面 host（不用 glob），保证 reqwest 能正确跳过
export NO_PROXY="localhost,127.0.0.1,::1"
export no_proxy="localhost,127.0.0.1,::1"

readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly ROOT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
readonly DIST_DIR="$ROOT_DIR/dist"
readonly BIN_NAME="jarvis"

QUICK=0
NO_CONTROL=0
for arg in "$@"; do
    case "$arg" in
        --quick)      QUICK=1; NO_CONTROL=1 ;;
        --no-control) NO_CONTROL=1 ;;
        -h|--help)    sed -n '2,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "未知参数：$arg" >&2; exit 2 ;;
    esac
done

export PATH="$HOME/.cargo/bin:$PATH"

# --- 结果收集 ---------------------------------------------------------------
# 不用 set -e：要跑完全部检查再统一出报告，而不是第一个失败就停。
declare -a RESULT_NAMES=()
declare -a RESULT_STATES=()
declare -a RESULT_NOTES=()
FAILED=0

record() {
    local name="$1" state="$2" note="${3:-}"
    RESULT_NAMES+=("$name")
    RESULT_STATES+=("$state")
    RESULT_NOTES+=("$note")
    [ "$state" = "FAIL" ] && FAILED=1
}

log()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
ok()   { printf '\033[1;32m  ✔ %s\033[0m\n' "$*"; }
bad()  { printf '\033[1;31m  ’ %s\033[0m\n' "$*"; }
info() { printf '  · %s\n' "$*"; }

cd "$ROOT_DIR" || { echo "进不去 $ROOT_DIR" >&2; exit 1; }
[ -f Cargo.toml ] || { echo "$ROOT_DIR 里没有 Cargo.toml" >&2; exit 1; }

log "环境"
info "项目根：$ROOT_DIR"
info "rustc  ：$(rustc --version)"
info "cargo  ：$(cargo --version)"
info "gcc    ：$(gcc --version 2>/dev/null | head -1 || echo '未安装')"
info "musl   ：$(musl-gcc --version 2>/dev/null | head -1 || echo '未安装 musl-tools')"
info "内核   ：$(uname -sr)"

# --- 1. 构建 ----------------------------------------------------------------
if [ "$QUICK" -eq 0 ]; then
    log "1/6 构建 workspace"
    if cargo build --workspace 2>&1 | tail -5; then
        ok "构建通过"
        record "构建 (debug)" "PASS"
    else
        bad "构建失败"
        record "构建 (debug)" "FAIL" "见上方 cargo 输出"
    fi
else
    info "跳过构建（--quick）"
fi

# --- 2. 全量测试 ------------------------------------------------------------
log "2/6 全量测试"
TEST_LOG="$(mktemp)"
if cargo test --workspace >"$TEST_LOG" 2>&1; then
    PASSED=$(grep -E '^test result' "$TEST_LOG" | awk -F'[ ;]' '{s+=$4} END{print s+0}')
    FAILED_N=$(grep -E '^test result' "$TEST_LOG" | awk -F'[ ;]' '{s+=$6} END{print s+0}')
    IGNORED=$(grep -E '^test result' "$TEST_LOG" | grep -oE '[0-9]+ ignored' | awk '{s+=$1} END{print s+0}')
    ok "全量测试：$PASSED passed / $FAILED_N failed / $IGNORED ignored"
    record "全量测试" "PASS" "$PASSED passed, $IGNORED ignored"
else
    bad "全量测试有失败"
    grep -E '^test result|FAILED|panicked' "$TEST_LOG" | head -20 | sed 's/^/      /'
    record "全量测试" "FAIL" "见上方输出"
fi
rm -f "$TEST_LOG"

# --- 3. c-native 逐位一致性 -------------------------------------------------
log "3/6 c-native 逐位一致性（C 后端 vs Rust 参考实现）"
CVEC_LOG="$(mktemp)"
if CFLAGS="-O2 -ffp-contract=off" cargo test -p jarvis-cvec --features c-native >"$CVEC_LOG" 2>&1; then
    CVEC_PASSED=$(grep -E '^test result' "$CVEC_LOG" | head -1 | awk -F'[ ;]' '{print $4}')
    CROSS_N=$(grep -cE '^test cross_check::.* \.\.\. ok' "$CVEC_LOG" || true)
    ok "c-native：$CVEC_PASSED passed，其中 cross_check ${CROSS_N} 组逐位一致"
    record "c-native 一致性" "PASS" "$CVEC_PASSED passed, ${CROSS_N} cross_check"

    # 单独把 cross_check 逐条列出来，方便肉眼确认没被跳过。
    grep -E '^test cross_check::' "$CVEC_LOG" | sed 's/^/      /'
else
    bad "c-native 一致性失败 —— 两个后端的浮点结果不一致"
    grep -E '不一致|^test result|panicked|assertion' "$CVEC_LOG" | head -20 | sed 's/^/      /'
    record "c-native 一致性" "FAIL" "见上方 C/Rust 数值差异"
fi
rm -f "$CVEC_LOG"

# --- 4. FMA 反向对照 --------------------------------------------------------
# 为什么必须做：如果只报「全绿」，无法排除「cross_check 根本没编译进去」。
# 这里主动打开 FMA 收缩，让 C 侧多一次精度，测试必须变红。
# 红了才证明这套断言真的在比较 to_bits()。
if [ "$NO_CONTROL" -eq 0 ]; then
    log "4/6 FMA 反向对照（预期失败，用来证明断言有效）"
    CTRL_LOG="$(mktemp)"
    CFLAGS="-march=x86-64-v3 -ffp-contract=fast" \
        cargo test -p jarvis-cvec --features c-native >"$CTRL_LOG" 2>&1
    CTRL_RC=$?

    if [ "$CTRL_RC" -ne 0 ]; then
        DIFF_LINE=$(grep -oE 'dim=[0-9]+ [^：]*：C=[^ ]+ Rust=[^ ]+' "$CTRL_LOG" | head -1)
        ok "对照按预期失败 —— 断言确实在比较 to_bits()"
        [ -n "$DIFF_LINE" ] && info "捕获到的偏差：$DIFF_LINE"
        record "FMA 反向对照" "PASS" "对照组如预期变红"
    else
        bad "对照竟然通过了 —— cross_check 可能没生效！"
        info "这意味着「逐位一致」的结论不可信，先查 feature 是否真的编译了 C。"
        record "FMA 反向对照" "FAIL" "预期红却绿，断言可能失效"
    fi
    rm -f "$CTRL_LOG"
else
    info "跳过 FMA 对照（--no-control / --quick）"
fi

# --- 5. CLI 冒烟 ------------------------------------------------------------
log "5/6 CLI 冒烟"
BIN=""
for cand in \
    "$ROOT_DIR/target/x86_64-unknown-linux-musl/release/$BIN_NAME" \
    "$ROOT_DIR/target/release/$BIN_NAME" \
    "$ROOT_DIR/target/debug/$BIN_NAME" \
    "$DIST_DIR/jarvis-linux-musl-x86_64" \
    "$DIST_DIR/jarvis-linux-gnu-x86_64"
do
    [ -x "$cand" ] && BIN="$cand" && break
done

if [ -z "$BIN" ]; then
    bad "找不到任何可执行的 jarvis 产物"
    record "CLI 冒烟" "FAIL" "先跑 build-linux.sh"
else
    info "使用产物：$BIN"

    if VER="$("$BIN" --version 2>&1 | head -1)" && [ -n "$VER" ]; then
        ok "--version → $VER"
    else
        bad "--version 失败"
    fi

    DOCTOR_DIR="$(mktemp -d)"
    if "$BIN" doctor --data-dir "$DOCTOR_DIR" >/tmp/jarvis-doctor.log 2>&1; then
        OK_COUNT=$(grep -c '\[OK\]' /tmp/jarvis-doctor.log || true)
        BAD_COUNT=$(grep -cE '\[(FAIL|ERR|WARN)\]' /tmp/jarvis-doctor.log || true)
        ok "doctor 通过（$OK_COUNT 项 OK，$BAD_COUNT 项异常）"
        record "doctor" "PASS" "$OK_COUNT OK"
    else
        bad "doctor 失败"
        tail -20 /tmp/jarvis-doctor.log | sed 's/^/      /'
        record "doctor" "FAIL" "见上方输出"
    fi
    rm -rf "$DOCTOR_DIR"

    if timeout 120 "$BIN" wired >/tmp/jarvis-wired.log 2>&1; then
        WIRED_MSG=$(grep -E '接线自检通过' /tmp/jarvis-wired.log | tail -1)
        ok "wired 通过：${WIRED_MSG:-（无摘要行）}"
        record "wired" "PASS" "5 阶段接线正常"
    else
        bad "wired 失败"
        tail -20 /tmp/jarvis-wired.log | sed 's/^/      /'
        record "wired" "FAIL" "见上方输出"
    fi
fi

# --- 6. 静态产物检查 --------------------------------------------------------
log "6/6 静态产物检查"
if [ -x "$DIST_DIR/jarvis-linux-musl-x86_64" ]; then
    MUSL_BIN="$DIST_DIR/jarvis-linux-musl-x86_64"
    LDD_OUT="$(ldd "$MUSL_BIN" 2>&1 || true)"
    if printf '%s' "$LDD_OUT" | grep -qi 'not a dynamic executable\|statically linked'; then
        SIZE="$(numfmt --to=iec --suffix=B "$(stat -c '%s' "$MUSL_BIN")")"
        ok "musl 产物零动态依赖（$SIZE）"
        info "ldd → $(printf '%s' "$LDD_OUT" | head -1)"
        record "musl 静态产物" "PASS" "$SIZE, statically linked"
    else
        bad "musl 产物竟然是动态链接的"
        printf '%s\n' "$LDD_OUT" | sed 's/^/      /'
        record "musl 静态产物" "FAIL" "仍是动态链接"
    fi
else
    info "dist/ 里没有 musl 产物，跳过（构建：./scripts/build-linux.sh --musl）"
fi

# --- 汇总 -------------------------------------------------------------------
printf '\n\033[1;36m================ 验证汇总 ================\033[0m\n'
printf '%-24s %-6s %s\n' "检查项" "结果" "备注"
printf '%-24s %-6s %s\n' "------------------------" "------" "----------------------"
for i in "${!RESULT_NAMES[@]}"; do
    state="${RESULT_STATES[$i]}"
    if [ "$state" = "PASS" ]; then
        color='\033[1;32m'
    else
        color='\033[1;31m'
    fi
    printf "${color}%-24s %-6s\033[0m %s\n" \
        "${RESULT_NAMES[$i]}" "$state" "${RESULT_NOTES[$i]}"
done
printf '\n'

if [ "$FAILED" -eq 0 ]; then
    printf '\033[1;32m全部通过。\033[0m\n'
    exit 0
else
    printf '\033[1;31m有检查项失败，见上表。\033[0m\n'
    exit 1
fi
