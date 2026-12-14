"""Android schema-3 row and FPS-window aggregation, preserving legacy output."""
from perfcollect.capture.sampling import describe_metric_item, serialize_windows

from .android_frame_intervals import SfFrameIntervals
from .android_sampling import SF_FRAMES


def _report_value(value):
    if SF_FRAMES not in value:
        return value
    return {name: field for name, field in value.items() if name != SF_FRAMES}


def summarize_fps_windows(items):
    """聚合一次主循环内的 FPS 短窗，不对百分位做无效的简单平均。

    Jank 用采集器提供的 count/total 精确合并；P95/Max 只在 jank_total>0
    （本窗口确有新增帧间隔）时取窗口峰值，避免把沿用的旧帧时间重复计入。
    """
    items = list(items or [])
    if not items:
        return None
    jank_count = 0
    jank_total = 0
    p95_values = []
    max_values = []
    fresh_windows = 0
    for item in items:
        value = item.get("value") or {}
        count = value.get("jank_count")
        total = value.get("jank_total")
        if not isinstance(count, (int, float)) or not isinstance(total, (int, float)) or total <= 0:
            continue
        fresh_windows += 1
        jank_count += max(0, count)
        jank_total += total
        p95 = value.get("frame_p95_ms")
        frame_max = value.get("frame_max_ms")
        if isinstance(p95, (int, float)):
            p95_values.append(p95)
        if isinstance(frame_max, (int, float)):
            max_values.append(frame_max)
    out = {
        "window_count": len(items),
        "fresh_window_count": fresh_windows,
        "jank_count": jank_count,
        "jank_total": jank_total,
    }
    if jank_total > 0:
        out["jank_rate"] = round(jank_count / jank_total, 4)
    if p95_values:
        out["frame_p95_peak_ms"] = max(p95_values)
    if max_values:
        out["frame_max_peak_ms"] = max(max_values)
    return out


class SampleAggregator:
    """将同一目标代次的 mailbox 快照转换为稳定 JSONL 采样行。"""

    def __init__(self, capture_start):
        self._capture_start = float(capture_start)
        self._last_row_seq = {}
        self._sf_intervals = SfFrameIntervals()
        self._last_fps_window_seq = 0

    def build(self, captured_at, target, latest, pending=None, dropped=None, *,
              target_generation=0):
        captured_at = float(captured_at)
        pending = pending or {}
        dropped = dropped or {}
        row = {
            "ts": round(captured_at, 3),
            "t_ms": round((captured_at - self._capture_start) * 1000, 1),
            "target": target,
        }
        metric_meta = {}
        for key, item in latest.items():
            row[key] = _report_value(item["value"])
            metric_meta[key] = describe_metric_item(
                item, captured_at, self._capture_start,
                self._last_row_seq.get(key),
            )
            self._last_row_seq[key] = item["seq"]
        if metric_meta:
            row["metric_meta"] = metric_meta

        fps_pending = pending.get("fps")
        if fps_pending:
            intervals = []
            for item in fps_pending:
                seq = item["seq"]
                value = item["value"]
                intervals.extend(self._sf_intervals.project(
                    value.get(SF_FRAMES), value, target_generation,
                    contiguous=seq == self._last_fps_window_seq + 1))
                self._last_fps_window_seq = seq
            if intervals:
                row["frame_intervals_ns"] = intervals
            row["fps_windows"] = serialize_windows(
                ({**item, "value": _report_value(item["value"])} for item in fps_pending),
                self._capture_start)
            row["fps_window_summary"] = summarize_fps_windows(fps_pending)
        if dropped.get("fps"):
            row["fps_windows_dropped"] = dropped["fps"]
        return row
