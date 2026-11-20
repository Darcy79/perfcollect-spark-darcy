"""Project measured SurfaceFlinger intervals without joining coverage gaps."""


def _positive_ns(value):
    # Sidecar schema 1 stores nanoseconds as decimal strings.
    if isinstance(value, str) and len(value) <= 18 and value.isascii() and value.isdecimal():
        number = int(value)
        return number if number > 0 else None
    return None


class SfFrameIntervals:
    def __init__(self):
        self._target_generation = None
        self._layer = None
        self._layer_generation = None
        self._last_stamp = None
        self._covered = False

    def project(self, frames, fps, target_generation, *, contiguous=True):
        if target_generation != self._target_generation:
            self._target_generation = target_generation
            self._layer = None
            self._last_stamp = None
            self._covered = False
        if not contiguous:
            self._covered = False
        layer = fps.get("layer")
        if (not isinstance(frames, dict) or frames.get("available") is not True
                or frames.get("source") != "surfaceflinger_latency"
                or frames.get("clock_domain") != "device_surfaceflinger"
                or fps.get("error") or fps.get("source") not in (None, "sf", "surfaceflinger_latency")
                or not isinstance(layer, str) or not layer or frames.get("layer") != layer):
            self._covered = False
            return []

        stamps = frames.get("timestamps_ns")
        intervals = frames.get("intervals_ns")
        flags = frames.get("coverage_flags")
        generation = frames.get("layer_generation")
        if (not isinstance(stamps, list) or not isinstance(intervals, list)
                or len(stamps) != len(intervals) or len(stamps) > 4096
                or not isinstance(flags, list) or type(generation) is not int):
            self._covered = False
            return []
        stamps = [_positive_ns(stamp) for stamp in stamps]
        if (any(stamp is None for stamp in stamps)
                or any(a >= b for a, b in zip(stamps, stamps[1:]))):
            self._covered = False
            return []

        if layer != self._layer or "timestamp_regression" in flags:
            self._last_stamp = None
            self._covered = False
        if generation != self._layer_generation or flags:
            self._covered = False
        self._layer = layer
        self._layer_generation = generation
        if not stamps:
            return []

        watermark = self._last_stamp
        previous = watermark if self._covered else None
        measured = []
        for stamp, raw_gap in zip(stamps, intervals):
            gap = _positive_ns(raw_gap)
            if (gap is not None and previous is not None and stamp - previous == gap
                    and (watermark is None or (stamp > watermark and previous >= watermark))
                    and gap <= 2**53 - 1):
                measured.append(gap)
            # A repeated part of a reset buffer must not link to its first fresh frame.
            previous = stamp if watermark is None or stamp > watermark else None
        self._last_stamp = max(stamps[-1], watermark or 0)
        self._covered = watermark is None or stamps[-1] > watermark
        return measured
