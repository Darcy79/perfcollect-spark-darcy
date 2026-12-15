# Called by the desktop to prepare its optional USB capture interpreter.
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '..\..\..\tools\desktop_runtime.ps1')
$iosSource = Join-Path (Split-Path -Parent $PSScriptRoot) 'src'
$lock = Join-Path $PSScriptRoot 'requirements-windows-ios-py312.lock'
$localRoot = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { [Environment]::GetFolderPath('UserProfile') }
$runtimeRoot = [IO.Path]::GetFullPath((Join-Path $localRoot 'PerfCollect\runtimes'))
[void][IO.Directory]::CreateDirectory($runtimeRoot)
$runtimeRoot = (Resolve-Path -LiteralPath $runtimeRoot).ProviderPath
$runtime = Join-Path $runtimeRoot 'ios-py312'
$staging = Join-Path $runtimeRoot 'iu-312'
$rollback = "$runtime.rollback"
$python = Join-Path $runtime 'Scripts\python.exe'
$marker = Join-Path $runtime 'ready.sha256'
$log = "$runtime.prepare.log"

$check = @'
import sys
import sysconfig

if (sys.implementation.name != 'cpython' or sys.version_info[:2] != (3, 12)
        or sys.version_info.releaselevel != 'final' or sysconfig.get_platform() != 'win-amd64'
        or sys.prefix == sys.base_prefix):
    raise RuntimeError('iOS USB requires a Windows x64 CPython 3.12 virtual environment')
sys.path.insert(0, sys.argv[1])
from perfcollectios.runtime_check import worker_selftest
worker_selftest()
import openpyxl
print('iOS USB static environment, SDK import and openpyxl checks passed.')
'@

function Write-UsbLog([string]$Message) {
    [IO.File]::AppendAllText($log, $Message + [Environment]::NewLine)
}

function Invoke-UsbCommand([string]$Executable, [string[]]$Arguments) {
    # Windows PowerShell can wrap native stderr writes as error records. uv
    # writes normal progress there, so use the native exit code for failure.
    $ErrorActionPreference = 'Continue'
    $PSNativeCommandUseErrorActionPreference = $false
    Invoke-DesktopCommand $Executable $Arguments 2>&1 | ForEach-Object { Write-UsbLog ([string]$_) }
}

function Invoke-UsbGate([string]$Interpreter) {
    Write-UsbLog "Checking $Interpreter"
    Invoke-UsbCommand $Interpreter @('-I', '-B', '-c', $check, $iosSource)
}

function Assert-UsbDirectory([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $item = Get-Item -LiteralPath $Path -Force
    if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        (Split-Path -Parent $item.FullName) -ine $runtimeRoot) {
        throw "Unexpected iOS USB runtime path: $Path"
    }
}

function Clear-UsbDirectory([string]$Path) {
    Assert-UsbDirectory $Path
    if (Test-Path -LiteralPath $Path) { Remove-Item -LiteralPath $Path -Recurse -Force }
}

function Test-UsbReady {
    if (-not (Test-Path -LiteralPath $python -PathType Leaf) -or
        -not (Test-Path -LiteralPath $marker -PathType Leaf) -or
        [IO.File]::ReadAllText($marker).Trim() -cne $digest) { return $false }
    try {
        Invoke-UsbGate $python
        return $true
    } catch {
        Write-UsbLog "Existing iOS USB runtime check failed: $($_.Exception.Message)"
        return $false
    }
}

try {
    $guard = [IO.File]::Open("$runtime.install.lock", [IO.FileMode]::OpenOrCreate,
        [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
} catch [IO.IOException] {
    [Console]::Error.WriteLine('Could not acquire the iOS USB installation lock. Retry after the other preparation finishes.')
    exit 1
}

try {
    [IO.File]::WriteAllText($log, "Preparing iOS USB runtime at $([DateTimeOffset]::Now.ToString('o'))" +
        [Environment]::NewLine)
    $digest = Get-DesktopHash $lock
    Assert-UsbDirectory $runtime
    Assert-UsbDirectory $rollback
    Clear-UsbDirectory $staging
    if ((Test-Path -LiteralPath $rollback) -and -not (Test-Path -LiteralPath $marker -PathType Leaf)) {
        # If publication was interrupted before ready.sha256, restore the
        # previous environment before any download or retry.
        if (Test-Path -LiteralPath $runtime) { [IO.Directory]::Move($runtime, $staging) }
        [IO.Directory]::Move($rollback, $runtime)
        Clear-UsbDirectory $staging
    }
    Write-SetupStage 'check'
    if (-not (Test-UsbReady)) {
        Write-SetupStage 'runtime'
        $uv = Resolve-DesktopUv $runtimeRoot
        Invoke-UsbCommand $uv @('--no-config', 'venv', '--relocatable', '--managed-python',
            '--python', 'cpython-3.12-windows-x86_64-none', $staging)
        $stagedPython = Join-Path $staging 'Scripts\python.exe'
        Write-SetupStage 'components'
        Invoke-UsbCommand $uv @('--no-config', 'pip', 'sync', '--python', $stagedPython,
            '--default-index', 'https://pypi.org/simple', '--require-hashes', '--no-build', '--link-mode', 'copy', $lock)
        Write-SetupStage 'validate'
        Invoke-UsbGate $stagedPython
        if ((Get-DesktopHash $lock) -cne $digest) { throw 'The iOS USB dependency lock changed during preparation.' }

        Clear-UsbDirectory $rollback
        $previous = Test-Path -LiteralPath $runtime
        if ($previous) { [IO.Directory]::Move($runtime, $rollback) }
        $installed = $false
        try {
            [IO.Directory]::Move($staging, $runtime)
            $installed = $true
            Invoke-UsbGate $python
            if ((Get-DesktopHash $lock) -cne $digest) { throw 'The iOS USB dependency lock changed during publication.' }
            $pending = Join-Path $runtime 'ready.pending'
            [IO.File]::WriteAllText($pending, $digest)
            [IO.File]::Move($pending, $marker)
        } catch {
            if ($installed) { [IO.Directory]::Move($runtime, $staging) }
            if ($previous) { [IO.Directory]::Move($rollback, $runtime) }
            throw
        }
    }
    try { Clear-UsbDirectory $rollback }
    catch { Write-UsbLog "Could not remove the previous runtime directory. $($_.Exception.Message)" }
    Write-UsbLog "Ready: $python"
    Write-Output $python
    exit 0
} catch {
    $failure = $_.Exception.Message
    try { Write-UsbLog "Preparation failed: $failure" } catch { }
    [Console]::Error.WriteLine("iOS USB preparation failed. See $log. $failure")
    exit 1
} finally {
    try {
        try { Clear-UsbDirectory $staging }
        catch { Write-UsbLog "Could not remove the staging directory. $($_.Exception.Message)" }
    } finally { $guard.Dispose() }
}
