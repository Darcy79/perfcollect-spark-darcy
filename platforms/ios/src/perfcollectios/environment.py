"""Host-only inventory. Does not enumerate, pair, unlock, or query phones."""
import importlib.metadata
import platform
import shutil
import sys

from .environment_check import diagnose_environment


def inventory():
    packages = {}
    for name in ("pymobiledevice3", "tidevice"):
        try:
            packages[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            packages[name] = None
    return {"host_os": platform.platform(), "python": sys.version,
            "packages": packages,
            "tools": {name: shutil.which(name) for name in
                      ("pymobiledevice3", "tidevice", "ideviceinfo", "idevice_id", "iproxy", "xcrun", "xctrace", "devicectl")},
            "device_state": "unknown; no device queries executed", "real_cancel_bound_s": "unknown"}

