"""Standalone Android logcat monitor."""
import time

from platform_paths import import_builtin_module

LogcatMonitor = import_builtin_module("android.evidence.logcat").LogcatMonitor


if __name__ == "__main__":
    # 独立调试：python logcat.py [serial]
    import sys
    from platforms.android.connection.adb import Adb
    serial = sys.argv[1] if len(sys.argv) > 1 else ""
    adb = Adb(serial)
    mon = LogcatMonitor(adb, serial)
    mon.start()
    print("[+] logcat 监听中（Ctrl+C 停止），10 秒窗口…")
    try:
        deadline = time.time() + 10
        while time.time() < deadline:
            for ev in mon.get_events():
                t = ev["t_ms"] / 1000 if ev["t_ms"] is not None else -1
                print(f"[{t:8.1f}s] {ev['level']} {ev['tag']}: {ev['text']}")
            time.sleep(0.2)
    finally:
        mon.stop()
    print("[-] 监听结束")
