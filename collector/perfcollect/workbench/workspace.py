"""Persistent local dashboard and pre-capture device preparation."""
import errno
import signal
import sys
import threading
import time

from perfcollect.capture.capture_outcome import invoke_capture, completion_message


class ConsoleStartInput:
    """Windows终端备用输入：随等待循环轮询，不遗留跨采集会话的input线程。"""

    def __init__(self, console=None):
        if console is None and sys.platform == "win32" and sys.stdin and sys.stdin.isatty():
            import msvcrt
            console = msvcrt
        self.console = console
        self.buffer = []
        self.special = False
        # 丢弃在进入本次目标准备前留下的按键。
        if console:
            for _ in range(256):
                if not console.kbhit():
                    break
                console.getwch()

    def poll(self):
        if not self.console:
            return None
        for _ in range(256):
            if not self.console.kbhit():
                break
            char = self.console.getwch()
            if self.special:
                self.special = False
                continue
            if char in ("\x00", "\xe0"):
                self.special = True
            elif char in ("\r", "\n"):
                result = "".join(self.buffer)
                self.buffer.clear()
                print(flush=True)
                return result
            elif char == "\b":
                if self.buffer:
                    self.buffer.pop()
                    print("\b \b", end="", flush=True)
            elif char == "\x03":
                signal.raise_signal(signal.SIGINT)
                return None
            elif char.isprintable():
                self.buffer.append(char)
                print(char, end="", flush=True)
        return None


class WorkspacePortError(RuntimeError):
    """工作台未能绑定端口。"""

    def __init__(self, port):
        super().__init__(f"端口 {port} 已被占用")
        self.port = port


def port_candidates(preferred, explicit):
    return (preferred,) if explicit or preferred == 0 else range(preferred, 65536)


def start_workspace_server(preferred, explicit, output_dir, server_factory=None):
    """实际绑定后再选端口；只对地址占用回退，不掩盖权限等其他错误。"""
    if server_factory is None:
        from perfcollect.workbench.web import WebServer
        server_factory = WebServer
    for candidate in port_candidates(preferred, explicit):
        server = server_factory(port=candidate, output_dir=output_dir)
        try:
            actual = server.start()
            server.port = actual
            return server, actual
        except OSError as exc:
            server.stop()
            if exc.errno != errno.EADDRINUSE and getattr(exc, "winerror", None) != 10048:
                raise
            if explicit:
                raise WorkspacePortError(candidate) from exc
    raise WorkspacePortError(preferred)


class Preparation:
    def __init__(self, web, manager_factory=None, harmony_factory=None, platforms=None, ios_factory=None,
                 *, initial_platform=None):
        self.web = web
        self.backends = None
        if platforms is None:
            from perfcollect.adapters.builtin_platforms import builtin_platforms, BuiltinBackends
            self.backends = BuiltinBackends(manager_factory, harmony_factory, ios_factory)
            platforms = builtin_platforms(self.backends)
        self.platforms = dict(platforms)
        if not self.platforms:
            raise ValueError("至少需要注册一个采集平台")
        self.platform = initial_platform if initial_platform in self.platforms else next(iter(self.platforms))
        self.generation = 0
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.ready = threading.Event()
        self.discovery_wake = threading.Event()
        self.serial = None
        self.busy = False
        self._probes = set()
        self._scanned_generation = None
        self._failed_serial = None
        self.accepting = True
        self.state = {"devices": [], "message": self.platforms[self.platform].connection_prompt, "busy": False}

    def snapshot(self):
        with self.lock:
            return {**self.state, "platform": self.platform, "busy": self.busy, "refreshing": self.platform in self._probes,
                    "discovery_pending": self._scanned_generation != self.generation,
                    "available": self.accepting,
                    "capabilities": self.platforms[self.platform].capabilities.to_dict(),
                    "connection_prompt": self.platforms[self.platform].connection_prompt,
                    "platforms": {key: {"label": item.label or key, **item.capabilities.to_dict()}
                                  for key, item in self.platforms.items()}}

    def set_platform(self, platform):
        if platform not in self.platforms:
            return False, "此平台尚未提供采集后端"
        with self.lock:
            if self.busy or not self.accepting or self.closed.is_set():
                return False, "请先停止并返回连接准备页"
            self.platform = platform
            self.generation += 1
            self._failed_serial = None
            self.state.pop('preparation_action', None)
            self.state.pop('tool_offer', None)
            self.state.update(devices=[], message="正在检测所选系统的设备…")
            self.platforms[platform].reset()
        self.web.detach_device_services()
        self.web.set_status(platform=platform, target="", process_pattern="",
                            target_capabilities=self.platforms[platform].capabilities.to_dict())
        self.discovery_wake.set()
        return True, None

    def refresh(self):
        with self.lock:
            if self.busy or self.platform in self._probes or not self.accepting or self.closed.is_set():
                return
            platform, generation = self.platform, self.generation
            self._probes.add(platform)
        try:
            registration = self.platforms[platform]
            devices = registration.devices()
            message = registration.discovery_message(devices)
            with self.lock:
                if generation == self.generation and self.accepting and not self.busy:
                    self._scanned_generation = generation
                    self.state["devices"] = devices
                    self.state.pop('preparation_action', None)
                    self.state.pop('tool_offer', None)
                    # A background scan must not hide a failed connection while
                    # the user is still looking at the same available device.
                    if self._failed_serial and not any(
                            d.get('serial') == self._failed_serial and d.get('state') == 'device'
                            for d in devices):
                        self._failed_serial = None
                    if message is not None and not self._failed_serial:
                        self.state["message"] = message
        except Exception as exc:
            with self.lock:
                if generation == self.generation and self.accepting and not self.busy:
                    self._scanned_generation = generation
                    self.state["devices"] = []
                    self._failed_serial = None
                    self.state["preparation_action"] = getattr(exc, 'preparation_action', None)
                    self.state.pop('tool_offer', None)
                    if self.state['preparation_action'] == 'prepare_' + platform:
                        from perfcollect.workbench.desktop_device_tools import public_tool_offer
                        self.state['tool_offer'] = public_tool_offer(platform)
                    self.state["message"] = str(exc)
        finally:
            with self.lock:
                self._probes.discard(platform)
                if generation != self.generation and self.platform == platform:
                    self.discovery_wake.set()

    def choose(self, serial, wireless=False, expected_identity=None, platform=None):
        with self.lock:
            if self.busy or not self.accepting or self.closed.is_set():
                return False, "正在准备或采集中，请稍候；停止并保存后才能更换连接。"
            if platform is not None and platform != self.platform:
                return False, "平台选择已变化，请刷新设备列表。"
            if not serial:
                return False, "请先选择手机。"
            selected_platform = self.platform
            registration = self.platforms[selected_platform]
            error = registration.prepare_error(wireless)
            if error:
                return False, error
            self.busy = True
            self._failed_serial = None
            self.state["message"] = registration.wireless_preparing_message if wireless else registration.preparing_message
        def work():
            try:
                selected = registration.prepare(serial, wireless, expected_identity)
                with self.lock:
                    if self.closed.is_set():
                        return
                    self.serial = selected
                    self.state["prepared_connection"] = {"device": selected, "selected_serial": serial}
                    self.accepting = False
                    self.state["message"] = registration.wireless_ready_message if wireless else registration.ready_message
                    self.ready.set()
            except Exception as exc:
                with self.lock:
                    self._failed_serial = serial
                    self.state["message"] = str(exc)
            finally:
                with self.lock:
                    self.busy = False
        threading.Thread(target=work, daemon=True, name="device-prepare").start()
        return True, None

    def reset(self, message=None):
        self.web.detach_device_services()
        self.web.set_switch_callback(None)
        self.web.set_stop_callback(None)
        self.web.take_start_request()
        with self.lock:
            self._failed_serial = self.serial if message else None
            self.serial = None
            self.state.pop("prepared_connection", None)
            self.ready.clear()
            self.accepting = True
            self.state["message"] = message or self.platforms[self.platform].connection_prompt
        status = getattr(self.web, "status", {})
        # Legacy `completed` controls review visibility, never capture success.
        has_recording = isinstance(status, dict) and bool(status.get("report_name"))
        cleared = {} if has_recording else dict(device="", device_info=None, connection=None, pid=None)
        self.web.set_status(phase="prepare", platform=self.platform, workspace=True, running=False, completed=has_recording,
                            target_capabilities=self.platforms[self.platform].capabilities.to_dict(),
                            completion_error=(message or "") if has_recording else "", mismatch=None, **cleared)


def run_workspace(args, capture):
    from perfcollect.workbench.web import open_browser_when_ready
    preferred = 8080 if args.port is None else args.port
    try:
        web, port = start_workspace_server(preferred, args.port is not None, args.output)
    except (OSError, WorkspacePortError) as exc:
        print(f"[ERROR] 工作台启动失败：{exc}。请关闭已运行的窗口或使用其他--port。", flush=True)
        return 2
    prep = Preparation(web, initial_platform=getattr(args, 'desktop_platform', None))
    web.preparation = prep
    prep.reset("连接手机后，选择本次采集方式。")
    web.set_shutdown_callback(prep.closed.set)
    if getattr(args, 'desktop_ready_file', None):
        from desktop_runtime import publish_ready, watch_parent
        publish_ready(args.desktop_ready_file, port)
        watch_parent(web.request_shutdown)
    if preferred and port != preferred:
        print(f"[!] 端口 {preferred} 已被占用，改用 {port}", flush=True)
    print(f"[+] 看板已启动：http://127.0.0.1:{port}/；连接手机和选择应用均在页面完成。", flush=True)
    if not args.no_browser:
        open_browser_when_ready(port)

    def discover():
        while not prep.closed.is_set():
            prep.discovery_wake.clear()
            threading.Thread(target=prep.refresh,daemon=True,name="platform-device-probe").start()
            prep.discovery_wake.wait(3)
    threading.Thread(target=discover, daemon=True, name="device-discovery").start()
    signal.signal(signal.SIGINT, lambda *_: web.request_shutdown())
    try:
        while not prep.closed.is_set():
            if not prep.ready.wait(0.2) or prep.closed.is_set():
                continue
            serial = prep.serial
            web.clear_latest()
            web.set_status(phase="initializing", completed=False, run_id="", report_name="", started_at=None,
                           report_exports=None, capture_outcome=None, completion_error="", platform_failure_reason=None,
                           message="正在读取设备信息，请稍候…")
            error = None
            try:
                registration = prep.platforms[prep.platform]
                outcome = invoke_capture(lambda: registration.capture(web, serial, capture))
                web.set_status(capture_outcome=outcome.to_dict())
                exports = web.status.get("report_exports") if isinstance(web.status, dict) else None
                error = completion_message(outcome, exports)
                if error:
                    print(error, flush=True)
            except (Exception, SystemExit) as exc:
                error = f"采集准备或运行失败：{exc}。请检查连接后重试；已有记录不会被覆盖。"
                print(error, flush=True)
            finally:
                if not prep.closed.is_set():
                    prep.reset(error)
                    web.set_shutdown_callback(prep.closed.set)
                    signal.signal(signal.SIGINT, lambda *_: web.request_shutdown())
    finally:
        prep.closed.set()
        web.stop()
