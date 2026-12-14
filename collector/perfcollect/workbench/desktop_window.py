"""Native startup presentation, available before WebView2 can paint HTML."""


def bring_to_front(window):
    """One-shot presentation on explicit launch, never a persistent topmost window."""
    from System import Action
    from System.Windows.Forms import FormWindowState

    form = window.native

    def activate():
        if form.IsDisposed:
            return
        if form.WindowState == FormWindowState.Minimized:
            form.WindowState = FormWindowState.Normal
        if not form.Visible:
            form.Show()
        was_topmost = form.TopMost
        try:
            # A hidden launcher may not inherit foreground activation permission.
            # Raise only for this user-requested presentation, then restore z-order policy.
            form.TopMost = True
            form.BringToFront()
            form.Activate()
        finally:
            form.TopMost = was_topmost
        # Shown is raised before WinForms' first paint. Complete that paint while
        # the startup form is still transparent, then reveal its final bounds.
        form.Refresh()
        form.Opacity = 1

    if not form.IsDisposed:
        form.Invoke(Action(activate))


def centered_bounds(area, preferred):
    x, y, width, height = area
    w = max(1, min(preferred[0], width - 48 if width > 48 else width))
    h = max(1, min(preferred[1], height - 48 if height > 48 else height))
    return x + (width - w) // 2, y + (height - h) // 2, w, h


class StartupView:
    def __init__(self, window):
        from System import Action
        from System.Drawing import ColorTranslator, ContentAlignment, Font, Point, Rectangle, Size, Pen
        from System.Drawing.Drawing2D import SmoothingMode
        from System.Windows.Forms import Cursor, DockStyle, FormStartPosition, Label, Panel, Screen, Timer

        self.form = window.native
        # Suppress the unpainted native frame; on_shown reveals the fully laid-out
        # dark startup panel, independently of backend/WebView navigation speed.
        self.form.Opacity = 0
        self.action = Action
        self.dismissed = False
        area = Screen.FromPoint(Cursor.Position).WorkingArea
        x, y, w, h = centered_bounds((area.X, area.Y, area.Width, area.Height),
                                     (self.form.Width, self.form.Height))
        self.form.MinimumSize = Size(min(920, w), min(640, h))
        self.form.StartPosition = FormStartPosition.Manual
        self.form.Bounds = Rectangle(x, y, w, h)

        self.panel = Panel()
        self.panel.Dock = DockStyle.Fill
        self.panel.BackColor = ColorTranslator.FromHtml('#0e151d')
        self.panel.TabStop = False
        self.label = Label()
        self.label.Text = 'PerfCollect\n正在启动采集工作台…'
        self.label.Font = Font('Segoe UI', 14)
        self.label.ForeColor = ColorTranslator.FromHtml('#dbe9f4')
        self.label.TextAlign = ContentAlignment.MiddleCenter
        self.label.Size = Size(360, 80)
        self.spinner = Panel()
        self.spinner.Size = Size(44, 44)
        self.spinner.TabStop = False
        self.angle = 0

        def layout(*_):
            cx, cy = self.panel.ClientSize.Width // 2, self.panel.ClientSize.Height // 2
            self.spinner.Location = Point(cx - 22, cy - 66)
            self.label.Location = Point(cx - 180, cy - 10)

        def paint(_, event):
            event.Graphics.SmoothingMode = SmoothingMode.AntiAlias
            pen = Pen(ColorTranslator.FromHtml('#4fc3f7'), 3)
            try:
                event.Graphics.DrawArc(pen, 4, 4, 36, 36, self.angle, 260)
            finally:
                pen.Dispose()

        def tick(*_):
            self.angle = (self.angle + 15) % 360
            self.spinner.Invalidate()

        self.panel.Controls.Add(self.spinner)
        self.panel.Controls.Add(self.label)
        self.form.Controls.Add(self.panel)
        self.panel.BringToFront()
        self.panel.Resize += layout
        self.spinner.Paint += paint
        self.timer = Timer()
        self.timer.Interval = 40
        self.timer.Tick += tick
        layout()
        self.timer.Start()

    def dismiss(self):
        def remove():
            if self.dismissed:
                return
            self.dismissed = True
            self.timer.Stop()
            self.timer.Dispose()
            self.form.Controls.Remove(self.panel)
            self.label.Font.Dispose()
            self.panel.Dispose()
        if not self.form.IsDisposed:
            self.form.Invoke(self.action(remove))
