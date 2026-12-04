# nexus-brain 本地构建脚本（Windows / GNU toolchain）
#
# 放在 crate 内而不是 workspace 根：本文件只服务于 nexus-brain 的开发循环，
# 不该变成整个 workspace 的公共脚本。
#
# 背景：本机 rustup 默认 toolchain 是 stable-x86_64-pc-windows-gnu，
# 但 rustup 自带 self-contained 里只有 dlltool.exe / ld.exe / gcc.exe，
# 缺 as.exe —— dlltool 建导入库时会 CreateProcess 失败，
# 于是任何依赖 windows-sys 的 crate 都编不过。
#
# 解法：把 WinGet 装好的完整 mingw64 bin 前置到 PATH。
# 换机器时只需改 $MINGW_BIN。
#
# 用法：
#   pwsh -File crates/nexus-brain/build.ps1          # build
#   pwsh -File crates/nexus-brain/build.ps1 test     # test
#   pwsh -File crates/nexus-brain/build.ps1 core     # check --features core
#   pwsh -File crates/nexus-brain/build.ps1 all      # test + core

$ErrorActionPreference = 'Stop'

$MINGW_BIN = Join-Path $env:LOCALAPPDATA `
    'Microsoft\WinGet\Packages\BrechtSanders.WinLibs.POSIX.UCRT_Microsoft.Winget.Source_8wekyb3d8bbwe\mingw64\bin'

if (-not (Test-Path (Join-Path $MINGW_BIN 'as.exe'))) {
    Write-Host "警告：$MINGW_BIN 下没有 as.exe，构建可能因 dlltool 失败。" -ForegroundColor Yellow
    Write-Host "修复：winget install BrechtSanders.WinLibs.POSIX.UCRT" -ForegroundColor Yellow
}

$env:PATH = "$MINGW_BIN;$env:PATH"

# 独立 target 目录：避免与并行开发者抢 target/ 的文件锁
$env:CARGO_TARGET_DIR = Join-Path $PSScriptRoot '..\..\target-brain'

$root = Resolve-Path (Join-Path $PSScriptRoot '..\..')
Set-Location $root

$mode = if ($args.Count -gt 0) { $args[0] } else { 'build' }
$rest = if ($args.Count -gt 1) { $args[1..($args.Count - 1)] } else { @() }

switch ($mode) {
    'test'  { cargo test  -p nexus-brain @rest }
    'check' { cargo check -p nexus-brain @rest }
    'core'  { cargo check -p nexus-brain --features core }
    'all'   {
        cargo test  -p nexus-brain
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        cargo check -p nexus-brain --features core
    }
    default { cargo build -p nexus-brain @rest }
}
