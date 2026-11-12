param([string]$OutputPath = (Join-Path (Split-Path -Parent $PSScriptRoot) 'PerfCollect.exe'), [string]$LlvmBin = $env:PERFCOLLECT_LLVM_BIN, [switch]$TestArtifact)
$ErrorActionPreference = 'Stop'
if (-not $LlvmBin) {
    $found = Get-Command clang.exe -ErrorAction SilentlyContinue
    if ($found) { $LlvmBin = Split-Path -Parent $found.Source }
    else { $LlvmBin = Join-Path $env:ProgramFiles 'LLVM\bin' }
}
$compiler = Join-Path $LlvmBin 'clang.exe'
$linker = Join-Path $LlvmBin 'lld-link.exe'
$resourceCompiler = Join-Path $LlvmBin 'llvm-rc.exe'
if (-not (Test-Path $compiler) -or -not (Test-Path $linker) -or -not (Test-Path $resourceCompiler)) { throw 'LLVM clang.exe, lld-link.exe and llvm-rc.exe are required to rebuild the launcher. Set PERFCOLLECT_LLVM_BIN.' }
$OutputPath = [IO.Path]::GetFullPath($OutputPath)
$outputRoot = [IO.Path]::GetDirectoryName($OutputPath)
$buildRoot = Join-Path $outputRoot ('.launcher-build-' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $buildRoot | Out-Null
try {
    $exports = @{
        kernel32 = @('GetModuleFileNameW','GetCommandLineW','GetSystemDirectoryW','GetEnvironmentVariableW','SetEnvironmentVariableW','GetFileAttributesW','CreateDirectoryW','CreateFileW','CreateProcessW','WaitForSingleObject','GetExitCodeProcess','CloseHandle','GetLastError','GetFileSize','SetFilePointer','ReadFile','MultiByteToWideChar','ExitProcess')
        bcrypt = @('BCryptOpenAlgorithmProvider','BCryptCreateHash','BCryptHashData','BCryptFinishHash','BCryptDestroyHash','BCryptCloseAlgorithmProvider')
        user32 = @('MessageBoxW')
    }
    foreach ($library in $exports.Keys) {
        $definition = Join-Path $buildRoot ($library + '.def')
        [IO.File]::WriteAllText($definition, "LIBRARY $library.dll`nEXPORTS`n" + ($exports[$library] -join "`n"))
        & $linker /dll /noentry /machine:x64 "/def:$definition" "/out:$buildRoot\$library.dll" "/implib:$buildRoot\$library.lib"
        if ($LASTEXITCODE -ne 0) { throw 'Import library build failed.' }
    }
    $source = Join-Path $PSScriptRoot 'desktop_launcher\launcher.c'
    $icon = (Join-Path $PSScriptRoot 'desktop_launcher\perfcollect.ico').Replace('\','/')
    $resource = Join-Path $buildRoot 'launcher.rc'
    [IO.File]::WriteAllText($resource, '1 ICON "' + $icon + '"')
    & $resourceCompiler "/fo$buildRoot\launcher.res" $resource
    if ($LASTEXITCODE -ne 0) { throw 'Launcher icon build failed.' }
    & $compiler --target=x86_64-pc-windows-msvc -Os -Wall -Wextra -Werror -ffreestanding -fno-stack-protector -c $source -o "$buildRoot\launcher.obj"
    if ($LASTEXITCODE -ne 0) { throw 'Launcher compile failed.' }
    & $linker /entry:entry /subsystem:windows /machine:x64 /nodefaultlib /dynamicbase /nxcompat /timestamp:0 "/out:$buildRoot\PerfCollect.exe" "$buildRoot\launcher.obj" "$buildRoot\launcher.res" "$buildRoot\kernel32.lib" "$buildRoot\user32.lib" "$buildRoot\bcrypt.lib"
    if ($LASTEXITCODE -ne 0) { throw 'Launcher link failed.' }
    # Retain the existing launcher's security descriptor. Replacing the file with
    # a temporary workspace file can reintroduce an inherited Low integrity label.
    [IO.File]::WriteAllBytes($OutputPath, [IO.File]::ReadAllBytes("$buildRoot\PerfCollect.exe"))
    $permissions = & icacls.exe $OutputPath
    if ($permissions -match 'S-1-16-4096|Low Mandatory Level') {
        if (-not $TestArtifact) { throw 'Build output has Low integrity and is not a usable launcher. Build in a normal user directory; do not give this artifact to users.' }
    }
} finally {
    $resolvedBuild = [IO.Path]::GetFullPath($buildRoot)
    if ([IO.Path]::GetDirectoryName($resolvedBuild) -ne $outputRoot -or [IO.Path]::GetFileName($resolvedBuild) -notlike '.launcher-build-*') { throw 'Unexpected build cleanup path.' }
    if (Test-Path -LiteralPath $resolvedBuild) { Remove-Item -LiteralPath $resolvedBuild -Recurse -Force }
}

# 重建后把下面三个哈希同步进 tools/desktop_launcher/artifact-pins.json，
# 否则 tests/test_public_launcher.py 与 tools/make_zip.py 都会拦下这次改动。
$pinSources = [ordered]@{
    'PerfCollect.exe' = $OutputPath
    'launcher.c'      = (Join-Path $PSScriptRoot 'desktop_launcher\launcher.c')
    'perfcollect.ico' = (Join-Path $PSScriptRoot 'desktop_launcher\perfcollect.ico')
}
Write-Output 'artifact-pins.json:'
foreach ($pinName in $pinSources.Keys) {
    $pinBytes = [IO.File]::ReadAllBytes($pinSources[$pinName])
    if ($pinName -eq 'launcher.c') {
        $pinText = [Text.Encoding]::UTF8.GetString($pinBytes) -replace "`r`n", "`n"
        $pinBytes = [Text.Encoding]::UTF8.GetBytes($pinText)
    }
    $pinSha = [Security.Cryptography.SHA256]::Create().ComputeHash($pinBytes)
    Write-Output ('  "{0}": "{1}",' -f $pinName, (($pinSha | ForEach-Object { $_.ToString('x2') }) -join ''))
}
