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
    def _drive_rechecks(self, observations, *, stop_during_wait=False):
        user_stop = threading.Event()
        worker = WechatGameFps(None, 'SYNTHETIC', threading.Event(), user_stop)
        now = 100.0
        calls = []
        receipt_stream = iter(observations)

        def wait(seconds):
            nonlocal now
            if stop_during_wait and seconds <= 0.02:
                user_stop.set()
            now += seconds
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

        worker.closed.wait = wait
        with (patch('perfcollectharmony.wechat_game_fps.time') as clock,
              patch('perfcollectharmony.wechat_game_fps.observe_wagame_surface', side_effect=observe)):
            clock.monotonic.side_effect = lambda: now
            clock.monotonic_ns.side_effect = lambda: int(now * NS)
            worker._run()
            # Hold the host clock immediately after the final completed read.
            now = max((window[1] / NS for window in worker.pending), default=now) + .01
            metrics = [worker.next_metric() for _ in worker.pending.copy()]
        return worker.gap_recheck_summary(), calls, metrics

    @staticmethod
    def _ring(*times, queue='17'):
        pairs = [(stamp, stamp * 10) for stamp in times]
        return {**read(pairs), 'buffer_queue_id': queue, 'frame_records': pairs}

    def test_same_round_recovers_each_transient_gap_once_using_actual_read_interval(self):
        for reason in ('no_game_surface', 'no_new_records'):
            with self.subTest(reason=reason):
                baseline = self._ring(20, 10)
                first = read([], status=reason) if reason == 'no_game_surface' else baseline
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
                self.assertNotIn('frame_interval_observation', recovered)
                self.assertEqual([100], regular['frame_interval_observation']['intervals'])

    def test_persistent_no_new_records_back_off_and_keep_gaps(self):
        baseline = self._ring(20, 10)
        summary, calls, metrics = self._drive_rechecks((baseline,) * 7 + (self._ring(30, 20, 10),))
        counts = summary['counts']['no_new_records']
        self.assertEqual(1, counts['failed'])
        self.assertEqual(4, counts['skipped_backoff'])
        self.assertEqual(1, sum(deadline is not None for _, deadline in calls))
        self.assertEqual(['first_window'] + ['no_new_records'] * 5 + [None],
                         [metric['reason_code'] for metric in metrics])
        self.assertTrue(all(metric['value'] is None for metric in metrics[:-1]))
        self.assertNotIn('frame_interval_observation', metrics[-1])

    def test_persistent_missing_surface_discards_old_baseline(self):
        empty = {**read([], status='no_game_surface'), 'enumeration': {'empty_output': True}}
        summary, calls, metrics = self._drive_rechecks((self._ring(20, 10), empty, empty, empty, self._ring(30, 20)))
        self.assertEqual(1, sum(deadline is not None for _, deadline in calls))
        self.assertEqual(['first_window', 'no_game_surface', 'no_game_surface', 'first_window'],
                         [metric['reason_code'] for metric in metrics])
        self.assertIs(summary['recent_gaps'][0]['initial']['empty_output'], True)
        self.assertEqual(1, summary['counts']['no_game_surface']['skipped_no_baseline'])

    def test_retry_rejects_changed_queue_missing_queue_or_unproved_raw_overlap(self):
        baseline = self._ring(20, 10)
        for alternative, reason in (
                (self._ring(30, 20, queue='18'), 'layer_changed'),
                (self._ring(30, 20, queue=None), 'layer_changed'),
                ({**self._ring(30, 20), 'frame_records': [(30, 300), (10, 100)]}, 'recheck_continuity_unverified')):
            with self.subTest(reason=reason, queue=alternative['buffer_queue_id']):
                summary, calls, (_, gap) = self._drive_rechecks((baseline, read([], status='no_game_surface'), alternative))
                self.assertEqual(3, len(calls))
                self.assertEqual(reason, gap['reason_code'])
                self.assertIsNone(gap['value'])
                self.assertNotIn('frame_interval_observation', gap)
                self.assertEqual(1, summary['counts']['no_game_surface']['failed'])

    def test_no_retry_when_stopped_out_of_time_or_reading_normally(self):
        baseline, good = self._ring(20, 10), self._ring(30, 20, 10)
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
                (read([[6, 10], [4, 8], [5, 9]], 2 * NS), 'buffer_discontinuity'),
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
        self.assertEqual(1, worker.next_metric()['value'])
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
                self.assertEqual('metric_update', sample['observation_mode'])
                self.assertNotIn('frame_intervals_ns', sample)
                self.assertNotIn('fpsJitters', json.dumps(sample))
                self.assertNotIn(LAYER, json.dumps(sample))
            self.assertIn('spool_archive', recording.terminal)


    def _record_with_two_fps_windows(self, points):
        release = threading.Event()
        third = threading.Event()
        before = [(42, 100), (41, 84)]
        after = [(44, 132), (43, 116), (42, 100), (41, 84)]
        snapshots = iter((before, after))

        def observe(client, key, *, stop_event):
            release.wait(2)
            records = next(snapshots, None)
            if records is not None:
                stamp = time.monotonic_ns() - (NS if records is before else 0)
                return {**read(records, stamp), 'buffer_queue_id': '17', 'frame_records': records}
            third.set()
            stop_event.closed.wait(2)
            return read([], status='cancelled')

        with tempfile.TemporaryDirectory() as directory:
            recording, data = wechat_recording(directory, include_fps=True)
            data += row(3).replace(APP.encode(), WECHAT_PACKAGE.encode())
            called = []

            def on_sample():
                if not called:
                    release.set()
                    self.assertTrue(third.wait(2))
                called.append(True)

            with (patch('perfcollectharmony.wechat_game_fps.observe_wagame_surface', side_effect=observe),
                  patch('perfcollectharmony.wechat_game_fps._PERIOD_S', 0.001)):
                recording.collect(data, points=points, on_sample=on_sample)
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
