"""Bounded, receipt-sealed FPS P95 and Jank for one frame source."""
from dataclasses import dataclass

from .frame_jank import CandidateCadence, PERFDOG_PUBLIC
from .window_fps_p95 import ALGORITHM, Frame, FrameScope, MAX_FRAMES, p95_instantaneous_fps


@dataclass(frozen=True)
class FrameMetricValues:
    p95_fps: float | None
    jank_count: int | None
    big_jank_count: int | None
    stutter_ratio: float | None


@dataclass(frozen=True)
class FrameMetricWindow:
    scope: FrameScope
    stage: str
    begin_tick: int
    end_tick: int
    frame_count: int
    interval_count: int
    coverage_ref: str | None
    presentation_evidence_ref: str | None
    first_frame_ref: str | None
    last_frame_ref: str | None
    presentation: FrameMetricValues | None
    diagnostic: FrameMetricValues | None
    reason: str | None
    p95_algorithm: str = ALGORITHM
    jank_formula: str = PERFDOG_PUBLIC


class FrameMetricStream:
    """A single source/process/object/clock epoch. The caller owns window watermarks."""

    def __init__(self, scope, stage, begin_tick, window_ticks, *,
                 presentation_evidence_ref=None, max_frames=MAX_FRAMES):
        if not isinstance(scope, FrameScope) or stage not in ('insert', 'sample', 'device_event', 'presented'):
            raise ValueError('Invalid frame scope or stage')
        if (type(begin_tick) is not int or type(window_ticks) is not int
                or not 0 <= begin_tick < begin_tick + window_ticks <= 2**64 - 1):
            raise ValueError('Invalid native window')
        if type(max_frames) is not int or not 2 <= max_frames <= MAX_FRAMES:
            raise ValueError('Invalid frame buffer limit')
        if stage == 'presented':
            self._check_ref(presentation_evidence_ref)
            if presentation_evidence_ref is None:
                raise ValueError('Presented stage requires independent presentation evidence')
        elif presentation_evidence_ref is not None:
            raise ValueError('Diagnostic stages cannot carry presentation evidence')
        self._scope = scope
        self._stage = stage
        self._begin_tick = begin_tick
        self._window_ticks = window_ticks
        self._max_frames = max_frames
        self._presentation_evidence_ref = presentation_evidence_ref
        self._cadence = CandidateCadence((scope.ns_numerator, scope.ns_denominator), formula=PERFDOG_PUBLIC)
        self._last = None
        self._stopped = False
        self._clear_window()

    @staticmethod
    def _check_ref(ref):
        if ref is not None and (type(ref) is not str or not 0 < len(ref) <= 256):
            raise ValueError('Invalid evidence reference')

    @property
    def scope(self):
        return self._scope

    @property
    def stage(self):
        return self._stage

    @property
    def begin_tick(self):
        return self._begin_tick

    @property
    def end_tick(self):
        return self._begin_tick + self._window_ticks

    @property
    def resident_intervals(self):
        return len(self._deltas)

    def _clear_window(self):
        self._deltas = []
        self._count = 0
        self._first_ref = self._last_ref = None
        self._issue = None

    def interrupt(self, reason='source_discontinuity'):
        """Invalidate the open window and reset interval history."""
        self._check_ref(reason)
        self._issue = reason or 'source_discontinuity'
        self._last = None
        self._cadence.break_sequence()

    def offer(self, frame):
        if self._stopped:
            raise RuntimeError('Frame stream is stopped')
        if not isinstance(frame, Frame) or frame.scope != self.scope:
            raise ValueError('Start a separate stream for a different scope or clock epoch')
        if frame.tick < self.begin_tick:
            if self._last is not None and frame.ordinal > self._last.ordinal:
                self.interrupt('clock_regression_into_sealed_window')
            return False  # A late event cannot revise an emitted window.
        if frame.tick >= self.end_tick:
            raise ValueError('Seal the open window before accepting a later tick')
        if self._issue is not None:
            return False
        previous = self._last
        if previous is not None:
            if frame.ordinal == previous.ordinal and frame.tick == previous.tick:
                return False
            if frame.ordinal != previous.ordinal + 1 or frame.tick <= previous.tick:
                self.interrupt('sequence_gap_or_clock_regression')
                return False
        if self._count >= self._max_frames:
            self.interrupt('frame_buffer_limit')
            return False
        if self._count:
            self._deltas.append(frame.tick - previous.tick)
        else:
            self._first_ref = frame.evidence_ref
        self._last_ref = frame.evidence_ref
        self._count += 1
        self._last = frame
        self._cadence.offer(frame.tick)
        return True

    def close_window(self, *, end_tick, coverage_ref=None):
        if self._stopped:
            raise RuntimeError('Frame stream is stopped')
        if type(end_tick) is not int or end_tick != self.end_tick or end_tick >= 2**64:
            raise ValueError('Window watermark must match the open window')
        self._check_ref(coverage_ref)
        jank = self._cadence.take_window()
        reason = self._issue
        if reason is None and self.stage == 'presented' and coverage_ref is None:
            reason = 'source_coverage_unverified'
        if coverage_ref is None and (self.stage == 'presented' or not self._count):
            self._last = None
            self._cadence.break_sequence()
        values = None
        if reason is None and (self._deltas or jank['jank_like'] is not None):
            p95 = (p95_instantaneous_fps(self._deltas, self.scope.ns_numerator, self.scope.ns_denominator)[0]
                   if self._deltas else None)
            values = FrameMetricValues(p95, jank['jank_like'], jank['big_jank_like'], jank['stutter_like_ratio'])
        if reason is None and values is None:
            reason = 'insufficient_intervals'
        result = FrameMetricWindow(
            self.scope, self.stage, self.begin_tick, end_tick, self._count, len(self._deltas),
            coverage_ref, self._presentation_evidence_ref, self._first_ref, self._last_ref,
            values if self.stage == 'presented' else None,
            values if self.stage != 'presented' else None, reason,
        )
        self._begin_tick = end_tick
        self._clear_window()
        return result

    def stop(self):
        """Discard an unsealed tail. Returned windows belong to the caller."""
        self._clear_window()
        self._last = None
        self._cadence.take_window()
        self._cadence.break_sequence()
        self._stopped = True
