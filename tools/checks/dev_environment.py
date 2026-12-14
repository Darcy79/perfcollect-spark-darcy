"""Local test tools only. Never change PATH, install a tool or start a device service."""
import os
from pathlib import Path
import shutil
import sys


def _windows_roots():
    """Probe named install directories on fixed drives, without scanning the disk."""
    import ctypes

    for key in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        if os.environ.get(key):
            yield Path(os.environ[key])
    kernel = ctypes.windll.kernel32
    drives = kernel.GetLogicalDrives()
    for index in range(26):
        if drives & (1 << index):
            drive = chr(65 + index) + ":\\"
            if kernel.GetDriveTypeW(drive) == 3:  # DRIVE_FIXED
                yield Path(drive) / "Program Files"


def _candidates(variable, executable, *, java=False):
    if os.environ.get(variable):
        configured = Path(os.environ[variable].strip('"'))
        yield configured / "bin" if java else configured
    found = shutil.which(executable)
    if found:
        yield Path(found).parent
    if sys.platform != "win32":
        return
    seen = set()
    for root in _windows_roots():
        if root in seen:
            continue
        seen.add(root)
        studio = root / "Huawei" / "DevEco Studio"
        if java:
            yield studio / "jbr/bin"
            yield root / "Android/Android Studio/jbr/bin"
            for pattern in ("Java/jdk*/bin", "Microsoft/jdk*/bin", "JetBrains/*/jbr/bin"):
                yield from sorted(root.glob(pattern), reverse=True)
        else:
            yield root / "LLVM/bin"
            yield studio / "sdk/default/openharmony/native/llvm/bin"


def _complete(directories, names):
    for directory in directories:
        if directory.is_absolute() and all((directory / name).is_file() for name in names):
            return directory
    return None


def find_llvm_bin():
    return _complete(_candidates("PERFCOLLECT_LLVM_BIN", "clang.exe"),
                     ("clang.exe", "lld-link.exe", "llvm-rc.exe"))


def find_jdk_bin():
    suffix = ".exe" if sys.platform == "win32" else ""
    return _complete(_candidates("JAVA_HOME", "javac", java=True),
                     ("javac" + suffix, "java" + suffix))
