# -*- coding: utf-8 -*-
"""Android battery temperature from the power-supply ABI or Android Health HAL."""

import math


BATTERY = "/sys/class/power_supply/battery"
BATTERY_TEMP_COMMAND = ("cat", BATTERY + "/temp")
DUMPSYS_TEMP_COMMAND = ("sh", "-c", "dumpsys battery | grep '^[[:space:]]*temperature:'")
SYS_REPROBE_INTERVAL = 30.0
BATTERY_TEMP_MIN_C = -40.0
BATTERY_TEMP_MAX_C = 125.0


def _finite_number(raw):
    try:
        value = float(raw)
    except (ValueError, TypeError):
        return None
    return value if math.isfinite(value) else None


class ThermalCollector:
    def __init__(self, adb, base=BATTERY, sys_reprobe_interval=SYS_REPROBE_INTERVAL):
        self.adb = adb
        self.base = base
        self.sys_reprobe_interval = max(float(sys_reprobe_interval), 0.0)
        self._next_sys_probe = None

    def _read_sys(self, ts):
        if self.base != BATTERY or (self._next_sys_probe is not None and ts < self._next_sys_probe):
            return None
        try:
            value = _finite_number(self.adb.shell(list(BATTERY_TEMP_COMMAND)))
        except Exception:
            value = None
        self._next_sys_probe = ts + self.sys_reprobe_interval if value is None else None
        return value

    def _read_dumpsys(self):
        try:
            out = self.adb.shell(list(DUMPSYS_TEMP_COMMAND))
        except Exception:
            return None
        if isinstance(out, str):
            for line in out.splitlines():
                if line.lstrip().startswith("temperature:"):
                    value = _finite_number(line.split(":", 1)[1])
                    if value is not None:
                        return value
        return None

    def sample(self, ts):
        # Both known sources report tenths of a degree Celsius.
        raw = self._read_sys(ts)
        source = "battery_sysfs"
        if raw is None or not BATTERY_TEMP_MIN_C <= raw / 10 <= BATTERY_TEMP_MAX_C:
            fallback = self._read_dumpsys()
            if fallback is not None:
                raw = fallback
                source = "dumpsys_battery"
        if raw is None:
            return {"temp_c": None, "error": "read_fail"}
        if not BATTERY_TEMP_MIN_C <= raw / 10 <= BATTERY_TEMP_MAX_C:
            return {"temp_c": None, "error": "temperature_out_of_range"}
        return {"temp_c": round(raw / 10, 1), "temperature_source": source}
