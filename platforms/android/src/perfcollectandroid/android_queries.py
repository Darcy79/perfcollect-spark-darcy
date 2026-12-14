# -*- coding: utf-8 -*-
"""HTTP 无关的 Android 只读查询；不持有采集 worker 或更改连接模式。"""

import re
import threading
import time

from platforms.android.discovery.apk_label import get_apk_label


APPS_CACHE_TTL = 60


class AndroidQueries:
    def __init__(self, clock=time.time):
        self.clock = clock
        self._apps_cache = {}
        self._apps_scan_lock = threading.Lock()

    def probe_candidates(self, adb, pattern, *, wechat_package=None):
        from platforms.android.target.probe import probe_once
        if wechat_package is not None:
            return probe_once(adb, pattern, wechat_package=wechat_package)
        return probe_once(adb, pattern)

    def scan_apps(self, adb, force=False):
        """包列表 60s 缓存；并发只扫描一次，错误不缓存。"""
        serial = adb.serial
        if force:
            self._apps_cache.pop(serial, None)
        now = self.clock()
        cached = self._apps_cache.get(serial)
        if cached and cached[0] > now:
            return cached[1], None
        with self._apps_scan_lock:
            cached = self._apps_cache.get(serial)
            if cached and cached[0] > now:
                return cached[1], None
            try:
                out = adb.shell(["pm", "list", "packages", "-3", "-f"])
            except Exception as exc:
                return [], f"列出应用失败: {exc}"
            apps, seen = [], set()
            for line in out.splitlines():
                s = line.strip()
                if s.startswith("package:"):
                    rest = s[len("package:"):].strip()
                    path, _, pkg = rest.rpartition("=")
                    if not pkg:
                        pkg, path = path, ""
                    if pkg and pkg not in seen:
                        seen.add(pkg)
                        apps.append({"pkg": pkg, "apk": path})
            apps.sort(key=lambda a: a["pkg"])
            self._apps_cache[serial] = (self.clock() + APPS_CACHE_TTL, apps)
            return apps, None

    def find_aapt(self, adb):
        try:
            out = adb.shell(["sh", "-c",
                "ls /system/bin/aapt /system/bin/aapt2 /system/xbin/aapt "
                "/system/xbin/aapt2 2>/dev/null"])
        except Exception:
            return None
        for line in out.splitlines():
            if line.strip():
                return line.strip()
        return None

    def aapt_label(self, adb, aapt, apk_path, *, diagnostics=None):
        try:
            out = adb.shell([aapt, "dump", "badging", apk_path])
        except Exception as exc:
            if diagnostics is not None:
                diagnostics.update(reason="read_failed", exception_type=type(exc).__name__[:80])
            return None
        labels = {}
        fallback = None
        for line in out.splitlines():
            s = line.strip()
            match = re.fullmatch(r"application-label(?:-([^:]+))?:['\"](.*?)['\"]", s)
            if match and match.group(2).strip():
                labels.setdefault((match.group(1) or "").lower().replace("_", "-"), match.group(2))
            match = re.search(r"application:\s+label='(.*?)'", s)
            if match:
                fallback = fallback or match.group(1)
        # The product UI is Chinese. Prefer an available simplified Chinese
        # label without issuing another device command or translating names.
        for locale in ("zh-cn", "zh-hans", "zh-hans-cn", "zh", "", "zh-tw", "zh-hant", "zh-hk"):
            if locale in labels:
                if diagnostics is not None:
                    diagnostics["reason"] = "found"
                return labels[locale]
        if diagnostics is not None:
            diagnostics["reason"] = "found" if fallback else "label_missing" if out.strip() else "empty_output"
        return fallback

    def apk_label(self, adb, package, apk_path, *, diagnostics=None, cancelled=None):
        if diagnostics is None and cancelled is None:
            return get_apk_label(adb, package, apk_path)
        return get_apk_label(adb, package, apk_path, diagnostics=diagnostics, cancelled=cancelled)
