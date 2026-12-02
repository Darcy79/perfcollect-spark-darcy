# -*- coding: utf-8 -*-
"""功耗温度采集（V0.2 新增）。

双通道读取（覆盖不同机型权限差异）：
  1) 优先 /sys/class/power_supply/battery/*（部分机型可读，含电流 current_now）
  2) 失败降级 `dumpsys battery`（免 root 标准接口，含温度/电压，无电流）

单位统一：
  temp   -> °C（sys 为 0.1°C/单位；dumpsys 为 0.1°C）
  current-> mA（sys 为 uA）
  voltage-> V （sys 为 uV；dumpsys 为 mV）
  power  -> W （= 电压×电流，电流缺失时为 None）

容错：任一指标读不到返回 None，不中断采集。
"""

import math
import shlex

BATTERY = "/sys/class/power_supply/battery"
# sys 节点首次探测失败后的低频重试间隔。既避免不支持的 ROM 每轮多做
# 两次无效 cat，又不会因启动阶段一次 ADB 抖动就整段采集永久丢失电流/功率。
SYS_REPROBE_INTERVAL = 30.0

# Sanity bounds catch implausible unit mismatches without suppressing hot readings.
BATTERY_TEMP_MIN_C = -40.0
BATTERY_TEMP_MAX_C = 125.0


class ThermalCollector:
    def __init__(self, adb, base=BATTERY, sys_reprobe_interval=SYS_REPROBE_INTERVAL):
        self.adb = adb
        self.base = base
        self.sys_reprobe_interval = max(float(sys_reprobe_interval), 0.0)
        # 降级模式缓存：sys 节点若确认不可读（如部分设备需 root），直接走 dumpsys，
        # 避免每轮都做 3 次无效 cat 往返（性能优化 2026-08-12）
        self.sys_unavailable = None   # None=未探测, True=当前不可读
        self._next_sys_probe = 0.0

    def _probe_sys(self, ts):
        """探测 sys 节点是否可读；失败后降级，到期再低频重试。"""
        if self.sys_unavailable is False:
            return True
        if self.sys_unavailable is True and ts < self._next_sys_probe:
            return False
        ok = 0
        for name in ("temp", "current_now"):
            if self._read_sys(name) is not None:
                ok += 1
        # 只要有一个节点可读就保留 sys 通道；全部失败则降级
        self.sys_unavailable = ok == 0
        self._next_sys_probe = (ts + self.sys_reprobe_interval
                                if self.sys_unavailable else 0.0)
        return not self.sys_unavailable

    def _read_sys(self, name):
        """读 sys 节点原始值（float）。失败返回 None。"""
        try:
            out = self.adb.shell(["cat", f"{self.base}/{name}"])
            value = float(out.strip())
            return value if math.isfinite(value) else None
        except Exception:
            return None

    def _read_dumpsys(self):
        """降级源：dumpsys battery 的温度(0.1°C)与电压(mV)。返回 (temp, volt_mv) 或 None。"""
        try:
            out = self.adb.shell(["dumpsys", "battery"])
        except Exception:
            return None
        temp = volt = None
        for line in out.splitlines():
            s = line.strip()
            if s.startswith("temperature:"):
                try:
                    temp = float(s.split(":", 1)[1].strip())
                except ValueError:
                    pass
            elif s.startswith("voltage:"):
                try:
                    volt = float(s.split(":", 1)[1].strip())
                except ValueError:
                    pass
        if temp is None and volt is None:
            return None
        return temp, volt

    def _sample_sys(self, ts):
        if not self._probe_sys(ts):
            return None, None, None
        temp = self._read_sys("temp") if self.base == BATTERY else None
        return temp, self._read_sys("current_now"), self._read_sys("voltage_now")

    def sample(self, ts):
        result = {"temp_c": None, "current_ma": None, "voltage_v": None, "power_w": None}

        temp, cur, vol = self._sample_sys(ts)
        temperature_source = "battery_sysfs" if temp is not None else None

        # 降级：仅采用单位已知且成功读取的电池温度。
        invalid_temp = temp is not None and not BATTERY_TEMP_MIN_C <= temp / 10 <= BATTERY_TEMP_MAX_C
        if temp is None or invalid_temp or vol is None:
            d = self._read_dumpsys()
            if d:
                dt, dv = d
                if (temp is None or invalid_temp) and dt is not None and math.isfinite(dt):
                    temp = dt               # Android Health HAL: 0.1°C
                    temperature_source = "dumpsys_battery"
                if vol is None and dv is not None and math.isfinite(dv):
                    vol = dv * 1000         # mV -> uV

        if temp is not None:
            temp_c = temp / 10
            if BATTERY_TEMP_MIN_C <= temp_c <= BATTERY_TEMP_MAX_C:
                result["temp_c"] = round(temp_c, 1)
                result["temperature_source"] = temperature_source
            else:
                result["error"] = "temperature_out_of_range"
        if cur is not None:
            result["current_ma"] = round(abs(cur) / 1000, 1)
        if vol is not None:
            result["voltage_v"] = round(vol / 1e6, 2)
        if cur is not None and vol is not None:
            result["power_w"] = round(abs(cur) * vol / 1e12, 3)
        # v70：温度完全读不到时带错误码（此前静默空值 → 报告里只能兜底显示"该指标无值"）
        if result["temp_c"] is None and "error" not in result:
            result["error"] = "read_fail"
        return result


BATTERY_SYS_FIELDS = ("temp", "current_now", "voltage_now")


def battery_sys_command(base=BATTERY):
    path = shlex.quote(base)
    return ["sh", "-c", (
        "for field in temp current_now voltage_now; do "
        "  value=; "
        f'  IFS= read -r value 2>/dev/null < {path}/"$field"; '
        '  printf "%s=%s\\n" "$field" "$value"; '
        "done"
    )]


class BatchedThermalCollector(ThermalCollector):
    """Read battery sysfs in a single shell call, with per-field availability."""

    def _sample_sys(self, ts):
        if self.sys_unavailable and ts < self._next_sys_probe:
            return None, None, None

        values = {}
        try:
            out = self.adb.shell(battery_sys_command(self.base))
        except Exception:
            out = ""
        for line in (out or "").splitlines():
            name, _, field = line.partition("=")
            if name not in BATTERY_SYS_FIELDS:
                continue
            try:
                value = float(field.strip())
            except ValueError:
                continue
            if math.isfinite(value):
                values[name] = value

        self.sys_unavailable = not values
        self._next_sys_probe = ts + self.sys_reprobe_interval if self.sys_unavailable else 0.0
        temp = values.get("temp") if self.base == BATTERY else None
        return temp, values.get("current_now"), values.get("voltage_now")
