"""Standalone window reducer for independently validated frame timestamps."""
from dataclasses import dataclass


ALGORITHM = 'nearest_rank_p95_instantaneous_fps_v1'
MAX_FRAMES = 4096


def p95_instantaneous_fps(deltas, ns_numerator, ns_denominator):
    """Return P95 and its input delta for nonempty, validated positive intervals."""
    rank = (95 * len(deltas) + 99) // 100
    selected = sorted(deltas)[len(deltas) - rank]
    return (1_000_000_000 * ns_denominator) / (selected * ns_numerator), selected


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _text(value):
    return isinstance(value, str) and 0 < len(value) <= 256


@dataclass(frozen=True)
class FrameScope:
    source: str
    process_instance: str
    object_id: str
    object_generation: int
    clock: str
    clock_epoch: int
    ns_numerator: int
    ns_denominator: int

    def __post_init__(self):
        if not all(_text(v) for v in (self.source, self.process_instance, self.object_id, self.clock)):
            raise ValueError('Explicit source, process instance, object and clock required')
        if not all(_integer(v, 0, 2**53-1) for v in (self.object_generation, self.clock_epoch)):
            raise ValueError('Invalid frame or clock generation')
        if not all(_integer(v, 1, 2**32-1) for v in (self.ns_numerator, self.ns_denominator)):
            raise ValueError('Invalid native tick ratio')


@dataclass(frozen=True)
class Frame:
    scope: FrameScope
    tick: int
    ordinal: int
    evidence_ref: str

    def __post_init__(self):
        if not isinstance(self.scope, FrameScope) or not _text(self.evidence_ref):
            raise ValueError('Frame scope and evidence required')
        if not all(_integer(v, 0, 2**64-1) for v in (self.tick, self.ordinal)):
            raise ValueError('Invalid frame tick or source ordinal')


@dataclass(frozen=True)
class SealedFPSP95:
    scope: FrameScope
    begin_tick: int
    end_tick: int
    value_fps: float | None
    reason: str | None
    frame_count: int
    interval_count: int
    duplicate_count: int
    coverage_ref: str | None
    first_frame_ref: str | None
    last_frame_ref: str | None
    selected_delta_ticks: int | None
    unit: str = 'fps'
    algorithm: str = ALGORITHM


class WindowFPSP95:
    """One half-open window. The adapter owns coverage proof and window closure."""

    def __init__(self, scope, begin_tick, end_tick, *, max_frames=MAX_FRAMES):
        if not isinstance(scope, FrameScope) or not _integer(begin_tick, 0, 2**64-2):
            raise ValueError('Invalid window scope or beginning')
        if not _integer(end_tick, begin_tick+1, 2**64-1) or not _integer(max_frames, 1, MAX_FRAMES):
            raise ValueError('Invalid window end or resident frame limit')
        self._scope = scope
        self._begin = begin_tick
        self._end = end_tick
        self._limit = max_frames
        self._frames = {}
        self._duplicates = 0
        self._failure = None
        self._result = None

    def offer(self, frame):
        if self._result is not None:
            raise RuntimeError('A sealed window cannot accept new frames')
        if not isinstance(frame, Frame):
            raise ValueError('A typed frame with evidence is required')
        if self._failure is not None:
            return
        if frame.scope != self._scope:
            self._failure = 'frame_scope_changed'
            return
        if not self._begin <= frame.tick < self._end:
            raise ValueError('Frame tick is outside this half-open window')
        previous = self._frames.get(frame.ordinal)
        if previous is not None:
            if frame.tick == previous.tick:
                self._duplicates += 1
            else:
                self._failure = 'conflicting_frame_ordinal'
            return
        if len(self._frames) >= self._limit:
            self._failure = 'frame_buffer_limit'
            return
        self._frames[frame.ordinal] = frame

    def seal(self, *, coverage_complete, coverage_ref=None):
        if self._result is not None:
            return self._result
        if type(coverage_complete) is not bool or (coverage_ref is not None and not _text(coverage_ref)):
            raise ValueError('Invalid coverage receipt')
        if coverage_complete and coverage_ref is None:
            raise ValueError('Complete coverage requires a source receipt')
        frames = sorted(self._frames.values(), key=lambda frame: frame.ordinal)
        reason = self._failure or (None if coverage_complete else 'source_coverage_unverified')
        deltas = []
        if reason is None:
            for previous, frame in zip(frames, frames[1:]):
                if frame.ordinal != previous.ordinal + 1 or frame.tick <= previous.tick:
                    reason = 'frame_gap_or_regressed_clock'
                    break
                deltas.append(frame.tick - previous.tick)
            if not deltas and reason is None:
                reason = 'insufficient_intervals'

        selected = None
        value = None
        if reason is None:
            # Instantaneous FPS sorts in reverse interval order.
            value, selected = p95_instantaneous_fps(deltas, self._scope.ns_numerator, self._scope.ns_denominator)
        self._result = SealedFPSP95(
            self._scope, self._begin, self._end, value, reason, len(frames),
            len(deltas) if reason is None else 0, self._duplicates, coverage_ref,
            frames[0].evidence_ref if frames else None, frames[-1].evidence_ref if frames else None, selected,
        )
        self._frames.clear()
        return self._result
