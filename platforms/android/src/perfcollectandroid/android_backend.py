# -*- coding: utf-8 -*-
"""Android 目标装配：首次采集与热切换共用，不启动 worker 或选择探针。"""

from platforms.android.metrics.cpu import CpuCollector
from platforms.android.metrics.fps import FpsCollector
from platforms.android.metrics.mem import MemCollector
from platforms.android.metrics.network import NetworkCollector
from platforms.android.target.pidresolver import PidResolver


def create_resolver(adb, package, pattern, fixed_pid=None, fixed_name=None):
    return PidResolver(adb, package, pattern,
                       fixed_pid=fixed_pid, fixed_name=fixed_name)


def create_process_collectors(adb, package, pattern, resolver):
    return {
        "fps": FpsCollector(adb, package, pattern, target_resolver=resolver),
        "cpu": CpuCollector(adb, resolver),
        "mem": MemCollector(adb, resolver, package, min_interval=0),
    }


def create_target_collectors(adb, package, pattern, resolver):
    """Compatibility factory for callers of the original target-scoped interface."""
    return {
        **create_process_collectors(adb, package, pattern, resolver),
        "net": NetworkCollector(adb, resolver),
    }


def configure_sampling(adb, *, cpu_probe, fps_probe, fps_query_mode,
                       probe_interval, sampler_intervals, report_interval, connection):
    """Android 探针选择与回退声明；不启动 worker、不创建输出、不修改 CLI 参数。"""
    from platforms.android.runtime.cpu_probe import select_cpu_probe
    from perfcollect.capture.sampling_config import MIN_ANDROID_INTERVAL_S, resolve_probe_interval, sampling_descriptor

    probe_interval = resolve_probe_interval(probe_interval)
    sampler_intervals = {key: max(MIN_ANDROID_INTERVAL_S, interval)
                         for key, interval in sampler_intervals.items()}

    probe_selection = select_cpu_probe(adb, cpu_probe)
    cpu_path = probe_selection["path"]
    sampling_info = sampling_descriptor(sampler_intervals, report_interval)
    sampling_info["connection"] = connection
    sampling_info["fps_query_mode"] = fps_query_mode
    if fps_query_mode == "probe":
        from platforms.android.runtime.fps_probe import select_fps_probe
        fps_selection = select_fps_probe(adb, fps_probe)
        adb.fps_probe_path = fps_selection["path"]
        adb.fps_probe_reason = fps_selection["reason"]
        adb.fps_probe_interval = sampler_intervals["fps"]
        sampling_info["fps_probe"] = {**fps_selection, "interval_s": sampler_intervals["fps"]}
    sampling_info["cpu_probe"] = {"requested": bool(cpu_path), "mode": probe_selection["mode"],
                                  "interval_s": probe_interval,
                                  "implementation": probe_selection["implementation"],
                                  "fallback_interval_s": sampler_intervals["cpu"],
                                  "reason": probe_selection["reason"]}
    query_backend_status = {"requested": "native_c" if probe_selection["mode"] == "auto" else "adb_query",
                            "active": "adb_query", "reason": probe_selection["reason"]}
    if cpu_path:
        sampling_info["backend"] = "per_metric"
        sampling_info["streaming"] = True
    return cpu_path, sampling_info, query_backend_status
