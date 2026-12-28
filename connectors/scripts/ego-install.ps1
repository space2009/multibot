# ego lite 安装包装：先找已装的 ego-browser.exe，没有才跑官方安装脚本，
# 最后补一个稳定入口 ego-browser —— 官方只在引导时写 PATH，已经在跑的宿主进程读不到。
# 输出走 stderr，宿主按 utf-8 收；这里只用英文，免得编码把提示弄成乱码。

$ErrorActionPreference = 'Continue'

function Write-Log([string]$Message) {
    [Console]::Error.WriteLine("[ego-install] $Message")
}

function Find-Cli([string[]]$Roots) {
    foreach ($r in $Roots) {
        if ([string]::IsNullOrWhiteSpace($r)) { continue }
        $app = Join-Path (Join-Path (Join-Path $r 'Citro Labs') 'ego lite') 'Application'
        $cur = Join-Path $app 'Current\ego-browser.exe'
        if (Test-Path -LiteralPath $cur -PathType Leaf) { return $cur }
        if (-not (Test-Path -LiteralPath $app -PathType Container)) { continue }
        $hits = Get-ChildItem -LiteralPath $app -Directory -ErrorAction SilentlyContinue |
            Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName 'ego-browser.exe') -PathType Leaf }
        if ($hits) {
            $best = $hits | Sort-Object -Property Name -Descending | Select-Object -First 1
            return (Join-Path $best.FullName 'ego-browser.exe')
        }
    }
    return $null
}

$roots = @(
    $env:ProgramFiles,
    ${env:ProgramFiles(x86)},
    (Join-Path $env:LOCALAPPDATA 'Programs'),
    $env:LOCALAPPDATA
)

$cli = Find-Cli $roots

if (-not $cli) {
    Write-Log 'ego lite is not installed; running the official installer (a UAC prompt for ego Installer may appear, choose Yes)'
    $official = Join-Path $env:TEMP 'ego-official-install.ps1'
    try {
        Invoke-WebRequest -Uri 'https://raw.githubusercontent.com/citrolabs/ego-lite/main/skills/ego-browser/scripts/install.ps1' -OutFile $official -UseBasicParsing
    } catch {
        Write-Log ("could not download the official installer: " + $_.Exception.Message)
        exit 2
    }
    & powershell -NoProfile -ExecutionPolicy Bypass -File $official
    $code = $LASTEXITCODE
    Remove-Item -LiteralPath $official -Force -ErrorAction SilentlyContinue
    $cli = Find-Cli $roots
    if ($code -ne 0 -and -not $cli) {
        Write-Log ("official installer exited with code " + $code + "; see the messages above")
        exit $code
    }
}

if (-not $cli) {
    Write-Log 'installed, but ego-browser.exe is not on disk yet; finish onboarding in ego lite, then press Connect again'
    exit 0
}

# 稳定入口：优先放进已在 PATH 里的 npm 全局目录，退回 ~/.local/bin 并写进用户 PATH。
$npmDir = Join-Path $env:APPDATA 'npm'
$localDir = Join-Path $env:USERPROFILE '.local\bin'
if (-not (Test-Path -LiteralPath $localDir -PathType Container)) {
    New-Item -ItemType Directory -Path $localDir -Force | Out-Null
}

$targets = @()
if (Test-Path -LiteralPath $npmDir -PathType Container) { $targets += $npmDir }
$targets += $localDir

$body = [string[]]@('@echo off', ('"' + $cli + '" %*'))
foreach ($d in $targets) {
    $shim = Join-Path $d 'ego-browser.cmd'
    [System.IO.File]::WriteAllLines($shim, $body, [System.Text.Encoding]::ASCII)
    Write-Log ("shim: " + $shim)
}

# 用户 PATH 里补上 ~/.local/bin（幂等），供之后新起的进程用；保持 REG_EXPAND_SZ 类型不变。
try {
    $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Environment')
    $current = [string]$key.GetValue('Path', '', [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
    if ($current -notlike ('*' + $localDir + '*')) {
        $next = $current.TrimEnd(';')
        if ($next.Length -gt 0) { $next = $next + ';' }
        $next = $next + $localDir
        $key.SetValue('Path', $next, [Microsoft.Win32.RegistryValueKind]::ExpandString)
        Write-Log ("user PATH updated: " + $localDir)
    }
    $key.Close()
} catch {
    Write-Log ("could not update user PATH: " + $_.Exception.Message)
}

Write-Log ("ego-browser resolved to " + $cli)
exit 0
