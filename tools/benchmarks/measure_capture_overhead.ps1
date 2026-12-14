param(
    [Parameter(Mandatory=$true)][int[]]$ProcessIds,
    [ValidateRange(1,86400)][int]$DurationSeconds = 60,
    [ValidateRange(250,60000)][int]$IntervalMilliseconds = 1000,
    [string]$OutputFile = (Join-Path (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)) ('docs-local/host-overhead-' + [Guid]::NewGuid().ToString('N') + '.jsonl'))
)

# Read-only explicit-PID observer. No devices, process discovery, forced GC, or working-set changes.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$compileClock = [Diagnostics.Stopwatch]::StartNew()
if (-not ('PerfCollect.HostProcessCounters' -as [type])) { Add-Type -Path (Join-Path $PSScriptRoot 'HostProcessCounters.cs') }
$compileSeconds = $compileClock.Elapsed.TotalSeconds
$ids = @($ProcessIds | Select-Object -Unique)
if ($ids.Count -eq 0 -or @($ids | Where-Object { $_ -le 0 }).Count -ne 0) { throw 'Positive explicit process IDs required.' }
$destination = [IO.Path]::GetFullPath($OutputFile)
$protectedOutput = [IO.Path]::GetFullPath((Join-Path (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)) 'collector/output')) + [IO.Path]::DirectorySeparatorChar
if ($destination.StartsWith($protectedOutput, [StringComparison]::OrdinalIgnoreCase)) { throw 'User capture output is read-only.' }
[IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($destination)) | Out-Null
[PerfCollect.HostProcessCounters]::Observe($ids,$DurationSeconds,$IntervalMilliseconds,$destination,$compileSeconds)
