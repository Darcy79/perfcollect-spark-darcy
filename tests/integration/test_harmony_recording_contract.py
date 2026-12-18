"""Exercise the bundled Harmony recorder and the production JSONL receiver together."""
from contextlib import closing
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
HARMONY = ROOT / 'platforms' / 'harmonyos'

from platform_capture import BatchReceiver, read_report_rows

with patch.object(sys, 'path', [str(HARMONY / 'src'), str(HARMONY / 'tests'), *sys.path]):
    from test_wechat_game_fps import wechat_recording
    from test_app_recording import APP, row
    from test_process_disk_io import NS, READ, WRITE, snapshot, wire
    from test_render_surface import GAME, surface, timing
    from perfcollectharmony.frame_jank import GAME_JANK_KEYS
    from perfcollectharmony.hdc import CommandResult, HdcClient, bounded_runner
    from perfcollectharmony.wechat_game_fps import WECHAT_PACKAGE, WechatGameFps, _fps_metric


def game_window(sequence, intervals):
    second = 1_000_000_000
    end = (sequence + 1) * second
    fps = _fps_metric(None, end, second, len(intervals))
    if intervals:
        fps['frame_interval_observation'] = {
            'intervals': intervals, 'scope': 'game_render_layer',
            'source': 'RenderService.wagame_buffer.presentTime',
            'source_timestamp': {'clock_domain': 'RenderService_present', 'value': end, 'unit': 'ns'},
            'window_duration_ns': second, 'window_end_host_monotonic_ns': end,
        }
    return fps


def record_rows(directory, harness, points, **options):
    data = b''.join(row(i).replace(APP.encode(), WECHAT_PACKAGE.encode()) for i in range(points + 1))
    report = Path(directory) / 'report.jsonl'
    collect = harness.adapter.collect_app_recording
    with closing(BatchReceiver(report, harness.prepared['session_id'], 'harmonyos')) as receiver:
        def collect_to_report(preparation, observe, stop_event, **kwargs):
            def receive(event):
                ack = receiver.emit(event)
                observe(event)  # Let the synthetic transport stop at the requested sample.
                return ack
            return collect(preparation, receive, stop_event, **kwargs)

        with patch.object(harness.adapter, 'collect_app_recording', collect_to_report):
            harness.collect(data, points=points, **options)
    return read_report_rows(report)


class HarmonyRecordingContractTests(unittest.TestCase):
    def test_round_gap_compares_source_and_host_deltas_independently(self):
        from perfcollect.capture.platform_live import HarmonyRoundTiming
        timing = HarmonyRoundTiming()
        def point(device_ms, host_ms):
            return timing.observe({'source_timestamp': {'unit': 'ms', 'value': device_ms,
                'clock_domain': 'SP_daemon_timestamp_epoch_unverified'}}, host_ms * 1_000_000)
        self.assertIsNone(point(500, 9000))
        self.assertIsNone(point(1500, 10000))
        self.assertEqual(point(2500, 15000), {'device_ms': 1000, 'arrival_ms': 5000})
        self.assertEqual(point(7000, 16000), {'device_ms': 4500, 'arrival_ms': 1000})
        self.assertIsNone(point(1000, 17000))
        self.assertIsNone(timing.observe({}, 18000))
        self.assertIsNone(point(15000, 20000))

    def test_game_jank_failure_is_local_and_following_sample_survives_stop_and_readback(self):
        bad_clock = game_window(4, [16_000_000])
        bad_clock['frame_interval_observation']['source_timestamp']['value'] = float('nan')
        frames = [None, game_window(1, [16_000_000]), game_window(2, []),
                  game_window(3, [16_000_000, -1]), bad_clock,
                  game_window(5, [100_000_000, 300_000_000])]
        with tempfile.TemporaryDirectory() as directory:
            harness, _ = wechat_recording(directory, include_fps=True)
            with patch.object(WechatGameFps, 'next_metric', side_effect=frames):
                records = record_rows(directory, harness, len(frames))
            samples = [s for event in records for s in event.get('payload', {}).get('samples', [])]
            self.assertEqual([s['seq'] for s in samples], list(range(len(frames))))
            for sample in samples:
                metrics = sample['metrics']
                self.assertEqual(metrics['cpu_process_pct']['value'], 12)
                self.assertEqual(metrics['mem_pss_kb']['value'], 500)
            from perfcollect.reports.platform_export import chart_sample
            from perfcollect.capture.platform_live import LiveBatchProjection
            keys = ('frame_time.p50_ms', 'frame_time.p95_ms', 'frame_time.max_ms')
            live = LiveBatchProjection(platform='harmonyos').accept(samples, 1)['platform_series']
            for sample, point, expected_times in zip(samples, live, [
                    (None, None, None), (16, 16, 16), (None, None, None),
                    (None, None, None), (None, None, None), (100, 300, 300)]):
                self.assertTrue(set(keys).isdisjoint(sample['metrics']))
                history = chart_sample(sample, 'harmonyos')['metrics']
                self.assertEqual(tuple(history.get(k, {}).get('value') for k in keys), expected_times)
                self.assertEqual(tuple(point['values'].get(k) for k in keys), expected_times)
            self.assertTrue({'fps', *GAME_JANK_KEYS}.isdisjoint(samples[0]['metrics']))

            expected = [(1, 0, 0, None), (0, None, None, 'game_fps_zero_frames'),
                        (2, None, None, 'game_frame_intervals_invalid'),
                        (1, None, None, 'game_frame_device_timestamp_invalid'), (2, 2, 1, None)]
            for sample, (fps, jank, big, reason) in zip(samples[1:], expected, strict=True):
                metrics = sample['metrics']
                self.assertEqual(metrics['fps']['value'], fps)
                if reason == 'game_frame_intervals_invalid':
                    self.assertNotIn('frame_intervals_ns', sample)
                for key, value in zip(GAME_JANK_KEYS, (jank, big)):
                    self.assertEqual(metrics[key]['value'], value)
                    self.assertEqual(metrics[key]['reason_code'], reason)
                    self.assertEqual(metrics[key]['quality']['reason'], reason)

            self.assertEqual(records[-1]['event'], 'session_end')
            terminal = records[-1]['payload']
            self.assertEqual((terminal['status'], terminal['reason']), ('cancelled', 'user_stop'))
            self.assertEqual(terminal['sample_count'], len(frames))

    def test_consecutive_unlisted_game_windows_survive_recheck_and_report_readback(self):
        visible = surface(GAME) + '  BufferQueue: default-size = 1x1, uniqueId = 17\n'
        other = surface('composer')
        # One physical queue advances through two missed listings, then pauses and resumes.
        listings = [visible, other, other, visible, visible, None, visible, visible]
        newest_frames = [1, 2, 3, 4, 4, None, 5, 6]
        allow_read = threading.Semaphore(0)
        window_ready = threading.Semaphore(0)
        round_index = -1
        resource_samples = 0

        def enumerate_layers(key, *, stop_event, **options):
            nonlocal round_index
            if not isinstance(stop_event, WechatGameFps):
                return CommandResult(('fixture',), 0, '', '')
            if not allow_read.acquire(timeout=3):
                raise AssertionError('synthetic resource stream did not release the next game window')
            round_index += 1
            listing = listings[round_index]
            return CommandResult(('fixture',), int(listing is None), listing or '', '')

        def timestamps(key, name, **options):
            self.assertEqual(name, GAME)
            newest = newest_frames[round_index]
            rows = ''.join(f'{i}:{i * 16_000_000}\n' for i in range(newest, 0, -1))
            return CommandResult(('fixture',), 0, timing(GAME, rows), '',
                                 received_host_monotonic_ns=time.monotonic_ns())

        # Synchronize only fixture scheduling. Production parsing, window publication,
        # FIFO delivery and the recording/receiver contract run end-to-end.
        enqueue = WechatGameFps._enqueue

        def publish(worker, *args, **kwargs):
            enqueue(worker, *args, **kwargs)
            window_ready.release()

        def next_resource_sample():
            nonlocal resource_samples
            resource_samples += 1
            if resource_samples <= len(listings):
                allow_read.release()
                self.assertTrue(window_ready.acquire(timeout=3), 'game window was not published')

        with tempfile.TemporaryDirectory() as directory:
            harness, _ = wechat_recording(directory, include_fps=True)
            client = harness.adapter.client
            with (patch.object(client, 'render_service_surfaces', side_effect=enumerate_layers),
                  patch.object(client, 'render_service_surface_timing', side_effect=timestamps),
                  patch.object(WechatGameFps, '_enqueue', publish)):
                records = record_rows(directory, harness, len(listings) + 2, on_sample=next_resource_sample)

        samples = [s for event in records for s in event.get('payload', {}).get('samples', [])]
        self.assertEqual([s['seq'] for s in samples], list(range(len(listings) + 2)))
        self.assertNotIn('fps', samples[0]['metrics'])
        frame_samples = [s for s in samples if 'fps' in s['metrics']]
        windows = [s['metrics']['fps'] for s in frame_samples]
        self.assertEqual([w['reason_code'] for w in windows],
                         ['first_window', None, None, None, None, 'surface_query_failed', None, None])
        for window, new_frames in zip(windows, (None, 1, 1, 1, 0, None, 1, 1), strict=True):
            self.assertEqual(window.get('native_window', {}).get('new_records'), new_frames)
            if new_frames is None:
                self.assertIsNone(window['value'])
            else:
                self.assertAlmostEqual(window['value'], new_frames * 1e9 / window['native_window']['duration_ns'])
        for sample in samples:
            self.assertEqual(sample['metrics']['cpu_process_pct']['value'], 12)
            self.assertEqual(sample['metrics']['mem_pss_kb']['value'], 500)
        for i, sample in enumerate(frame_samples):
            with self.subTest(window=i):
                intervals = sample.get('frame_intervals_ns')
                self.assertEqual(intervals, [16_000_000] if i in (2, 3, 7) else None)
                for key in GAME_JANK_KEYS:
                    self.assertEqual(sample['metrics'][key]['value'], 0 if intervals else None)
        self.assertEqual(samples[-1]['frame_intervals_ns'], [16_000_000])
        self.assertEqual([samples[-1]['metrics'][key]['value'] for key in GAME_JANK_KEYS], [0, 0])
        self.assertEqual(records[-1]['event'], 'session_end')
        terminal = records[-1]['payload']
        self.assertEqual((terminal['status'], terminal['reason'], terminal['sample_count']),
                         ('cancelled', 'user_stop', len(samples)))
        self.assertEqual(terminal['fps_window_delivery']['delivered'], len(listings))
        self.assertEqual(terminal['fps_gap_rechecks']['counts']['no_game_surface']['recovered'], 2)

    def test_disk_tail_timeout_recovers_both_counter_pairs_in_saved_report(self):
        # Gate the producer on real receiver acknowledgements. The final frame
        # is followed by a failed exit, not an invalidation of the 30 good frames.
        advance, ready = threading.Semaphore(0), threading.Semaphore(0)
        capacity = 'cpu.process_percent_of_device_capacity'
        keys = (READ, WRITE, capacity)
        sessions = iter((range(30), range(30, 32)))

        def disk_stream(*args, on_chunk, stop_event, **kwargs):
            indices = next(sessions)
            for index in indices:
                if not advance.acquire(timeout=3):
                    raise AssertionError('resource receiver stalled')
                stamp = (index + 1) * 2_350_000_000
                frame = snapshot(stamp, index * 47, index * 94, name=WECHAT_PACKAGE,
                                 storage_pid=123, process_ticks=(10 * index, 0),
                                 aggregate_cpu=f'cpu 100 0 0 {index * 100} 0 0 0 0')
                on_chunk('stdout', wire(frame), stamp)
                ready.release()
            if indices.start == 0:
                return CommandResult(('fake',), -1, '', '', timed_out=True, output_complete=False,
                                     output_omission_reason='timeout', local_process_reaped=True)
            stop_event.closed.wait(3)
            return CommandResult(('fake',), 0, '', '')

        acknowledgements = 0

        def next_sample():
            nonlocal acknowledgements
            acknowledgements += 1
            # The timeout event is enqueued between the final counter pair
            # and the first observation from the new session.
            if acknowledgements <= 32:
                advance.release()
                self.assertTrue(ready.acquire(timeout=3))

        with tempfile.TemporaryDirectory() as directory:
            harness, _ = wechat_recording(directory, include_fps=True)
            harness.adapter.client.stream_process_disk_io.side_effect = disk_stream
            with (patch('perfcollectharmony.process_disk_io._MIN_RETRY_S', .01),
                  patch.object(WechatGameFps, 'next_metric', return_value=game_window(1, [16_000_000]))):
                records = record_rows(directory, harness, 34, on_sample=next_sample)

        samples = [s for event in records if event['event'] == 'sample_batch' for s in event['payload']['samples']]
        self.assertEqual([s['seq'] for s in samples], list(range(34)))
        for sample in samples:
            metrics = sample['metrics']
            self.assertEqual((12, 500, 1), tuple(metrics[k]['value'] for k in ('cpu_process_pct', 'mem_pss_kb', 'fps')))
        for i in (1, 32):
            self.assertEqual(('process_disk_first_window', 'process_disk_first_window',
                              'process_cpu_capacity_first_window'),
                             tuple(samples[i]['metrics'][k]['reason_code'] for k in keys))
        for i in (*range(2, 31), 33):
            self.assertEqual((20, 40, 10), tuple(samples[i]['metrics'][k]['value'] for k in keys))
        for key in keys:
            metric = samples[31]['metrics'][key]
            self.assertEqual((None, 'process_disk_segment_tail_timeout'), (metric['value'], metric['reason_code']))
        self.assertEqual(records[-1]['event'], 'session_end')
        terminal = records[-1]['payload']
        self.assertEqual((terminal['reason'], terminal['sample_count']), ('user_stop', 34))
        delivery = terminal['process_disk_delivery']
        self.assertTrue(delivery['worker_stopped'])
        self.assertEqual((2, 1, 1, 33, 0), tuple(delivery[k] for k in (
            'transport_sessions', 'failed_sessions', 'segment_tail_timeouts', 'delivered', 'unconsumed_at_stop')))

    def test_disk_pipe_arrivals_validate_wall_deltas_and_survive_report_readback(self):
        epoch = 1_700_000_000 * NS
        counters = [(100, 400), (200, 460), (460, 600), (460, 720), (460, 840), (460, 960)]
        process_ticks = [0, 12, 12, 15, 16, 25]
        # The second pair exceeds the 500 ms allowance by exactly 1 ns.
        arrivals = [8 * NS, 10 * NS + 500_000_000, 12 * NS + 1_000_000_001, 14 * NS + 1_000_000_001]
        arrivals.extend([16 * NS + 1_000_000_001, 18 * NS + 1_000_000_001])
        ready = threading.Semaphore(0)
        disk_key = ('never-launch-hdc', '-t', 'SYNTHETIC', 'shell')
        emit_frames = '''
import pathlib, sys, time
directory = pathlib.Path(sys.argv[1])
for frame in sorted(directory.glob('*.disk')):
    while not frame.with_suffix('.ready').exists():
        time.sleep(.005)
    sys.stdout.buffer.write(frame.read_bytes())
    sys.stdout.buffer.flush()
time.sleep(30)
'''
        with tempfile.TemporaryDirectory() as directory:
            harness, _ = wechat_recording(directory, include_fps=False)
            client = harness.adapter.client
            for i, (read_bytes, write_bytes) in enumerate(counters):
                shot = snapshot(epoch + 2 * i * NS, read_bytes, write_bytes, name=WECHAT_PACKAGE,
                                storage_pid=123, wall=True, process_ticks=(process_ticks[i], 0),
                                aggregate_cpu="unavailable" if i == 3 else f"cpu 100 0 0 {100*i} 0 0 0 0")
                (Path(directory) / f'{i}.disk').write_bytes(wire(shot))

            def run_disk_pipe(argv, timeout, *args, **kwargs):
                if tuple(argv[:4]) == disk_key:
                    receive = kwargs['on_chunk']

                    def on_chunk(stream, data, stamp):
                        accepted = receive(stream, data, stamp)
                        if b'__pc_window__' in data:
                            ready.release()
                        return accepted

                    kwargs['on_chunk'] = on_chunk
                    argv = (sys.executable, '-c', emit_frames, directory)
                return bounded_runner(argv, timeout, *args, **kwargs)

            # Release precisely one pipe write per completed resource point. The real HDC
            # disk transport picks its clock and timestamps each read before parsing.
            released = 0

            def next_resource_sample():
                nonlocal released
                if released < len(counters):
                    (Path(directory) / f'{released}.ready').touch()
                    released += 1
                    self.assertTrue(ready.acquire(timeout=3), 'disk pipe window was not consumed')

            with (patch.object(client, 'stream_process_disk_io', HdcClient.stream_process_disk_io.__get__(client)),
                  patch('perfcollectharmony.hdc.bounded_runner', side_effect=run_disk_pipe),
                  patch('perfcollectharmony.hdc.time', wraps=time) as transport_clock):
                transport_clock.perf_counter_ns.side_effect = arrivals
                records = record_rows(directory, harness, len(counters) + 1, on_sample=next_resource_sample)
                self.assertEqual(transport_clock.perf_counter_ns.call_count, len(counters))

        samples = [s for event in records for s in event.get('payload', {}).get('samples', [])]
        self.assertEqual([s['seq'] for s in samples], list(range(len(counters) + 1)))
        self.assertTrue({READ, WRITE}.isdisjoint(samples[0]['metrics']))
        expected = [(None, None, 'process_disk_first_window'), (50, 30, None),
                    (None, None, 'process_disk_wall_delta_unverified'), (0, 60, None), (0, 60, None), (0, 60, None)]
        capacity = [s['metrics']['cpu.process_percent_of_device_capacity'] for s in samples[1:]]
        self.assertEqual([m['value'] for m in capacity], [None, 12, 0, None, None, 9])
        self.assertTrue(capacity[3]['reason_code'])
        for sample in samples:
            self.assertEqual(sample['metrics']['cpu_process_pct']['value'], 12)
            self.assertEqual(sample['metrics']['mem_pss_kb']['value'], 500)
        for sample, (read, write, reason), raw in zip(samples[1:], expected, counters, strict=True):
            for key, rate, count in zip((READ, WRITE), (read, write), raw, strict=True):
                metric = sample['metrics'][key]
                self.assertEqual((metric['value'], metric['reason_code'], metric['raw']), (rate, reason, str(count)))
                self.assertEqual(metric['window']['clock_domain'], 'device_wall_epoch_ns')
                self.assertEqual(metric['counter_source'], 'hidumper_storage')
        self.assertEqual(records[-1]['event'], 'session_end')
        terminal = records[-1]['payload']
        self.assertEqual((terminal['status'], terminal['reason'], terminal['sample_count']),
                         ('cancelled', 'user_stop', len(samples)))
        delivery = terminal['process_disk_delivery']
        self.assertTrue(delivery['worker_stopped'])
        self.assertEqual((delivery['transport_sessions'], delivery['delivered'], delivery['unconsumed_at_stop']),
                         (1, len(counters), 0))
        rejected = delivery['wall_delta_rejections']
        self.assertEqual((rejected['arrival_clock_domain'], rejected['count']), ('host_perf_counter_ns', 1))
        self.assertEqual(rejected['recent'], [{'device_delta_ns': 2 * NS, 'host_delta_ns': 2 * NS + 500_000_001,
                                               'deviation_ns': 500_000_001}])
