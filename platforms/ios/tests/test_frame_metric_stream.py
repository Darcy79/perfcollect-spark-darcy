import unittest
from dataclasses import FrozenInstanceError, replace

from perfcollectios.frame_metric_stream import FrameMetricStream
from perfcollectios.window_fps_p95 import Frame, FrameScope


SCOPE = FrameScope('fixture', 'process@1', 'queue', 1, 'fixture-clock', 1, 1_000_000, 1)


def offer(stream, ticks, first_ordinal=0):
    for ordinal, tick in enumerate(ticks, first_ordinal):
        stream.offer(Frame(stream.scope, tick, ordinal, f'row:{ordinal}'))


class FrameMetricStreamTests(unittest.TestCase):
    def test_candidate_scope_never_enters_presentation_metric(self):
        stream = FrameMetricStream(SCOPE, 'insert', 0, 1000)
        with self.assertRaises(AttributeError):
            stream.stage = 'presented'
        offer(stream, [0, 50, 100, 150, 280])
        point = stream.close_window(end_tick=1000, coverage_ref='test')
        self.assertIsNone(point.presentation)
        self.assertEqual((point.diagnostic.p95_fps, point.diagnostic.jank_count,
                          point.diagnostic.big_jank_count), (20, 1, 1))
        with self.assertRaises(FrozenInstanceError):
            point.diagnostic.jank_count = 2
        self.assertFalse(stream.offer(Frame(SCOPE, 280, 4, 'late')))
        self.assertEqual(point.diagnostic.jank_count, 1)

    def test_presentation_requires_stage_and_window_receipts(self):
        with self.assertRaises(ValueError):
            FrameMetricStream(SCOPE, 'presented', 0, 1000)
        stream = FrameMetricStream(SCOPE, 'presented', 0, 1000, presentation_evidence_ref='stage-proof')
        offer(stream, [0, 50, 100, 150])
        first = stream.close_window(end_tick=1000)
        self.assertEqual(first.reason, 'source_coverage_unverified')
        self.assertIsNone(first.presentation)
        offer(stream, [1000, 1050, 1100, 1150], 10)
        second = stream.close_window(end_tick=2000, coverage_ref='source-watermark')
        self.assertEqual(second.presentation.p95_fps, 20)
        self.assertIsNone(second.presentation.jank_count)
        self.assertIsNone(second.diagnostic)

    def test_cross_window_jank_carries_only_contiguous_baseline(self):
        stream = FrameMetricStream(SCOPE, 'sample', 0, 1000)
        offer(stream, [800, 850, 900, 950])
        self.assertIsNone(stream.close_window(end_tick=1000).diagnostic.jank_count)
        offer(stream, [1080], 4)
        point = stream.close_window(end_tick=2000)
        self.assertIsNone(point.diagnostic.p95_fps)
        self.assertEqual((point.diagnostic.jank_count, point.diagnostic.big_jank_count), (1, 1))
        stream.close_window(end_tick=3000)
        offer(stream, [3010, 3060], 5)
        self.assertIsNone(stream.close_window(end_tick=4000).diagnostic.jank_count)

    def test_gap_regression_wrong_scope_and_stop(self):
        stream = FrameMetricStream(SCOPE, 'device_event', 0, 1000, max_frames=3)
        offer(stream, [0, 50, 100, 150])
        point = stream.close_window(end_tick=1000)
        self.assertEqual(point.reason, 'frame_buffer_limit')
        other = replace(SCOPE, clock_epoch=2)
        with self.assertRaises(ValueError):
            stream.offer(Frame(other, 1100, 0, 'other-clock'))
        offer(stream, [1100, 1150], 20)
        self.assertFalse(stream.offer(Frame(SCOPE, 1175, 23, 'gap')))
        self.assertEqual(stream.close_window(end_tick=2000).reason, 'sequence_gap_or_clock_regression')
        offer(stream, [2100, 2150], 50)
        self.assertFalse(stream.offer(Frame(SCOPE, 1950, 52, 'clock-regression')))
        self.assertEqual(stream.close_window(end_tick=3000).reason, 'clock_regression_into_sealed_window')
        offer(stream, [3100, 3150], 100)
        stream.stop()
        self.assertEqual(stream.resident_intervals, 0)
        with self.assertRaises(RuntimeError):
            stream.close_window(end_tick=4000)
