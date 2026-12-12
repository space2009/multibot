# 一键把后端打成 onedir，供 Tauri 打包时收进 resources/backend。
# 用法（项目根）：powershell -ExecutionPolicy Bypass -File packaging\build-backend.ps1

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

Write-Host "[1/2] PyInstaller 打包后端…"
py -3.12 -m PyInstaller packaging\backend.spec --noconfirm --clean --log-level WARN
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 失败" }

$exe = Join-Path $root 'dist\multibot-backend\multibot-backend.exe'
if (-not (Test-Path $exe)) { throw "没找到 $exe" }

$mb = [math]::Round(((Get-ChildItem (Join-Path $root 'dist\multibot-backend') -Recurse |
    Measure-Object Length -Sum).Sum / 1MB), 1)
Write-Host "[2/2] 完成：dist\multibot-backend（$mb MB）"
Write-Host "      接下来执行：npm run build"