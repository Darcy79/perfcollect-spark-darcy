# -*- coding: utf-8 -*-
"""设备信息探测（2026-08-27）。

启动时一次 `adb shell` 拿全设备信息（getprop 型号/平台 + wm size + cpuinfo_max_freq），
失败项静默置 None。写进 status（实时看板）+ jsonl meta 行（历史报告），
让报告打开即知被测设备，不依赖当前是否连接设备。

"""

import re
from device_specs import android_ddr_ram
from platform_paths import load_android_module

load_android_module("android_advertised_ram")
from android_advertised_ram import probe_advertised_ram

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


_UNKNOWN_SOC_VALUES = {
    "-", "--", "0", "n/a", "na", "none", "null", "unknown", "undefined",
    "unavailable", "unsupported", "unspecified", "not available", "not applicable",
}


def _usable_soc_value(raw):
    value = (raw or "").strip().replace("\t", " ")
    if not value or not value.isprintable() or " ".join(value.casefold().split()) in _UNKNOWN_SOC_VALUES:
        return None
    return value


def _parse_hardware(raw):
    """Read the full Hardware value, including spaces in the SoC name."""
    value = re.sub(r"^\s*Hardware\s*[:：]\s*", "", raw or "", count=1, flags=re.IGNORECASE)
    return _usable_soc_value(value)


def _nominal_ddr_ram(prop, bootconfig, cmdline):
    if prop:
        return android_ddr_ram(prop)

    # AOSP imports androidboot.ddr_size into ro.boot.ddr_size.
    # Fall back to the boot parameter itself when the property is absent.
    candidates = []
    for path, output in (("/proc/bootconfig", bootconfig), ("/proc/cmdline", cmdline)):
        for line in (output or "").splitlines():
            match = re.fullmatch(r'\s*androidboot\.ddr_size\s*=\s*(.*?)\s*', line)
            if not match:
                continue
            raw = match[1]
            if raw.startswith('"') and raw.endswith('"'):
                raw = raw[1:-1]
            candidate = android_ddr_ram(raw, source=f"{path}: androidboot.ddr_size")
            if not candidate:
                return {}
            candidates.append(candidate)
    if candidates and len({row["ram_nominal_gb"] for row in candidates}) == 1:
        return candidates[0]
    return {}


def parse_device_info(out):
    """解析 probe_device_info 的合并 shell 输出（标记分隔），返回 device dict。

    SoC 型号和厂商在现有设备与运存字段末尾。字段缺失或解析失败时保留缺数。
    """
    seg = (out or "").split("__PDDEV__")
    seg += [""] * (16 - len(seg))

    def _s(i):
        return seg[i].strip() or None

    model = _s(0)
    marketname = _s(1)
    name = _s(2)
    board = _s(3)
    soc_model = _usable_soc_value(_s(14))
    soc_manufacturer = _usable_soc_value(_s(15))
    hardware = soc_model or _parse_hardware(_s(4))
    hardware_source = None
    if hardware:
        hardware_source = "ro.soc.model" if soc_model else "/proc/cpuinfo: Hardware"
    resolution = parse_wm_size(_s(5))
    ram = re.search(r"^MemTotal:\s+(\d+) kB", _s(8) or "", re.M)
    cpu_freq_mhz = _mhz_from_khz(_s(6))

    return {
        **_nominal_ddr_ram(_s(9), _s(10), _s(11)),
        "model": model,
        "model_code": name or model,        # ro.product.name 作型号代码兜底
        "market_name": _market_name(model, marketname),
        "board_platform": board,            # 平台代号（test-board 等）
        "cpu_hardware": hardware,
        "cpu_hardware_source": hardware_source,
        "soc_manufacturer": soc_manufacturer,
        "cpu_max_freq_mhz": cpu_freq_mhz,
        "screen_resolution": resolution,
        "ram_total_bytes": int(ram[1])*1024 if ram else None,
        "system_version": "Android " + _s(7) if _s(7) else None,
    }


def probe_device_info(adb):
    """合并读取设备资料，缺少固件容量时按系统能力追加一次标称运存查询。"""
    cmd = (
        "getprop ro.product.model; echo __PDDEV__; "
        "getprop ro.product.marketname; echo __PDDEV__; "
        "getprop ro.product.name; echo __PDDEV__; "
        "getprop ro.board.platform; echo __PDDEV__; "
        "grep -i '^[[:space:]]*Hardware[[:space:]]*:' /proc/cpuinfo | head -1; echo __PDDEV__; "
        "wm size; echo __PDDEV__; "
        "cat /sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq; echo __PDDEV__; "
        "getprop ro.build.version.release; echo __PDDEV__; "
        "grep ^MemTotal: /proc/meminfo; echo __PDDEV__; "
        'ddr=$(getprop ro.boot.ddr_size); printf "%s\\n" "$ddr"; '
        'echo __PDDEV__; '
        'if [ -z "$ddr" ]; then '
        'grep -E "^[[:space:]]*androidboot\\.ddr_size[[:space:]]*=" /proc/bootconfig 2>/dev/null; fi; '
        'echo __PDDEV__; '
        'if [ -z "$ddr" ]; then '
        """grep -oE '("[^"]*"|[^"[:space:]])+' /proc/cmdline 2>/dev/null """
        "| grep '^androidboot\\.ddr_size='; fi; "
        'echo __PDDEV__; getprop ro.build.version.sdk; '
        'echo __PDDEV__; '
        'case ":$BOOTCLASSPATH:" in '
        '  */miui-framework.jar:*|*/miui.jar:*) echo FRAMEWORK ;; '
        '  *) getprop ro.miui.ui.version.name ;; '
        'esac; echo __PDDEV__; '
        'getprop ro.soc.model; echo __PDDEV__; getprop ro.soc.manufacturer; :'
    )
    try:
        out = adb.shell(["sh", "-c", cmd])
        info = parse_device_info(out)
    except Exception:
        return {
            "model": None, "model_code": None, "market_name": None,
            "board_platform": None, "cpu_hardware": None,
            "cpu_max_freq_mhz": None, "screen_resolution": None, "system_version": None,
        }

    if "ram_nominal_gb" not in info:
        segments = (out or "").split("__PDDEV__", 15)
        if len(segments) >= 14:
            sdk, framework = (value.strip() for value in segments[12:14])
            has_system_api = re.fullmatch(r"[0-9]{1,3}", sdk) and int(sdk) >= 34
            has_xiaomi_framework = framework == "FRAMEWORK" or re.fullmatch(
                r"V[0-9][0-9A-Za-z._-]*", framework,
            )
            if has_system_api or has_xiaomi_framework:
                info.update(probe_advertised_ram(adb))
    return info
