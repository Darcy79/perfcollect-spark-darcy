# Runtime preparation is per-user and does not change PATH, iOS, or Android environments.
function Get-DesktopHash([string]$Path) {
    $sha = [Security.Cryptography.SHA256]::Create()
    $stream = [IO.File]::OpenRead($Path)
    try { return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-','').ToLowerInvariant() }
    finally { $stream.Dispose(); $sha.Dispose() }
}
function Receive-DesktopFile([string]$Uri, [string]$Destination) {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    try { Invoke-WebRequest -Uri $Uri -OutFile $Destination -UseBasicParsing -TimeoutSec 120 }
    catch { throw "Could not download a required runtime from $Uri. Check the network/proxy and retry. $($_.Exception.Message)" }
}
function Resolve-DesktopUv([string]$RuntimeRoot) {
    $version = '0.11.16'
    $folder = Join-Path $RuntimeRoot "uv-$version"
    $binary = Join-Path $folder 'uv.exe'
    if (Test-Path -LiteralPath $binary) { return $binary }
    $existing = Get-Command uv.exe -ErrorAction SilentlyContinue
    if ($existing) { return $existing.Source }
    New-Item -ItemType Directory -Path $folder -Force | Out-Null
    $archive = Join-Path $folder 'uv.zip'
    Receive-DesktopFile "https://github.com/astral-sh/uv/releases/download/$version/uv-x86_64-pc-windows-msvc.zip" $archive
    if ((Get-DesktopHash $archive) -ne 'dd9d6d6554bfab265bfa98aa8e8a406c5c3a7b97582f93de1f4d48d9154a0395') {
        Remove-Item -LiteralPath $archive -Force
        throw 'The uv download failed SHA-256 verification. Retry the preparation.'
    }
    [void][Reflection.Assembly]::LoadWithPartialName('System.IO.Compression.FileSystem')
    [IO.Compression.ZipFile]::ExtractToDirectory($archive, $folder)
    Remove-Item -LiteralPath $archive -Force
    if (-not (Test-Path -LiteralPath $binary)) { throw 'The verified uv archive does not contain uv.exe.' }
    return $binary
}
function Test-DesktopWebView {
    foreach ($key in @(
        'HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',
        'HKCU:\Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}')) {
        $item = Get-ItemProperty -LiteralPath $key -Name pv -ErrorAction SilentlyContinue
        $version = $null
        if ($item -and [version]::TryParse([string]$item.pv, [ref]$version) -and $version -gt [version]'0.0.0.0') { return $true }
    }
    return $false
}
function Ensure-DesktopWebView([string]$RuntimeRoot) {
    if (Test-DesktopWebView) { return }
    $installer = Join-Path $RuntimeRoot 'MicrosoftEdgeWebview2Setup.exe'
    Receive-DesktopFile 'https://go.microsoft.com/fwlink/p/?LinkId=2124703' $installer
    $signature = Get-AuthenticodeSignature -LiteralPath $installer
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'O=Microsoft Corporation(,|$)') {
        throw 'WebView2 installer signature verification failed. No installer was executed.'
    }
    # Microsoft selects a per-user installation when this process is not elevated.
    $process = Start-Process -FilePath $installer -ArgumentList '/silent','/install' -WindowStyle Hidden -PassThru
    if (-not $process.WaitForExit(300000)) { throw 'WebView2 preparation is still running. Wait for it to finish before retrying.' }
    if (-not (Test-DesktopWebView)) { throw "WebView2 preparation failed (exit $($process.ExitCode)). Check company installation policy or network access." }
}
function Invoke-DesktopCommand([string]$Executable, [string[]]$Arguments) {
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Runtime preparation command failed (exit $LASTEXITCODE): $([IO.Path]::GetFileName($Executable)) $($Arguments -join ' ')" }
}
function Get-DesktopPython([string]$PublicRoot, [string]$RuntimeRoot) {
    $lock = Join-Path $PublicRoot 'tools\desktop-requirements.lock'
    $digest = Get-DesktopHash $lock
    $environment = Join-Path $RuntimeRoot ('desktop-py312-' + $digest.Substring(0,12))
    $python = Join-Path $environment 'Scripts\python.exe'
    $pythonw = Join-Path $environment 'Scripts\pythonw.exe'
    $marker = Join-Path $environment 'ready.sha256'
    if ((Test-Path -LiteralPath $python) -and (Test-Path -LiteralPath $pythonw) -and (Test-Path -LiteralPath $marker) -and ([IO.File]::ReadAllText($marker).Trim() -eq $digest)) { return $python }
    $uv = Resolve-DesktopUv $RuntimeRoot
    if (-not (Test-Path -LiteralPath $python) -or -not (Test-Path -LiteralPath $pythonw)) {
        Invoke-DesktopCommand $uv @('venv','--allow-existing','--python','3.12','--managed-python',$environment) | Out-Host
    }
    Invoke-DesktopCommand $uv @('pip','sync','--python',$python,'--require-hashes',$lock) | Out-Host
    Invoke-DesktopCommand $python @('-c','import webview; import clr; import openpyxl') | Out-Host
    [IO.File]::WriteAllText($marker, $digest)
    return $python
}
