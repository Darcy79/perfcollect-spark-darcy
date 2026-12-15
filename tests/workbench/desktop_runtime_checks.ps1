param([string]$PublicRoot,[string]$ScratchRoot)
$ErrorActionPreference='Stop'
. (Join-Path $PublicRoot 'tools/desktop_runtime.ps1')
function Assert($Condition,$Message) { if (-not $Condition) { throw $Message } }
$empty=Join-Path $ScratchRoot 'empty';[IO.File]::WriteAllText($empty,'')
Assert ((Get-DesktopHash $empty) -eq 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855') 'hash mismatch'
function Get-ItemProperty { return @{pv='invalid'} }
Assert (-not (Test-DesktopWebView)) 'invalid WebView version accepted'
function Get-ItemProperty { return @{pv='149.0.0.1'} }
Assert (Test-DesktopWebView) 'valid WebView version rejected'
& {
    $spec=Get-DesktopUvSpec
    Assert ($spec.Version -eq '0.11.16' -and $spec.WheelUrl.EndsWith('/uv-0.11.16-py3-none-win_amd64.whl')) 'unexpected uv version'
    $root=Join-Path $ScratchRoot 'download'
    $project=Join-Path $ScratchRoot 'isolated project'
    $offline=Join-Path $project 'runtime-offline'
    $package=Join-Path $offline 'uv-x86_64-pc-windows-msvc.zip'
    $wheel=Join-Path $project 'uv.whl'
    $binary=Join-Path $root 'uv-0.11.16\uv.exe'
    [void][IO.Directory]::CreateDirectory($offline)
    $requests=New-Object Collections.ArrayList
    $checks=New-Object Collections.ArrayList
    $external=@()
    function Get-Command { return $external }
    function Get-DesktopUvSpec { return $spec }
    function Test-DesktopCommand($Executable,$Arguments,$Expected) {
        [void]$checks.Add($Executable)
        if ($Executable -eq 'old.exe') { return -not $Arguments.Contains('--default-index') }
        if ($Executable -eq 'broken.exe') { return $false }
        return $Executable -eq 'working.exe' -or [IO.File]::ReadAllText($Executable) -ceq 'fixture'
    }
    function Receive-DesktopFile($Uri,$Destination) {
        [void]$requests.Add($Uri)
        if ($Uri -eq $spec.WheelUrl -and [IO.File]::Exists($wheel)) { [IO.File]::Copy($wheel,$Destination) }
        else { [IO.File]::WriteAllText($Destination,'invalid download') }
    }
    $failed=$false
    try { Resolve-DesktopUv $root $project } catch { $failed=$_.Exception.Message -like '*SHA-256*' }
    Assert ($failed -and !$checks.Count -and !(Test-Path -LiteralPath $binary)) 'unverified download accepted'
    Assert ($requests.Count -eq 2 -and $requests[0].StartsWith('https://github.com/') -and $requests[1] -eq $spec.WheelUrl) 'wrong fallback order'
    [IO.File]::WriteAllText($binary,'damaged')
    $external=@(@{Source='broken.exe'},@{Source='old.exe'},@{Source='working.exe'})
    Assert ((Resolve-DesktopUv $root $project) -eq 'working.exe') 'usable external uv not reused'
    Assert (!$checks.Contains($binary) -and $requests.Count -eq 2) 'unverified cached uv executed'
    $requests.Clear()
    $external=@(@{Source='old.exe'})
    $fixture=Join-Path $root 'fixture'
    [IO.File]::WriteAllText($fixture,'fixture')
    $spec.ExeHash=Get-DesktopHash $fixture
    function Write-FixtureArchive($Path,$Member) {
        $file=[IO.Compression.ZipFile]::Open($Path,'Create')
        try { [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($file,$fixture,$Member) }
        finally { $file.Dispose() }
    }
    Write-FixtureArchive $wheel 'uv-0.11.16.data/scripts/uv.exe'
    $spec.WheelHash=Get-DesktopHash $wheel
    Assert ((Resolve-DesktopUv $root $project) -eq $binary) 'failed to replace damaged uv with verified wheel'
    Assert ($requests.Count -eq 2 -and (Get-DesktopHash $binary) -eq $spec.ExeHash) 'wheel fallback failed'
    $requests.Clear()
    $checks.Clear()
    Assert ((Resolve-DesktopUv $root $project) -eq $binary -and $checks.Contains($binary) -and !$requests.Count) 'verified uv cache not reused'
    Remove-Item -LiteralPath $binary
    Write-FixtureArchive $package 'uv.exe'
    $spec.ZipHash=Get-DesktopHash $package
    Assert ((Resolve-DesktopUv $root $project) -eq $binary -and !$requests.Count) 'offline ZIP was not preferred'
    $external=@()
    $checks.Clear()
    $spec.ExeHash=Get-DesktopHash $empty
    $failed=$false
    try { Resolve-DesktopUv $root $project } catch { $failed=$_.Exception.Message -like '*Executable SHA-256*' }
    Assert ($failed -and !$checks.Count) 'an invalid executable in a verified archive was started'
    $spec.ExeHash=Get-DesktopHash $fixture
    $requests.Clear()
    $other=[IO.File]::Open("$binary.lock",'OpenOrCreate','ReadWrite','None')
    $release=[PowerShell]::Create()
    try {
        [void]$release.AddScript('param($guard) Start-Sleep -Milliseconds 300; $guard.Dispose()').AddArgument($other)
        $handle=$release.BeginInvoke()
        Assert ((Resolve-DesktopUv $root $project) -eq $binary -and !$requests.Count) 'concurrent prepare did not reuse cache'
        [void]$release.EndInvoke($handle)
    } finally { $other.Dispose(); $release.Dispose() }
    $leftovers=Get-ChildItem -LiteralPath (Split-Path $binary) | Where-Object { $_.Name -notin 'uv.exe','uv.exe.lock' }
    Assert ([IO.File]::Exists($package) -and !$leftovers) 'unexpected temporary files'
}
$lock=Join-Path $PublicRoot 'tools/desktop-requirements.lock'
$digest=Get-DesktopHash $lock
$runtime=Join-Path $ScratchRoot 'runtime'
$folder=Join-Path $runtime ('desktop-py312-'+$digest.Substring(0,12))
New-Item -ItemType Directory -Path (Join-Path $folder 'Scripts') -Force | Out-Null
$python=Join-Path $folder 'Scripts/python.exe';[IO.File]::WriteAllText($python,'fixture')
[IO.File]::WriteAllText((Join-Path $folder 'Scripts/pythonw.exe'),'fixture')
[IO.File]::WriteAllText((Join-Path $folder 'ready.sha256'),$digest)
function Resolve-DesktopUv { throw 'cached environment unexpectedly requested uv' }
function Test-DesktopPython { return $true }
Assert ((Get-DesktopPython $PublicRoot $runtime) -eq $python) 'cached environment not reused offline'
[IO.File]::WriteAllText((Join-Path $folder 'ready.sha256'),'stale')
function Resolve-DesktopUv { return 'fixture-uv.exe' }
$script:commands=@()
function Invoke-DesktopCommand($Executable,$Arguments) {
    $script:commands += ,@($Executable,$Arguments)
    if ($Arguments -contains 'venv') { [void][IO.Directory]::CreateDirectory((Join-Path $Arguments[-1] 'Scripts')) }
}
[void](Get-DesktopPython $PublicRoot $runtime)
Assert ($script:commands.Count -eq 2) 'stale environment did not sync and validate'
Assert ($script:commands[1][1] -contains '--require-hashes') 'dependency hash verification omitted'
Assert ([IO.File]::ReadAllText((Join-Path $folder 'ready.sha256')) -eq $digest) 'ready marker not refreshed'
$script:validations=0
function Test-DesktopPython { $script:validations++; return $script:validations -gt 1 }
Assert ((Get-DesktopPython $PublicRoot $runtime) -eq $python) 'broken desktop runtime not repaired'
Assert ($script:commands.Count -eq 4 -and $script:validations -eq 3) 'repair skipped pre- or post-publication validation'
function Test-DesktopPython($Folder) { return -not $Folder.EndsWith($digest.Substring(0,12)) }
$failed=$false
try { Get-DesktopPython $PublicRoot $runtime } catch { $failed=$_.Exception.Message -like '*Published*' }
Assert ($failed -and [IO.Directory]::Exists($folder) -and ![IO.File]::Exists((Join-Path $folder 'ready.sha256'))) 'failed repair left a ready marker'
$script:started=$false
function Test-DesktopWebView { return $false }
function Receive-DesktopFile($Uri,$Destination) { [IO.File]::WriteAllText($Destination,'invalid download') }
function Get-AuthenticodeSignature { return @{Status='NotSigned';SignerCertificate=$null} }
function Start-Process { $script:started=$true }
$failed=$false
try { Ensure-DesktopWebView $ScratchRoot } catch { $failed=$_.Exception.Message -like '*signature*' }
Assert ($failed -and -not $script:started) 'unsigned WebView installer executed'
& (Join-Path $PSScriptRoot 'desktop_progress_checks.ps1')
Write-Output 'Desktop bootstrap checks passed'
