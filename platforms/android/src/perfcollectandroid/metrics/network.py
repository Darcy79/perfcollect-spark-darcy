# -*- coding: utf-8 -*-
"""网络流量采集（V0.2 新增）。

目标进程的网络收发速率：`/proc/<pid>/net/dev` 双采样点差值。
- rx_bytes / tx_bytes 为接口累计字节，差值 ÷ 时间间隔 = 速率
- 聚合所有非回环(lo)接口（wlan0 / rmnet0 / eth0 等）
- ⚠️ 口径（2026-08-21 修正）：Android 上普通 App 与 shell 共享 root netns，
  该文件实际是**整机流量**（排除 lo），不是进程级流量；前台小游戏占绝大部分时
  近似可用，但微信主进程心跳/系统后台同步也会被计入。免 root 无严格进程级方案
  （PerfDog 官方免 root 模式同理），报告口径须标注"整机（除 lo）"。

容错：读取失败返回 None 字段，不中断采集；进程网络统计可能受限，视机型。
"""


DEVICE_NETWORK_COMMAND = ("cat", "/proc/net/dev")


def parse_interfaces(out):
    """Parse one complete snapshot. A loopback-only snapshot has no usable interfaces."""
    counters = {}
    seen = set()
    for line in (out or "").splitlines():
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        name = name.strip()
        fields = rest.split()
        if not name or name in seen or len(fields) < 9:
            return None
        try:
            rx, tx = int(fields[0]), int(fields[8])
        except ValueError:
            return None
        if rx < 0 or tx < 0:
            return None
        seen.add(name)
        if name != "lo":
            counters[name] = (rx, tx)
    return counters if seen else None


class DeviceNetworkCollector:
    """Track device network counters across report target changes."""

    def __init__(self, adb):
        self.adb = adb
        self._last = None

    def sample(self, ts):
        result = {"rx_kbps": None, "tx_kbps": None, "scope": "device"}
        try:
            current = parse_interfaces(self.adb.shell(list(DEVICE_NETWORK_COMMAND)))
        except Exception:
            current = None
        if current is None:
            result["error"] = "read_fail"
            return result

        previous = self._last
        if previous is not None and ts <= previous[0]:
            return result
        self._last = (ts, current)
        if not current:
            result["error"] = "no_interfaces"
            return result
        if previous is None:
            return result
        last_ts, last = previous
        if current.keys() != last.keys():
            result["error"] = "interface_changed"
            return result

        for index, field in enumerate(("rx_kbps", "tx_kbps")):
            deltas = [counts[index] - last[name][index] for name, counts in current.items()]
            if min(deltas) < 0:
                result["error"] = "counter_reset"
            else:
                result[field] = round(sum(deltas) / (ts - last_ts) / 1024, 2)
        return result


class NetworkCollector:
    def __init__(self, adb, pid_resolver):
        self.adb = adb
        self.pid_resolver = pid_resolver
        self._last = None  # (ts, rx, tx)

    def _read(self, pid):
        """读取进程累计 rx/tx 字节，失败返回 None。"""
        try:
            out = self.adb.shell(["cat", f"/proc/{pid}/net/dev"])
        except Exception:
            return None
        counters = parse_interfaces(out)
        if not counters:
            return None
        return tuple(map(sum, zip(*counters.values())))

    def sample(self, ts):
        pid = self.pid_resolver.current_pid(ts)
        result = {"pid": pid, "rx_kbps": None, "tx_kbps": None}
        if not pid:
            # v70：带错误码（与 cpu.py/mem.py 一致）——此前静默空值，报告里只能兜底
            # 显示"该指标无值"，看不出是进程未解析到
            result["error"] = "no_pid"
            return result
        cur = self._read(pid)
        if cur is None:
            result["error"] = "read_fail"    # v70：/proc/<pid>/net/dev 读取失败
            return result
        if self._last is not None:
            last_ts, last_rx, last_tx = self._last
            dt = ts - last_ts
            if dt > 0:
                drx = cur[0] - last_rx
                dtx = cur[1] - last_tx
                result["rx_kbps"] = round(max(drx, 0) / dt / 1024, 2)   # KB/s
                result["tx_kbps"] = round(max(dtx, 0) / dt / 1024, 2)
        self._last = (ts, cur[0], cur[1])
        return result
