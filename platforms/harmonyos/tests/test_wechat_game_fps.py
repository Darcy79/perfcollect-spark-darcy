"""Offline tests for the game-layer rate and the public recording interface."""
from pathlib import Path
import json
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.hdc import CommandResult
from perfcollectharmony.wechat_game_fps import WECHAT_PACKAGE, WechatGameFps, _fps_metric, _window
from test_app_recording import APP, LocalRecording, row
from test_render_surface import ENUMERATE, surface, timing

LAYER = 'wagame-synthetic-privateSurface'
NS = 1_000_000_000


def wechat_recording(directory, *, include_fps):
    recording = LocalRecording(directory)
    apps = recording.apps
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
        worker = WechatGameFps(None, 'SYNTHETIC', threading.Event(), user_stop)
        now = time.monotonic_ns()
        reads = iter((read([[4, 8], [3, 7]], now - 1_250_000_000),
                      read([[6, 10], [5, 9], [4, 8]], now)))

        def observe(client, key, *, stop_event):
            snapshot = next(reads, None)
            if snapshot is not None:
                return snapshot
            third.set()
            user_stop.wait(2)
            return read([], status='cancelled')

        with (patch('perfcollectharmony.wechat_game_fps.observe_wagame_surface', side_effect=observe),
              patch('perfcollectharmony.wechat_game_fps._PERIOD_S', 0.001)):
            try:
                self.assertIsNone(worker.next_metric()['value'])
                self.assertTrue(third.wait(2))
                fps = worker.next_metric()
                self.assertAlmostEqual(1.6, fps['value'])
                self.assertEqual('game_render_layer', fps['scope'])
                self.assertEqual('游戏图层观测 FPS', fps['view']['label'])
                self.assertEqual(1.25, fps['aggregation']['weight'])
                self.assertEqual({'duration_ns': 1_250_000_000, 'end_host_monotonic_ns': now, 'new_records': 2},
                                 fps['native_window'])
                self.assertNotIn(LAYER, repr(fps))
                self.assertIsNone(worker.next_metric()['value'])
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
        worker.pending = (None, time.monotonic_ns() - 3 * NS, NS, 12)
        self.assertEqual('stale_observation', worker.next_metric()['reason_code'])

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
                self.assertEqual('wechat_host_process', sample['metrics']['cpu_process_pct']['scope'])
                self.assertEqual('wechat_host_process', sample['target']['process_scope'])
                self.assertIsNone(sample['metrics']['fps']['value'])
                self.assertNotIn('frame_intervals_ns', sample)
                self.assertNotIn('fpsJitters', json.dumps(sample))
                self.assertNotIn(LAYER, json.dumps(sample))
            self.assertIn('spool_archive', recording.terminal)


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
                    self.assertEqual('wechat_host_process', sample['target']['process_scope'])
                    self.assertEqual('wechat_host_process', sample['metrics']['mem_pss_kb']['scope'])
                    self.assertNotIn('fps', sample['metrics'])
                    self.assertNotIn('fps', sample['metric_timing'])
                    self.assertNotIn('fpsJitters', json.dumps(sample))

    def test_wechat_mode_rejects_other_packages(self):
        with tempfile.TemporaryDirectory() as directory:
            recording = LocalRecording(directory)
            with self.assertRaises(ValueError):
                recording.adapter.prepare_app_recording(recording.apps, 'invalid', 'SYNTHETIC', APP,
                    help_response=recording.help, connection_generation='offline', wechat_game=True)
