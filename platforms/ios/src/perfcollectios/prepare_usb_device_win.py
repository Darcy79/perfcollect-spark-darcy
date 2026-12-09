"""Windows ownership handles used only by explicit iOS USB preparation."""
import asyncio
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading

from .transport import TransportError
from .tunneld_usb import HOST, PORT


class Handles:
    def __init__(self):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.create_event = kernel.CreateEventW
        self.create_event.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        self.create_event.restype = wintypes.HANDLE
        self.open_event = kernel.OpenEventW
        self.open_event.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        self.open_event.restype = wintypes.HANDLE
        self.create_mutex = kernel.CreateMutexW
        self.create_mutex.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        self.create_mutex.restype = wintypes.HANDLE
        self.close = kernel.CloseHandle
        self.close.argtypes = [wintypes.HANDLE]
        self.close.restype = wintypes.BOOL
        self.set_event = kernel.SetEvent
        self.set_event.argtypes = [wintypes.HANDLE]
        self.set_event.restype = wintypes.BOOL
        self.wait = kernel.WaitForSingleObject
        self.wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.wait.restype = wintypes.DWORD

    @contextmanager
    def lock(self):
        ctypes.set_last_error(0)
        handle = self.create_mutex(None, False, r"Local\PerfCollect.IOS.USB.Preparation")
        error = ctypes.get_last_error()
        if not handle:
            raise ctypes.WinError(error)
        try:
            if error == 183:
                raise TransportError("service_unavailable", "已有 iOS USB 准备正在运行，请等待后重试。")
            yield
        finally:
            self.close(handle)

    @contextmanager
    def signals(self, token, *, create):
        events = {}
        try:
            for key in ("ready", "commit", "abort", "closed"):
                name = rf"Local\PerfCollect.IOS.USB.{token}.{key}"
                if create:
                    ctypes.set_last_error(0)
                    handle = self.create_event(None, True, False, name)
                    error = ctypes.get_last_error()
                else:
                    handle = self.open_event(0x100002, False, name)  # SYNCHRONIZE | EVENT_MODIFY_STATE
                    error = ctypes.get_last_error()
                if handle:
                    events[key] = handle
                if not handle or (create and error == 183):
                    raise ctypes.WinError(error)
            yield Signals(self, events)
        finally:
            for handle in events.values():
                self.close(handle)


class Signals:
    def __init__(self, api, events):
        self.api, self.events = api, events

    def set(self, key):
        if not self.api.set_event(self.events[key]):
            raise ctypes.WinError(ctypes.get_last_error())

    def is_set(self, key):
        result = self.api.wait(self.events[key], 0)
        if result not in (0, 258):
            raise ctypes.WinError(ctypes.get_last_error())
        return result == 0


def process_started(pid):
    import psutil
    try:
        process = psutil.Process(pid)
        return process.create_time() if process.is_running() else None
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def desktop_parent_started(pid):
    """Allow a direct desktop parent or one positively identified venv redirector."""
    import psutil
    try:
        worker = psutil.Process()
        parent = worker.parent()
        if parent is None:
            return None
        if parent.pid != pid:
            launcher = os.path.normcase(os.path.abspath(sys.executable))
            actual = os.path.normcase(os.path.abspath(parent.exe()))
            if sys.prefix == sys.base_prefix or actual != launcher:
                return None
            desktop = parent.parent()
            if desktop is None or desktop.pid != pid:
                return None
            if not desktop.create_time() <= parent.create_time() <= worker.create_time():
                return None
        else:
            desktop = parent
        started = desktop.create_time()
        return started if process_started(pid) == started and parent.is_running() else None
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return None


def is_elevated():
    return bool(ctypes.WinDLL("shell32").IsUserAnAdmin())


def exclusive_listener():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((HOST, PORT))
        return sock
    except BaseException:
        sock.close()
        raise


def _runas(arguments):
    class ShellExecuteInfo(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG), ("hwnd", wintypes.HWND),
                    ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR),
                    ("lpParameters", wintypes.LPCWSTR), ("lpDirectory", wintypes.LPCWSTR),
                    ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                    ("lpIDList", wintypes.LPVOID), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                    ("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    execute = shell.ShellExecuteExW
    execute.argtypes = [ctypes.POINTER(ShellExecuteInfo)]
    execute.restype = wintypes.BOOL
    source = str(Path(__file__).resolve().parents[1])
    code = "import sys; sys.path.insert(0,sys.argv.pop(1)); from perfcollectios.prepare_usb_device import main; raise SystemExit(main())"
    info = ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = 0x100 | 0x40  # SEE_MASK_NOASYNC | SEE_MASK_NOCLOSEPROCESS
    info.lpVerb = "runas"
    info.lpFile = sys.executable
    info.lpParameters = subprocess.list2cmdline(["-I", "-B", "-c", code, source, *arguments])
    info.lpDirectory = str(Path(os.environ["SystemRoot"]) / "System32")
    info.nShow = 0
    if not execute(ctypes.byref(info)):
        code = ctypes.get_last_error()
        if code == 1223:
            raise TransportError("cancelled", "已取消 Windows 管理员授权，未启动 iOS USB 隧道。")
        raise ctypes.WinError(code)
    if info.hProcess:
        Handles().close(info.hProcess)


async def request_elevation(arguments):
    loop = asyncio.get_running_loop()
    result = loop.create_future()
    def finish(error):
        if not result.done():
            if error is None:
                result.set_result(None)
            else:
                result.set_exception(error)
    def launch():
        error = None
        try:
            _runas(arguments)
        except Exception as exc:
            error = exc
        if not loop.is_closed():
            try:
                loop.call_soon_threadsafe(finish, error)
            except RuntimeError:
                pass
    # UAC is a Windows-owned prompt. On local timeout the elevated child
    # independently rejects an expired/cancelled rendezvous before binding.
    threading.Thread(target=launch, daemon=True).start()
    await result
