"""Map one SmartPerf round to explicitly sourced, unconverted metrics."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re

from .frame_jank import frame_jank_metrics


# Local metric name -> (SmartPerf field, unit, scope).
SCALAR_FIELDS: dict[str, tuple[str, str, str]] = {
    "fps": ("fps", "fps", "unknown"),
    "refreshrate": ("refreshrate", "Hz", "display"),
    "cpu_process_pct": ("ProcCpuUsage", "%", "process"),
    "cpu_process_user_pct": ("ProcUCpuUsage", "%", "process"),
    "cpu_process_sys_pct": ("ProcSCpuUsage", "%", "process"),
    "cpu_process_load": ("ProcCpuLoad", "unknown", "process"),
    "cpu_total_pct": ("TotalcpuUsage", "%", "device"),
    "cpu_total_user_pct": ("TotalcpuuserUsage", "%", "device"),
    "cpu_total_system_pct": ("TotalcpusystemUsage", "%", "device"),
    "cpu_total_idle_pct": ("TotalcpuidleUsage", "%", "device"),
    "cpu_total_iowait_pct": ("TotalcpuioWaitUsage", "%", "device"),
    "cpu_total_irq_pct": ("TotalcpuirqUsage", "%", "device"),
    "cpu_total_nice_pct": ("TotalcpuniceUsage", "%", "device"),
    "cpu_total_softirq_pct": ("TotalcpusoftIrqUsage", "%", "device"),
    "mem_pss_kb": ("pss", "kB", "process"),
    "mem_native_heap_kb": ("nativeHeapPss", "kB", "process"),
    "mem_arkts_heap_kb": ("arktsHeapPss", "kB", "process"),
    "mem_gpu_kb": ("gpuPss", "kB", "process"),
    "mem_graphic_kb": ("graphicPss", "kB", "process"),
    "mem_stack_kb": ("stackPss", "kB", "process"),
    "mem_ashmem_kb": ("ashmem", "kB", "process"),
    "mem_swap_pss_kb": ("swapPss", "kB", "process"),
    "mem_swap_kb": ("swap", "kB", "process"),
    "mem_private_clean_kb": ("privateClean", "kB", "process"),
    "mem_private_dirty_kb": ("privateDirty", "kB", "process"),
    "mem_shared_clean_kb": ("sharedClean", "kB", "process"),
    "mem_shared_dirty_kb": ("sharedDirty", "kB", "process"),
    "mem_heap_size_kb": ("heapSize", "kB", "process"),
    "mem_heap_alloc_kb": ("heapAlloc", "kB", "process"),
    "mem_heap_free_kb": ("heapFree", "kB", "process"),
    "mem_anon_page_kb": ("anonPage", "kB", "process"),
    "mem_file_page_kb": ("filePage", "kB", "process"),
    "mem_db_kb": ("db", "kB", "process"),
    "mem_dev_kb": ("dev", "kB", "process"),
    "mem_guard_kb": ("guard", "kB", "process"),
    "mem_hap_kb": ("hap", "kB", "process"),
    "mem_so_kb": ("so", "kB", "process"),
    "mem_ttf_kb": ("ttf", "kB", "process"),
    "sys_mem_total_kb": ("memTotal", "kB", "device"),
    "sys_mem_free_kb": ("memFree", "kB", "device"),
    "sys_mem_available_kb": ("memAvailable", "kB", "device"),
    "net_up_delta": ("networkUp", "bytes/s", "device"),
    "net_down_delta": ("networkDown", "bytes/s", "device"),
    "therm_soc_c": ("soc_thermal", "C", "device"),
    "therm_shell_front_c": ("shell_front", "C", "device"),
    "therm_shell_frame_c": ("shell_frame", "C", "device"),
    "therm_shell_back_c": ("shell_back", "C", "device"),
    "therm_system_h_c": ("system_h", "C", "device"),
    "therm_npu_c": ("npu_thermal", "C", "device"),
    "therm_battery_c": ("Battery", "C", "device"),
    "gpu_load": ("gpuLoad", "%", "device"),
    "gpu_cur_freq": ("gpuFrequency", "Hz", "device"),
    "therm_gpu_c": ("gpu", "C", "device"),
    "therm_cluster0_c": ("cluster0", "C", "device"),
}

CORE_FIELD = re.compile(
    r"^cpu(\d+)(Usage|Frequency|_curFrequency|idleUsage|ioWaitUsage|irqUsage|"
    r"niceUsage|softIrqUsage|systemUsage|userUsage)$"
)
CORE_NAMES = {
    "Usage": ("usage_pct", "%"),
    "Frequency": ("freq", "unknown"),
    "_curFrequency": ("cur_freq", "unknown"),
    "idleUsage": ("idle_pct", "%"),
    "ioWaitUsage": ("iowait_pct", "%"),
    "irqUsage": ("irq_pct", "%"),
    "niceUsage": ("nice_pct", "%"),
    "softIrqUsage": ("softirq_pct", "%"),
    "systemUsage": ("system_pct", "%"),
    "userUsage": ("user_pct", "%"),
}
_CORE_PERCENT = re.compile(r'[0-9]{1,3}(?:\.[0-9]{1,12})?')


def reported_logical_cpu_count(fields, *, timestamp_ms):
    """Project evidence from one caller-validated complete SmartPerf round."""
    core_ids = set()
    for field in fields:
        match = CORE_FIELD.fullmatch(field)
        if match is not None:
            index = match[1]
            if not index.isascii() or len(index) > 4 or (len(index) > 1 and index[0] == '0'):
                return None
            core_ids.add(int(index))
    count = len(core_ids)
    if not count or count > 8192 or core_ids != set(range(count)):
        return None
    for index in range(count):
        usage = fields.get(f'cpu{index}Usage', '')
        idle = fields.get(f'cpu{index}idleUsage', '')
        if not _CORE_PERCENT.fullmatch(usage) or not _CORE_PERCENT.fullmatch(idle):
            return None
        used, idle = Decimal(usage), Decimal(idle)
        if used > 100 or idle > 100 or abs(used + idle - 100) > Decimal('0.01'):
            return None
    return {'value': count, 'unit': 'logical_cpus', 'scope': 'device',
            'source': 'SP_daemon.per_core_usage_and_idle', 'reason': None,
            'semantics': 'logical CPUs reported in one complete SmartPerf round',
            'source_timestamp_ms': timestamp_ms,
            'evidence_fields': ['cpu{index}Usage', 'cpu{index}idleUsage']}


def _number(raw: str) -> int | float:
    value = Decimal(raw)
    if not value.is_finite():
        raise InvalidOperation
    return int(value) if value == value.to_integral_value() else float(value)


def _metric(
    fields: dict[str, str], source_field: str, unit: str, scope: str,
    source_version: str, *, package_provided: bool = True,
) -> dict[str, object]:
    raw = fields.get(source_field)
    reason: str | None = None
    value: int | float | None = None
    if raw is None:
        reason = "missing_field"
    elif raw.upper() == "NA":
        if source_field.lower().startswith("child"):
            reason = "not_applicable"
        elif source_field in {"fps", "fpsJitters"} and not package_provided:
            reason = "not_provided"
        else:
            reason = "unknown_na"
    else:
        try:
            value = _number(raw)
        except (InvalidOperation, ValueError, OverflowError):
            reason = "invalid_value"
    return {
        "value": value,
        "unit": unit,
        "source": f"SP_daemon.{source_field}",
        "source_version": source_version,
        "scope": scope,
        "reason_code": reason,
        "raw": raw,
    }


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _child_unit(name: str) -> str:
    lower = name.lower()
    if "usage" in lower:
        return "%"
    if any(token in lower for token in ("pss", "heap", "clean", "dirty", "swap", "ashmem")):
        return "kB"
    return "unknown"


def map_round(
    fields: dict[str, str], *, round_index: int, package: str,
    source_version: str = "unknown", package_provided: bool = True,
    source_version_reason: str | None = None, include_fps: bool = False,
) -> dict[str, object]:
    """Keep every raw field; mapped values also retain exact source text."""
    metrics: dict[str, dict[str, object]] = {
        name: _metric(fields, source, unit, scope, source_version,
                      package_provided=package_provided)
        for name, (source, unit, scope) in SCALAR_FIELDS.items()
    }
    mapped_sources = {source for source, _, _ in SCALAR_FIELDS.values()}

    intervals = _metric(fields, "fpsJitters", "ns", "unknown", source_version,
                        package_provided=package_provided)
    if fields.get("fpsJitters") not in (None, "NA"):
        try:
            intervals["value"] = [int(part) for part in fields["fpsJitters"].split(";;") if part]
            intervals["reason_code"] = None
        except ValueError:
            intervals["value"] = None
            intervals["reason_code"] = "invalid_value"
    metrics["frame_intervals_ns"] = intervals
    mapped_sources.add("fpsJitters")

    cores: dict[int, dict[str, object]] = {}
    for source, raw in fields.items():
        match = CORE_FIELD.fullmatch(source)
        if match:
            core_id = int(match.group(1))
            key, unit = CORE_NAMES[match.group(2)]
            item = _metric(fields, source, unit, "device", source_version)
            cores.setdefault(core_id, {"core": core_id})[key] = item["value"]
            metrics[f"cpu_{core_id}_{key}"] = item
            mapped_sources.add(source)
        elif source.lower().startswith("child"):
            metrics[_snake(source)] = _metric(
                fields, source, _child_unit(source), "process", source_version
            )
            mapped_sources.add(source)

    # Unknown firmware fields are still exposed, especially when their value is NA.
    for source in fields.keys() - mapped_sources - {"timestamp", "ProcId", "ProcAppName"}:
        metrics[f"raw_{_snake(source)}"] = _metric(
            fields, source, "unknown", "unknown", source_version
        )

    for name, item in metrics.items():
        item['source_version_reason'] = (source_version_reason or 'not_observed') if source_version == 'unknown' else None
        if name in ('gpu_load', 'gpu_cur_freq', 'therm_gpu_c', 'net_up_delta', 'net_down_delta',
                    'frame_intervals_ns', 'therm_battery_c', 'therm_cluster0_c'):
            item['semantic_source'] = 'huawei_smartperf_guidelines'
        if name in ('net_up_delta', 'net_down_delta'):
            item['statistic'] = 'native_rate'
        if name in ('fps', 'frame_intervals_ns'):
            item['scope_status'] = 'unverified'
            item['scope_reason'] = 'package_selection_is_not_ownership_proof'
        if name.startswith('cpu_') and item['unit'] == '%':
            item['normalization'] = 'unknown'
            item['normalization_reason'] = 'version_matched_denominator_not_confirmed'
        if name.startswith('therm_'):
            item['reliability'] = 'unverified'
            item['reliability_reason'] = 'independent_sensor_check_unavailable'

    if include_fps:
        metrics.update(frame_jank_metrics(intervals))

    def positive_int(raw: str | None) -> int | None:
        if raw and raw.isdecimal() and int(raw) > 0:
            return int(raw)
        return None

    return {
        "event": "sample",
        "round": round_index,
        "ts": positive_int(fields.get("timestamp")),
        "proc": {"name": fields.get("ProcAppName") if fields.get("ProcAppName") not in (None, "NA") else None,
                 "pid": positive_int(fields.get("ProcId"))},
        "metrics": metrics,
        "frame_intervals_ns": intervals["value"],
        "cpu_per_core": [cores[core] for core in sorted(cores)],
        "raw_fields": dict(fields),
    }
