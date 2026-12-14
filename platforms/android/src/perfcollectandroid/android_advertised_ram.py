"""One-shot Android and Xiaomi ROM sources for the device's advertised RAM."""
import base64
import re
import shlex
from subprocess import TimeoutExpired

from platforms.android.connection.adb import AdbError

from . import _PLATFORM_ROOT

_PROBE = _PLATFORM_ROOT / "probes" / "advertised_ram.dex"
_SOURCES = {
    "system": "ActivityManager.MemoryInfo.advertisedMem",
    "miui": "miui.util.HardwareInfo.getTotalPhysicalMemory",
}
_GB = 1000**3
_GIB = 1024**3


def probe_advertised_ram(adb):
    """Run the bundled DEX once through the selected ADB endpoint."""
    try:
        encoded = base64.b64encode(_PROBE.read_bytes()).decode("ascii")
        command = (
            'dir=$(mktemp -d /data/local/tmp/perfcollect_ram.XXXXXXXX) || exit 1; '
            'dex="$dir/probe.dex"; '
            """trap 'rm -f "$dex"; rmdir "$dir"' EXIT; """
            "trap 'exit 1' HUP INT TERM; "
            '(chmod 400 "$dex" && printf %s ' + encoded + ' | base64 -d >&3) '
            '3>"$dex" || exit 1; '
            'CLASSPATH="$dex" timeout -k 1 4 app_process /system/bin PerfCollectAdvertisedRam'
        )
        out = adb._run(["shell", "-T", "sh", "-c", shlex.quote(command)], timeout=7)
    except (AdbError, OSError, TimeoutExpired):
        return {}
    rows = re.findall(r"^PERFCOLLECT_RAM_V1 ([a-z]+) ([0-9]{1,12})$", out, re.M)
    if len(rows) != 1:
        return {}
    mode, raw = rows[0]
    source = _SOURCES.get(mode)
    if source is None:
        return {}
    capacity = int(raw)
    if not _GB <= capacity <= 256 * _GIB:
        return {}
    result = {"ram_nominal_bytes": capacity, "ram_nominal_source": source}
    for unit in (_GB, _GIB):
        if capacity % unit == 0 and capacity // unit <= 256:
            result["ram_nominal_gb"] = capacity // unit
            break
    return result
