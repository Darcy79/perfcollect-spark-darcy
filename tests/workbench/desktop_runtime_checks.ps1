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
function Get-Command { return $null }
function Receive-DesktopFile($Uri,$Destination) { [IO.File]::WriteAllText($Destination,'invalid download') }
$failed=$false
try { Resolve-DesktopUv (Join-Path $ScratchRoot 'download') } catch { $failed=$_.Exception.Message -like '*SHA-256*' }
Assert $failed 'unverified download accepted'
$lock=Join-Path $PublicRoot 'tools/desktop-requirements.lock'
$digest=Get-DesktopHash $lock
$runtime=Join-Path $ScratchRoot 'runtime'
$folder=Join-Path $runtime ('desktop-py312-'+$digest.Substring(0,12))
New-Item -ItemType Directory -Path (Join-Path $folder 'Scripts') -Force | Out-Null
$python=Join-Path $folder 'Scripts/python.exe';[IO.File]::WriteAllText($python,'fixture')
[IO.File]::WriteAllText((Join-Path $folder 'Scripts/pythonw.exe'),'fixture')
[IO.File]::WriteAllText((Join-Path $folder 'ready.sha256'),$digest)
function Resolve-DesktopUv { throw 'cached environment unexpectedly requested uv' }
Assert ((Get-DesktopPython $PublicRoot $runtime) -eq $python) 'cached environment not reused offline'
[IO.File]::WriteAllText((Join-Path $folder 'ready.sha256'),'stale')
function Resolve-DesktopUv { return 'fixture-uv.exe' }
$script:commands=@()
function Invoke-DesktopCommand($Executable,$Arguments) { $script:commands += ,@($Executable,$Arguments) }
[void](Get-DesktopPython $PublicRoot $runtime)
Assert ($script:commands.Count -eq 2) 'stale environment did not sync and validate'
Assert ($script:commands[0][1] -contains '--require-hashes') 'dependency hash verification omitted'
Assert ([IO.File]::ReadAllText((Join-Path $folder 'ready.sha256')) -eq $digest) 'ready marker not refreshed'
$script:started=$false
function Test-DesktopWebView { return $false }
function Get-AuthenticodeSignature { return @{Status='NotSigned';SignerCertificate=$null} }
function Start-Process { $script:started=$true }
$failed=$false
try { Ensure-DesktopWebView $ScratchRoot } catch { $failed=$_.Exception.Message -like '*signature*' }
Assert ($failed -and -not $script:started) 'unsigned WebView installer executed'
Write-Output 'Desktop bootstrap checks passed'
