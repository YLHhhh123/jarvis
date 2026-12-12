<#
.SYNOPSIS
    Jarvis 仓库一键验证：Rust 全量 + 两套 Python 测试，最后给一张汇总表。

.DESCRIPTION
    这个脚本存在的理由：本仓库的构建产物在**带外目录**（``target-msvc``），
    而 Rust 的 C 依赖（ring / libsqlite3-sys）需要 MSVC 的 ``cl.exe``。两者
    都不在「双击一个 cargo test」的默认假设里 —— 直接跑会有两种失败：

      * 找不到 ``cl.exe`` → ``failed to run custom build command for ring``
      * ``CARGO_TARGET_DIR`` 没设 → 产物落在 ``target/``，而测试与文档都指向
        ``target-msvc``，于是端到端用例找不到二进制。

    脚本把这两件事都钉死，顺序也固定，避免「手动跑绿了、别人跑红」。

.PARAMETER SkipRust
    跳过 ``cargo test --workspace``（只想跑 Python 时用）。

.PARAMETER SkipPython
    跳过两套 Python 测试。

.PARAMETER CargoTargetDir
    带外构建目录。默认仓库根下的 ``target-msvc``。

.PARAMETER NoFail
    即使有用例失败也以 0 退出（只出报告，给 CI 的“先看数”用）。

.EXAMPLE
    pwsh -File scripts/verify.ps1

.EXAMPLE
    pwsh -File scripts/verify.ps1 -SkipRust
#>
[CmdletBinding()]
param(
    [switch]$SkipRust,
    [switch]$SkipPython,
    [string]$CargoTargetDir,
    [switch]$NoFail
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

# ---------------------------------------------------------------------------
# 定位仓库根：脚本在 scripts/ 下，往上一级
# ---------------------------------------------------------------------------
$RepoRoot = Split-Path -Parent $PSScriptRoot
if (-not (Test-Path (Join-Path $RepoRoot 'Cargo.toml'))) {
    throw "在 $RepoRoot 下找不到 Cargo.toml，脚本位置可能不对"
}
Push-Location $RepoRoot

if (-not $CargoTargetDir) {
    $CargoTargetDir = Join-Path $RepoRoot 'target-msvc'
}

# ---------------------------------------------------------------------------
# 输出小工具：结果收集 + 彩色摘要
# ---------------------------------------------------------------------------
$script:Results = [System.Collections.Generic.List[object]]::new()

function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host ('=' * 78) -ForegroundColor DarkCyan
    Write-Host "  $Text" -ForegroundColor Cyan
    Write-Host ('=' * 78) -ForegroundColor DarkCyan
}

function Add-Result {
    param(
        [string]$Name,
        [bool]$Ok,
        [string]$Detail,
        [double]$Seconds
    )
    $script:Results.Add([pscustomobject]@{
        Name    = $Name
        Ok      = $Ok
        Detail  = $Detail
        Seconds = [math]::Round($Seconds, 1)
    })
}

function Find-VcVars {
    <#
      找 vcvars64.bat。顺序：环境里已就绪的 cl.exe → VS 安装目录。
      VS 2022/2026 的路径布局一样，用 vswhere 最稳，但它不一定在；
      所以直接按常见路径探，再退回递归搜（限制深度，避免扫全盘）。
    #>
    $existing = Get-Command cl.exe -ErrorAction SilentlyContinue
    if ($existing) { return $null }  # 已经能编译，不用 vcvars

    $candidates = @(
        'C:\Program Files\Microsoft Visual Studio\18\Community\VC\Auxiliary\Build\vcvars64.bat'
        'C:\Program Files\Microsoft Visual Studio\18\BuildTools\VC\Auxiliary\Build\vcvars64.bat'
        'C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools\VC\Auxiliary\Build\vcvars64.bat'
        'C:\Program Files\Microsoft Visual Studio\18\Professional\VC\Auxiliary\Build\vcvars64.bat'
        'C:\Program Files\Microsoft Visual Studio\18\Enterprise\VC\Auxiliary\Build\vcvars64.bat'
        'C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat'
        'C:\Program Files\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat'
        'C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat'
        'C:\Program Files\Microsoft Visual Studio\2022\Professional\VC\Auxiliary\Build\vcvars64.bat'
        'C:\Program Files\Microsoft Visual Studio\2022\Enterprise\VC\Auxiliary\Build\vcvars64.bat'
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) { return $c }
    }
    return $null
}

# ---------------------------------------------------------------------------
# 1) Rust 全量测试
# ---------------------------------------------------------------------------
$rustOk = $true
$rustDetail = 'skipped'
$rustSeconds = 0.0

if (-not $SkipRust) {
    Write-Step 'cargo test --workspace'

    $vcvars = Find-VcVars
    if ($vcvars) {
        Write-Host "  MSVC 环境: $vcvars" -ForegroundColor DarkGray
    } else {
        Write-Host '  MSVC 环境: 已在 PATH 里（cl.exe 可用）' -ForegroundColor DarkGray
    }
    Write-Host "  CARGO_TARGET_DIR: $CargoTargetDir" -ForegroundColor DarkGray
    Write-Host '  注意：Windows 原生、不用 WSL。' -ForegroundColor DarkGray

    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    # 用 cmd 是为了能让 vcvars64.bat 在自己的 shell 里 set 环境；
    # PowerShell 直接 call .bat 不会把环境变量带回来。
    $inner = "set `"CARGO_TARGET_DIR=$CargoTargetDir`" && cargo test --workspace"
    if ($vcvars) {
        $inner = "call `"$vcvars`" >nul 2>&1 && $inner"
    }
    $outFile = Join-Path $RepoRoot '_verify_cargo.log'
    & cmd.exe /c "$inner 2>&1" | Tee-Object -FilePath $outFile | Out-Null
    $code = $LASTEXITCODE
    $sw.Stop()
    $rustSeconds = $sw.Elapsed.TotalSeconds

    $text = Get-Content $outFile -Raw -ErrorAction SilentlyContinue
    if (-not $text) { $text = '' }

    # 汇总所有 "test result: ok. N passed; M failed; ..."
    $passed = 0; $failed = 0; $ignored = 0
    foreach ($m in [regex]::Matches($text, 'test result: \w+\.\s+(\d+) passed;\s+(\d+) failed;\s+(\d+) ignored')) {
        $passed += [int]$m.Groups[1].Value
        $failed += [int]$m.Groups[2].Value
        $ignored += [int]$m.Groups[3].Value
    }

    if ($code -eq 0) {
        $rustDetail = "$passed passed, $ignored ignored"
        Write-Host "  [OK] $rustDetail  ($([math]::Round($rustSeconds,1))s)" -ForegroundColor Green
    } else {
        $rustOk = $false
        $rustDetail = "$passed passed, $failed FAILED"
        Write-Host "  [FAIL] $rustDetail  (exit=$code)" -ForegroundColor Red
        Write-Host '  失败摘要：' -ForegroundColor Yellow
        Select-String -Path $outFile -Pattern '^(failures:|    [a-z_:]+$|error\[|error:)' |
            Select-Object -First 25 |
            ForEach-Object { Write-Host "    $($_.Line)" -ForegroundColor DarkYellow }
        Write-Host "  完整输出: $outFile" -ForegroundColor DarkGray
    }
    Add-Result -Name 'cargo test --workspace' -Ok $rustOk -Detail $rustDetail -Seconds $rustSeconds
}

# ---------------------------------------------------------------------------
# 2) plugin-host-py 宿主测试
# ---------------------------------------------------------------------------
function Invoke-PySuite {
    param(
        [string]$Name,
        [string[]]$Arguments,
        [int]$ExpectedMin = 0
    )

    Write-Step $Name
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $outFile = Join-Path $RepoRoot ("_verify_" + ($Name -replace '[^A-Za-z0-9]+', '_') + '.log')
    & python @Arguments 2>&1 | Tee-Object -FilePath $outFile | Out-Null
    $code = $LASTEXITCODE
    $sw.Stop()

    $text = Get-Content $outFile -Raw -ErrorAction SilentlyContinue
    if (-not $text) { $text = '' }

    # unittest: "Ran N tests in X"       pytest: "N passed in X"
    $ran = $null
    $m = [regex]::Match($text, '^Ran (\d+) tests? in', 'Multiline')
    if ($m.Success) {
        $ran = [int]$m.Groups[1].Value
    } else {
        $m2 = [regex]::Match($text, '(\d+) passed')
        if ($m2.Success) { $ran = [int]$m2.Groups[1].Value }
    }

    $ok = ($code -eq 0)
    if ($ok -and $ran -ne $null -and $ExpectedMin -gt 0 -and $ran -lt $ExpectedMin) {
        # 数量突然掉下来通常意味着 discover 没找到用例（路径错/依赖缺失），
        # 这种「绿的假象」比红更危险。
        $ok = $false
        Write-Host "  [FAIL] 只跑了 $ran 条，少于基线 $ExpectedMin —— 很可能 discover 没扫到用例" -ForegroundColor Red
    }

    if ($ok) {
        $detail = if ($ran -ne $null) { "$ran tests" } else { 'passed' }
        Write-Host "  [OK] $detail  ($([math]::Round($sw.Elapsed.TotalSeconds,1))s)" -ForegroundColor Green
    } else {
        $detail = if ($ran -ne $null) { "$ran tests, FAILED" } else { 'FAILED' }
        Write-Host "  [FAIL] $detail  (exit=$code)" -ForegroundColor Red
        Select-String -Path $outFile -Pattern '^(FAILED|ERROR|FAIL:|E   )' |
            Select-Object -First 20 |
            ForEach-Object { Write-Host "    $($_.Line)" -ForegroundColor DarkYellow }
        Write-Host "  完整输出: $outFile" -ForegroundColor DarkGray
    }
    Add-Result -Name $Name -Ok $ok -Detail $detail -Seconds $sw.Elapsed.TotalSeconds
}

if (-not $SkipPython) {
    # 两套测试不能混：plugin-host-py 是纯 unittest（宿主 + 插件），
    # adapters/core 是 pytest（有自己的 pyproject 与 asyncio_mode=auto）。
    Invoke-PySuite -Name 'plugin-host-py 宿主' -ExpectedMin 180 -Arguments @(
        '-m', 'unittest', 'discover', '-s', 'adapters/plugin-host-py/tests'
    )

    Invoke-PySuite -Name 'plugin-host-py 插件' -ExpectedMin 4000 -Arguments @(
        '-m', 'unittest', 'discover', '-s', 'adapters/plugin-host-py/plugins', '-p', 'test_*.py'
    )

    Invoke-PySuite -Name 'adapters/core (pytest)' -ExpectedMin 1000 -Arguments @(
        '-m', 'pytest', 'adapters/core/tests', '-q'
    )
}

# ---------------------------------------------------------------------------
# 3) 汇总
# ---------------------------------------------------------------------------
Pop-Location

Write-Host ''
Write-Host ('=' * 78) -ForegroundColor DarkCyan
Write-Host '  验证汇总' -ForegroundColor Cyan
Write-Host ('=' * 78) -ForegroundColor DarkCyan
Write-Host ''

$script:Results | Format-Table -AutoSize -Property `
    @{ N = '结果'; E = { if ($_.Ok) { 'PASS' } else { 'FAIL' } } },
    @{ N = '套件'; E = { $_.Name } },
    @{ N = '详情'; E = { $_.Detail } },
    @{ N = '耗时(s)'; E = { $_.Seconds } } |
    Out-String -Width 200 |
    Write-Host

$bad = @($script:Results | Where-Object { -not $_.Ok })
if ($bad.Count -eq 0) {
    Write-Host "  全部通过（$($script:Results.Count) 个套件）" -ForegroundColor Green
    exit 0
}

Write-Host "  $($bad.Count) 个套件失败：" -ForegroundColor Red
foreach ($b in $bad) {
    Write-Host "    - $($b.Name): $($b.Detail)" -ForegroundColor Red
}
if ($NoFail) {
    Write-Host '  （-NoFail：以 0 退出）' -ForegroundColor Yellow
    exit 0
}
exit 1
