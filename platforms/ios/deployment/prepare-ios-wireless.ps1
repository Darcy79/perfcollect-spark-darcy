param(
    [string]$UvPath
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$lock = Join-Path $PSScriptRoot 'requirements-windows-ios-py314.lock'
$iosSource = Join-Path (Split-Path -Parent $PSScriptRoot) 'src'
$desktopRuntime = Join-Path $PSScriptRoot '..\..\..\tools\desktop_runtime.ps1'
. $desktopRuntime

if ([string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) { throw 'LOCALAPPDATA is required.' }
$runtimeRoot = [IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA 'PerfCollect\runtimes'))
[void][IO.Directory]::CreateDirectory($runtimeRoot)
$runtimeRoot = (Resolve-Path -LiteralPath $runtimeRoot).ProviderPath
$runtime = Join-Path $runtimeRoot 'ios-wireless-py314'
$rollback = "$runtime.rollback"
# Keep the staging path short for SDK modules with deeply nested names.
$staging = Join-Path $runtimeRoot ('iw-' + [Guid]::NewGuid().ToString('N').Substring(0, 8))
$pythonRelative = 'Scripts\python.exe'
$marker = Join-Path $runtime 'ready.sha256'
$digest = Get-DesktopHash $lock

$check = @'
import sys
import sysconfig

if sys.implementation.name != 'cpython' or sys.version_info[:2] != (3, 14):
    raise RuntimeError('iOS wireless requires CPython 3.14')
if sys.version_info.releaselevel != 'final' or sysconfig.get_platform() != 'win-amd64':
    raise RuntimeError('iOS wireless requires stable Windows x64 CPython')
sys.path.insert(0, sys.argv[1])
from perfcollectios.runtime_check import worker_selftest
result = worker_selftest(remote_pairing=True)
wireless = result['data']['remote_pairing']
if not result['ok'] or not wireless['ready'] or wireless['tls_psk'] != 'native':
    raise RuntimeError('iOS wireless SDK and native TLS-PSK selftest did not pass')
print('iOS wireless SDK and native TLS-PSK selftest passed.')
'@

function Invoke-WirelessSelftest([string]$Python) {
    Invoke-DesktopCommand $Python @('-I', '-B', '-c', $check, $iosSource) | Out-Host
}

function Test-WirelessRuntime {
    $python = Join-Path $runtime $pythonRelative
    if (-not (Test-Path -LiteralPath $python -PathType Leaf) -or
        -not (Test-Path -LiteralPath $marker -PathType Leaf) -or
        [IO.File]::ReadAllText($marker).Trim() -cne $digest) { return $false }
    try { Invoke-WirelessSelftest $python }
    catch { return $false }
    return $true
}

function Assert-OwnedDirectory([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $item = Get-Item -LiteralPath $Path -Force
    if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        (Split-Path -Parent $item.FullName) -ine $runtimeRoot) {
        throw "Unexpected iOS wireless runtime path: $Path"
    }
}

function Clear-OwnedDirectory([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return }
    Assert-OwnedDirectory $Path
    try { Remove-Item -LiteralPath $Path -Recurse -Force }
    catch { Write-Warning "Could not clean the owned iOS wireless directory $Path. $($_.Exception.Message)" }
}

try {
    $guard = [IO.File]::Open("$runtime.install.lock", [IO.FileMode]::OpenOrCreate,
        [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
}
catch [IO.IOException] {
    throw "Could not acquire the iOS wireless installation lock. Check whether preparation is already running. $($_.Exception.Message)"
}

try {
    Assert-OwnedDirectory $runtime
    Assert-OwnedDirectory $rollback
    if ((Test-Path -LiteralPath $rollback) -and -not (Test-Path -LiteralPath $marker)) {
        # Recover an interrupted publication before preparing another environment.
        if (Test-Path -LiteralPath $runtime) { [IO.Directory]::Move($runtime, $staging) }
        [IO.Directory]::Move($rollback, $runtime)
        Clear-OwnedDirectory $staging
    }
    Write-SetupStage 'check'
    if (Test-WirelessRuntime) {
        Clear-OwnedDirectory $rollback
        Write-Output (Join-Path $runtime $pythonRelative)
        return
    }

    Write-SetupStage 'runtime'
    if ($UvPath) {
        $uv = (Resolve-Path -LiteralPath $UvPath).ProviderPath
    } else {
        $uv = Resolve-DesktopUv $runtimeRoot
    }
    Invoke-DesktopCommand $uv @('--no-config', 'venv', '--relocatable', '--managed-python',
        '--python', 'cpython-3.14-windows-x86_64-none', $staging) | Out-Host
    $stagedPython = Join-Path $staging $pythonRelative
    Write-SetupStage 'components'
    Invoke-DesktopCommand $uv @('--no-config', 'pip', 'sync', '--python', $stagedPython,
        '--default-index', 'https://pypi.org/simple', '--require-hashes', '--no-build', '--link-mode', 'copy', $lock) | Out-Host
    Write-SetupStage 'validate'
    Invoke-WirelessSelftest $stagedPython
    if ((Get-DesktopHash $lock) -cne $digest) { throw 'The iOS wireless dependency lock changed during preparation.' }
    [IO.File]::WriteAllText((Join-Path $staging 'ready.pending'), $digest)

    Clear-OwnedDirectory $rollback
    $previous = Test-Path -LiteralPath $runtime
    if ($previous) { [IO.Directory]::Move($runtime, $rollback) }
    $publishedPython = Join-Path $runtime $pythonRelative
    $installed = $false
    try {
        [IO.Directory]::Move($staging, $runtime)
        $installed = $true
        Invoke-WirelessSelftest $publishedPython
        [IO.File]::Move((Join-Path $runtime 'ready.pending'), $marker)
    }
    catch {
        if ($installed) { [IO.Directory]::Move($runtime, $staging) }
        if ($previous) { [IO.Directory]::Move($rollback, $runtime) }
        throw
    }
    Clear-OwnedDirectory $rollback
    Write-Output $publishedPython
}
finally {
    try { Clear-OwnedDirectory $staging }
    finally { $guard.Dispose() }
}
