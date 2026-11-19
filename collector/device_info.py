# -*- coding: utf-8 -*-
"""设备信息探测（2026-08-27）。

启动时一次 `adb shell` 拿全设备信息（getprop 型号/平台 + wm size + cpuinfo_max_freq），
失败项静默置 None。写进 status（实时看板）+ jsonl meta 行（历史报告），
让报告打开即知被测设备，不依赖当前是否连接设备。

"""

import re
from device_specs import android_ddr_ram, nominal_ram

# Optional per-installation aliases for devices without a market name.
def _load_model_aliases():
    import json
    from pathlib import Path
    try:
        aliases = json.loads(Path(__file__).with_name("device_models.local.json").read_text(encoding="utf-8"))
        if isinstance(aliases, dict):
            return {key: value for key, value in aliases.items() if isinstance(key, str) and isinstance(value, str)}
    except (OSError, ValueError):
        pass
    return {}

MODEL_MARKET_MAP = _load_model_aliases()


def _mhz_from_khz(raw):
    """kHz 数值 → MHz 字符串（如 '1804.8'）；解析失败返回 None。"""
    try:
        v = int(str(raw).strip())
        if v <= 0:
            return None
        return f"{v / 1000:.1f}"
    except (ValueError, TypeError):
        return None


def _market_name(model, marketname):
    """市场名：优先厂商写好的 marketname，其次本机映射表，否则 None（前端显示"未知"）。"""
    if marketname:
        return marketname
    return MODEL_MARKET_MAP.get(model)


def parse_wm_size(out):
    """解析 `wm size` 输出 'Physical size: 1080x2388' → '1080×2388'。"""
    m = re.search(r"Physical size:\s*(\d+)\s*x\s*(\d+)", out or "")
    if m:
        return f"{m.group(1)}×{m.group(2)}"
    return None


def _parse_hardware(raw):
    """'Hardware\t: TEST-SOC' → 'TEST-SOC'（/proc/cpuinfo Hardware 行）。"""
    if not raw:
        return None
    m = re.search(r"Hardware\s*[:：]\s*(\S+)", raw)
    return m.group(1) if m else raw.strip().split()[-1] if raw.strip() else None


def parse_device_info(out):
    """解析 probe_device_info 的合并 shell 输出（标记分隔），返回 device dict。

    各段顺序：model / marketname / name / board / hardware / wm_size / cpu_freq / android_release。
    字段缺失/解析失败置 None。
    """
    seg = (out or "").split("__PDDEV__")
    seg = seg if len(seg) >= 9 else seg + [""] * (9 - len(seg))

    def _s(i):
        return seg[i].strip() or None

    model = _s(0)
    marketname = _s(1)
    name = _s(2)
    board = _s(3)
    hardware = _parse_hardware(_s(4))
    resolution = parse_wm_size(_s(5))
    ram = re.search(r"^MemTotal:\s+(\d+) kB", _s(8) or "", re.M)
    cpu_freq_mhz = _mhz_from_khz(_s(6))

    return {
        **(android_ddr_ram(seg[9] if len(seg)>9 else "") or nominal_ram("android",model)),
        "model": model,
        "model_code": name or model,        # ro.product.name 作型号代码兜底
        "market_name": _market_name(model, marketname),
        "board_platform": board,            # 平台代号（test-board 等）
        "cpu_hardware": hardware,           # TEST-SOC 等
        "cpu_max_freq_mhz": cpu_freq_mhz,
        "screen_resolution": resolution,
        "ram_total_bytes": int(ram[1])*1024 if ram else None,
        "system_version": "Android " + _s(7) if _s(7) else None,
    }


def probe_device_info(adb):
    """一次 shell 往返拿全设备信息；任何失败静默返回全 None dict。

    合并命令（`adb shell sh -c '...'`）一次往返取：getprop 五项 + wm size +
    cpuinfo_max_freq，避免多次 adb 往返拖慢启动。
    """
    cmd = (
        "getprop ro.product.model; echo __PDDEV__; "
        "getprop ro.product.marketname; echo __PDDEV__; "
        "getprop ro.product.name; echo __PDDEV__; "
        "getprop ro.board.platform; echo __PDDEV__; "
        "cat /proc/cpuinfo | grep -i hardware | head -1; echo __PDDEV__; "
        "wm size; echo __PDDEV__; "
        "cat /sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq; echo __PDDEV__; "
        "getprop ro.build.version.release; echo __PDDEV__; grep ^MemTotal: /proc/meminfo; echo __PDDEV__; getprop ro.boot.ddr_size"
    )
    try:
        out = adb.shell(["sh", "-c", cmd])
        return parse_device_info(out)
    except Exception:
        return {
            "model": None, "model_code": None, "market_name": None,
            "board_platform": None, "cpu_hardware": None,
            "cpu_max_freq_mhz": None, "screen_resolution": None, "system_version": None,
        }
