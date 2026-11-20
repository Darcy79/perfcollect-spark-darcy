param(
    [string]$PublicRoot = (Split-Path -Parent $PSScriptRoot),
    [string]$IosSourceRoot = $env:PERFCOLLECT_IOS_SOURCE,
    [string]$PythonPath = $env:PERFCOLLECT_IOS_PYTHON,
    [ValidateSet('manual', 'continuous_metrics_v1', 'continuous_metrics_v1_60s', 'continuous_metrics_v1_10m', 'continuous_metrics_v1_30m', 'continuous_metrics_v1_60m')]
    [string]$CaptureProfile = 'manual',
    [switch]$CheckOnly
)

# Use the backend-owned locked environment; never install into the Android runtime.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
try {
    $workspaceRoot = (Resolve-Path -LiteralPath $PublicRoot).ProviderPath
    $useDefaultSource = [string]::IsNullOrWhiteSpace($IosSourceRoot)
    if ([string]::IsNullOrWhiteSpace($IosSourceRoot)) {
        $IosSourceRoot = Join-Path $workspaceRoot 'platforms/ios'
    }
    $iosRoot = (Resolve-Path -LiteralPath $IosSourceRoot).ProviderPath
    if ([string]::IsNullOrWhiteSpace($PythonPath)) {
        $PythonPath = Join-Path $iosRoot '.venv-ios\Scripts\python.exe'
        $userRuntime = Join-Path $env:LOCALAPPDATA 'PerfCollect\runtimes\ios-py312'
        $runtimeMarker = Join-Path $userRuntime 'ready.sha256'
        if ($useDefaultSource -and (Test-Path -LiteralPath $runtimeMarker -PathType Leaf)) {
            $lock = Join-Path $iosRoot 'deployment\requirements-windows-ios-py312.lock'
            $sha = [Security.Cryptography.SHA256]::Create()
            try {
                $lf = [IO.File]::ReadAllText($lock).Replace("`r`n", "`n")
                $digests = foreach ($content in @($lf, $lf.Replace("`n", "`r`n"))) {
                    [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($content))).Replace('-', '')
                }
            }
            finally { $sha.Dispose() }
            if ([IO.File]::ReadAllText($runtimeMarker).Trim() -notin $digests) {
                throw 'Prepared user iOS environment does not match the dependency lock. Revalidate it or select PERFCOLLECT_IOS_PYTHON explicitly.'
            }
            $PythonPath = Join-Path $userRuntime 'Scripts\python.exe'
        }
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
        }
        if ($CheckOnly) {
            & $backendLauncher -PythonPath $pythonExecutable -PublicRoot $workspaceRoot -IosSourceRoot $iosRoot -CheckOnly
            $launchCode = $LASTEXITCODE
        } else {
            # The public preparation gate validates iOS before discovery; the
            # workstation can show its initial page without blocking on it.
            $previousSource = $env:PERFCOLLECT_IOS_SOURCE
            $previousPython = $env:PERFCOLLECT_IOS_PYTHON
            $env:PERFCOLLECT_IOS_SOURCE = $iosRoot
            $env:PERFCOLLECT_IOS_PYTHON = $pythonExecutable
            Push-Location (Join-Path $workspaceRoot 'collector')
            $previousEncoding = $env:PYTHONIOENCODING
            try {
                $env:PYTHONIOENCODING = [Console]::OutputEncoding.WebName
                $opened = $false
                & $pythonExecutable -u -B main.py --web --no-browser | ForEach-Object {
                    Write-Host $_
                    if (-not $opened -and $_ -match '^\[\+\].*?http://127\.0\.0\.1:(\d{1,5})/') {
                        $url = "http://127.0.0.1:$($Matches[1])/"
                        $opened = $true
                        try {
                            Write-Host "[INFO] Opening dashboard in default browser: $url"
                            Start-Process -FilePath $url -WindowStyle Normal -ErrorAction Stop
                        } catch { Write-Warning "Open $url in your browser. $($_.Exception.Message)" }
                    }
                }
                $launchCode = $LASTEXITCODE
            }
            finally {
                $env:PYTHONIOENCODING = $previousEncoding
                Pop-Location
                $env:PERFCOLLECT_IOS_SOURCE = $previousSource
                $env:PERFCOLLECT_IOS_PYTHON = $previousPython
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
