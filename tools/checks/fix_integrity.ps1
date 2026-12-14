# 发布前体检：确认仓库目录与 PerfCollect.exe 不是「低完整性」。
# Codex 沙箱会给它写过的目录/文件打 Low Mandatory Level 标签，
# 低完整性的可执行文件会被 Windows SmartScreen 拦下（"无法识别的应用"）。
# 用法：
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools\checks\fix_integrity.ps1            # 体检并修复
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools\checks\fix_integrity.ps1 -CheckOnly  # 只体检；有问题退出码 1
param([switch]$CheckOnly)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$exe = Join-Path $root 'PerfCollect.exe'

function Get-Integrity([string]$Path) {
    $out = (& icacls.exe $Path) 2>&1 | Out-String
    if ($out -match 'Low Mandatory Level') { return 'Low' }
    if ($out -match 'Medium Mandatory Level') { return 'Medium' }
    if ($out -match 'High Mandatory Level') { return 'High' }
    return 'Unlabeled'
}

$problems = @()
foreach ($item in @(@{ Name = '目录'; Path = $root }, @{ Name = 'PerfCollect.exe'; Path = $exe })) {
    if (-not (Test-Path -LiteralPath $item.Path)) { continue }
    $level = Get-Integrity $item.Path
    Write-Output ("  {0,-18} {1}" -f $item.Name, $level)
    if ($level -eq 'Low') { $problems += $item.Path }
}

if ($problems.Count -eq 0) {
    Write-Output '完整性体检通过：没有低完整性对象。'
    exit 0
}

if ($CheckOnly) {
    Write-Output '完整性体检未通过：存在低完整性对象。'
    exit 1
}

Write-Output '发现低完整性对象，开始修复…'
# 目录：改回 Medium，并让此后新建的文件继承 Medium。
& icacls.exe $root /setintegritylevel '(OI)(CI)Medium' | Out-Null
if ($LASTEXITCODE -ne 0) { throw '无法修改目录完整性标签。' }

# 可执行文件：文件的 ACL 里可能有沙箱账号，直接改标签会被拒绝；
# 交给 git 重写一份（内容不变，哈希不变），新文件继承目录的 Medium。
if ((Get-Integrity $exe) -eq 'Low') {
    $git = (Get-Command git.exe -ErrorAction SilentlyContinue).Source
    if (-not $git) { $git = 'C:\Program Files\Git\bin\git.exe' }
    if (-not (Test-Path -LiteralPath $git)) { throw '找不到 git，无法重写 PerfCollect.exe；请手动删除后 git checkout -- PerfCollect.exe' }
    & icacls.exe $exe /setintegritylevel 'Medium' 2>&1 | Out-Null
    if ((Get-Integrity $exe) -eq 'Low') {
        Remove-Item -LiteralPath $exe -Force
        & $git -C $root checkout -- 'PerfCollect.exe'
        if ($LASTEXITCODE -ne 0) { throw 'git checkout 未能恢复 PerfCollect.exe。' }
    }
}

Write-Output '修复后：'
$ok = $true
foreach ($item in @(@{ Name = '目录'; Path = $root }, @{ Name = 'PerfCollect.exe'; Path = $exe })) {
    if (-not (Test-Path -LiteralPath $item.Path)) { continue }
    $level = Get-Integrity $item.Path
    Write-Output ("  {0,-18} {1}" -f $item.Name, $level)
    if ($level -eq 'Low') { $ok = $false }
}
if (-not $ok) { throw '修复未完成：仍有低完整性对象。' }
Write-Output '完整性已恢复为 Medium。'
