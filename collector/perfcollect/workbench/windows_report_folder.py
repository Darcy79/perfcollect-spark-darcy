"""Bring the exact Explorer folder to the front after a user opens a report."""
from contextlib import ExitStack
import ctypes
from ctypes import wintypes
import os
import time
import uuid


class _Variant(ctypes.Structure):
    # VARIANT's largest union member is a pair of pointers (BRECORD).
    _fields_ = [("vt", ctypes.c_ushort), ("reserved", ctypes.c_ushort * 3),
                ("value", ctypes.c_void_p), ("extra", ctypes.c_void_p)]


def _guid(text):
    return (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)


def _find_folder_window(folder):
    """Match a Shell namespace item by PIDL; captions need not be unique."""
    ptr = ctypes.c_void_p
    ole32 = ctypes.OleDLL("ole32")
    shell32 = ctypes.WinDLL("shell32")
    with ExitStack() as cleanup:
        ole32.CoInitialize(None)
        ole32.CoUninitialize.restype = None
        cleanup.callback(ole32.CoUninitialize)

        windows = ptr()
        clsid = _guid("9ba05972-f6a8-11cf-a442-00a0c90a8f39")  # ShellWindows
        iid = _guid("85cb6900-4d95-11cf-960c-0080c7f4ee85")  # IShellWindows
        ole32.CoCreateInstance(ctypes.byref(clsid), None, 4, ctypes.byref(iid), ctypes.byref(windows))
        methods = ctypes.cast(windows, ctypes.POINTER(ctypes.POINTER(ptr))).contents
        release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ptr)(methods[2])  # IUnknown.Release
        cleanup.callback(release, windows)

        pidl = ptr()
        ctypes.OleDLL("shell32").SHParseDisplayName(folder, None, ctypes.byref(pidl), 0, None)
        ole32.CoTaskMemFree.restype = None
        cleanup.callback(ole32.CoTaskMemFree, pidl)
        item = _Variant()
        ctypes.OleDLL("propsys").InitVariantFromBuffer(pidl, shell32.ILGetSize(pidl), ctypes.byref(item))
        cleanup.callback(ctypes.OleDLL("oleaut32").VariantClear, ctypes.byref(item))

        location = _Variant()
        location.vt = 0x400C  # VT_BYREF | VT_VARIANT, wrapping the serialized PIDL
        location.value = ctypes.addressof(item)
        find = ctypes.WINFUNCTYPE(
            ctypes.c_long, ptr, ctypes.POINTER(_Variant), ctypes.POINTER(_Variant), ctypes.c_int,
            ctypes.POINTER(ctypes.c_long), ctypes.c_int, ctypes.POINTER(ptr),
        )(methods[15])  # IShellWindows.FindWindowSW
        deadline = time.monotonic() + 2
        root, dispatch = _Variant(), ptr()
        while True:
            handle = ctypes.c_long()
            hr = find(windows, ctypes.byref(location), ctypes.byref(root), 1, ctypes.byref(handle),
                      0, ctypes.byref(dispatch))
            if dispatch:
                methods_out = ctypes.cast(dispatch, ctypes.POINTER(ctypes.POINTER(ptr))).contents
                ctypes.WINFUNCTYPE(ctypes.c_ulong, ptr)(methods_out[2])(dispatch)
                dispatch.value = None
            if hr == 0 and handle.value:
                # On tabbed Explorer, FindWindowSW returns the ShellTabWindowClass child.
                user32 = ctypes.windll.user32
                user32.GetAncestor.restype = wintypes.HWND
                return user32.GetAncestor(wintypes.HWND(handle.value), 2)  # GA_ROOT
            if hr < 0 or time.monotonic() >= deadline:
                return None
            time.sleep(.08)


def open_in_foreground(folder):
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = wintypes.HWND
    previous = user32.GetForegroundWindow()
    os.startfile(folder)
    try:
        handle = _find_folder_window(folder)
    except OSError:
        # The Shell has already opened the folder, even if activation is unavailable.
        return
    current = user32.GetForegroundWindow()
    if not handle or current == handle or current != previous:
        return  # Already visible, or the user has moved to another window.
    hwnd = wintypes.HWND(handle)
    if user32.IsIconic(hwnd):
        user32.ShowWindowAsync(hwnd, 9)  # SW_RESTORE
    if not user32.SetForegroundWindow(hwnd):
        # A background process can be denied activation. Request visibility
        # within the normal z-order without overriding keyboard focus.
        user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x53)  # NOMOVE|NOSIZE|NOACTIVATE|SHOWWINDOW
