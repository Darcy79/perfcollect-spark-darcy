param(
    [Parameter(Mandatory = $true)][string]$PythonPath,
    [Parameter(Mandatory = $true)][string]$PublicRoot,
    [string]$IosSourceRoot = (Split-Path -Parent $PSScriptRoot),
    [switch]$CheckOnly
)

# Internal dependency of the unified public launcher; not a separate iOS UI.
# No installation, uv environment resolution, network configuration or SDK imports here.
# The public application is launched only after a successful static environment gate.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$iosPython = (Resolve-Path -LiteralPath $PythonPath).ProviderPath
$iosSource = (Resolve-Path -LiteralPath $IosSourceRoot).ProviderPath
$publicSource = (Resolve-Path -LiteralPath $PublicRoot).ProviderPath
$gateScript = Join-Path $iosSource 'run_ios.py'
$mainScript = Join-Path $publicSource 'collector\main.py'
if (-not (Test-Path -LiteralPath $iosPython -PathType Leaf)) { throw 'PythonPath must identify a Python executable.' }
if (-not (Test-Path -LiteralPath $gateScript -PathType Leaf)) { throw 'iOS source launcher missing.' }
if (-not (Test-Path -LiteralPath $mainScript -PathType Leaf)) { throw 'Public collector/main.py missing.' }
$previousSource = [Environment]::GetEnvironmentVariable('PERFCOLLECT_IOS_SOURCE', 'Process')
$launchCode = 0
try {
    $env:PERFCOLLECT_IOS_SOURCE = $iosSource
    if ($CheckOnly) {
        & $iosPython -B $gateScript environment --require-distribution openpyxl
        $launchCode = $LASTEXITCODE
    } else {
        # Selecting iOS performs the static gate before device discovery.
        Push-Location (Split-Path -Parent $mainScript)
        try {
            & $iosPython -B $mainScript --web
            $launchCode = $LASTEXITCODE
        }
        finally { Pop-Location }
    }
}
finally {
    if ($null -eq $previousSource) {
        Remove-Item -LiteralPath 'Env:PERFCOLLECT_IOS_SOURCE' -ErrorAction SilentlyContinue
    }
    else { $env:PERFCOLLECT_IOS_SOURCE = $previousSource }
}
exit $launchCode
