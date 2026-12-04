//! 构建脚本：只在 `c-native` feature 启用时编译 C 源。
//!
//! ## 为什么整个原生构建都被 cfg 包住
//!
//! 默认构建时这个脚本除了打印几条 `rerun-if-changed` 之外什么都不做 —— 不找
//! 编译器、不探测路径、不下载任何东西。本机没有 gcc/clang，构建脚本里任何
//! 「顺手探测一下」的逻辑都可能变成默认构建的失败点。
//!
//! ## 为什么带这些编译开关
//!
//! `csrc/vec.c` 与 `src/rust_impl.rs` 要求**逐位一致**，而默认的 -O3 会做两件
//! 破坏这个前提的事：
//!
//! - **FMA 收缩**（`-ffp-contract=fast`）：把 `a*b+c` 合并成一条 fma 指令，
//!   中间结果不经过 f32 舍入。比 Rust 默认（不收缩）多一次精度，末位就对不上。
//!   所以显式关掉收缩。
//! - **-ffast-math**：会重排浮点累加、把 NaN/Inf 当未定义行为。热路径上的分数
//!   漂移对检索系统是灾难，绝对不能开。这里反过来保证它没被外部 CFLAGS 打开。
//!
//! `-fno-math-errno` 是安全的：它只是允许编译器不设置 `errno`，不改变 `sqrtf`
//! 的结果值，但能让它内联成指令。
//!
//! 这些 flag 全部走 `flag_if_supported`，所以同一份脚本在 MSVC / GCC / Clang
//! 下都不会因为不认识的开关而炸掉。

fn main() {
    // build.rs 自身改动要触发重跑。
    println!("cargo:rerun-if-changed=build.rs");
    // C 源与头文件改动要触发重跑（默认关闭 feature 时也无害）。
    println!("cargo:rerun-if-changed=csrc/vec.c");
    println!("cargo:rerun-if-changed=csrc/vec.h");

    #[cfg(feature = "c-native")]
    build_native();
}

/// 编译 `csrc/vec.c` 成静态库 `jarvis_cvec_native`。
///
/// 只有在 `--features c-native` 下才会被调用。找不到编译器时给出**能照着做**
/// 的报错，而不是让 cc 抛一段看不懂的输出 —— 这个 feature 是可选加速，误开的
/// 人应该马上知道「要么装编译器，要么关掉 feature」。
#[cfg(feature = "c-native")]
fn build_native() {
    // 先探测编译器，失败时给出可操作的提示。
    if let Err(err) = cc::Build::new().file("csrc/vec.c").try_get_compiler() {
        panic!(
            "\n\
             jarvis-cvec: feature `c-native` 已开启，但本机找不到可用的 C 编译器。\n\
             \n\
             可选的处理方式（按推荐顺序）：\n\
               1. 关掉这个 feature，回到纯 Rust 后端（默认就是它）：\n\
                  cargo test -p jarvis-cvec\n\
               2. 装一个 C 工具链后重试：\n\
                  Windows: 装 mingw-w64（MSYS2 的 mingw-w64-x86_64-gcc 或 winlibs），\n\
                           并确保 gcc 在 PATH 里；x86_64-pc-windows-gnu 与它天然配套。\n\
                  Linux:   apt install build-essential\n\
               3. 用环境变量指定编译器路径：\n\
                  $env:CC = 'C:\\path\\to\\gcc.exe'\n\
             \n\
             原始错误：{err}\n"
        );
    }

    cc::Build::new()
        .file("csrc/vec.c")
        .include("csrc")
        .opt_level(3)
        // 禁 FMA 收缩：否则 C 侧比 Rust 侧多一次精度，逐位一致就没了。
        .flag_if_supported("-ffp-contract=off")
        // 显式保证没开 fast-math（有些环境把 -Ofast 塞进 CFLAGS）。
        .flag_if_supported("-fno-fast-math")
        // 只影响 errno，不影响结果值；让 sqrtf 能内联成指令。
        .flag_if_supported("-fno-math-errno")
        // MSVC 没有上面这些 GCC 风格开关，用 /fp:precise 表达同样的「不做收缩」。
        .flag_if_supported("/fp:precise")
        .warnings(true)
        .compile("jarvis_cvec_native");
}
