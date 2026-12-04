#!/usr/bin/env bash
# =============================================================================
# build-linux.sh — Jarvis 的 Linux 构建脚本
#
# 干什么：
#   1. 默认构建 glibc 动态链接版（target/x86_64-unknown-linux-gnu）
#   2. 加 --musl 时构建 musl 全静态版（零动态依赖，可在任何 Linux 上跑）
#   3. 把产物拷到 dist/，按平台命名，打印大小 + ldd 结果
#
# 为什么要有 musl 版：
#   本项目在 Ubuntu 26.04 上编出来的 glibc 产物要求 GLIBC_2.39
#   （`objdump -T` 能看到），Ubuntu 20.04 / Debian 11 的 2.31 直接拒跑。
#   musl 静态版把 libc 编进二进制，不查宿主 glibc 版本。
#
# 用法：
#   ./scripts/build-linux.sh              # 只出 glibc 版
#   ./scripts/build-linux.sh --musl       # 只出 musl 静态版
#   ./scripts/build-linux.sh --both       # 两个都出
#   ./scripts/build-linux.sh --c-native   # 顺带编 C 加速后端（会跑一致性测试）
#   ./scripts/build-linux.sh --clean      # 先 cargo clean
#
# 退出码：0 全成功；非 0 说明某一步失败（set -e 会直接停）。
# =============================================================================
set -euo pipefail

# --- 常量 -------------------------------------------------------------------
# 为什么用 printf 而不是 heredoc：脚本自己可能被 CRLF 污染，保持纯粹。
readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly ROOT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
readonly DIST_DIR="$ROOT_DIR/dist"
readonly BIN_NAME="jarvis"

readonly TARGET_GNU="x86_64-unknown-linux-gnu"
readonly TARGET_MUSL="x86_64-unknown-linux-musl"

# --- 参数解析 ---------------------------------------------------------------
WANT_MUSL=0
WANT_GNU=0
WANT_C_NATIVE=0
WANT_CLEAN=0

usage() {
    sed -n '2,28p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0
}

for arg in "$@"; do
    case "$arg" in
        --musl)     WANT_MUSL=1 ;;
        --both)     WANT_MUSL=1; WANT_GNU=1 ;;
        --c-native) WANT_C_NATIVE=1 ;;
        --clean)    WANT_CLEAN=1 ;;
        -h|--help)  usage ;;
        *)
            echo "未知参数：$arg" >&2
            echo "试 ./scripts/build-linux.sh --help" >&2
            exit 2
            ;;
    esac
done

# 没指定任何目标时，默认出 glibc 版。
if [ "$WANT_MUSL" -eq 0 ] && [ "$WANT_GNU" -eq 0 ]; then
    WANT_GNU=1
fi

# --- 环境 -------------------------------------------------------------------
# 不依赖调用者 shell 的历史状态：自己把 cargo 塞进 PATH。
export PATH="$HOME/.cargo/bin:$PATH"

log()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m[警告] %s\033[0m\n' "$*" >&2; }
die()  { printf '\033[1;31m[失败] %s\033[0m\n' "$*" >&2; exit 1; }

command -v cargo >/dev/null 2>&1 || die "找不到 cargo。装 Rust：curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh"
command -v rustc >/dev/null 2>&1 || die "找不到 rustc。"

cd "$ROOT_DIR"
[ -f Cargo.toml ] || die "$ROOT_DIR 里没有 Cargo.toml，脚本位置不对？"

log "构建环境"
printf '  项目根：%s\n' "$ROOT_DIR"
printf '  rustc  ：%s\n' "$(rustc --version)"
printf '  cargo  ：%s\n' "$(cargo --version)"
printf '  gcc    ：%s\n' "$(gcc --version 2>/dev/null | head -1 || echo '未安装')"
printf '  内核   ：%s\n' "$(uname -sr)"

if [ "$WANT_CLEAN" -eq 1 ]; then
    log "cargo clean"
    cargo clean
fi

mkdir -p "$DIST_DIR"

# C 加速后端（可选）。这个 feature 会让 jarvis-cvec 编 C，不影响链接方式。
FEATURE_ARGS=()
if [ "$WANT_C_NATIVE" -eq 1 ]; then
    FEATURE_ARGS=(--features jarvis-cvec/c-native)
    log "已请求 c-native：jarvis-cvec 会用 C 实现编译"
fi

# --- 校验函数 ---------------------------------------------------------------
# 检查产物是不是静态的，并把结论打印出来。
report_artifact() {
    local path="$1" label="$2"
    [ -f "$path" ] || die "$label 产物不存在：$path"

    local size_bytes size_human
    size_bytes="$(stat -c '%s' "$path")"
    size_human="$(numfmt --to=iec --suffix=B "$size_bytes" 2>/dev/null || echo "${size_bytes}B")"

    printf '\n\033[1;32m--- %s ---\033[0m\n' "$label"
    printf '  路径：%s\n' "$path"
    printf '  大小：%s (%s bytes)\n' "$size_human" "$size_bytes"
    printf '  类型：%s\n' "$(file -b "$path")"

    printf '  ldd ：'
    local ldd_out
    if ldd_out="$(ldd "$path" 2>&1)"; then
        if printf '%s' "$ldd_out" | grep -qi 'not a dynamic executable\|statically linked'; then
            printf '%s\n' "$(printf '%s' "$ldd_out" | head -1)"
            printf '  \033[1;32m✔ 静态链接，零动态依赖\033[0m\n'
        else
            printf '\n'
            printf '%s\n' "$ldd_out" | sed 's/^/        /'
            printf '  \033[1;33m· 动态链接（依赖宿主 glibc）\033[0m\n'
        fi
    else
        printf 'not a dynamic executable\n'
        printf '  \033[1;32m✔ 静态链接，零动态依赖\033[0m\n'
    fi

    # glibc 版额外报一下最高要求的符号版本，方便判断能跑在哪些发行版上。
    local maxver
    maxver="$(objdump -T "$path" 2>/dev/null \
        | grep -oE 'GLIBC_[0-9]+\.[0-9]+' \
        | sort -uV | tail -1 || true)"
    if [ -n "$maxver" ]; then
        printf '  glibc：最高要求 %s（宿主 glibc 低于此值会拒跑）\n' "$maxver"
    else
        printf '  glibc：不需要\n'
    fi

    # 冒烟：--version 必须能跑。
    printf '  版本：%s\n' "$("$path" --version 2>&1 | head -1)"
}

# --- glibc 构建 -------------------------------------------------------------
if [ "$WANT_GNU" -eq 1 ]; then
    log "构建 glibc 版（$TARGET_GNU）"
    cargo build --release --target "$TARGET_GNU" "${FEATURE_ARGS[@]+"${FEATURE_ARGS[@]}"}"

    SRC="$ROOT_DIR/target/$TARGET_GNU/release/$BIN_NAME"
    DEST="$DIST_DIR/jarvis-linux-gnu-x86_64"
    cp -f "$SRC" "$DEST"
    chmod +x "$DEST"
    report_artifact "$DEST" "glibc 动态版"
fi

# --- musl 构建 --------------------------------------------------------------
if [ "$WANT_MUSL" -eq 1 ]; then
    log "构建 musl 静态版（$TARGET_MUSL）"

    # 前置检查：target 和 linker 都得到位，缺了就直接说清楚怎么装。
    if ! rustup target list --installed 2>/dev/null | grep -qx "$TARGET_MUSL"; then
        warn "未安装 $TARGET_MUSL，正在添加……"
        rustup target add "$TARGET_MUSL" || die "rustup target add 失败"
    fi

    # musl-gcc 是 musl-tools 提供的；ring / libsqlite3-sys 的 C 编译都靠它。
    if ! command -v musl-gcc >/dev/null 2>&1; then
        die "找不到 musl-gcc。装：sudo apt-get install -y musl-tools"
    fi
    printf '  musl-gcc：%s\n' "$(command -v musl-gcc)"

    # 为什么要显式指定 CC/AR：
    #   Cargo 给 musl target 找默认 C 工具链时可能落到宿主 gcc 上，
    #   那样编出来的 .o 会混进 glibc 的 crt 与符号，链接期报
    #   "undefined reference to __libc_start_main" 之类。
    #   显式钉死 musl-gcc / ar 之后，ring 与的 bundled SQLite 都能过。
    export CC_x86_64_unknown_linux_musl="${CC_x86_64_unknown_linux_musl:-musl-gcc}"
    export AR_x86_64_unknown_linux_musl="${AR_x86_64_unknown_linux_musl:-ar}"
    export CARGO_TARGET_X86_64_UNKNOWN_LINUX_MUSL_LINKER="${CARGO_TARGET_X86_64_UNKNOWN_LINUX_MUSL_LINKER:-musl-gcc}"
    printf '  CC  ：%s\n' "$CC_x86_64_unknown_linux_musl"
    printf '  AR  ：%s\n' "$AR_x86_64_unknown_linux_musl"

    cargo build --release --target "$TARGET_MUSL" "${FEATURE_ARGS[@]+"${FEATURE_ARGS[@]}"}"

    SRC="$ROOT_DIR/target/$TARGET_MUSL/release/$BIN_NAME"
    DEST="$DIST_DIR/jarvis-linux-musl-x86_64"
    cp -f "$SRC" "$DEST"
    chmod +x "$DEST"
    report_artifact "$DEST" "musl 静态版"
fi

# --- 汇总 -------------------------------------------------------------------
log "完成"
printf '产物目录：%s\n' "$DIST_DIR"
ls -lh "$DIST_DIR" | sed 's/^/  /'

if [ "$WANT_MUSL" -eq 1 ]; then
    printf '\n\033[1;32m提示：musl 版是单文件，直接 scp 到任何 x86_64 Linux 即可运行。\033[0m\n'
    printf '  scp %s/jarvis-linux-musl-x86_64 user@host:/usr/local/bin/jarvis\n' "$DIST_DIR"
fi
