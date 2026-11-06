param(
    [string]$PublicRoot = (Split-Path -Parent $PSScriptRoot),
    [string]$IosSourceRoot = $env:PERFCOLLECT_IOS_SOURCE,
    [string]$PythonPath = $env:PERFCOLLECT_IOS_PYTHON,
    [ValidateSet('minimal', 'sdk_standard_paced_bounded', 'sdk_standard_paced_stream', 'ios_app_frames_180s', 'ios_app_frames_receive_25s', 'continuous_metrics_v1', 'continuous_metrics_v1_60s', 'continuous_metrics_v1_10m', 'continuous_metrics_v1_30m', 'continuous_metrics_v1_60m')]
    [string]$CaptureProfile = 'continuous_metrics_v1',
    [switch]$CheckOnly
)

# Use the backend-owned locked environment; never install into the Android runtime.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
try {
    $workspaceRoot = (Resolve-Path -LiteralPath $PublicRoot).ProviderPath
    if ([string]::IsNullOrWhiteSpace($IosSourceRoot)) {
        $IosSourceRoot = Join-Path $workspaceRoot 'platforms/ios'
    }
    $iosRoot = (Resolve-Path -LiteralPath $IosSourceRoot).ProviderPath
    if ([string]::IsNullOrWhiteSpace($PythonPath)) {
        $PythonPath = Join-Path $iosRoot '.venv-ios\Scripts\python.exe'
    }
    $pythonExecutable = (Resolve-Path -LiteralPath $PythonPath).ProviderPath
    $backendLauncher = Join-Path $iosRoot 'deployment\start-public-ios.ps1'
    if (-not (Test-Path -LiteralPath $backendLauncher -PathType Leaf)) {
        throw 'iOS deployment/start-public-ios.ps1 missing; complete the iOS backend environment first.'
    }
    $previousProfile = [Environment]::GetEnvironmentVariable('PERFCOLLECT_IOS_CAPTURE_PROFILE', 'Process')
    try {
        $env:PERFCOLLECT_IOS_CAPTURE_PROFILE = $CaptureProfile
        if (-not $CheckOnly) {
            Write-Host ('[INFO] iOS capture profile: ' + $CaptureProfile)
            if ($CaptureProfile -eq 'ios_app_frames_180s') {
                Write-Host '[INFO] Experimental process/object FPS: 180s; CPU/memory are preparation observations only.'
            }
            if ($CaptureProfile -eq 'ios_app_frames_receive_25s') {
                Write-Host '[INFO] Explicit 25s receive diagnostic; records transport provenance, not an FPS stability pass.'
            }
            if ($CaptureProfile -eq 'sdk_standard_paced_stream') {
                if ($env:PERFCOLLECT_IOS_STREAM_WINDOW -eq 'short') {
                    Write-Host '[INFO] Persistent short test: 3 observations / 15s; per-point delivery.'
                } else {
                    Write-Host '[INFO] Persistent controlled test: 60s window, up to 120 observations; per-point CPU/memory/disk counters.'
                }
            }
        }
        if ($CheckOnly) {
            & $backendLauncher -PythonPath $pythonExecutable -PublicRoot $workspaceRoot -IosSourceRoot $iosRoot -CheckOnly
            $launchCode = $LASTEXITCODE
        } else {
            # The public preparation gate validates iOS before discovery; the
            # workstation can show its initial page without blocking on it.
            $previousSource = $env:PERFCOLLECT_IOS_SOURCE
            $env:PERFCOLLECT_IOS_SOURCE = $iosRoot
            Push-Location (Join-Path $workspaceRoot 'collector')
            try {
                & $pythonExecutable -B main.py --web
                $launchCode = $LASTEXITCODE
            }
            finally {
                Pop-Location
                $env:PERFCOLLECT_IOS_SOURCE = $previousSource
            }
        }
    }
    finally {
        if ($null -eq $previousProfile) {
            Remove-Item -LiteralPath 'Env:PERFCOLLECT_IOS_CAPTURE_PROFILE' -ErrorAction SilentlyContinue
        }
        else { $env:PERFCOLLECT_IOS_CAPTURE_PROFILE = $previousProfile }
    }
    exit $launchCode
}
catch {
    Write-Error ('iOS workspace launch failed: ' + $_.Exception.Message)
    exit 1
}
