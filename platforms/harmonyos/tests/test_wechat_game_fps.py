"""Offline tests for the game-layer rate and the public recording interface."""
from pathlib import Path
import json
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.frame_jank import GAME_JANK_KEYS, JANK_KEYS, game_frame_jank_metrics, harmony_frame_time_metrics
from perfcollectharmony.hdc import CommandResult
from perfcollectharmony.wechat_game_fps import WECHAT_PACKAGE, WechatGameFps, _fps_metric, _present_intervals, _window
from test_app_recording import APP, LocalRecording, row
from test_render_surface import ENUMERATE, surface, timing

LAYER = 'wagame-synthetic-privateSurface'
NS = 1_000_000_000


def wechat_recording(directory, *, include_fps):
    recording = LocalRecording(directory)
    apps = recording.apps
    recording.adapter.client.render_service_surfaces = Mock(return_value=CommandResult(('synthetic',), 0, '', ''))
    apps['apps'][0]['package'] = WECHAT_PACKAGE
    processes = apps['evidence']['processes']
    processes['stdout'] = processes['stdout'].replace(APP, WECHAT_PACKAGE)
    fps_option = {} if include_fps is None else {'include_fps': include_fps}
    recording.prepared = recording.adapter.prepare_app_recording(
        apps, 'wechat', 'SYNTHETIC', WECHAT_PACKAGE, help_response=recording.help,
        connection_generation='offline', wechat_game=True, **fps_option)

    def shell(key, command, *, timeout_s):
        response = recording.shell(key, command, timeout_s=timeout_s)
        if command == 'ps -ef':
            return CommandResult(response.argv, 0, response.stdout.replace(APP, WECHAT_PACKAGE), '')
        return response

    recording.adapter.client.shell.side_effect = shell
    data = b''.join(row(i).replace(APP.encode(), WECHAT_PACKAGE.encode()) for i in range(3))
    return recording, data


def read(pairs, stamp=NS, *, name=LAYER, node=1, layer=2, status='observed'):
    return {'status': status, 'layer': {'name': name, 'node_id': node, 'layer_id': layer},
            'timestamp_pairs': pairs, 'read_host_monotonic_ns': stamp}


class WechatGameFpsTests(unittest.TestCase):
    def _drive_rechecks(self, observations, *, stop_during_wait=False, loop_overshoot_s=0, client=None):
        user_stop = threading.Event()
        worker = WechatGameFps(client, 'SYNTHETIC', threading.Event(), user_stop)
        now = 100.0
        calls = []
        receipt_stream = iter(observations)

        def wait(seconds):
            nonlocal now
            if stop_during_wait and seconds <= 0.02:
                user_stop.set()
            now += seconds
            if seconds > 0.02:
                now += loop_overshoot_s
            return user_stop.is_set()

        def observe(client, key, *, stop_event, deadline_s=None):
            nonlocal now
            shot = next(receipt_stream, None)
            if shot is None:
                user_stop.set()
                return read([], status='cancelled')
            calls.append((now, deadline_s))
            now += shot.get('delay', .025)
            return {**shot, 'read_host_monotonic_ns': int(now * NS)}

        def direct(client, key, layer_name, *, stop_event, deadline_s):
            self.assertEqual(LAYER, layer_name)
            shot = observe(client, key, stop_event=stop_event, deadline_s=deadline_s)
            return {key: value for key, value in shot.items() if key not in ('layer', 'buffer_queue_id')}

        worker.closed.wait = wait
        with (patch('perfcollectharmony.wechat_game_fps.time') as clock,
              patch('perfcollectharmony.wechat_game_fps.observe_wagame_surface', side_effect=observe),
              patch('perfcollectharmony.wechat_game_fps.read_wagame_surface_timestamps', side_effect=direct)):
            clock.monotonic.side_effect = lambda: now
            clock.monotonic_ns.side_effect = lambda: int(now * NS)
            worker._run()
            # Hold the host clock immediately after the final completed read.
            now = max((window[1] / NS for window in worker.pending), default=now) + .01
            metrics = [worker.next_metric() for _ in worker.pending.copy()]
        return worker.gap_recheck_summary(), calls, metrics

    @staticmethod
    def _ring(*times, queue='17', complete=True):
        pairs = [(stamp, stamp * 10) for stamp in times]
        return {**read(pairs), 'buffer_queue_id': queue, 'frame_records': pairs, 'frame_records_complete': complete}

    def test_same_round_recovers_each_transient_gap_once_using_actual_read_interval(self):
        for reason in ('no_game_surface', 'no_new_records'):
            with self.subTest(reason=reason):
                baseline = self._ring(20, 10)
                first = read([], status=reason) if reason == 'no_game_surface' else {
                    **baseline, 'frame_records_complete': False}
                summary, calls, (initial, recovered, regular) = self._drive_rechecks((
                    baseline, first, self._ring(30, 20, 10), self._ring(40, 30, 20)))
                self.assertEqual('first_window', initial['reason_code'])
                self.assertEqual(4, len(calls))
                self.assertEqual([False, False, True, False], [deadline is not None for _, deadline in calls])
                self.assertAlmostEqual(.08 + .025, calls[2][0] - calls[1][0])
                self.assertLessEqual(calls[2][1] - calls[1][0], 1)
                self.assertEqual(1, summary['counts'][reason]['recovered'])
                evidence, = summary['recent_gaps']
                self.assertIs(evidence['recheck']['advanced'], True)
                self.assertEqual(3, evidence['recheck']['timestamp_records'])
                self.assertNotIn(LAYER, repr(summary))
                read_interval = round((calls[2][0] - calls[0][0]) * NS)
                self.assertAlmostEqual(read_interval, recovered['native_window']['duration_ns'], delta=1)
                self.assertAlmostEqual(NS / read_interval, recovered['value'])
                self.assert_frame_window(recovered, [100])
                self.assertEqual(1, regular['native_window']['new_records'])
                self.assert_frame_window(regular, [100])

    def assert_frame_window(self, metric, expected):
        frame, window = metric['frame_interval_observation'], metric['native_window']
        self.assertEqual(expected, frame['intervals'])
        self.assertEqual(window['duration_ns'], frame['window_duration_ns'])
        self.assertEqual(window['end_host_monotonic_ns'], frame['window_end_host_monotonic_ns'])

    def test_direct_recheck_rejects_lookalike_history_and_faults_without_another_lookup(self):
        baseline = self._ring(20, 10)
        gap = read([], status='no_game_surface')
        for rejected in (self._ring(20, 10), self._ring(30, 10), self._ring(30, 30, 20),
                         {**self._ring(30, 20), 'frame_records': [(30, 200), (20, 200)]},
                         {**self._ring(30, 20), 'frame_records': None},
                         {'status': 'ambiguous_layer_section'}, {'status': 'timing_query_failed'}):
            with self.subTest(rejected=rejected):
                summary, calls, (_, missing) = self._drive_rechecks((baseline, gap, rejected))
                self.assertEqual(3, len(calls))
                self.assertEqual('no_game_surface', missing['reason_code'])
                self.assertIsNone(missing['value'])
                self.assertEqual(1, summary['counts']['no_game_surface']['failed'])
        summary, calls, _ = self._drive_rechecks((baseline, {**gap, 'delay': 8},))
        self.assertEqual(2, len(calls))
        self.assertEqual(1, summary['counts']['no_game_surface']['skipped_no_baseline'])
        summary, calls, _ = self._drive_rechecks((baseline, gap), stop_during_wait=True)
        self.assertEqual(2, len(calls))
        self.assertEqual(1, summary['counts']['no_game_surface']['cancelled_before_query'])

    def test_fresh_enumeration_does_not_redeliver_a_direct_read(self):
        resumed = self._ring(30, 20, 10)
        _, calls, (_, direct, baseline, regular) = self._drive_rechecks((
            self._ring(20, 10), read([], status='no_game_surface'), resumed, resumed, self._ring(40, 30, 20)))
        self.assertEqual(5, len(calls))
        self.assertEqual(1, direct['native_window']['new_records'])
        self.assert_frame_window(direct, [100])
        self.assertEqual('no_new_records', baseline['reason_code'])
        self.assertEqual(1, regular['native_window']['new_records'])
        self.assert_frame_window(regular, [100])

    def test_consecutive_missing_enumerations_use_latest_direct_window_without_double_count(self):
        gap = read([], status='no_game_surface')
        with patch('perfcollectharmony.wechat_game_fps._MAX_AGE_NS', 8 * NS):
            _, calls, metrics = self._drive_rechecks((
                self._ring(20, 10, complete=False), gap, self._ring(30, 20, complete=False), gap, self._ring(40, 30),
                gap, self._ring(50, 40), self._ring(60, 50), self._ring(70, 60)))
        self.assertEqual([False, False, True, False, True, False, True, False, False],
                         [deadline is not None for _, deadline in calls])
        self.assertEqual([1] * 5, [metric['native_window']['new_records'] for metric in metrics[1:]])
        self.assertTrue(all(metric['frame_interval_reason'] == 'direct_read_queue_unverified'
                            for metric in metrics[1:3]))
        for metric in metrics[3:]:
            self.assert_frame_window(metric, [100])

    def test_direct_rechecks_continue_beyond_three_but_never_renew_identity_expiry(self):
        gap = read([], status='no_game_surface')
        base = self._ring(20, 10)
        readings = tuple(item for newest in range(30, 100, 10) for item in (gap, self._ring(newest, newest - 10)))
        with patch('perfcollectharmony.wechat_game_fps._MAX_AGE_NS', 16 * NS):
            summary, calls, metrics = self._drive_rechecks((base, *readings, gap, gap))
        self.assertEqual(7, sum(deadline is not None for _, deadline in calls))
        self.assertEqual(7, summary['counts']['no_game_surface']['recovered'])
        self.assertGreaterEqual(summary['counts']['no_game_surface']['skipped_no_baseline'], 1)
        self.assertIsNone(metrics[-1]['value'])
        self.assertTrue(all(end is None or end <= 108.025 for _, end in calls))
        summary, calls, metrics = self._drive_rechecks((
            base, gap, self._ring(30, 20), {**gap, 'delay': 7.1}, self._ring(60, 30)))
        self.assertEqual(1, sum(deadline is not None for _, deadline in calls))
        self.assertEqual(1, summary['counts']['no_game_surface']['skipped_no_baseline'])
        self.assertEqual('first_window', [metric for metric in metrics if metric is not None][-1]['reason_code'])

    def test_failed_direct_retry_after_success_respects_backoff(self):
        gap = read([], status='no_game_surface')
        summary, calls, _ = self._drive_rechecks((
            self._ring(20, 10), gap, self._ring(30, 20), gap, read([], status='timing_query_failed'), gap, gap))
        self.assertEqual(2, sum(deadline is not None for _, deadline in calls))
        counts = summary['counts']['no_game_surface']
        self.assertEqual((1, 1, 2), (counts['recovered'], counts['failed'], counts['skipped_backoff']))

    def test_full_recheck_can_prove_zero_only_without_conflicting_initial_ring(self):
        base = self._ring(20, 10)
        for initial, expected, reason in (
                ({**base, 'frame_records_complete': False}, 0, 'raw_ring_incomplete'),
                (self._ring(20), None, 'raw_ring_changed')):
            with self.subTest(expected=expected):
                summary, calls, (_, metric) = self._drive_rechecks((base, initial, base))
                self.assertEqual(1, sum(deadline is not None for _, deadline in calls))
                self.assertEqual(expected, metric['value'])
                self.assertNotIn('frame_interval_observation', metric)
                evidence, = summary['recent_gaps']
                self.assertEqual(reason, evidence['initial']['zero_unverified_reason'])
                self.assertNotIn('frame_records', evidence['initial'])

    def test_reconfirmed_window_requires_original_identity_and_strict_direct_overlap(self):
        resumed = self._ring(30, 20, 10)
        for current, reason in ((self._ring(40, 30, queue='18'), 'layer_changed'),
                                (self._ring(40, 20, 10), 'recheck_continuity_unverified'),
                                ({**self._ring(40, 30), 'delay': 8}, 'first_window')):
            with self.subTest(reason=reason):
                _, calls, points = self._drive_rechecks((
                    self._ring(20, 10), read([], status='no_game_surface'), resumed, current))
                self.assertEqual(4, len(calls))
                rejected = [point for point in points if point is not None][-1]
                self.assertEqual(reason, rejected['reason_code'])
                self.assertIsNone(rejected['value'])
                for point in points:
                    if point is not None and point['value'] is not None:
                        self.assertEqual('direct_read_queue_unverified', point['frame_interval_reason'])

    def test_hidden_original_layer_and_explicit_link_break_never_reconfirm_name_only_cursor(self):
        base = self._ring(20, 10)
        gap = read([], status='no_game_surface')
        hidden = {'status': 'surface_selection_required', 'layers': [{**base['layer'], 'visible': False}]}
        broken = {'status': 'render_link_interrupted'}
        for failure, reason, link in ((hidden, 'layer_not_visible', 'unknown'),
                                      (broken, 'render_link_interrupted', 'interrupted')):
            with self.subTest(reason=reason), patch('perfcollectharmony.wechat_game_fps._MAX_AGE_NS', 8 * NS):
                _, calls, (_, direct, missing, fresh, regular) = self._drive_rechecks(
                    (base, gap, self._ring(30, 20), failure, self._ring(40, 30), self._ring(50, 40)))
                self.assertEqual(1, sum(deadline is not None for _, deadline in calls))
                self.assertEqual('direct_read_queue_unverified', direct['frame_interval_reason'])
                self.assertEqual(reason, missing['reason_code'])
                self.assertEqual(reason, missing['frame_interval_reason'])
                self.assertEqual('unknown', missing['app_foreground_status'])
                self.assertEqual(link, missing['link_status'])
                self.assertEqual('first_window', fresh['reason_code'])
                self.assert_frame_window(regular, [100])
                for window in (direct, missing):
                    self.assertEqual({window['frame_interval_reason']},
                                     {item['reason_code'] for item in harmony_frame_time_metrics(
                                         {'metrics': {'fps': window}}).values()})

    def test_late_reconfirmation_cannot_modify_already_delivered_fps(self):
        worker = WechatGameFps(None, 'SYNTHETIC', threading.Event(), None)
        worker.thread = object()
        worker._enqueue((None, NS, NS, 1), frame_reason='direct_read_queue_unverified')
        worker.direct_confirmation = (NS, {'intervals': [100]})
        with patch('perfcollectharmony.wechat_game_fps.time.monotonic_ns', return_value=2 * NS):
            self.assertIsNone(worker.next_metric())
        with patch('perfcollectharmony.wechat_game_fps.time.monotonic_ns', return_value=2_500_000_000):
            metric = worker.next_metric()
        self.assertEqual(1, metric['value'])
        self.assertEqual('direct_read_queue_unverified', metric['frame_interval_reason'])
        worker._resolve_direct_confirmation(True, 2_600_000_000)
        self.assertNotIn('frame_interval_observation', metric)
        self.assertEqual(1, worker.window_summary()['delivered'])

    def test_consecutive_gaps_check_current_ability_state_once_and_never_guess_background(self):
        from dataclasses import replace
        from perfcollectharmony import wechat_game_fps

        base = self._ring(20, 10)
        missing = {'status': 'surface_query_failed'}

        def ability(state, package=WECHAT_PACKAGE, index=1):
            return f'AbilityRecord ID #{index}\nbundle name [{package}]\n{state}\n'

        background = ability('state #BACKGROUND') + ability('state #FOREGROUND', 'com.example.other', 2)
        for response, lag, expected in (
                (CommandResult(('fake',), 0, background, ''), 0, 'target_background'),
                (CommandResult(('fake',), 0, background + ability('state #FOREGROUND', index=3), ''), 0,
                 'surface_query_failed'),
                (CommandResult(('fake',), 0, background + ability('state #ACTIVATING', index=3), ''), 0,
                 'surface_query_failed'),
                (CommandResult(('fake',), 0, background + ability('app state #FOREGROUND', index=3), ''), 0,
                 'surface_query_failed'),
                (CommandResult(('fake',), 0, background, '', output_limited=True), 0, 'surface_query_failed'),
                (CommandResult(('fake',), 0, background, ''), -2 * NS, 'surface_query_failed'),
                (CommandResult(('fake',), 0, ability('state #BACKGROUND', 'com.tencent.wechat.other'), ''), 0,
                 'surface_query_failed')):
            with self.subTest(expected=expected, response=response):
                def read_ability(key, *, stop_event, timeout_s):
                    self.assertEqual('SYNTHETIC', key)
                    self.assertFalse(stop_event.is_set())
                    self.assertLessEqual(timeout_s, .45)
                    return replace(response, received_host_monotonic_ns=wechat_game_fps.time.monotonic_ns() + lag)

                client = Mock()
                client.app_ability_dump.side_effect = read_ability
                _, calls, (_, first, second, third, fourth, resumed) = self._drive_rechecks(
                    (base, missing, missing, missing, missing, self._ring(30, 20)), client=client)
                client.app_ability_dump.assert_called_once()
                self.assertEqual([None] * 6, [deadline for _, deadline in calls])
                self.assertEqual(['surface_query_failed'] * 3,
                                 [point['reason_code'] for point in (first, second, fourth)])
                self.assertEqual(expected, third['reason_code'])
                if expected == 'target_background':
                    self.assertEqual('background', third['app_foreground_status'])
                    self.assertEqual('aa dump -l:AbilityRecord.state', third['background_evidence_source'])
                    self.assertEqual('first_window', resumed['reason_code'])
                else:
                    self.assertEqual('unknown', third['app_foreground_status'])
                    self.assert_frame_window(resumed, [100])

    def test_persistent_no_new_records_back_off_and_keep_gaps(self):
        baseline = self._ring(20, 10, complete=False)
        summary, calls, metrics = self._drive_rechecks((baseline,) * 7 + (self._ring(30, 20, 10),))
        counts = summary['counts']['no_new_records']
        self.assertEqual(1, counts['failed'])
        self.assertEqual(4, counts['skipped_backoff'])
        self.assertEqual(1, sum(deadline is not None for _, deadline in calls))
        self.assertEqual(['first_window'] + ['no_new_records'] * 5 + [None],
                         [metric['reason_code'] for metric in metrics])
        self.assertTrue(all(metric['value'] is None for metric in metrics[:-1]))
        self.assertNotIn('frame_interval_observation', metrics[-1])

    def test_equal_complete_queue_windows_emit_zero_without_retry_and_resume_frame_tail(self):
        same = self._ring(20, 10)
        with patch('perfcollectharmony.wechat_game_fps._MAX_AGE_NS', 5 * NS):
            summary, calls, (first, zero, again, resumed, normal) = self._drive_rechecks(
                (same, same, same, self._ring(30, 20, 10), self._ring(40, 30, 20)))
        self.assertEqual('first_window', first['reason_code'])
        self.assertEqual([None] * 5, [deadline for _, deadline in calls])
        self.assertEqual([], summary['recent_gaps'])
        for metric in (zero, again):
            self.assertEqual(0, metric['value'])
            self.assertIsNone(metric['reason_code'])
            self.assertEqual(0, metric['native_window']['new_records'])
            self.assertEqual(NS, metric['native_window']['duration_ns'])
            self.assertEqual(1, metric['aggregation']['weight'])
            self.assertNotIn('frame_interval_observation', metric)
        self.assertEqual(1, resumed['value'])
        self.assertNotIn('frame_interval_observation', resumed)
        self.assertEqual([100], normal['frame_interval_observation']['intervals'])

    def test_zero_requires_verified_unchanged_full_buffer_and_adjacent_reads(self):
        prior = self._ring(20, 10)
        for before, after in (
                (self._ring(20, 10, queue=None), self._ring(20, 10, queue=None)),
                (prior, self._ring(20)),
                (prior, {**prior, 'frame_records': None}),
                (prior, {**prior, 'frame_records_complete': False}),
                (prior, {**prior, 'layer': {**prior['layer'], 'node_id': 3}}),
                (prior, {**prior, 'layer': {**prior['layer'], 'layer_id': 3}}),
                (prior, self._ring(20, 10, queue='18')),
                (self._ring(10, 20), self._ring(10, 20)),
                (prior, prior)):
            baseline, _ = _window(None, before)
            stamp = NS if before is after else 2 * NS
            _, view = _window(baseline, {**after, 'read_host_monotonic_ns': stamp}, previous_read=before)
            self.assertIsNone(_fps_metric(*view)['value'])
        _, calls, (_, missing, unproven, zero) = self._drive_rechecks(
            (prior, read([], status='timing_query_failed'), prior, prior, prior))
        self.assertEqual('timing_query_failed', missing['reason_code'])
        self.assertIsNone(unproven['value'])
        self.assertEqual(0, zero['value'])
        self.assertEqual(1, sum(deadline is not None for _, deadline in calls))

    def test_missing_surface_keeps_gaps_then_recovers_only_the_verified_interval(self):
        empty = {**read([], status='no_game_surface'), 'enumeration': {'empty_output': True}}
        summary, calls, metrics = self._drive_rechecks((self._ring(20, 10), *([empty] * 5),
                                                       self._ring(30, 20), self._ring(40, 30, 20)))
        self.assertEqual(1, sum(deadline is not None for _, deadline in calls))
        self.assertEqual(['first_window', *(['no_game_surface'] * 4), None, None],
                         [metric['reason_code'] for metric in metrics])
        interval, normal = metrics[-2:]
        self.assertEqual(5 * NS, interval['native_window']['duration_ns'])
        self.assertEqual(1, interval['native_window']['new_records'])
        self.assert_frame_window(interval, [100])
        self.assert_frame_window(normal, [100])
        self.assertIs(summary['recent_gaps'][0]['initial']['empty_output'], True)
        self.assertEqual(3, summary['counts']['no_game_surface']['skipped_backoff'])

    def test_across_round_recovery_requires_unexpired_layer_and_raw_continuity(self):
        empty = read([], status='no_game_surface')
        baseline = self._ring(20, 10)
        for alternative, reason in (
                ({**self._ring(30, 20), 'delay': 8}, 'first_window'),
                (self._ring(30, 20, queue='18'), 'layer_changed'),
                ({**self._ring(30, 20), 'layer': {**baseline['layer'], 'node_id': 99}}, 'layer_changed'),
                (self._ring(40, 30), 'no_buffer_overlap'),
                ({**self._ring(30, 20), 'frame_records': [(30, 300), (10, 100)]}, 'gap_continuity_unverified')):
            with self.subTest(reason=reason):
                _, _, (_, gap, rejected) = self._drive_rechecks((baseline, empty, empty, alternative))
                self.assertEqual('no_game_surface', gap['reason_code'])
                self.assertEqual(reason, rejected['reason_code'])
                self.assertIsNone(rejected['value'])
                self.assertNotIn('frame_interval_observation', rejected)

    def test_mixed_surface_and_timing_failures_preserve_only_provable_recovery(self):
        baseline = self._ring(20, 10)
        surface_failed = {'status': 'surface_query_failed'}
        timing_failed = {**baseline, 'status': 'timing_query_failed'}
        summary, calls, metrics = self._drive_rechecks((baseline, surface_failed, timing_failed, surface_failed,
                                                       self._ring(30, 20), self._ring(40, 30, 20)))
        self.assertEqual(['first_window', 'surface_query_failed', 'timing_query_failed', 'surface_query_failed',
                          None, None], [metric['reason_code'] for metric in metrics])
        self.assertEqual([None] * 6, [deadline for _, deadline in calls])
        self.assertAlmostEqual(4 * NS, metrics[-2]['native_window']['duration_ns'], delta=1)
        self.assert_frame_window(metrics[-2], [100])
        self.assert_frame_window(metrics[-1], [100])
        self.assertEqual(3, len(summary['recent_gaps']))

        for failure, current, reason in (
                ({**timing_failed, 'buffer_queue_id': '18'}, self._ring(30, 20), 'first_window'),
                (timing_failed, self._ring(30, 20, queue='18'), 'layer_changed'),
                (timing_failed, {**self._ring(30, 20), 'frame_records': [(30, 300), (10, 100)]},
                 'gap_continuity_unverified'),
                (timing_failed, {**self._ring(30, 20), 'delay': 8}, 'first_window')):
            with self.subTest(reason=reason):
                _, _, (_, _, _, rejected) = self._drive_rechecks((baseline, surface_failed, failure, current))
                self.assertEqual(reason, rejected['reason_code'])
                self.assertIsNone(rejected['value'])

    def test_timing_diagnostics_locate_slow_success_wait_and_recheck_independently(self):
        base = self._ring(20, 10)
        advanced = self._ring(30, 20, 10)
        slow = {**advanced, 'delay': 4.25, 'command_durations_ns': {'enumeration': 1_800_000_000,
                                                                 'timestamps': 2_300_000_000}}
        summary, calls, points = self._drive_rechecks((base, slow, self._ring(40, 30)))
        self.assertEqual(3, len(calls))
        self.assertIsNotNone(points[1]['value'])
        timing = summary['window_timing']
        slowest, = [row for row in timing['slowest_work'] if row['work_ns'] > 4 * NS]
        self.assertIsNone(slowest['window_reason'])
        self.assertAlmostEqual(4.25 * NS, slowest['initial']['duration_ns'], delta=1)
        self.assertEqual((1_800_000_000, 2_300_000_000),
                         (slowest['initial']['enumeration_ns'], slowest['initial']['timestamps_ns']))
        self.assertEqual((0, 0), (slowest['requested_loop_wait_ns'], slowest['loop_wait_ns']))
        self.assertGreater(timing['longest_intervals'][0]['read_interval_ns'], 5 * NS)
        self.assertNotIn(LAYER, repr(timing))

        summary, _, _ = self._drive_rechecks((base, advanced), loop_overshoot_s=3)
        waited = summary['window_timing']['longest_intervals'][0]
        self.assertAlmostEqual(4 * NS, waited['round_start_interval_ns'], delta=1)
        self.assertAlmostEqual(3.975 * NS, waited['previous_loop_wait_ns'], delta=1)
        self.assertAlmostEqual(.025 * NS, waited['previous_work_ns'], delta=1)
        self.assertAlmostEqual(.975 * NS, waited['requested_loop_wait_ns'], delta=1)
        self.assertAlmostEqual(.025 * NS, waited['initial']['duration_ns'], delta=1)

        empty = {'status': 'no_game_surface', 'command_durations_ns': {'enumeration': 20_000_000, 'timestamps': None}}
        retry = {**advanced, 'command_durations_ns': {'enumeration': None, 'timestamps': 10_000_000}}
        summary, calls, _ = self._drive_rechecks((base, empty, retry))
        row = summary['window_timing']['slowest_work'][0]
        self.assertEqual(3, len(calls))
        self.assertAlmostEqual(.08 * NS, row['recheck_wait_ns'], delta=1)
        self.assertEqual((20_000_000, None), (row['initial']['enumeration_ns'], row['initial']['timestamps_ns']))
        self.assertEqual((None, 10_000_000), (row['recheck']['enumeration_ns'], row['recheck']['timestamps_ns']))

        failures = [{'status': 'surface_query_failed', 'delay': 2.5}] * 8
        summary, _, _ = self._drive_rechecks((base, {**advanced, 'delay': 1.5}, *failures))
        self.assertTrue(all(row['window_reason'] == 'surface_query_failed'
                            for row in summary['window_timing']['slowest_work']))
        successful, = summary['window_timing']['slowest_successful_work']
        self.assertAlmostEqual(1.5 * NS, successful['work_ns'], delta=1)

    def test_retry_rejects_changed_queue_missing_queue_or_unproved_raw_overlap(self):
        baseline = self._ring(20, 10, complete=False)
        for alternative, reason in (
                (self._ring(30, 20, queue='18'), 'layer_changed'),
                (self._ring(30, 20, queue=None), 'layer_changed'),
                ({**self._ring(30, 20), 'frame_records': [(30, 300), (10, 100)]}, 'recheck_continuity_unverified')):
            with self.subTest(reason=reason, queue=alternative['buffer_queue_id']):
                summary, calls, (_, gap) = self._drive_rechecks((baseline, baseline, alternative))
                self.assertEqual(3, len(calls))
                self.assertEqual(reason, gap['reason_code'])
                self.assertIsNone(gap['value'])
                self.assertNotIn('frame_interval_observation', gap)
                self.assertEqual(1, summary['counts']['no_new_records']['failed'])

    def test_no_retry_when_stopped_out_of_time_or_reading_normally(self):
        baseline, good = self._ring(20, 10, complete=False), self._ring(30, 20, 10)
        summary, calls, metrics = self._drive_rechecks((baseline, baseline, good), stop_during_wait=True)
        self.assertEqual(2, len(calls))
        self.assertEqual(1, len(metrics))
        self.assertEqual(1, summary['counts']['no_new_records']['cancelled_before_query'])

        summary, calls, metrics = self._drive_rechecks((baseline, {**baseline, 'delay': .85}))
        self.assertEqual(2, len(calls))
        self.assertEqual('no_new_records', metrics[-1]['reason_code'])
        self.assertEqual(1, summary['counts']['no_new_records']['skipped_budget'])

        summary, calls, metrics = self._drive_rechecks((baseline, baseline, {**good, 'delay': .5}))
        self.assertEqual('no_new_records', metrics[-1]['reason_code'])
        self.assertEqual(1, summary['counts']['no_new_records']['timed_out'])

        summary, calls, metrics = self._drive_rechecks((baseline, good))
        self.assertEqual([None, None], [deadline for _, deadline in calls])
        self.assertEqual([], summary['recent_gaps'])
        self.assertEqual([100], metrics[-1]['frame_interval_observation']['intervals'])

    def test_gap_evidence_is_bounded_and_does_not_retain_layer_data(self):
        empty = {**read([], status='no_game_surface'), 'enumeration': {'game_headers': 2, 'parsed_game_layers': 0},
                 'private_dump': LAYER}
        summary, calls, _ = self._drive_rechecks((empty,) * 20)
        self.assertEqual(20, len(calls))
        self.assertEqual(20, summary['counts']['no_game_surface']['skipped_no_baseline'])
        self.assertEqual(16, len(summary['recent_gaps']))
        self.assertEqual(8, len(summary['window_timing']['slowest_work']))
        self.assertEqual(8, len(summary['window_timing']['longest_intervals']))
        self.assertEqual(4, summary['older_gaps_omitted'])
        self.assertEqual(2, summary['recent_gaps'][-1]['initial']['game_headers'])
        self.assertNotIn(LAYER, repr(summary))

    def test_counts_only_new_ordered_pairs_in_an_overlapping_window(self):
        baseline, view = _window(None, read([[4, 8], [3, 7], [2, 6]]))
        self.assertEqual('first_window', view[0])
        _, view = _window(baseline, read([[10, 11], [9, 10], [4, 8], [3, 7]], NS + 1_250_000_000))
        self.assertEqual((None, NS + 1_250_000_000, 1_250_000_000, 2), view)
        _, view = _window(baseline, read([[0, 1], [99, (1 << 63) - 1], [4, 8]], NS * 2))
        self.assertEqual('no_new_records', view[0])

    def test_three_buffer_reads_preserve_counts_and_real_window_weights(self):
        def records(newest):
            return [[value, value + 10_000] for value in range(newest, newest - 384, -1)]

        baseline, _ = _window(None, read(records(384)))
        second_ns = NS + 2_537_000_000
        baseline, view = _window(baseline, read(records(549), second_ns))
        metric = _fps_metric(*view)
        self.assertAlmostEqual(165 / 2.537, metric['value'])
        self.assertEqual(2.537, metric['aggregation']['weight'])
        self.assertEqual('experimental', metric['semantic_status'])
        self.assertEqual({'duration_ns': 2_537_000_000, 'end_host_monotonic_ns': second_ns, 'new_records': 165},
                         metric['native_window'])
        _, view = _window(baseline, read(records(599), second_ns + 802_000_000))
        metric = _fps_metric(*view)
        self.assertAlmostEqual(50 / 0.802, metric['value'])
        self.assertEqual(0.802, metric['aggregation']['weight'])
        _, view = _window(baseline, read(records(599), second_ns + 8 * NS))
        self.assertEqual((None, second_ns + 8 * NS, 8 * NS, 50), view)
        _, view = _window(baseline, read(records(933), second_ns + 8 * NS))
        self.assertEqual('no_buffer_overlap', view[0])

    def test_gaps_changes_stale_and_reordered_buffers_do_not_publish_rates(self):
        baseline, _ = _window(None, read([[4, 8], [3, 7], [2, 6]]))
        for snapshot, reason in (
                (read([[4, 8], [3, 7]], 2 * NS), 'no_new_records'),
                (read([[6, 10], [5, 9]], 2 * NS), 'no_buffer_overlap'),
                (read([[6, 10], [3, 7], [2, 6]], 2 * NS), 'buffer_discontinuity'),
                (read([[6, 10], [4, 8], [5, 9]], 2 * NS), 'frame_ring_unordered'),
                (read([[6, 10], [4, 8]], 9 * NS + 1), 'invalid_window_length'),
                (read([[6, 10], [4, 8]], 2 * NS, name=LAYER + '2'), 'layer_changed'),
                (read([[6, 10], [4, 8]], 2 * NS, node=3), 'layer_changed'),
                (read([[6, 10], [4, 8]], 2 * NS, layer=3), 'layer_changed'),
                (read([], 2 * NS, status='ambiguous_layer'), 'ambiguous_layer'),
                (read([], 2 * NS, status='timing_query_failed'), 'timing_query_failed'),
                (read([], 2 * NS, status='layer_not_visible'), 'layer_not_visible')):
            with self.subTest(reason=reason):
                _, view = _window(baseline, snapshot)
                self.assertEqual(reason, view[0])
                self.assertEqual((None, None), view[2:])
        reset, _ = _window(baseline, read([], 2 * NS, status='timing_query_failed'))
        self.assertIsNone(reset)
        self.assertEqual('first_window', _window(reset, read([[4, 8]], 3 * NS))[1][0])

    def test_worker_delivers_once_with_actual_window_and_without_private_fields(self):
        user_stop = threading.Event()
        third = threading.Event()
        release = threading.Event()
        worker = WechatGameFps(None, 'SYNTHETIC', threading.Event(), user_stop)
        now = time.monotonic_ns()
        reads = iter((read([[4, 8], [3, 7]], now - 1_250_000_000),
                      read([[6, 10], [5, 9], [4, 8]], now)))

        def observe(client, key, *, stop_event):
            release.wait(2)
            snapshot = next(reads, None)
            if snapshot is not None:
                return snapshot
            third.set()
            user_stop.wait(2)
            return read([], status='cancelled')

        with (patch('perfcollectharmony.wechat_game_fps.observe_wagame_surface', side_effect=observe),
              patch('perfcollectharmony.wechat_game_fps._PERIOD_S', 0.001)):
            try:
                self.assertIsNone(worker.next_metric())
                release.set()
                self.assertTrue(third.wait(2))
                self.assertEqual('first_window', worker.next_metric()['reason_code'])
                fps = worker.next_metric()
                self.assertAlmostEqual(1.6, fps['value'])
                self.assertEqual('game_render_layer', fps['scope'])
                self.assertEqual('游戏图层观测 FPS', fps['view']['label'])
                self.assertEqual(1.25, fps['aggregation']['weight'])
                self.assertEqual({'duration_ns': 1_250_000_000, 'end_host_monotonic_ns': now, 'new_records': 2},
                                 fps['native_window'])
                self.assertNotIn(LAYER, repr(fps))
                self.assertIsNone(worker.next_metric())
            finally:
                user_stop.set()
                worker.close()
        self.assertFalse(worker.thread.is_alive())

    def test_render_commands_receive_the_same_bounded_stop_signal(self):
        stop = threading.Event()
        adapter = HarmonyAdapter.bounded('never-launch-hdc')

        def runner(argv, timeout_s, output_budget_bytes, *, stop_event):
            self.assertIs(stop, stop_event)
            self.assertEqual(3, timeout_s)
            self.assertEqual(524288, output_budget_bytes)
            text = surface(LAYER) if argv[-1] == ENUMERATE else timing(LAYER)
            return CommandResult(tuple(argv), 0, text, '')

        with patch('perfcollectharmony.hdc.bounded_runner', side_effect=runner) as run:
            snapshot = adapter.observe_wagame_surface('SYNTHETIC', stop_event=stop)
        self.assertEqual('observed', snapshot['status'])
        self.assertIs(type(snapshot['read_host_monotonic_ns']), int)
        self.assertEqual(2, run.call_count)

    def test_aged_unread_value_becomes_missing(self):
        worker = WechatGameFps(None, 'SYNTHETIC', threading.Event(), None)
        worker.closed.set()
        worker._enqueue((None, time.monotonic_ns() - 3 * NS, NS, 12))
        self.assertIsNone(worker.next_metric())
        self.assertEqual(1, worker.window_summary()['expired'])

    def test_fifo_delivery_keeps_real_gaps_and_accounts_loss(self):
        worker = WechatGameFps(None, 'SYNTHETIC', threading.Event(), None)
        worker.closed.set()
        stamp = time.monotonic_ns()
        frame = {'intervals': [16]}
        worker._enqueue(('no_game_surface', stamp, None, None))
        for count in range(1, 9):
            worker._enqueue((None, stamp, NS, count), frame)
        first = worker.next_metric()
        self.assertEqual(1, first['value'])
        self.assertEqual('frame_window_queue_overwritten', first['frame_interval_reason'])
        self.assertEqual({'overwritten': 1, 'expired': 0}, first['queue_window_losses'])
        fps = worker.next_metric()
        self.assertEqual(2, fps['value'])
        self.assertIn('frame_interval_observation', fps)
        worker._enqueue(('no_game_surface', stamp, None, None))
        for expected in range(3, 9):
            self.assertEqual(expected, worker.next_metric()['value'])
        gap = worker.next_metric()
        self.assertEqual('no_game_surface', gap['reason_code'])
        self.assertIsNone(gap['value'])
        worker._enqueue((None, stamp, NS, 10), frame)
        self.assertEqual({'capacity': 8, 'produced': 11, 'delivered': 9, 'overwritten': 1,
                          'expired': 0, 'unconsumed_at_stop': 1, 'frame_windows_suppressed': 1},
                         worker.window_summary())

    def test_expired_queue_window_marks_next_fps_only_with_exact_loss_reason(self):
        worker = WechatGameFps(None, 'SYNTHETIC', threading.Event(), None)
        worker.closed.set()
        worker._enqueue((None, NS, NS, 1), {'intervals': [16]})
        worker._enqueue((None, 4 * NS, NS, 2), {'intervals': [16]})
        with patch('perfcollectharmony.wechat_game_fps.time.monotonic_ns', return_value=4 * NS):
            fps = worker.next_metric()
        self.assertEqual(2, fps['value'])
        self.assertNotIn('frame_interval_observation', fps)
        self.assertEqual('frame_window_queue_expired', fps['frame_interval_reason'])
        self.assertEqual({'overwritten': 0, 'expired': 1}, fps['queue_window_losses'])

    def test_unordered_positive_ring_can_never_be_used_for_frame_time(self):
        base = self._ring(20, 10)
        pairs = [(30, 190), (20, 200), (10, 100)]
        unordered = {**self._ring(30, 20, 10), 'timestamp_pairs': pairs, 'frame_records': pairs}
        _, _, (_, fps) = self._drive_rechecks((base, unordered))
        self.assertIsNone(fps['value'])
        self.assertEqual('frame_ring_unordered', fps['reason_code'])
        self.assertEqual('frame_ring_unordered', fps['frame_interval_reason'])
        self.assertNotIn('frame_interval_observation', fps)

    def test_present_intervals_cross_real_read_boundary_and_collapse_equal_present(self):
        before = {'frame_records': [(2, 100), (1, 88)], 'buffer_queue_id': '17'}
        after = {'frame_records': [(5, 133), (4, 116), (3, 100), (2, 100)],
                 'buffer_queue_id': '17'}
        view = (None, 2 * NS, NS, 3)
        frame = _present_intervals(before, after, view)
        self.assertEqual([16, 17], frame['intervals'])
        self.assertEqual({'value': 133, 'unit': 'ns', 'clock_domain': 'RenderService_present'},
                         frame['source_timestamp'])
        for rejected in (
                {**after, 'buffer_queue_id': 'different'},
                {**after, 'frame_records': None},
                {**after, 'frame_records': [(5, 133), (4, 0), (3, 100), (2, 100)]},
                {**after, 'frame_records': [(5, 105), (4, 116), (3, 100), (2, 100)]},
                {**after, 'frame_records': [(5, 133), (4, 116), (3, 100), (2, 100), (1, 90)]}):
            self.assertIsNone(_present_intervals(before, rejected, view))
        self.assertIsNone(_present_intervals(before, after, ('layer_changed', 2 * NS, None, None)))

    def test_formal_recording_keeps_resources_live_during_blocked_graphics(self):
        started = threading.Event()
        stopped = threading.Event()
        samples_seen = []

        def observe(client, key, *, stop_event):
            started.set()
            deadline = time.monotonic() + 3
            while not stop_event.is_set() and time.monotonic() < deadline:
                stopped.wait(0.005)
            if stop_event.is_set():
                stopped.set()
            return read([], status='cancelled')

        with tempfile.TemporaryDirectory() as directory:
            recording, data = wechat_recording(directory, include_fps=True)
            self.assertIs(recording.prepared['wechat_game_fps'], True)
            self.assertIs(recording.prepared['options']['include_fps'], False)

            def on_sample():
                if not samples_seen:
                    self.assertTrue(started.wait(2))
                self.assertFalse(stopped.is_set())
                samples_seen.append(True)

            with patch('perfcollectharmony.wechat_game_fps.observe_wagame_surface', side_effect=observe):
                result = recording.collect(data, points=2, on_sample=on_sample)
            self.assertEqual(2, result.sample_count)
            self.assertEqual(1, len(recording.launches))
            self.assertNotIn('-f', recording.launches[0][-1].split())
            self.assertTrue(stopped.is_set())
            samples = [event['payload']['samples'][0] for event in recording.events
                       if event['event'] == 'sample_batch']
            for sample in samples:
                self.assertEqual('wechat_host_process_unattributed', sample['metrics']['cpu_process_pct']['scope'])
                self.assertEqual('wechat_host_process_unattributed', sample['target']['process_scope'])
                self.assertNotIn('fps', sample['metrics'])
                self.assertNotIn('fps', sample['metric_timing'])
                self.assertTrue(set(GAME_JANK_KEYS).isdisjoint(sample['metrics']))
                self.assertEqual('metric_update', sample['observation_mode'])
                self.assertNotIn('frame_intervals_ns', sample)
                self.assertNotIn('fpsJitters', json.dumps(sample))
                self.assertNotIn(LAYER, json.dumps(sample))
            self.assertIn('spool_archive', recording.terminal)


    def _record_with_two_fps_windows(self, points, *, zero=False, jank=False):
        release = threading.Event()
        third = threading.Event()
        before = [(42, 100), (41, 84)]
        after = list(before) if zero else [(44, 132), (43, 116), (42, 100), (41, 84)]
        if jank:
            after = [(44, 400_000_100), (43, 100_000_100), *before]
        snapshots = iter((before, after))

        def observe(client, key, *, stop_event):
            release.wait(2)
            records = next(snapshots, None)
            if records is not None:
                stamp = time.monotonic_ns() - (NS if records is before else 0)
                return {**read(records, stamp), 'buffer_queue_id': '17', 'frame_records': records,
                        'frame_records_complete': True}
            third.set()
            stop_event.closed.wait(2)
            return read([], status='cancelled')

        with tempfile.TemporaryDirectory() as directory:
            recording, data = wechat_recording(directory, include_fps=True)
            data += b''.join(row(i).replace(APP.encode(), WECHAT_PACKAGE.encode())
                             for i in range(3, max(4, points + 1)))
            called = []

            def on_sample():
                if not called:
                    release.set()
                    self.assertTrue(third.wait(2))
                called.append(True)

            with (patch('perfcollectharmony.wechat_game_fps.observe_wagame_surface', side_effect=observe),
                  patch('perfcollectharmony.wechat_game_fps._PERIOD_S', 0.001),
                  patch('perfcollectharmony.wechat_game_fps.read_wagame_surface_timestamps') as direct):
                recording.collect(data, points=points, on_sample=on_sample)
                direct.assert_not_called()
            samples = [event['payload']['samples'][0] for event in recording.events
                       if event['event'] == 'sample_batch']
            return samples, recording.terminal

    def test_formal_sample_carries_present_intervals_on_its_own_clock_once(self):
        (first, baseline, current), terminal = self._record_with_two_fps_windows(3)
        self.assertNotIn('fps', first['metrics'])
        self.assertEqual('first_window', baseline['metrics']['fps']['reason_code'])
        self.assertNotIn('frame_intervals_ns', baseline)
        self.assertEqual([16, 16], current['frame_intervals_ns'])
        frame = current['frame_interval_observation']
        self.assertEqual('game_render_layer', frame['scope'])
        self.assertEqual('RenderService.wagame_buffer.presentTime', frame['source'])
        self.assertEqual(132, frame['source_timestamp']['value'])
        self.assertEqual('ms', current['source_timestamp']['unit'])
        self.assertEqual('ns', frame['source_timestamp']['unit'])
        self.assertEqual(2, terminal['fps_window_delivery']['delivered'])
        self.assertEqual([], terminal['fps_gap_rechecks']['recent_gaps'])
        self.assertEqual('host_monotonic_ns', terminal['fps_gap_rechecks']['window_timing']['clock'])

    def test_formal_sample_publishes_observed_zero_without_frame_tail(self):
        (first, baseline, current), terminal = self._record_with_two_fps_windows(3, zero=True)
        self.assertNotIn('fps', first['metrics'])
        self.assertIsNone(baseline['metrics']['fps']['value'])
        metric = current['metrics']['fps']
        self.assertEqual(0, metric['value'])
        self.assertEqual('observed', metric['quality']['status'])
        self.assertEqual(0, metric['native_window']['new_records'])
        self.assertGreater(metric['aggregation']['weight'], 0)
        self.assertNotIn('frame_intervals_ns', current)
        self.assertNotIn('frame_interval_observation', current)
        for key in GAME_JANK_KEYS:
            self.assertIsNone(current['metrics'][key]['value'])
            self.assertEqual('game_fps_zero_frames', current['metrics'][key]['reason_code'])
        self.assertEqual([], terminal['fps_gap_rechecks']['recent_gaps'])

    def test_formal_sample_counts_game_jank_once_without_affecting_resources(self):
        (first, baseline, current, tail), terminal = self._record_with_two_fps_windows(4, jank=True)
        for sample in (first, baseline, current, tail):
            metrics = sample['metrics']
            self.assertEqual(12, metrics['cpu_process_pct']['value'])
            self.assertEqual(500, metrics['mem_pss_kb']['value'])
            self.assertTrue(set(JANK_KEYS).isdisjoint(metrics))
        for sample in (first, tail):
            self.assertTrue(set(GAME_JANK_KEYS).isdisjoint(sample['metrics']))
        self.assertTrue(all(baseline['metrics'][key]['reason_code'] == 'first_window'
                            for key in GAME_JANK_KEYS))
        self.assertEqual((2, 1), tuple(current['metrics'][key]['value'] for key in GAME_JANK_KEYS))
        legacy = {**current, 'metrics': {key: metric for key, metric in current['metrics'].items()
                                        if key not in GAME_JANK_KEYS}}
        for key, derived in game_frame_jank_metrics(legacy).items():
            public = current['metrics'][key]
            self.assertEqual(derived, {field: public[field] for field in derived})
            self.assertEqual('unverified', public['semantic_status'])
            self.assertEqual({'status': 'raw_value', 'reason': None}, public['quality'])
        self.assertEqual(2, terminal['fps_window_delivery']['delivered'])

    def test_invalid_game_frame_evidence_leaves_jank_missing_and_next_window_delivers_zero(self):
        def fps_window(end, intervals):
            fps = _fps_metric(None, end, NS, 1)
            fps['frame_interval_observation'] = {
                'intervals': intervals, 'scope': 'game_render_layer',
                'source': 'RenderService.wagame_buffer.presentTime',
                'source_timestamp': {'value': end, 'unit': 'ns', 'clock_domain': 'RenderService_present'},
                'window_end_host_monotonic_ns': end, 'window_duration_ns': NS,
            }
            return fps

        bad_intervals = fps_window(2 * NS, [float('nan')])
        bad_timestamp = fps_window(3 * NS, [16_000_000])
        bad_timestamp['frame_interval_observation']['source_timestamp']['value'] = float('nan')
        bad_duration = fps_window(4 * NS, [16_000_000])
        bad_duration['frame_interval_observation']['window_duration_ns'] = float('inf')
        bad_structure = fps_window(5 * NS, [16_000_000])
        bad_structure['frame_interval_observation'] = [float('nan')]
        with tempfile.TemporaryDirectory() as directory:
            recording, data = wechat_recording(directory, include_fps=True)
            data += b''.join(row(i).replace(APP.encode(), WECHAT_PACKAGE.encode()) for i in range(3, 7))
            with patch.object(WechatGameFps, 'next_metric', side_effect=(
                    bad_intervals, bad_timestamp, bad_duration, bad_structure,
                    fps_window(6 * NS, [16_000_000]), None)):
                result = recording.collect(data, points=6)
            samples = [event['payload']['samples'][0] for event in recording.events
                       if event['event'] == 'sample_batch']
            stop_trigger = recording.terminal['stop_trigger']
        *rejected, healthy, tail = samples
        for sample in samples:
            json.dumps(sample, allow_nan=False)
            self.assertEqual(12, sample['metrics']['cpu_process_pct']['value'])
            self.assertEqual(500, sample['metrics']['mem_pss_kb']['value'])
        for bad, reason in zip(rejected, (
                'game_frame_intervals_invalid', 'game_frame_device_timestamp_invalid',
                'game_frame_window_invalid', 'game_frame_observation_invalid'), strict=True):
            self.assertEqual(1, bad['metrics']['fps']['value'])
            self.assertNotIn('frame_intervals_ns', bad)
            self.assertNotIn('frame_interval_observation', bad)
            for key in GAME_JANK_KEYS:
                metric = bad['metrics'][key]
                self.assertIsNone(metric['value'])
                self.assertEqual(reason, metric['reason_code'])
                self.assertEqual({'status': 'missing', 'reason': reason}, metric['quality'])
        for key in GAME_JANK_KEYS:
            metric = healthy['metrics'][key]
            self.assertEqual(0, metric['value'])
            self.assertEqual({'status': 'raw_value', 'reason': None}, metric['quality'])
        self.assertTrue(set(GAME_JANK_KEYS).isdisjoint(tail['metrics']))
        self.assertEqual(('cancelled', 6, 'user_stop'), (result.status, result.sample_count, stop_trigger))

    def test_last_pre_stop_window_is_archived_without_reusing_resource_sample(self):
        samples, terminal = self._record_with_two_fps_windows(2)
        self.assertEqual(2, terminal['sample_count'])
        self.assertTrue(all('frame_intervals_ns' not in sample for sample in samples))
        summary = terminal['fps_window_delivery']
        self.assertEqual((2, 1, 1), (summary['produced'], summary['delivered'], summary['unconsumed_at_stop']))
        archive = terminal['fps_terminal_window_archive']
        self.assertEqual('archive_only_no_resource_alignment', archive['policy'])
        last, = archive['windows']
        self.assertEqual('before_stop_proven', last['disposition'])
        self.assertLessEqual(last['read_host_monotonic_ns'], last['active_witness_host_monotonic_ns'])
        self.assertLessEqual(last['active_witness_host_monotonic_ns'], archive['stop_observed_host_monotonic_ns'])
        frame = last['frame_observation']
        self.assertEqual([16, 16], frame['intervals'])
        self.assertEqual([(44, 132), (43, 116), (42, 100)], frame['present_records_newest_first'])
        self.assertEqual({}, game_frame_jank_metrics(last))
        self.assertFalse(any(sample['metrics'].get(key, {}).get('value') is not None
                             for sample in samples for key in GAME_JANK_KEYS))

    def test_terminal_archive_marks_unproven_cutoff(self):
        worker = WechatGameFps(None, 'SYNTHETIC', threading.Event(), None)
        worker._enqueue((None, 100, 10, 2), active_witness_ns=110)
        worker._enqueue((None, 120, 10, 2))
        archive = worker.terminal_window_archive(115)
        self.assertEqual(['before_stop_proven', 'stop_cutoff_unproven'],
                         [window['disposition'] for window in archive['windows']])
        self.assertEqual(0, worker.window_summary()['delivered'])

    def test_disabled_or_omitted_fps_keeps_only_wechat_host_resources(self):
        for include_fps in (False, None):
            with self.subTest(include_fps=include_fps), tempfile.TemporaryDirectory() as directory:
                recording, data = wechat_recording(directory, include_fps=include_fps)
                self.assertIs(recording.prepared['wechat_game'], True)
                self.assertIs(recording.prepared['wechat_game_fps'], False)
                with patch('perfcollectharmony.app_recording.WechatGameFps') as worker:
                    result = recording.collect(data, points=2)
                worker.assert_not_called()
                self.assertEqual(2, result.sample_count)
                self.assertEqual(1, len(recording.launches))
                self.assertNotIn('-f', recording.launches[0][-1].split())
                for event in recording.events:
                    if event['event'] != 'sample_batch':
                        continue
                    sample, = event['payload']['samples']
                    self.assertEqual('wechat_host_process_unattributed', sample['target']['process_scope'])
                    self.assertEqual('wechat_host_process_unattributed', sample['metrics']['mem_pss_kb']['scope'])
                    self.assertNotIn('fps', sample['metrics'])
                    self.assertNotIn('fps', sample['metric_timing'])
                    self.assertNotIn('fpsJitters', json.dumps(sample))

    def test_wechat_mode_rejects_other_packages(self):
        with tempfile.TemporaryDirectory() as directory:
            recording = LocalRecording(directory)
            with self.assertRaises(ValueError):
                recording.adapter.prepare_app_recording(recording.apps, 'invalid', 'SYNTHETIC', APP,
                    help_response=recording.help, connection_generation='offline', wechat_game=True)
