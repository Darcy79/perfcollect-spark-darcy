import json
import unittest
from dataclasses import FrozenInstanceError, asdict, replace

from perfcollectios.window_fps_p95 import Frame, FrameScope, WindowFPSP95


SCOPE = FrameScope('test', 'pid-1:launch-2', 'queue-3', 4, 'test-clock', 5, 1_000_000_000, 3600)


def frame(tick, ordinal, scope=SCOPE):
    return Frame(scope, tick, ordinal, f'frame:{ordinal}')


def seal(window):
    return window.seal(coverage_complete=True, coverage_ref='source-receipt')


class WindowFPSP95Test(unittest.TestCase):
    def test_rate_changes_only_affect_new_points(self):
        results = []
        saved = []
        for second, delta, expected in [(101, 40, 90), (120, 30, 120), (121, 120, 30), (122, 60, 60)]:
            start = second * 3600
            window = WindowFPSP95(SCOPE, start, start + 3600)
            for ordinal in range(expected):
                window.offer(frame(start + ordinal * delta, second * 200 + ordinal))
            point = seal(window)
            self.assertEqual((point.value_fps, point.frame_count, point.interval_count),
                             (expected, expected, expected - 1))
            self.assertIs(point, window.seal(coverage_complete=False))
            with self.assertRaises(RuntimeError):
                window.offer(frame(start + 1, 0))
            results.append(point)
            saved.append(json.dumps(asdict(point), sort_keys=True))
        self.assertEqual(saved, [json.dumps(asdict(point), sort_keys=True) for point in results])
        with self.assertRaises(FrozenInstanceError):
            results[0].value_fps = 120

    def test_p95_fps_orders_the_fastest_intervals_high(self):
        window = WindowFPSP95(SCOPE, 0, 3600)
        tick = 0
        window.offer(frame(tick, 0))
        for ordinal, delta in enumerate([30] * 2 + [120] * 18, 1):
            tick += delta
            window.offer(frame(tick, ordinal))
        point = seal(window)
        self.assertEqual((point.value_fps, point.selected_delta_ticks, point.unit), (120, 30, 'fps'))

    def test_window_is_half_open(self):
        window = WindowFPSP95(SCOPE, 100, 300)
        for outside in (99, 300):
            with self.assertRaises(ValueError):
                window.offer(frame(outside, 0))
        window.offer(frame(100, 1))
        window.offer(frame(160, 2))
        self.assertEqual(seal(window).value_fps, 60)

    def test_out_of_order_and_identical_retransmission(self):
        window = WindowFPSP95(SCOPE, 0, 3600, max_frames=3)
        for sample in (frame(120, 2), frame(0, 0), frame(120, 2), frame(60, 1)):
            window.offer(sample)
        point = seal(window)
        self.assertEqual((point.value_fps, point.interval_count, point.duplicate_count), (60, 2, 1))

    def test_ambiguous_or_incomplete_samples_fail_closed(self):
        for samples, reason in (
            ([], 'insufficient_intervals'),
            ([frame(60, 1)], 'insufficient_intervals'),
            ([frame(60, 1), frame(120, 3)], 'frame_gap_or_regressed_clock'),
            ([frame(120, 1), frame(60, 2)], 'frame_gap_or_regressed_clock'),
            ([frame(60, 1), frame(60, 2)], 'frame_gap_or_regressed_clock'),
            ([frame(60, 1), frame(120, 1)], 'conflicting_frame_ordinal'),
            ([frame(60, 1), frame(120, 2), frame(180, 3)], 'frame_buffer_limit'),
        ):
            with self.subTest(reason=reason):
                window = WindowFPSP95(SCOPE, 0, 3600, max_frames=2)
                for sample in samples:
                    window.offer(sample)
                point = seal(window)
                self.assertEqual((point.value_fps, point.interval_count, point.reason), (None, 0, reason))

    def test_does_not_mix_scope_or_clock(self):
        for field, other in (('source', 'other-source'), ('process_instance', 'pid-1:launch-3'),
                             ('object_id', 'other-queue'), ('object_generation', 6),
                             ('clock', 'other-clock'), ('clock_epoch', 6), ('ns_denominator', 4800)):
            with self.subTest(field=field):
                window = WindowFPSP95(SCOPE, 0, 3600)
                window.offer(frame(60, 1))
                window.offer(frame(120, 2, replace(SCOPE, **{field: other})))
                self.assertEqual(seal(window).reason, 'frame_scope_changed')

    def test_missing_receipt_and_missing_coverage(self):
        window = WindowFPSP95(SCOPE, 0, 3600)
        window.offer(frame(60, 1))
        window.offer(frame(120, 2))
        with self.assertRaises(ValueError):
            window.seal(coverage_complete=True)
        point = window.seal(coverage_complete=False)
        self.assertEqual((point.value_fps, point.reason), (None, 'source_coverage_unverified'))
        self.assertIs(point, seal(window))
