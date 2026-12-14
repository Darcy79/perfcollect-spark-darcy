"""Read old Android SF intervals when the report windows match its sidecar."""
import zlib

from perfcollect.storage.capture_storage import existing_sample_detail
from perfcollect.history.sample_diagnostics import records

from .android_frame_intervals import SfFrameIntervals


def _finite_time(value):
    return type(value) in (int, float) and abs(value) <= 2**53


def _requested_windows(rows):
    requested = {}
    for index, row in enumerate(rows):
        if (not isinstance(row, dict) or row.get("event") or "frame_intervals_ns" in row
                or not _finite_time(row.get("ts")) or not _finite_time(row.get("t_ms"))
                or not isinstance(row.get("fps_windows"), list)):
            continue
        for position, window in enumerate(row["fps_windows"]):
            if not isinstance(window, dict) or type(window.get("seq")) is not int:
                continue
            seq = window["seq"]
            if seq in requested:
                requested[seq] = None   # An ambiguous window belongs to neither row.
            else:
                contiguous = position != 0 or not row.get("fps_windows_dropped")
                requested[seq] = index, window, contiguous
    return requested


def _matches(sample, row, window, meta_ts):
    completed = (sample.get("timing") or {}).get("host_completed_at")
    relative_ms = window.get("sampled_t_ms")
    if (not _finite_time(completed) or not _finite_time(relative_ms) or relative_ms < 0
            or completed < meta_ts - 0.00051
            or not isinstance(window.get("data"), dict)
            or sample.get("data") != window["data"] or sample.get("target") != row.get("target")
            or not isinstance(row.get("target"), str)):
        return False
    # Main ts is rounded to 1 ms; both relative positions are rounded to 0.1 ms.
    start = row["ts"] - row["t_ms"] / 1000
    return abs(max(0.0, (completed - start) * 1000) - relative_ms) <= 0.61


def _read_intervals(path, rows, requested):
    state = {"bytes": 0, "complete": True, "invalid_rows": 0}
    projector = SfFrameIntervals()
    matched = {}
    sequence = fps_sequence = 0
    ended = False
    for line_no, sample in enumerate(records(path, state)):
        event = sample.get("event")
        if line_no == 0:
            if (event != "meta" or sample.get("schema_version") != 1
                    or sample.get("recording") != "per_sample"
                    or sample.get("frame_interval_semantics") != "observed_present_interval"):
                return {}
            continue
        if ended:
            return {}
        if event == "capture_end":
            ended = sample.get("samples") == sequence
            if not ended:
                return {}
            continue
        sequence += 1
        if event != "metric_sample" or sample.get("seq") != sequence:
            return {}
        if sample.get("metric") != "fps":
            continue
        fps_sequence += 1  # Mailbox increments once for each accepted FPS publication.
        data, generation = sample.get("data"), sample.get("target_generation")
        target = sample.get("target")
        if (not isinstance(data, dict) or type(generation) is not int
                or not isinstance(target, str)
                or not isinstance(sample.get("timing"), dict)):
            return {}
        match = requested.get(fps_sequence)
        contiguous = match is None or match[2]
        intervals = projector.project(sample.get("frames"), data, (target, generation),
                                      contiguous=contiguous)
        if match is None:
            continue
        index, window, _ = match
        if _matches(sample, rows[index], window, rows[0]["ts"]):
            matched[fps_sequence] = generation, intervals
    return matched if ended and state["complete"] and not state["invalid_rows"] else {}


def restore_android_frame_intervals(report_path, rows):
    """Enrich old parsed rows in memory with traceable SF evidence."""
    if not rows or not isinstance(rows[0], dict):
        return rows
    meta = rows[0]
    if (meta.get("event") != "meta" or meta.get("schema_version") != 3
            or meta.get("platform") not in (None, "android")
            or meta.get("fps_window_mode") != "preserved"
            or meta.get("metric_freshness_mode") != "sampled_at"
            or meta.get("frame_interval_mode") is not None
            or not _finite_time(meta.get("ts"))):
        return rows
    requested = _requested_windows(rows)
    if not requested:
        return rows
    try:
        sidecar = existing_sample_detail(report_path)
        matched = _read_intervals(sidecar, rows, requested)
    except (OSError, EOFError, zlib.error, ValueError, RecursionError):
        return rows
    for row in rows:
        if (not isinstance(row, dict) or row.get("event") or "frame_intervals_ns" in row
                or not isinstance(row.get("fps_windows"), list)):
            continue
        windows = row["fps_windows"]
        if not all(isinstance(window, dict) and type(window.get("seq")) is int
                   and window["seq"] in matched for window in windows):
            continue
        sequences = [window["seq"] for window in windows]
        if any(b != a + 1 for a, b in zip(sequences, sequences[1:])):
            continue
        parts = [matched[seq] for seq in sequences]
        if len({generation for generation, _ in parts}) != 1:
            continue
        intervals = [gap for _, gaps in parts for gap in gaps]
        if intervals:
            row["frame_intervals_ns"] = intervals
    return rows
