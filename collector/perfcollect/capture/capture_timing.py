"""Capture timing validation shared by entry points."""
import math

from perfcollect.capture.sampling_config import MIN_ANDROID_INTERVAL_S

def resolve_capture_timing(cli_interval, cli_duration, config):
    """解析采集节奏：命令行 > config.json > 内置默认值。

    config 使用对用户更直观的 interval_ms / duration_s；运行时统一换算为秒。
    返回 (interval_s, duration_s)，非法值抛出可直接展示给用户的 ValueError。
    """
    config = config or {}
    raw_interval = cli_interval if cli_interval is not None else config.get("interval_ms", 500)
    raw_duration = cli_duration if cli_duration is not None else config.get("duration_s", 0)
    try:
        interval = float(raw_interval) if cli_interval is not None else float(raw_interval) / 1000.0
    except (TypeError, ValueError):
        raise ValueError("采样间隔必须是数字（--interval 秒，或 config.interval_ms 毫秒）")
    try:
        duration = float(raw_duration)
    except (TypeError, ValueError):
        raise ValueError("采集时长必须是数字（--duration 或 config.duration_s，单位秒）")
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("采样间隔必须大于 0")
    if duration < 0:
        raise ValueError("采集时长不能小于 0（0 表示手动停止）")
    return max(MIN_ANDROID_INTERVAL_S, interval), duration

