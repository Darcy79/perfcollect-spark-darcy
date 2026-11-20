"""Boundary and malformed-input regressions for Harmony frame counts."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from perfcollectharmony.frame_jank import JANK_KEYS, frame_interval_fields, frame_jank_metrics
from perfcollectharmony.metrics import map_round


class FrameJankTests(unittest.TestCase):
    def test_inclusive_boundary_counts(self):
        for value, expected in ((99_999_999, (0, 0)), (100_000_000, (1, 0)),
                                (149_999_999, (1, 0)), (150_000_000, (1, 0)),
                                (299_999_999, (1, 0)), (300_000_000, (1, 1))):
            with self.subTest(value=value):
                source = {'raw': str(value), 'value': [value], 'reason_code': None,
                          'scope': 'unknown', 'scope_reason': 'package_selection_is_not_ownership_proof',
                          'source_version': 'unknown'}
                result = frame_jank_metrics(source)
                self.assertEqual(expected, tuple(result[key]['value'] for key in JANK_KEYS))

    def test_entire_window_rejected_if_missing_or_any_token_is_invalid(self):
        cases = ((None, 'missing_field'), ('NA', 'unknown_na'), ('', 'empty_frame_intervals'),
                 ('100000000;;0', 'invalid_frame_intervals'), ('300000000;;-1', 'invalid_frame_intervals'),
                 ('100000000;;bad', 'invalid_frame_intervals'), ('100000000;;;;1', 'invalid_frame_intervals'),
                 ('100000000;;', 'invalid_frame_intervals'))
        for raw, reason in cases:
            with self.subTest(raw=raw):
                fields = {} if raw is None else {'fpsJitters': raw}
                sample = map_round(fields, round_index=0, package='org.example.app', include_fps=True)
                self.assertEqual(fields, sample['raw_fields'])
                self.assertEqual({}, frame_interval_fields(sample['metrics']))
                for key in JANK_KEYS:
                    metric = sample['metrics'][key]
                    self.assertEqual((None, reason), (metric['value'], metric['reason_code']))

    def test_inclusive_total_contains_big_and_requires_explicit_fps(self):
        fields = {'fps': '60', 'fpsJitters': '99;;100000000;;300000000;;300000001'}
        default = map_round(fields, round_index=0, package='org.example.app')
        enabled = map_round(fields, round_index=0, package='org.example.app', include_fps=True)
        self.assertEqual(default['frame_intervals_ns'], enabled['frame_intervals_ns'])
        projected = frame_interval_fields(enabled['metrics'])
        self.assertEqual({'frame_intervals_ns': [99, 100000000, 300000000, 300000001]}, projected)
        self.assertIsNot(projected['frame_intervals_ns'], enabled['frame_intervals_ns'])
        self.assertFalse(any(key in default['metrics'] for key in JANK_KEYS))
        self.assertEqual((3, 2), tuple(enabled['metrics'][key]['value'] for key in JANK_KEYS))
        for key, label in zip(JANK_KEYS, ('Jank', 'BigJank')):
            metric = enabled['metrics'][key]
            self.assertEqual(('count', 'window_count', 'unknown', 'unknown',
                              'perfcollect.harmony.frame_intervals', 'sp-jank-100-300ms-v1'),
                             tuple(metric[field] for field in ('unit', 'statistic', 'scope', 'source_version',
                                                               'source', 'algorithm_version')))
            self.assertEqual((1, label, '卡顿', ['sum']),
                             tuple(metric['view'][field] for field in ('version', 'label', 'group', 'summary')))
