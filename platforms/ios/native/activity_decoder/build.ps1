param(
 [Parameter(Mandatory = $true)][string]$Toolchain,
 [string]$OutputDirectory = "$PSScriptRoot/build"
)
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force -Path $OutputDirectory | Out-Null
$pythonPath = Join-Path $PSScriptRoot '../../.venv-ios/Scripts/python.exe'
& $pythonPath -B "$PSScriptRoot/build.py" --toolchain $Toolchain --output $OutputDirectory
if ($LASTEXITCODE -ne 0) { throw 'Native C build failed' }
