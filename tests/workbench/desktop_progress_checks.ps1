param([string]$FrameDirectory)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
. (Join-Path $root 'tools/desktop_runtime.ps1')
. (Join-Path $root 'tools/desktop_progress.ps1')
if ($FrameDirectory) {
    $FrameDirectory = [IO.Path]::GetFullPath($FrameDirectory)
    foreach ($part in 'switch','progress') {
        [void][IO.Directory]::CreateDirectory((Join-Path $FrameDirectory $part))
    }
}

function Assert-Progress($Value,$Message) { if (-not $Value) { throw $Message } }

# Exercise the real controls, callbacks and drawing code with a hidden form.
# Only the Windows message pump is replaced. No installer or device is used.
$offscreen = {
    $timer.Stop()
    $state.Open = $true
    $state.Apartment = [Threading.Thread]::CurrentThread.GetApartmentState().ToString()
    $deadline = [DateTime]::UtcNow.AddSeconds(15)
    function Click-Button($button) {
        $button.GetType().GetMethod('OnClick',[Reflection.BindingFlags]'NonPublic,Instance').Invoke($button,@([EventArgs]::Empty))
    }
    function Save-Frame($file) {
        if (-not $state.Directory -and $file -notin @('00-select','03-download','05-error','08-ready')) { return }
        if ($form.Visible) { throw 'Offscreen form became visible' }
        $bitmap = [Drawing.Bitmap]::new($form.Width,$form.Height)
        try {
            $form.DrawToBitmap($bitmap,$form.ClientRectangle)
            # A hidden form does not composite its children. Draw each control
            # separately into its normal region without ever calling Show().
            $controls = @()
            if ($name -eq 'choose') { $controls = $choices + @($prepare,$quit) }
            elseif ($view.Failure) { $controls = @($retry,$details,$quit) }
            foreach ($button in $controls) {
                $button.DrawToBitmap($bitmap,$button.Bounds)
            }
            if ($state.Fault -or $bitmap.GetPixel([int](27*$scale),[int](28*$scale)).B -lt 150) {
                throw "Progress paint failed: $($state.Fault)"
            }
            if ($state.Directory) { $bitmap.Save((Join-Path $state.Directory "$file.png"),[Drawing.Imaging.ImageFormat]::Png) }
        } finally { $bitmap.Dispose() }
    }
    function Set-Time($ms) {
        $state.Clock = @{ElapsedMilliseconds=$ms}
        Update-Window
    }
    try {
        while (-not $state.Stop) {
            if ([DateTime]::UtcNow -gt $deadline) { throw "Offscreen test timed out at $name" }
            if (-not $state.Task) { Start-Sleep -Milliseconds 8; continue }
            $command = $state.Task
            if ($command -eq 'failure' -and -not $state.View.Failure) { Start-Sleep -Milliseconds 8; continue }
            $clock = $state.Clock
            try {
                $animate = $true
                $state.View.Since = 0
                Set-Time 0
                switch ($command) {
                    'choose' {
                        if ($selected -ne 'desktop' -or $state.Action -or $name -ne 'choose') { throw 'Missing confirmation gate' }
                        Save-Frame '00-select'
                        $animate = $false
                        foreach ($index in 1,2,3) {
                            $choices[$index].Checked = $true
                            Update-Window
                            if ($currentX -ne $targetX -or $state.Action -or $selected -ne $choices[$index].Tag) {
                                throw 'Changing selection must not start setup'
                            }
                        }
                        $animate = $true
                        $choices[0].Checked = $true
                        for ($i=0;$i -le 6;$i++) {
                            Set-Time (33*$i)
                            Save-Frame ("switch/{0:000}" -f $i)
                        }
                        if ($selected -ne 'android' -or $currentX -ne $targetX) { throw 'System indicator did not settle' }
                        Save-Frame '01-android'
                        Click-Button $prepare
                    }
                    'check' {
                        for ($i=0;$i -le 6;$i++) {
                            Set-Time (33*$i)
                            Save-Frame ("progress/{0:000}" -f $i)
                        }
                        Save-Frame '02-check'
                    }
                    'download' {
                        Set-Time 18000
                        Save-Frame '03-download'
                        if ($state.Directory) {
                            for ($i=0;$i -lt 30;$i++) {
                                Set-Time (18000+33*$i)
                                Save-Frame ("progress/{0:000}" -f ($i+7))
                            }
                        }
                        Set-Time 68000
                        if ($name -ne 'slow') { throw 'Slow download not identified' }
                        Save-Frame '04-slow'
                    }
                    'failure' {
                        $state.View.Since = 69000
                        Set-Time 69300
                        if ($name -ne 'networkError' -or $seconds -ne 69) { throw 'Download error classification or elapsed time wrong' }
                        Save-Frame '05-error'
                        Click-Button $details
                        Set-Time 69365
                        $partial = $form.Height
                        if ($partial -le 212*$scale -or $partial -ge 300*$scale) { throw 'Details expansion jumped' }
                        Click-Button $details
                        Set-Time 69420
                        if ($form.Height -ge $partial -or $form.Height -le 212*$scale) { throw 'Details reversal jumped' }
                        Click-Button $details
                        Set-Time 69620
                        if ($form.Height -ne [int](300*$scale) -or $detailText.Text -notmatch 'Could not download') { throw 'No error details' }
                        Click-Button $details
                        Set-Time 69820
                        if ($form.Height -ne [int](212*$scale) -or $seconds -ne 69) { throw 'Details collapse failed' }
                        $animate = $false
                        Click-Button $details
                        if ($form.Height -ne [int](300*$scale) -or $resizing) { throw 'Reduced motion should be immediate' }
                        Click-Button $details
                        $state.Clock = $clock
                        Click-Button $retry
                    }
                    'retry' {
                        Set-Time 340
                        if ($name -ne 'check' -or $view.Failure) { throw 'Retry did not reset view' }
                        Save-Frame '06-retry'
                    }
                    'install' { Set-Time 38000; Save-Frame '07-install' }
                    'ready' { $state.View.Since = 45000; Set-Time 45500; Save-Frame '08-ready' }
                    'quit' { Click-Button $quit }
                    'exit' { if (-not $view.Failure) { throw 'Expected error state' }; Click-Button $quit }
                    default { throw "Unexpected task $command" }
                }
            } finally { $state.Clock = $clock }
            $state.Task = ''
        }
    } catch { $state.TestFailure = "$($_.Exception.Message) $($_.ScriptStackTrace)"; throw }
}
function Request-Frame($Name) {
    if ($Name) { $progress.State.Task = $Name }
    $limit = [DateTime]::UtcNow.AddSeconds(10)
    while ($progress.State.Task) {
        if ($progress.Handle.AsyncWaitHandle.WaitOne(10) -or [DateTime]::UtcNow -gt $limit) {
            throw "Offscreen task $Name failed: $($progress.State.TestFailure) $($progress.State.Fault)"
        }
    }
}
$progress = Start-DesktopProgress $offscreen
try {
    $progress.State.Directory = $FrameDirectory
    Request-Frame 'choose'
    Assert-Progress ($progress.State.Apartment -eq 'STA') 'Window is not STA'
    Assert-Progress ((Wait-DesktopSelection $progress) -eq 'android') 'Selected system lost'
    Request-Frame 'check'
    Set-DesktopPhase 'download'
    Request-Frame 'download'
    $progress.State.Task = 'failure'
    Assert-Progress ((Wait-DesktopRetry $progress 'Could not download a component') -eq 'retry') "Retry failed: $($progress.State.TestFailure)"
    Request-Frame
    Request-Frame 'retry'
    Set-DesktopPhase 'install'
    Request-Frame 'install'
    Set-DesktopPhase 'ready'
    Request-Frame 'ready'
} finally { Stop-DesktopProgress $progress }
Assert-Progress ($progress.Handle.IsCompleted -and -not $progress.State.Open -and -not $script:desktopProgressState) 'UI worker leaked'

foreach ($action in 'quit','exit') {
    $progress = Start-DesktopProgress $offscreen
    try {
        if ($action -eq 'exit') { Set-DesktopPhase 'error' 'Bad signature' }
        Request-Frame $action
        Assert-Progress ($progress.State.Action -eq 'exit' -and -not $progress.State.Choice) 'Dismissed form started setup'
    } finally { Stop-DesktopProgress $progress }
}
$progress = Start-DesktopProgress { }
try {
    $blocked = $false
    try { Wait-DesktopSelection $progress } catch { $blocked=$true }
    Assert-Progress $blocked 'A closed view silently approved installation'
} finally { Stop-DesktopProgress $progress }

# Real timer and message pump, but no visible form.
$progress = Start-DesktopProgress {
    $form.add_FormClosed({ [Windows.Forms.Application]::ExitThread() })
    $timer.add_Tick({
        $state.Observed = $name
        if ($state.Stop) { [Windows.Forms.Application]::ExitThread() }
    })
    [Windows.Forms.Application]::Run()
}
try {
    Set-DesktopPhase 'packages'
    $limit = [DateTime]::UtcNow.AddSeconds(5)
    while (-not $progress.State.Observed -and [DateTime]::UtcNow -lt $limit) {
        if ($progress.Handle.AsyncWaitHandle.WaitOne(40)) { break }
    }
    Assert-Progress ($progress.State.Observed -eq 'packages') 'Message pump did not observe the latest stage'
} finally { Stop-DesktopProgress $progress }
Assert-Progress ($progress.Handle.IsCompleted -and -not $progress.State.Fault) 'Message pump did not exit cleanly'
Write-Output 'Desktop progress checks passed'
