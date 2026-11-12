param([string]$PublicRoot = (Split-Path -Parent $PSScriptRoot), [switch]$Diagnose)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$prepareLock = $null
try {
    $workspaceRoot = (Resolve-Path -LiteralPath $PublicRoot).ProviderPath
    . (Join-Path $PSScriptRoot 'desktop_runtime.ps1')
    $base = Join-Path $env:LOCALAPPDATA 'PerfCollect'
    $logRoot = Join-Path $base 'desktop'
    $runtimeRoot = Join-Path $base 'runtimes'
    New-Item -ItemType Directory -Path $logRoot,$runtimeRoot -Force | Out-Null
    $env:PYTHONUTF8 = '1'
    $env:PYTHONIOENCODING = 'utf-8'
    $env:UV_CACHE_DIR = Join-Path $base 'desktop-cache'
    Set-Location -LiteralPath $workspaceRoot
    # Only serialize preparation. A running window must not hold this lock.
    $deadline = [DateTime]::UtcNow.AddMinutes(10)
    while (-not $prepareLock) {
        try { $prepareLock = [IO.File]::Open((Join-Path $runtimeRoot 'desktop-prepare.lock'), 'OpenOrCreate', 'ReadWrite', 'None') }
        catch [IO.IOException] {
            if ([DateTime]::UtcNow -gt $deadline) { throw 'Another desktop preparation is still running. Retry after it completes.' }
            Start-Sleep -Milliseconds 500
        }
    }
    try {
        Write-Output 'Preparing desktop runtime...'
        Ensure-DesktopWebView $runtimeRoot
        $python = Get-DesktopPython $workspaceRoot $runtimeRoot
    } finally { $prepareLock.Dispose(); $prepareLock = $null }
    if ($Diagnose) {
        Invoke-DesktopCommand $python @('-c','import webview; import clr; import openpyxl')
        Write-Output 'Desktop runtime ready. Dependency imports and WebView2 checks passed.'
        exit 0
    }
    $pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
    # uv's venv trampoline may be a console executable even when named pythonw.
    # CREATE_NO_WINDOW suppresses that console without applying SW_HIDE to the GUI.
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $pythonw
    $info.Arguments = 'collector/desktop.py'
    $info.WorkingDirectory = $workspaceRoot
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $process = [Diagnostics.Process]::Start($info)
    $process.WaitForExit()
    if ($process.ExitCode -ne 0) {
        throw "Window launch failed (exit $($process.ExitCode)). See desktop.log under $logRoot."
    }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
} finally {
    if ($prepareLock) { $prepareLock.Dispose() }
}
