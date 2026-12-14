# -*- coding: utf-8 -*-
"""ADB 桥：设备发现、命令执行、环境自检。

仅使用 Python 标准库。
adb 定位策略：依次探测候选路径，用 `adb version` 验证可用性——
  1) C:/platform-tools/adb.exe（常见解压位置）
  2) 环境变量 ANDROID_HOME 下的 platform-tools/adb.exe
  3) 当前用户目录下的 platform-tools/adb.exe
  4) PATH 中的 adb
  5) 当前版本 manifest 锁定的 PerfCollect 托管 ADB
这样即使 PATH 里的 adb 损坏（如误复制进 System32 导致 DLL 加载失败），
也能自动切换到可用的那份。
"""

import json
import os
from pathlib import Path
from platform_paths import platform_root
import re
import shutil
import subprocess
import time


class AdbError(Exception):
    """ADB 相关错误，带用户可读的中文信息。"""


class AdbToolMissing(AdbError):
    """No runnable ADB was found during tool discovery."""

    preparation_action = "prepare_android"

    def __init__(self):
        super().__init__(
            "未找到可用的 ADB。请在桌面准备页安装 Android 工具，"
            "或将已解压的 Android SDK Platform-Tools 加入 PATH。"
        )


_WINDOWS_TOOL_MANIFEST = (
    platform_root("android") / "deployment" / "windows-tool.json"
)


def _managed_adb_path():
    local_app_data = os.environ.get("LOCALAPPDATA")
    if os.name != "nt" or not local_app_data:
        return None
    try:
        with _WINDOWS_TOOL_MANIFEST.open(encoding="utf-8") as manifest:
            data = json.load(manifest)
    except (OSError, ValueError):
        return None
    digest = data.get("sha256") if isinstance(data, dict) else None
    if not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None:
        return None
    return str(Path(local_app_data) / "PerfCollect" / "device-tools" / "android" / digest / "adb.exe")


# 瞬时通道错误特征（对异常文本做小写包含匹配）：adb 链路抖动，重试可能恢复。
# 命令本身失败（Permission denied / No such file or directory 等）重试无意义。
# （2026-09-11 事故：主机 adb 通道瞬时失败被逐指标判成 no_layer/pid 失效，
# 造成大面积数据空洞；单次重试即可消除大部分瞬时抖动。）
_TRANSIENT_ERRORS = (
    "error: closed", "device offline", "device not found",
    "adb: device", "connection reset",
)


def _adb_candidates():
    yield r"C:\platform-tools\adb.exe"
    android_home = os.environ.get("ANDROID_HOME")
    if android_home:
        yield os.path.join(android_home, "platform-tools", "adb.exe")
    yield os.path.expanduser(r"~\platform-tools\adb.exe")
    yield shutil.which("adb")
    yield _managed_adb_path()


def _find_adb():
    """返回第一个可用的 adb 绝对路径；全失败返回 None。"""
    seen = set()
    for path in _adb_candidates():
        if not path or path in seen:
            continue
        seen.add(path)
        if not os.path.isfile(path):
            continue
        # 用 `adb version` 验证可执行性，过滤掉"文件在但 DLL 缺失"的坏安装
        try:
            r = subprocess.run([path, "version"], capture_output=True, timeout=10)
            if r.returncode == 0:
                return path
        except Exception:
            continue
    return None


class Adb:
    """封装 adb 命令。构造时自动探测设备并锁定 serial。"""

    def __init__(self, serial=""):
        self.adb = _find_adb()
        if not self.adb:
            raise AdbToolMissing()
        self.serial = ""
        self._base = [self.adb]
        if serial:
            self.serial = serial
            self._base = [self.adb, "-s", serial]
        # 自检：确认有设备在线
        self._probe()

    def _probe(self):
        out = self._run(["devices"])
        lines = [l for l in out.splitlines() if l.strip() and not l.strip().startswith("List")]
        if not lines:
            raise AdbError("未检测到设备，请连接USB并授权，或使用实时看板准备无线连接。")
        if self.serial:
            ok = any(
                l.split()[0] == self.serial and l.split()[1] == "device"
                for l in lines
                if len(l.split()) >= 2
            )
            if not ok:
                raise AdbError(f"设备 {self.serial} 不在线（当前连接: {[l.split()[0] for l in lines]}）")
            return
        online = [l.split()[0] for l in lines if len(l.split()) >= 2 and l.split()[1] == "device"]
        if len(online) > 1:
            raise AdbError("检测到多个ADB连接，请用 --serial 指定设备，或在实时看板选择：" + ", ".join(online))
        if online:
            self.serial = online[0]
            self._base = [self.adb, "-s", self.serial]
            return
        raise AdbError("未找到处于 device 状态的设备（有 device 前缀设备但未授权，请在手机上允许 USB 调试）。")

    def is_device_alive(self):
        """探活：设备是否仍在线（连续采样失败时的断连诊断用，2026-08-21）。"""
        try:
            out = self._run(["devices"])
            for l in out.splitlines():
                parts = l.split()
                if len(parts) >= 2 and parts[0] == self.serial and parts[1] == "device":
                    return True
        except Exception:
            pass
        return False

    @staticmethod
    def _is_transient(exc):
        """判定是否为值得重试的 adb 瞬时通道错误。

        超时（subprocess.TimeoutExpired）**不算**可重试错误——20s 超时后再重试
        一次，单点最坏耗时翻倍到 40s；且超时通常意味设备端长时间无响应，立即
        重试大概率仍超时。取舍：超时直接抛出，由上层退避节奏处理
        （main.backoff_sleep）。
        """
        if isinstance(exc, subprocess.TimeoutExpired):
            return False
        s = str(exc).lower()
        return any(k in s for k in _TRANSIENT_ERRORS)

    def shell(self, args, retries=1):
        """执行 adb shell 命令，返回 stdout 文本。

        瞬时通道错误（error: closed / device offline 等）自动重试 retries 次
        （默认 1 次，间隔 ~0.15s）；命令本身失败与超时不重试。
        默认仅 1 次：本方法被 fps(0.5s)/cpu(1s)/mem(2s) 等高频采样线程共用，
        多次重试会成倍放大设备负载与最坏单点延迟。

        参数统一用单引号包裹再发给设备端 shell——
        layer 名含 [ ] ( ) 等 shell 特殊字符（如 SurfaceView[com.tencent.mm/...]），
        不包裹会被 glob/子shell 展开导致命令失败。
        """
        quoted = ["'" + a.replace("'", "'\\''") + "'" for a in args]
        attempt = 0
        while True:
            try:
                return self._run(["shell"] + quoted)
            except Exception as e:
                attempt += 1
                if attempt > retries or not self._is_transient(e):
                    raise
                time.sleep(0.15)

    def fps_shell(self, args):
        """Reuse a dedicated shell; on any channel failure return to ordinary queries."""
        from platforms.android.connection.adb_fps import FpsShell, FpsShellError
        self.fps_probe_recording = None
        if getattr(self, "fps_query_mode", "persistent") != "probe":
            self.close_fps_probe()
        if getattr(self, "fps_query_mode", "persistent") == "probe" and not getattr(self, "_fps_probe_disabled", False):
            from platforms.android.runtime.fps_probe import FpsProbe
            try:
                path = getattr(self, "fps_probe_path", None)
                if not path:
                    raise FpsShellError(getattr(self, "fps_probe_reason", None) or "FPS probe unavailable")
                channel = getattr(self, "_fps_probe_channel", None)
                if channel is not None and channel.layer != args[-1]:
                    self.close_fps_probe()
                    channel = None
                if channel is None:
                    channel = FpsProbe(self, path, args[-1], getattr(self, "fps_probe_interval", .5))
                    self._fps_probe_channel = channel
                result = channel.query(args)
                self.fps_probe_recording = channel.recording
                self.fps_query_transport = "native_fps_probe"
                return result
            except (FpsShellError, AdbError, OSError, ValueError, subprocess.SubprocessError) as error:
                self.fps_query_fallback_reason = "FPS probe fallback: " + str(error)[:180]
                self._fps_probe_disabled = True
                self.close_fps_probe()
        if getattr(self, "fps_query_mode", "persistent") == "oneshot" or getattr(self, "_fps_disabled", False):
            self.fps_query_transport = "oneshot"
            return self.shell(args)
        try:
            if getattr(self, "_fps_channel", None) is None:
                self._fps_channel = FpsShell(self._base)
            result = self._fps_channel.query(args)
            self.fps_query_transport = "persistent"
            return result
        except (FpsShellError, OSError) as error:
            self.fps_query_fallback_reason = str(error)[:200]
            self._fps_disabled = True
            self.close_fps_shell()
            self.fps_query_transport = "oneshot"
            return self.shell(args)

    def close_fps_probe(self):
        channel, self._fps_probe_channel = getattr(self, "_fps_probe_channel", None), None
        if channel is not None:
            channel.close()

    def close_fps_shell(self):
        self.close_fps_probe()
        channel, self._fps_channel = getattr(self, "_fps_channel", None), None
        if channel is not None:
            channel.close()

    def exec_out(self, args, timeout=30):
        """执行 adb exec-out，返回原始 stdout（bytes，保留二进制）。

        用于读取 APK 内部二进制文件（unzip -p 提取的 AXML / resources.arsc）——
        shell() 的 text 模式会破坏二进制数据，必须走 exec-out。
        """
        quoted = ["'" + a.replace("'", "'\\''") + "'" for a in args]
        proc = subprocess.run(
            self._base + ["exec-out"] + quoted,
            capture_output=True,
            timeout=timeout,
        )
        return proc.stdout

    def _run(self, args, timeout=20):
        proc = subprocess.run(
            self._base + args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if proc.returncode != 0:
            raise AdbError(f"adb 命令失败: {' '.join(self._base + args)}\n{proc.stderr.strip()[:500]}")
        return proc.stdout
