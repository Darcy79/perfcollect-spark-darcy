"""Boundary and malformed-input regressions for Harmony frame statistics."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from perfcollectharmony.frame_jank import (
    FRAME_TIME_KEYS, GAME_JANK_KEYS, JANK_KEYS, frame_interval_fields, frame_jank_metrics,
    game_frame_jank_metrics, harmony_frame_time_metrics,
)
from perfcollectharmony.metrics import map_round


class FrameJankTests(unittest.TestCase):
    @staticmethod
    def game_sample(*intervals):
        return {
            'metrics': {'fps': {'value': 60, 'scope': 'game_render_layer', 'source': 'RenderService.wagame_buffer'}},
            'frame_intervals_ns': list(intervals),
            'frame_interval_observation': {
                'scope': 'game_render_layer', 'source': 'RenderService.wagame_buffer.presentTime',
                'source_timestamp': {'value': 3_000_000_000, 'unit': 'ns', 'clock_domain': 'RenderService_present'},
                'window_end_host_monotonic_ns': 5_000_000_000, 'window_duration_ns': 1_000_000_000,
            },
        }

    def test_game_counts_inclusive_thresholds_and_healthy_zero(self):
        for intervals, counts in (
                ((99_999_999,), (0, 0)),
                ((100_000_000, 299_999_999, 300_000_000, 300_000_001), (4, 2))):
            sample = self.game_sample(*intervals)
            before = deepcopy(sample)
            derived = game_frame_jank_metrics(sample)
            self.assertEqual(before, sample)
            self.assertEqual(counts, tuple(derived[key]['value'] for key in GAME_JANK_KEYS))
            for key, label in zip(GAME_JANK_KEYS, ('Jank', 'BigJank')):
                metric = derived[key]
                self.assertEqual(('count', 'game_render_layer', 'perfcollect.harmony.game_frame_intervals'),
                                 (metric['unit'], metric['scope'], metric['source']))
                self.assertEqual(('game-jank-100-300ms-v1',) * 2,
                                 (metric['source_version'], metric['algorithm_version']))
                self.assertEqual((label, '卡顿', ['sum']),
                                 tuple(metric['view'][field] for field in ('label', 'group', 'summary')))

    def test_game_missing_reasons_cover_fps_interval_identity_and_clock(self):
        for changes, reason in (
                ({'value': 0}, 'game_fps_zero_frames'),
                ({'value': None, 'reason_code': 'no_game_surface'}, 'game_fps_observation_missing'),
                ({'value': True}, 'game_fps_value_invalid'),
                ({'scope': 'process'}, 'game_frame_identity_unverified')):
            sample = self.game_sample(100_000_000)
            sample['metrics']['fps'].update(changes)
            self.assert_game_missing(sample, reason)
        for intervals, reason in (
                (None, 'game_frame_intervals_missing'), ([], 'game_frame_intervals_empty'),
                ([100_000_000, 0], 'game_frame_intervals_invalid'),
                ([100_000_000, -1], 'game_frame_intervals_invalid'),
                ([100_000_000, True], 'game_frame_intervals_invalid'),
                ([100_000_000, 1.5], 'game_frame_intervals_invalid')):
            sample = self.game_sample(100_000_000)
            sample['frame_intervals_ns'] = intervals
            self.assert_game_missing(sample, reason)
        for changes, reason in (
                ({'source': 'SP_daemon.fpsJitters'}, 'game_frame_identity_unverified'),
                ({'scope': 'process'}, 'game_frame_identity_unverified'),
                ({'source_timestamp': None}, 'game_frame_device_timestamp_missing'),
                ({'source_timestamp': {'value': 100, 'unit': 'ns', 'clock_domain': 'host_monotonic'}},
                 'game_frame_device_timestamp_invalid'),
                ({'source_timestamp': {'value': 100, 'unit': 'ms', 'clock_domain': 'RenderService_present'}},
                 'game_frame_device_timestamp_invalid'),
                ({'window_duration_ns': None}, 'game_frame_window_missing'),
                ({'window_duration_ns': 0}, 'game_frame_window_invalid')):
            sample = self.game_sample(100_000_000)
            sample['frame_interval_observation'].update(changes)
            self.assert_game_missing(sample, reason)
        sample = self.game_sample(100_000_000)
        del sample['frame_interval_observation']
        self.assert_game_missing(sample, 'game_frame_observation_missing')
        sample = self.game_sample(100_000_000)
        sample['metrics']['fps']['native_window'] = {'duration_ns': 100, 'end_host_monotonic_ns': 5_000_000_000}
        self.assert_game_missing(sample, 'game_frame_window_invalid')

    def assert_game_missing(self, sample, reason):
        derived = game_frame_jank_metrics(sample)
        self.assertEqual([(None, reason)] * 2,
                         [(derived[key]['value'], derived[key]['reason_code']) for key in GAME_JANK_KEYS])
        frame_time = harmony_frame_time_metrics(sample)
        self.assertEqual([(None, reason)] * 3,
                         [(frame_time[key]['value'], frame_time[key]['reason_code']) for key in FRAME_TIME_KEYS])

    def test_game_projection_preserves_existing_metrics_and_ignores_non_game_rows(self):
        sample = self.game_sample(100_000_000, 300_000_000)
        sample['metrics'][GAME_JANK_KEYS[0]] = {'value': 17}
        self.assertEqual([GAME_JANK_KEYS[1]], list(game_frame_jank_metrics(sample)))
        self.assertEqual(17, sample['metrics'][GAME_JANK_KEYS[0]]['value'])
        sample['metrics'].update(game_frame_jank_metrics(sample))
        self.assertEqual({}, game_frame_jank_metrics(sample))
        sample['metrics'] = {'fps': {'source': 'SP_daemon.fps', 'value': 60}}
        self.assertEqual({}, game_frame_jank_metrics(sample))
        del sample['metrics']['fps']
        self.assertEqual({}, game_frame_jank_metrics(sample))
        self.assertEqual({}, game_frame_jank_metrics({'frame_observation': {'intervals': [300_000_000]}}))

    def test_legacy_waiting_placeholder_is_not_an_observed_fps_window(self):
        sample = self.game_sample()
        sample['metrics']['fps'].update(value=None, reason_code='waiting_for_window')
        del sample['frame_intervals_ns']
        del sample['frame_interval_observation']
        self.assertEqual({}, game_frame_jank_metrics(sample))
        self.assertEqual({}, harmony_frame_time_metrics(sample))
        sample['metrics']['fps']['reason_code'] = 'timing_query_failed'
        self.assert_game_missing(sample, 'game_fps_observation_missing')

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

    def test_frame_time_projects_nearest_rank_with_native_source_and_view(self):
        values = [index * 1_000_000 + 500_000 for index in range(20, 0, -1)]
        ordinary = {'metrics': map_round({'fpsJitters': ';;'.join(map(str, values))}, round_index=0,
                                         package='org.example.app', include_fps=True)['metrics']}
        game = self.game_sample(*values)
        for sample, source, scope in ((ordinary, 'SP_daemon.fpsJitters', 'unknown'),
                                      (game, 'RenderService.wagame_buffer.presentTime', 'game_render_layer')):
            with self.subTest(source=source):
                before = deepcopy(sample)
                metrics = harmony_frame_time_metrics(sample)
                self.assertEqual(before, sample)
                self.assertEqual((10.5, 19.5, 20.5), tuple(metrics[key]['value'] for key in FRAME_TIME_KEYS))
                colors = ('#80deea', '#ffab40', '#ef5350')
                for key, label, color in zip(FRAME_TIME_KEYS, ('P50', 'P95', 'Max'), colors):
                    metric = metrics[key]
                    self.assertEqual(('ms', scope, source, None), tuple(metric[field] for field in (
                        'unit', 'scope', 'source', 'reason_code')))
                    self.assertEqual({'version': 1, 'label': label, 'group': '帧时间', 'color': color, 'summary': []},
                                     metric['view'])
                sample['metrics'][FRAME_TIME_KEYS[0]] = {'value': 7}
                self.assertEqual(FRAME_TIME_KEYS[1:], tuple(harmony_frame_time_metrics(sample)))
                sample['metrics'].update(metrics)
                self.assertEqual({}, harmony_frame_time_metrics(sample))

        self.assertEqual({'duration_ns': 1_000_000_000, 'end_host_monotonic_ns': 5_000_000_000},
                         game['metrics'][FRAME_TIME_KEYS[0]]['native_window'])
        self.assertEqual('one_native_fpsJitters_round', ordinary['metrics'][FRAME_TIME_KEYS[0]]['window']['reason'])
        self.assertEqual([0.000001] * 3, [item['value'] for item in harmony_frame_time_metrics(self.game_sample(1)).values()])

    def test_frame_time_requires_matching_complete_smartperf_evidence(self):
        native = {'scope': 'unknown', 'source': 'SP_daemon.fpsJitters', 'unit': 'ns',
                  'raw': '16000000;;32000000', 'value': [16_000_000, 32_000_000]}
        self.assertEqual({}, harmony_frame_time_metrics({'metrics': {'fps': {'value': 60}}}))
        sample = {'metrics': {'frame_intervals_ns': native}, 'frame_intervals_ns': [16_000_000, 33_000_000]}
        self.assertEqual({'invalid_frame_intervals'},
                         {metric['reason_code'] for metric in harmony_frame_time_metrics(sample).values()})
        sample.pop('frame_intervals_ns')
        for changes, reason in (({'raw': None, 'reason_code': 'missing_field'}, 'missing_field'),
                                ({'raw': '16000000;;'}, 'invalid_frame_intervals'),
                                ({'value': [16_000_000, 31_000_000]}, 'invalid_frame_intervals'),
                                ({'value': [16_000_000, True]}, 'invalid_frame_intervals'),
                                ({'raw': float('nan')}, 'invalid_frame_intervals'),
                                ({'raw': str(1 << 63), 'value': [1 << 63]}, 'invalid_frame_intervals')):
            with self.subTest(changes=changes):
                sample['metrics']['frame_intervals_ns'] = {**native, **changes}
                derived = harmony_frame_time_metrics(sample)
                self.assertEqual([(None, reason)] * 3,
                                 [(metric['value'], metric['reason_code']) for metric in derived.values()])
        sample['metrics']['frame_intervals_ns'] = native
        sample['metrics']['fps'] = {'source': 'other_source', 'value': 60}
        self.assertEqual({}, harmony_frame_time_metrics(sample))

    def test_frame_time_retains_saved_game_rejection_after_invalid_evidence_is_removed(self):
        sample = self.game_sample(16_000_000)
        sample['frame_interval_observation']['source_timestamp']['value'] = float('nan')
        sample['metrics'].update(game_frame_jank_metrics(sample))
        del sample['frame_intervals_ns'], sample['frame_interval_observation']
        derived = harmony_frame_time_metrics(sample)
        self.assertEqual({'game_frame_device_timestamp_invalid'},
                         {metric['reason_code'] for metric in derived.values()})
        del sample['metrics'][GAME_JANK_KEYS[1]]
        derived = harmony_frame_time_metrics(sample)
        self.assertEqual({'game_frame_intervals_missing'}, {metric['reason_code'] for metric in derived.values()})
