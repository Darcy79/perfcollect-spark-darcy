param([string]$PublicRoot = (Split-Path -Parent $PSScriptRoot), [switch]$Diagnose)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$prepareLock = $null
$progress = $null
$firstSetup = 'desktop'
try {
    $workspaceRoot = (Resolve-Path -LiteralPath $PublicRoot).ProviderPath
    . (Join-Path $PSScriptRoot 'desktop_runtime.ps1')
    $base = Join-Path $env:LOCALAPPDATA 'PerfCollect'
    $logRoot = Join-Path $base 'desktop'
    $runtimeRoot = Join-Path $base 'runtimes'
    $env:PYTHONUTF8 = '1'
    $env:PYTHONIOENCODING = 'utf-8'
    $env:UV_CACHE_DIR = Join-Path $base 'desktop-cache'
    Set-Location -LiteralPath $workspaceRoot
    if (-not $Diagnose) {
        # Never start downloading on an interactive cold launch without consent.
        if ($env:PERFCOLLECT_LAUNCHER_QUIET -eq '1' -or
            -not [Environment]::UserInteractive -or [Diagnostics.Process]::GetCurrentProcess().SessionId -eq 0 -or
            ([Environment]::GetCommandLineArgs() -match '^-NonI')) {
            throw 'Interactive confirmation is required. No workbench components were installed.'
        }
        . (Join-Path $PSScriptRoot 'desktop_progress.ps1')
        $progress = Start-DesktopProgress
        $firstSetup = Wait-DesktopSelection $progress
        if ($firstSetup -eq 'exit') { exit 0 }
    }
    while ($true) {
        try {
            New-Item -ItemType Directory -Path $logRoot,$runtimeRoot -Force | Out-Null
            Set-DesktopPhase 'check'
            $deadline = [DateTime]::UtcNow.AddMinutes(10)
            while (-not $prepareLock) {
                try { $prepareLock = [IO.File]::Open((Join-Path $runtimeRoot 'desktop-prepare.lock'), 'OpenOrCreate', 'ReadWrite', 'None') }
                catch [IO.IOException] {
                    if ([DateTime]::UtcNow -gt $deadline) { throw 'Another desktop preparation is still running. Retry after it completes.' }
                    Set-DesktopPhase 'waiting'
                    Start-Sleep -Milliseconds 500
                }
            }
            # Neither a running window nor a retry prompt may hold this lock.
            try {
                Set-DesktopPhase 'check'
                Write-Output 'Preparing desktop runtime...'
                Ensure-DesktopWebView $runtimeRoot
                $python = Get-DesktopPython $workspaceRoot $runtimeRoot
            } finally { $prepareLock.Dispose(); $prepareLock = $null }
            break
        } catch {
            if (-not $progress) { throw }
            [Console]::Error.WriteLine($_.Exception.Message)
            $action = Wait-DesktopRetry $progress $_.Exception.Message
            if ($action -eq 'exit') { exit 0 } # User dismissed the error; avoid a second native dialog.
            if ($action -ne 'retry') { throw }
        }
    }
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
    if ($firstSetup -cin @('android','ios','harmonyos')) {
        $info.Arguments += " --first-setup $firstSetup"
    }
    $info.WorkingDirectory = $workspaceRoot
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $process = [Diagnostics.Process]::Start($info)
    if ($progress) {
        Set-DesktopPhase 'ready'
        Stop-DesktopProgress $progress
        $progress = $null
    }
    $process.WaitForExit()
    if ($process.ExitCode -ne 0) {
        throw "Window launch failed (exit $($process.ExitCode)). See desktop.log under $logRoot."
    }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
} finally {
    if ($prepareLock) { $prepareLock.Dispose() }
    if ($progress) { Stop-DesktopProgress $progress }
}
