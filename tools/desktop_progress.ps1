# The launcher has no Python or WebView2 dependency at this point. Keep all
# WinForms objects on one STA thread, including while the installer is blocked.
function Start-DesktopProgress([scriptblock]$RunWindow = {
    if (-not $state.Stop) { [Windows.Forms.Application]::Run($form) }
}) {
    $state = [hashtable]::Synchronized(@{
        Clock = [Diagnostics.Stopwatch]::StartNew()
        Stop = $false; Action = ''; Open = $false
        View = @{Name='choose'; Since=0; Failure=''}
    })
    $space = [RunspaceFactory]::CreateRunspace()
    $worker = [PowerShell]::Create()
    try {
        $space.ApartmentState = 'STA'
        $space.ThreadOptions = 'ReuseThread'
        $space.Open()
        $worker.Runspace = $space
        # Keep setup and the message pump in a single pipeline on Windows
        # PowerShell. Tests replace only the pump with an offscreen renderer.
        $program = ${function:Initialize-DesktopWindow}.ToString() + [Environment]::NewLine +
            'try {' + $RunWindow.ToString() + '} finally { Close-ProgressWindow }'
        $null = $worker.AddScript($program).AddArgument($state)
        $handle = $worker.BeginInvoke()
        $script:desktopProgressState = $state
        return @{State=$state; Handle=$handle; Worker=$worker; Space=$space}
    } catch {
        $worker.Dispose()
        $space.Dispose()
        throw
    }
}

function Wait-DesktopSelection($Progress) {
    $state = $Progress.State
    $deadline = [DateTime]::UtcNow.AddSeconds(12)
    while (-not $state.Action) {
        if ($Progress.Handle.AsyncWaitHandle.WaitOne(50)) { break }
        if (-not $state.Open -and [DateTime]::UtcNow -ge $deadline) { break }
    }
    if ($state.Action -eq 'exit') { return 'exit' }
    if ($state.Stop -or -not $state.Open -or $state.Action -ne 'prepare' -or
        $state.Choice -cnotin @('android','ios','harmonyos','desktop')) {
        throw '无法打开工作台准备页，尚未安装任何组件。请重新启动 PerfCollect。'
    }
    $state.Clock.Restart()
    Set-DesktopPhase 'check'
    return $state.Choice
}

function Wait-DesktopRetry($Progress, [string]$Message) {
    $state = $Progress.State
    $state.Action = ''
    $phase = if ($Message -match 'Could not download' -and $Message -notmatch 'SHA-256|signature') { 'networkError' } else { 'error' }
    Set-DesktopPhase $phase $Message
    $deadline = [DateTime]::UtcNow.AddSeconds(10)
    while (-not $state.Action) {
        if ($Progress.Handle.AsyncWaitHandle.WaitOne(80)) { break }
        if (-not $state.Open -and [DateTime]::UtcNow -ge $deadline) { break }
    }
    if ($state.Action -eq 'retry') {
        $state.Clock.Restart()
        Set-DesktopPhase 'check'
    }
    return $state.Action
}

function Stop-DesktopProgress($Progress) {
    $script:desktopProgressState = $null
    try {
        if ($Progress.State.Open -and $Progress.State.View.Name -eq 'ready') {
            $null = $Progress.Handle.AsyncWaitHandle.WaitOne(320)
        }
        $Progress.State.Stop = $true
        if (-not $Progress.Handle.AsyncWaitHandle.WaitOne(1500)) { $Progress.Worker.Stop() }
        $null = $Progress.Worker.EndInvoke($Progress.Handle)
        if ($Progress.State.Fault) { [Console]::Error.WriteLine($Progress.State.Fault) }
    } catch {
        [Console]::Error.WriteLine("Progress unavailable: $($_.Exception.Message)")
    } finally {
        $Progress.Worker.Dispose()
        $Progress.Space.Dispose()
    }
}

function Initialize-DesktopWindow($state) {
    $ErrorActionPreference = 'Stop'
    Add-Type -AssemblyName System.Windows.Forms,System.Drawing
    $phases = @{
        choose = @('准备采集工作台','只准备工作台，以后连接设备时再按需准备。',0)
        check = @('正在检查运行环境','已有的组件会直接使用。',0)
        waiting = @('正在等待其他窗口准备完成','此窗口会自动继续，无需重复启动。',0)
        download = @('正在下载工作台组件','首次启动需要联网，准备完成后会自动打开工作台。',1)
        webview = @('正在准备显示组件','正在安装工作台所需的显示组件。',1)
        runtime = @('正在准备工作台组件','正在检查可复用的组件和本地安装包。',1)
        python = @('正在准备运行环境','缺少的组件会自动下载，请保持网络连接。',1)
        packages = @('正在准备工作台组件','正在下载和安装所需的组件。',1)
        slow = @('下载时间比平时长','仍在尝试连接。请检查网络或代理设置。',1)
        install = @('正在安装并检查组件','正在验证运行环境，工作台很快就会打开。',2)
        ready = @('工作台已就绪','正在打开采集工作台。',3)
        networkError = @('下载暂时中断','请检查电脑的网络连接，然后重试。',1)
        error = @('工作台准备未完成','可查看详情排查问题，重新尝试时会复用已有组件。',0)
    }
    # Windows' "Animation effects" preference, including Windows 10/11.
    $mask = (Get-ItemProperty 'HKCU:\Control Panel\Desktop' -Name UserPreferencesMask -ErrorAction SilentlyContinue).UserPreferencesMask
    $animate = $mask.Length -lt 5 -or ($mask[4] -band 2)
    $form = [Windows.Forms.Form]::new()
    $form.FormBorderStyle = 'None'
    $form.StartPosition = 'CenterScreen'
    $form.AutoScaleMode = 'None'
    $form.Text = 'PerfCollect'
    $form.BackColor = [Drawing.ColorTranslator]::FromHtml('#17232e')
    $form.GetType().GetProperty('DoubleBuffered',[Reflection.BindingFlags]'Instance,NonPublic').SetValue($form,$true)
    $context = $form.CreateGraphics()
    $scale = $context.DpiX / 96
    $context.Dispose()
    $timer = [Windows.Forms.Timer]::new()
    $timer.Interval = 40
    $resources = @{}
    function Ink($hex) {
        if (-not $resources[$hex]) { $resources[$hex] = [Drawing.SolidBrush]::new([Drawing.ColorTranslator]::FromHtml("#$hex")) }
        return $resources[$hex]
    }
    function Stroke($hex, $width=1) {
        $key = "$hex-$width"
        if (-not $resources[$key]) { $resources[$key] = [Drawing.Pen]::new((Ink $hex),$width) }
        return $resources[$key]
    }
    function Typeface($size,$style='Regular') {
        $key = "$size-$style"
        if (-not $resources[$key]) { $resources[$key] = [Drawing.Font]::new('Microsoft YaHei UI',$size,$style,[Drawing.GraphicsUnit]::Pixel) }
        return $resources[$key]
    }
    function Round-Box($x,$y,$w,$h,$r) {
        $path = [Drawing.Drawing2D.GraphicsPath]::new()
        $d = $r*2
        $path.AddArc($x,$y,$d,$d,180,90)
        $path.AddArc(($x+$w-$d),$y,$d,$d,270,90)
        $path.AddArc(($x+$w-$d),($y+$h-$d),$d,$d,0,90)
        $path.AddArc($x,($y+$h-$d),$d,$d,90,90)
        $path.CloseFigure()
        return $path
    }
    function Set-WindowHeight($height) {
        if ($form.ClientSize.Width -eq [int](460*$scale) -and $form.ClientSize.Height -eq [int]($height*$scale)) { return }
        $form.ClientSize = [Drawing.Size]::new((460*$scale),($height*$scale))
        $outline = Round-Box 0 0 $form.Width $form.Height (13*$scale)
        $form.Region = [Drawing.Region]::new($outline)
        $outline.Dispose()
    }
    function Add-Action($text,$x,$width,$primary,$y=155,$option='') {
        if ($option) {
            $button = [Windows.Forms.RadioButton]::new()
            $button.Appearance = 'Button'
            $button.TextAlign = 'MiddleCenter'
            $button.Tag = $option
            $button.FlatAppearance.CheckedBackColor = (Ink '173848').Color
        } else { $button = [Windows.Forms.Button]::new() }
        $button.SetBounds(($x*$scale),($y*$scale),($width*$scale),(34*$scale))
        $button.Text = $text
        $button.Visible = $false
        $button.Cursor = 'Hand'
        $button.FlatStyle = 'Flat'
        $button.Font = Typeface (13*$scale)
        $button.ForeColor = (Ink $(if ($primary) {'062639'} else {'cce1ee'})).Color
        $button.BackColor = (Ink $(if ($primary) {'58cef3'} else {'17232e'})).Color
        $button.FlatAppearance.BorderColor = (Ink $(if ($primary) {'6bd6f6'} else {'40596b'})).Color
        $button.FlatAppearance.MouseOverBackColor = (Ink $(if ($primary) {'82ddfa'} else {'243a4a'})).Color
        $button.FlatAppearance.BorderSize = 0
        $button.add_Paint({
            param($sender,$eventArgs)
            $graphics = $eventArgs.Graphics
            $graphics.SmoothingMode = 'AntiAlias'
            $outline = Round-Box 1 1 ($sender.Width-2) ($sender.Height-2) (6*$scale)
            $pen = [Drawing.Pen]::new($sender.FlatAppearance.BorderColor,1)
            try {
                $saved = $graphics.Save()
                $graphics.SetClip($outline,[Drawing.Drawing2D.CombineMode]::Exclude)
                $graphics.FillRectangle((Ink '17232e'),-1,-1,($sender.Width+2),($sender.Height+2))
                $graphics.Restore($saved)
                $graphics.DrawPath($pen,$outline)
            } finally { $outline.Dispose(); $pen.Dispose() }
        })
        $form.Controls.Add($button)
        return $button
    }
    $retry = Add-Action '重新尝试' 338 98 $true
    $details = Add-Action '查看详情' 232 96 $false
    $quit = Add-Action '退出' 24 68 $false
    $prepare = Add-Action '一键准备环境' 302 134 $true 213
    $choices = @(
        Add-Action 'Android' 24 97 $false 153 'android'
        Add-Action 'iOS' 129 97 $false 153 'ios'
        Add-Action 'HarmonyOS' 234 97 $false 153 'harmonyos'
        Add-Action '仅工作台' 339 97 $false 153 'desktop'
    )
    $selected = 'desktop'
    $selectedLabel = ''
    $targetX = $currentX = $startX = 339
    $selectTime = -1000
    foreach ($choice in $choices) {
        $choice.add_CheckedChanged({
            param($sender,$eventArgs)
            $color = if ($sender.Checked) { '58cef3' } else { 'cce1ee' }
            $sender.ForeColor = (Ink $color).Color
            $sender.FlatAppearance.BorderColor = (Ink $(if ($sender.Checked) {'58cef3'} else {'40596b'})).Color
            if ($sender.Checked) {
                $script:selected = $sender.Tag
                $script:selectedLabel = $sender.Text
                $script:startX = $currentX
                $script:targetX = $sender.Left / $scale
                $script:selectTime = $state.Clock.ElapsedMilliseconds
            }
        })
    }
    $choices[3].Checked = $true
    $prepare.add_Click({
        if ($state.View.Name -eq 'choose' -and $prepare.Enabled) {
            $prepare.Enabled = $false
            $state.Choice = $selected
            $state.Action = 'prepare'
        }
    })
    $detailText = [Windows.Forms.TextBox]::new()
    $detailText.Multiline = $true
    $detailText.ReadOnly = $true
    $detailText.ScrollBars = 'Vertical'
    $detailText.Visible = $false
    $detailText.BackColor = (Ink '15212b').Color
    $detailText.ForeColor = (Ink 'c6dbe8').Color
    $detailText.Font = Typeface (12*$scale)
    $detailText.SetBounds((24*$scale),(201*$scale),(412*$scale),(79*$scale))
    $form.Controls.Add($detailText)
    $form.AcceptButton = $retry
    $form.CancelButton = $quit
    $retry.add_Click({
        if ($state.View.Failure -and $retry.Enabled) {
            $retry.Enabled = $false
            $state.Action = 'retry'
        }
    })
    $quit.add_Click({ if ($state.View.Failure -or $state.View.Name -eq 'choose') { $form.Close() } })
    $details.add_Click({
        if (-not $state.View.Failure) { return }
        $opening = $details.Text -eq '查看详情'
        $details.Text = if ($opening) { '收起详情' } else { '查看详情' }
        # Reuse the form timer. Reversals start at the current height and
        # never restart the failure message or its frozen elapsed clock.
        $script:oldHeight = $form.ClientSize.Height/$scale
        $script:newHeight = if ($opening) { 300 } else { 212 }
        $script:detailStart = $state.Clock.ElapsedMilliseconds
        $script:resizing = $animate
        $detailText.Visible = $opening -or $animate
        if (-not $animate) { Set-WindowHeight $newHeight }
        $form.Invalidate()
    })
    $form.add_FormClosing({
        param($sender,$eventArgs)
        if (-not $state.Stop -and $eventArgs.CloseReason -eq 'UserClosing') {
            if ($state.View.Failure -or $state.View.Name -eq 'choose') { $state.Action = 'exit' }
            else { $eventArgs.Cancel = $true }
        }
    })

    function Draw-Check($g,$x,$y,$color) {
        $pen = Stroke $color 1.6
        $g.DrawLine($pen,($x-4),$y,($x-1),($y+3))
        $g.DrawLine($pen,($x-1),($y+3),($x+5),($y-3))
    }
    function Draw-Window($g) {
        $g.ScaleTransform($scale,$scale)
        $g.SmoothingMode = 'AntiAlias'
        $g.TextRenderingHint = 'ClearTypeGridFit'
        $g.FillRectangle((Ink '15212b'),0,0,460,58)
        $g.DrawLine((Stroke '293d4c'),0,58,460,58)
        $box = Round-Box 1 1 458 (($form.Height/$scale)-2) 12
        $g.DrawPath((Stroke '3a5263'),$box)
        $box.Dispose()
        $mark = Round-Box 24 17 24 24 6
        $g.FillPath((Ink '58cef3'),$mark)
        $mark.Dispose()
        $g.DrawString('P',(Typeface 18 Bold),(Ink '102433'),27,16)
        $g.DrawString('PerfCollect',(Typeface 16 Bold),(Ink 'eef6fc'),55,18)
        if ($name -ne 'choose') {
            $g.DrawString('已用时',(Typeface 12),(Ink '9fb6c5'),350,21)
            $g.DrawString(('{0:00}:{1:00}' -f [Math]::Floor($seconds/60),($seconds%60)),(Typeface 12),(Ink 'c6dbe8'),395,21)
        }
        $label,$note,$step = $phases[$name]
        if ($name -eq 'choose') {
            if ($selected -ne 'desktop') { $note = "将联网准备工作台和 $selectedLabel 缺少的组件。" }
            $g.DrawString($label,(Typeface 19 Bold),(Ink 'eef6fc'),21,77)
            $g.DrawString($note,(Typeface 13),(Ink 'a7bdca'),22,112)
            $g.FillRectangle((Ink '58cef3'),($currentX+16),191,65,2)
            return
        }
        if ($view.Failure) {
            $g.DrawEllipse((Stroke 'ffb477' 1.5),24,86,18,18)
            $g.DrawString('!',(Typeface 13 Bold),(Ink 'ffb477'),29,86)
        } elseif ($name -eq 'ready') {
            $g.DrawEllipse((Stroke '73dca4' 1.5),24,86,18,18)
            Draw-Check $g 33 95 '73dca4'
        } else {
            $g.DrawEllipse((Stroke '395666' 2),24,86,18,18)
            $g.DrawArc((Stroke '58cef3' 2),24,86,18,18,(180+360*($motion%950)/950),165)
        }
        $lift = 3*$remaining
        $g.DrawString($label,(Typeface 19 Bold),(Ink 'eef6fc'),52,(81+$lift))
        $g.DrawString($note,(Typeface 13),(Ink 'a7bdca'),22,(116+$lift))
        if ($view.Failure) { return }
        $steps = @('检查环境','下载组件','安装与检查')
        for ($i=0;$i -lt 3;$i++) {
            $x = 24+163*$i
            $ink = '92a9b9'
            if ($step -gt $i) {
                $ink = 'c6dbe8'
                $g.FillEllipse((Ink '244553'),$x,160,18,18)
                Draw-Check $g ($x+9) 169 '58cef3'
            } else {
                $border = '4b6270'
                if ($step -eq $i) {
                    $ink = $border = '58cef3'
                    $g.FillEllipse((Ink '173848'),$x,160,18,18)
                }
                $g.DrawEllipse((Stroke $border),$x,160,18,18)
                $g.DrawString([string]($i+1),(Typeface 11),(Ink $ink),($x+4),161)
            }
            $g.DrawString($steps[$i],(Typeface 12),(Ink $ink),($x+23),160)
            if ($i -eq 2) { break }
            $bar = if ($step -gt $i) { '43839c' } else { '344b59' }
            $g.FillRectangle((Ink $bar),($x+86),168,68,2)
            if ($step -eq $i) {
                $offset = if ($animate) { 24*(1-[Math]::Cos($motion*[Math]::PI/1000)) } else { 24 }
                $g.FillRectangle((Ink '52c7e9'),($x+86+$offset),168,20,2)
            }
        }
    }
    function Update-Window {
        $snapshot = $state.View
        $elapsed = $state.Clock.ElapsedMilliseconds
        $held = $snapshot.Failure -or $snapshot.Name -eq 'ready'
        $second = if ($held) { [Math]::Floor($snapshot.Since/1000) } else { [Math]::Floor($elapsed/1000) }
        $age = [Math]::Max(0.0,($elapsed-$snapshot.Since))
        $script:remaining = if ($animate) { [Math]::Pow([Math]::Max(0.0,1-$age/190),3) } else { 0 }
        $phase = $snapshot.Name
        if ($phase -eq 'download' -and $elapsed-$snapshot.Since -ge 60000) { $phase = 'slow' }
        if ($name -ne $phase -or -not [object]::ReferenceEquals($view,$snapshot)) {
            $script:detailStart = $null
            $script:resizing = [bool]$name -and $animate
            $script:oldHeight = $form.ClientSize.Height/$scale
            $script:view = $snapshot
            $script:name = $phase
            $form.Text = 'PerfCollect · ' + $phases[$name][0]
            $choosing = $name -eq 'choose'
            $prepare.Visible = $choosing
            foreach ($choice in $choices) { $choice.Visible = $choosing }
            $form.AcceptButton = if ($choosing) { $prepare } else { $retry }
            $retry.Visible = $details.Visible = [bool]$view.Failure
            $quit.Visible = $choosing -or $view.Failure
            $quit.Top = if ($choosing) {213*$scale} else {155*$scale}
            $retry.Enabled = $true
            $details.Text = '查看详情'
            $detailText.Visible = $false
            $detailText.Text = $view.Failure
            $script:newHeight = if ($choosing) {270} elseif ($view.Failure) {212} else {202}
            if (-not $resizing) { Set-WindowHeight $newHeight }
            if ($view.Failure) { $retry.Select() }
        } elseif ($phase -eq 'choose') {
            if ($currentX -eq $targetX) { return }
            $t = if ($animate) { [Math]::Min(1.0,[Math]::Max(0.0,($elapsed-$selectTime)/180)) } else { 1.0 }
            $script:currentX = $targetX+($startX-$targetX)*[Math]::Pow((1-$t),3)
        } elseif (-not $resizing -and $seconds -eq $second -and (-not $animate -or $held)) {
            return
        }
        if ($resizing) {
            $fraction = $remaining
            if ($null -ne $detailStart) {
                $fraction = [Math]::Pow([Math]::Max(0.0,1-($elapsed-$detailStart)/180),3)
            }
            Set-WindowHeight ($newHeight+($oldHeight-$newHeight)*$fraction)
            if ($fraction -eq 0) {
                $script:resizing = $false
                if ($null -ne $detailStart -and $newHeight -eq 212) { $detailText.Visible = $false }
            }
        }
        $script:seconds = $second
        $script:motion = if ($animate) { $elapsed } else { 0 }
        $form.Invalidate()
    }
    function Resolve-ProgressError($errorRecord) {
        $state.Stop = $true
        $state.Fault = $errorRecord.Exception.Message
        $form.Close()
    }
    $form.add_Paint({
        param($sender,$eventArgs)
        try { Draw-Window $eventArgs.Graphics }
        catch { Resolve-ProgressError $_ }
    })
    $timer.add_Tick({
        try {
            if ($state.Stop) { $form.Close() }
            else { Update-Window }
        } catch { Resolve-ProgressError $_ }
    })
    $form.add_Shown({ $state.Open = $true })
    function Close-ProgressWindow {
        $timer.Stop()
        $form.Dispose()
        foreach ($item in $resources.Values) { $item.Dispose() }
        $timer.Dispose()
        $state.Open = $false
    }
    Update-Window
    $timer.Start()
}
