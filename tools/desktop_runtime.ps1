# Runtime preparation is per-user and does not change PATH, iOS, or Android environments.
function Write-SetupStage([string]$Stage) {
    # Optional desktop observer. Never send progress through the installer's
    # stdout (its final value can be the path of the published interpreter).
    if ($env:PERFCOLLECT_SETUP_PROGRESS) {
        try {
            [IO.File]::WriteAllText($env:PERFCOLLECT_SETUP_PROGRESS, $Stage, [Text.Encoding]::ASCII)
        } catch {
            # A reader or a closed window must not interrupt installation.
        }
    }
}

# Only start_desktop.ps1 attaches a local window. Both iOS installers also
# source this file, and must keep their own progress and stdout independent.
$script:desktopProgressState = $null
function Set-DesktopPhase([string]$Name, [string]$Failure = '') {
    $state = $script:desktopProgressState
    if ($state -and ($state.View.Name -ne $Name -or $Failure)) {
        $state.View = @{Name=$Name; Since=$state.Clock.ElapsedMilliseconds; Failure=$Failure}
    }
}

function Get-DesktopHash([string]$Path) {
    $sha = [Security.Cryptography.SHA256]::Create()
    $stream = [IO.File]::OpenRead($Path)
    try { return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-','').ToLowerInvariant() }
    finally { $stream.Dispose(); $sha.Dispose() }
}
function Receive-DesktopFile([string]$Uri, [string]$Destination) {
    Set-DesktopPhase 'download'
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    try { Invoke-WebRequest -Uri $Uri -OutFile $Destination -UseBasicParsing -TimeoutSec 120 }
    catch { throw "Could not download a required runtime from $Uri. Check the network/proxy and retry. $($_.Exception.Message)" }
}
function Test-DesktopCommand([string]$Executable, [string]$Arguments, [string]$Expected = '', [int]$TimeoutMs = 5000) {
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $Executable
    $info.Arguments = $Arguments
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    # Hide unsupported uv options on PATH, preserve Python import errors in the launcher log.
    $info.RedirectStandardError = [bool]$Expected
    $process = $null
    try {
        $process = [Diagnostics.Process]::Start($info)
        $output = $process.StandardOutput.ReadToEndAsync()
        if ($info.RedirectStandardError) { $null = $process.StandardError.BaseStream.CopyToAsync([IO.Stream]::Null) }
        if (-not $process.WaitForExit($TimeoutMs)) { $process.Kill(); return $false }
        return ($process.ExitCode -eq 0 -and $output.Wait(1000) -and $output.Result.Contains($Expected))
    } catch { return $false }
    finally { if ($process) { $process.Dispose() } }
}
function Test-DesktopUv([string]$Path) {
    # Check the options used by the desktop and both iOS installers, including on older uv.
    return (Test-DesktopCommand $Path '--no-config --offline venv --managed-python --relocatable --help' '--relocatable') -and
        (Test-DesktopCommand $Path '--no-config --offline pip sync --default-index https://pypi.org/simple --require-hashes --no-build --link-mode copy --help' '--require-hashes')
}
function Get-DesktopUvSpec {
    # The GitHub and PyPI distributions contain the same Windows x64 executable.
    return @{
        Version = '0.11.16'
        ExeHash = 'c5a583d5f1f6d055fc1c32c87d8eceee90edc69a5b9af5da70811befdfc04880'
        ZipHash = 'dd9d6d6554bfab265bfa98aa8e8a406c5c3a7b97582f93de1f4d48d9154a0395'
        WheelHash = 'e901aafa5007beffafe57bfa44e5e248d99fb5d97036a3718fd65cf9723c5cd3'
        WheelUrl = 'https://files.pythonhosted.org/packages/8f/38/99627cb995a03389b227ce4b12b08e770565d0aa7850cd0420973194a638/uv-0.11.16-py3-none-win_amd64.whl'
    }
}
function Install-DesktopUv($Spec, [string]$Binary, [string]$PublicRoot) {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = 'uv-x86_64-pc-windows-msvc.zip'
    $local = Join-Path $PublicRoot "runtime-offline\$zip"
    $sources = @(
        if (Test-Path -LiteralPath $local -PathType Leaf) {
            @{Name='local'; Hash=$Spec.ZipHash; Member='uv.exe'}
        }
        @{Name='GitHub'; Url="https://github.com/astral-sh/uv/releases/download/$($Spec.Version)/$zip"; Hash=$Spec.ZipHash; Member='uv.exe'}
        @{Name='PyPI'; Url=$Spec.WheelUrl; Hash=$Spec.WheelHash; Member="uv-$($Spec.Version).data/scripts/uv.exe"}
    )
    $errors = @()
    foreach ($source in $sources) {
        $stage = "$Binary.$([Guid]::NewGuid().ToString('N'))"
        $archive = "$stage.zip"
        $candidate = "$stage.exe"
        try {
            if ($source.Name -eq 'local') { [IO.File]::Copy($local, $archive) }
            else { Receive-DesktopFile $source.Url $archive }
            if ((Get-DesktopHash $archive) -ne $source.Hash) { throw 'Archive SHA-256 verification failed.' }
            $bundle = [IO.Compression.ZipFile]::OpenRead($archive)
            try {
                $entry = $bundle.GetEntry($source.Member)
                if (-not $entry) { throw 'uv.exe missing from archive.' }
                [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $candidate)
            } finally { $bundle.Dispose() }
            if ((Get-DesktopHash $candidate) -ne $Spec.ExeHash) { throw 'Executable SHA-256 verification failed.' }
            if (-not (Test-DesktopUv $candidate)) { throw 'The verified uv.exe could not run.' }
            if ([IO.File]::Exists($Binary)) { [IO.File]::Replace($candidate, $Binary, "$stage.previous") }
            else { [IO.File]::Move($candidate, $Binary) }
            return $Binary
        } catch {
            $errors += "$($source.Name): $($_.Exception.Message)"
        } finally {
            foreach ($file in @($archive,$candidate,"$stage.previous")) {
                if ([IO.File]::Exists($file)) { Remove-Item -LiteralPath $file -Force }
            }
        }
    }
    throw "Could not prepare uv. $($errors -join ' | ') You can supply the official $zip at $local."
}
function Resolve-DesktopUv([string]$RuntimeRoot, [string]$PublicRoot = (Split-Path -Parent $PSScriptRoot)) {
    $spec = Get-DesktopUvSpec
    $folder = Join-Path $RuntimeRoot "uv-$($spec.Version)"
    $binary = Join-Path $folder 'uv.exe'
    [void][IO.Directory]::CreateDirectory($folder)
    if ((Get-Item -LiteralPath $folder -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Unexpected uv cache location: $folder"
    }
    # Desktop, USB and wireless installers use separate locks and share this executable.
    $deadline = [DateTime]::UtcNow.AddMinutes(5)
    $guard = $null
    while (-not $guard) {
        try { $guard = [IO.File]::Open("$binary.lock", 'OpenOrCreate', 'ReadWrite', 'None') }
        catch [IO.IOException] {
            if ([DateTime]::UtcNow -ge $deadline) { throw 'Timed out waiting for uv preparation.' }
            Start-Sleep -Milliseconds 250
        }
    }
    try {
        if ([IO.File]::Exists($binary) -and (Get-DesktopHash $binary) -eq $spec.ExeHash -and
            (Test-DesktopUv $binary)) { return $binary }
        foreach ($existing in @(Get-Command uv.exe -CommandType Application -All -ErrorAction SilentlyContinue)) {
            if ($existing -and $existing.Source -ne $binary -and (Test-DesktopUv $existing.Source)) { return $existing.Source }
        }
        return Install-DesktopUv $spec $binary $PublicRoot
    } finally { $guard.Dispose() }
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
    Set-DesktopPhase 'webview'
    $process = Start-Process -FilePath $installer -ArgumentList '/silent','/install' -WindowStyle Hidden -PassThru
    if (-not $process.WaitForExit(300000)) { throw 'WebView2 preparation is still running. Wait for it to finish before retrying.' }
    if (-not (Test-DesktopWebView)) { throw "WebView2 preparation failed (exit $($process.ExitCode)). Check company installation policy or network access." }
}
function Invoke-DesktopCommand([string]$Executable, [string[]]$Arguments) {
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Runtime preparation command failed (exit $LASTEXITCODE): $([IO.Path]::GetFileName($Executable)) $($Arguments -join ' ')" }
}
function Test-DesktopPython([string]$Folder) {
    # Only preparation and diagnosis run this check. The native warm path stays unchanged.
    $check = '-I -B -c "import sys, sysconfig, webview, clr, openpyxl; assert sys.version_info[:2] == (3,12) and sys.prefix != sys.base_prefix and sysconfig.get_platform() == ''win-amd64''"'
    return (Test-DesktopCommand (Join-Path $Folder 'Scripts\python.exe') $check -TimeoutMs 30000) -and
        (Test-DesktopCommand (Join-Path $Folder 'Scripts\pythonw.exe') '-I -B -c "import sys; assert sys.version_info[:2] == (3,12)"')
}
function Get-DesktopPython([string]$PublicRoot, [string]$RuntimeRoot) {
    $lock = Join-Path $PublicRoot 'tools\desktop-requirements.lock'
    $digest = Get-DesktopHash $lock
    $RuntimeRoot = (Resolve-Path -LiteralPath $RuntimeRoot).ProviderPath
    $environment = Join-Path $RuntimeRoot ('desktop-py312-' + $digest.Substring(0,12))
    $python = Join-Path $environment 'Scripts\python.exe'
    $marker = Join-Path $environment 'ready.sha256'
    if ((Test-Path -LiteralPath $environment) -and
        ((Get-Item -LiteralPath $environment -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Unexpected desktop environment location: $environment"
    }
    if ([IO.File]::Exists($marker)) {
        if ([IO.File]::ReadAllText($marker) -ceq $digest -and (Test-DesktopPython $environment)) { return $python }
        # Never let the fast path reuse a failed interpreter, even if repair is interrupted.
        Remove-Item -LiteralPath $marker -Force
    }
    Set-DesktopPhase 'runtime'
    $uv = Resolve-DesktopUv $RuntimeRoot $PublicRoot
    # Recreate the venv in a fresh sibling. A pip sync in place would trust stale metadata
    # even when an installed package or the interpreter was deleted.
    $stage = "$environment.$([Guid]::NewGuid().ToString('N').Substring(0,8))"
    $previous = "$stage.previous"
    $published = $false
    if ([IO.Directory]::Exists($stage) -or [IO.Directory]::Exists($previous)) { throw 'Staging directory already exists.' }
    try {
        Set-DesktopPhase 'python'
        Invoke-DesktopCommand $uv @('--no-config','venv','--relocatable','--python','3.12','--managed-python',$stage) | Out-Host
        $stagedPython = Join-Path $stage 'Scripts\python.exe'
        Set-DesktopPhase 'packages'
        Invoke-DesktopCommand $uv @('--no-config','pip','sync','--python',$stagedPython,'--link-mode','copy','--require-hashes',$lock) | Out-Host
        Set-DesktopPhase 'install'
        if (-not (Test-DesktopPython $stage)) { throw 'Desktop Python or dependency checks failed.' }
        if ([IO.Directory]::Exists($environment)) { [IO.Directory]::Move($environment,$previous) }
        try {
            [IO.Directory]::Move($stage,$environment)
            if (-not (Test-DesktopPython $environment)) { throw 'Published desktop Python failed validation.' }
            if ((Get-DesktopHash $lock) -cne $digest) { throw 'Desktop requirements changed during setup.' }
            [IO.File]::WriteAllText($marker, $digest)
            $published = $true
        } catch {
            if ([IO.Directory]::Exists($environment)) { [IO.Directory]::Move($environment,$stage) }
            if ([IO.Directory]::Exists($previous)) { [IO.Directory]::Move($previous,$environment) }
            throw
        }
    } finally {
        # Keep the previous directory if restoring it failed.
        $discard = if ($published) { $previous } else { $stage }
        if ([IO.Directory]::Exists($discard) -and
            (Split-Path -Parent (Resolve-Path -LiteralPath $discard).ProviderPath) -eq $RuntimeRoot -and
            -not ((Get-Item -LiteralPath $discard -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            Remove-Item -LiteralPath $discard -Recurse -Force -ErrorAction Continue
        }
    }
    return $python
}
