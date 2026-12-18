"""Offline disk-source, formal delivery and fault isolation coverage."""
from pathlib import Path
import sys
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.hdc import CommandResult, HdcClient, bounded_runner
from perfcollectharmony.process_disk_io import CPU_CAPACITY_KEY, ProcessDiskIo, _parse_snapshot, bound_start_ticks
from test_app_recording import APP, LocalRecording, row
from test_wechat_game_fps import WECHAT_PACKAGE, wechat_recording


READ = 'io.process_disk_read_bytes_per_second'
WRITE = 'io.process_disk_write_bytes_per_second'
NS = 1_000_000_000


def snapshot(stamp, read, write, *, first=50, last=None, name=APP, cmdline=None, device_clock=True,
             transport_ns=20_000_000, wall=False, storage_pid=None, storage_text=None, io_unavailable=False,
             process_ticks=(0, 0), aggregate_cpu='cpu 1 0 0 1 0 0 0 0'):
    def stat(tick):
        return '123 (proc name) S ' + '0 ' * 10 + f'{process_ticks[0]} {process_ticks[1]} ' + '0 ' * 6 + str(tick)

    fields = ['rchar: 999999', 'wchar: 999999']
    if read is not None:
        fields.append(f'read_bytes: {read}')
    if write is not None:
        fields.append(f'write_bytes: {write}')
    uptime = f'{stamp // NS}.{stamp % NS:09d} 0.00' if device_clock else ''
    clock = f'wall_ns\n{stamp}' if wall else f'uptime\n{uptime}'
    if io_unavailable:
        fields = ['unavailable', 'permission_denied']
    elif storage_text is not None:
        fields = ['hidumper_storage', storage_text]
    elif storage_pid is not None:
        fields[:0] = ['hidumper_storage', f'/proc/{storage_pid}/io']
    else:
        fields.insert(0, 'procfs')
    cmdline = name.encode() + b'\0' if cmdline is None else cmdline
    lines = [stat(first), '__pc_cmdline__', cmdline.hex(' '), '__pc_io__',
             *fields, '__pc_clock__', clock, '__pc_cpu__', aggregate_cpu,
             '__pc_stat__', stat(first if last is None else last)]
    return CommandResult(('fake',), 0, '\n'.join(lines), '',
                         started_host_monotonic_ns=stamp - transport_ns, received_host_monotonic_ns=stamp)


def wire(receipt):
    return (receipt.stdout + '\n__pc_window__\n').encode()


class ProcessDiskTests(unittest.TestCase):
    def worker(self, *, start_ticks=None):
        return ProcessDiskIo(Mock(), 'SYNTHETIC', 123, APP, threading.Event(), None, start_ticks=start_ticks)

    @staticmethod
    def observe(worker, receipt):
        args = _parse_snapshot(receipt.stdout, 123, worker.name.encode() + b'\0')
        return worker._observation(*args)

    def test_actual_elapsed_and_directional_reset_or_missing(self):
        worker = self.worker()
        receipts = [snapshot(NS, 100, 400), snapshot(3 * NS, 130, 500),
                    snapshot(6 * NS, 4, 650), snapshot(8 * NS, None, 650),
                    snapshot(10 * NS, 700, None), snapshot(12 * NS, 900, 1)]
        expected_values = (('process_disk_first_window', 'process_disk_first_window'), (15, 50),
                         ('process_disk_counter_reset', 50), ('process_disk_counter_unavailable', 0),
                         ('process_disk_first_window', 'process_disk_counter_unavailable'),
                         (100, 'process_disk_first_window'))
        for receipt, expected in zip(receipts, expected_values, strict=True):
            metrics, _, _ = self.observe(worker, receipt)
            self.assertEqual(expected, tuple(metrics[key]['reason_code'] or metrics[key]['value'] for key in (READ, WRITE)))
            self.assertEqual(('bytes/s', 'process'), (metrics[READ]['unit'], metrics[READ]['scope']))

    def test_capacity_uses_same_instance_tick_deltas_without_guest_or_disk_counters(self):
        worker = self.worker(start_ticks=50)
        rows = (
            snapshot(NS, 10, 20, process_ticks=(11, 9), aggregate_cpu='cpu 100 20 30 300 10 5 6 7 50 60'),
            snapshot(3 * NS, None, None, io_unavailable=True, process_ticks=(17, 13),
                     aggregate_cpu='cpu 105 21 32 380 13 8 10 9 999 999'),
            snapshot(5 * NS, 40, 60, process_ticks=(17, 13), aggregate_cpu='cpu 110 22 34 460 16 11 14 11'),
            snapshot(7 * NS, 60, 100, process_ticks=(18, 14), aggregate_cpu='cpu0 110 22 34 460 16 11 14 11'),
            snapshot(9 * NS, 80, 140, process_ticks=(19, 15), aggregate_cpu='cpu 120 24 38 620 22 17 22 15'),
            snapshot(11 * NS, 100, 180, process_ticks=(21, 16), aggregate_cpu='cpu 125 25 40 700 25 20 26 17'),
            snapshot(13 * NS, 120, 220, process_ticks=(18, 30), aggregate_cpu='cpu 130 26 42 780 28 23 30 19'),
            snapshot(15 * NS, 140, 260, process_ticks=(19, 31), aggregate_cpu='cpu 135 27 44 860 31 26 34 21', first=51),
        )
        observed = [self.observe(worker, receipt)[0] for receipt in rows]
        self.assertEqual(['process_cpu_capacity_first_window', None, None, 'process_cpu_capacity_counters_unavailable',
                          'process_cpu_capacity_first_window', None, 'process_cpu_capacity_counter_reset',
                          'target_instance_changed'], [point[CPU_CAPACITY_KEY]['reason_code'] for point in observed])
        self.assertEqual('permission_denied', observed[1][READ]['reason_code'])
        cpu = observed[1][CPU_CAPACITY_KEY]
        self.assertEqual(10, cpu['value'])
        self.assertEqual({'process_ticks': '30', 'device_ticks': '578'}, cpu['raw'])
        self.assertEqual({'duration_ns': 2 * NS, 'clock_domain': 'device_proc_uptime',
                          'process_delta_ticks': 10, 'device_delta_ticks': 100}, cpu['native_window'])
        self.assertEqual(0, observed[2][CPU_CAPACITY_KEY]['value'])
        self.assertEqual(10, observed[3][READ]['value'])
        self.assertEqual(3, observed[5][CPU_CAPACITY_KEY]['value'])

    def test_failed_read_restarts_baseline_and_instance_change_refuses_both_directions(self):
        worker = self.worker(start_ticks=50)
        observed = [self.observe(worker, snapshot(NS, 100, 200))[0],
                    worker._observation(None, {}, None, 'permission_denied')[0],
                    self.observe(worker, snapshot(5 * NS, 300, 400))[0],
                    self.observe(worker, snapshot(7 * NS, 500, 600, first=51))[0]]
        for metrics, reason in zip(observed, ('process_disk_first_window', 'permission_denied',
                                             'process_disk_first_window', 'target_instance_changed'), strict=True):
            self.assertTrue(all(metrics[key]['value'] is None and metrics[key]['reason_code'] == reason
                                for key in (READ, WRITE)))
        for receipt in (snapshot(NS, 100, 200, last=51), snapshot(NS, 100, 200, name='org.example.other')):
            self.assertEqual('target_instance_changed', self.observe(self.worker(), receipt)[2])
        self.assertEqual('process_disk_first_window',
                         self.observe(self.worker(), snapshot(NS, 10, 20, first=51))[0][READ]['reason_code'])

    def test_bounded_hdc_batch_and_public_descriptors(self):
        stop = threading.Event()
        on_chunk = Mock()
        client = HdcClient('never-launch', output_budget_bytes=65536)
        with patch('perfcollectharmony.hdc.bounded_runner', return_value=snapshot(NS, 1, 2)) as run:
            client.stream_process_disk_io('SYNTHETIC', 123, cmdline_bytes=16, on_chunk=on_chunk, stop_event=stop)
            with self.assertRaises(ValueError):
                client.stream_process_disk_io('SYNTHETIC', 123, cmdline_bytes=257, on_chunk=on_chunk, stop_event=stop)
        run.assert_called_once()
        argv, timeout, output_limit = run.call_args.args
        self.assertEqual(('never-launch', '-t', 'SYNTHETIC', 'shell'), argv[:4])
        self.assertEqual(2, argv[-1].count('/proc/123/stat'))
        self.assertIn('if [ -z "$io_source" ]', argv[-1])
        self.assertEqual(1, argv[-1].count('hidumper --storage 123'))
        self.assertIn('od -An -v -tx1 -N 16 /proc/123/cmdline', argv[-1])
        self.assertIn('if [ -z "$clock_source" ]', argv[-1])
        self.assertEqual(1, argv[-1].count('date +%s%N'))
        self.assertIn('[ "$i" -lt 30 ]', argv[-1])
        self.assertIn('sleep 2 || exit 1', argv[-1])
        self.assertIn('__pc_segment_end__', argv[-1])
        loop = argv[-1].split('do ', 1)[1].split('; done', 1)[0]
        self.assertEqual(1, loop.count('printf '))
        self.assertIn('&& read_io && read_clock', loop)
        self.assertIn('read -r cpu user nice system idle iowait irq softirq steal rest 2>/dev/null < /proc/stat', loop)
        self.assertIn('after=$(cat /proc/123/stat)', loop)
        self.assertEqual((90, 65536, {'on_chunk': on_chunk, 'stop_event': stop, 'idle_timeout_s': 5,
                                     '_chunk_clock_ns': time.perf_counter_ns}),
                         (timeout, output_limit, run.call_args.kwargs))
        described = {item['key']: item for item in HarmonyAdapter(client).describe()['metrics']}
        for key in (READ, WRITE):
            self.assertEqual(('bytes/s', 'process', 'preflight_required', '磁盘'), (
                described[key]['unit'], described[key]['scope'], described[key]['reason_code'], described[key]['view']['group']))

    def test_real_pipe_uses_disk_clock_only_for_disk_chunk_callback(self):
        spawn = subprocess.Popen
        child = (sys.executable, '-c', "import os; os.write(1,b'window')")
        disk_chunks, normal_chunks = Mock(), Mock()
        with (patch('perfcollectharmony.hdc.subprocess.Popen', side_effect=lambda _, **kwargs: spawn(child, **kwargs)),
              patch('perfcollectharmony.hdc.time.perf_counter_ns', return_value=101) as precise,
              patch('perfcollectharmony.hdc.time.monotonic_ns', return_value=202)):
            disk = HdcClient('synthetic').stream_process_disk_io(
                'SYNTHETIC', 123, cmdline_bytes=16, on_chunk=disk_chunks, stop_event=threading.Event())
            normal = bounded_runner(child, 3, on_chunk=normal_chunks)
        self.assertTrue(disk.ok and normal.ok)
        disk_chunks.assert_called_once_with('stdout', b'window', 101)
        normal_chunks.assert_called_once_with('stdout', b'window', 202)
        precise.assert_called_once()

    def test_wall_delta_accepts_quarter_period_inclusive_and_recovers_on_next_pair(self):
        worker = self.worker()
        epoch = 1_700_000_000 * NS
        arrivals = (NS, 3_300_000_000, 5_800_000_000, 8_300_000_001, 10_300_000_001)

        def read_disk(*args, on_chunk, **kwargs):
            for index, arrival in enumerate(arrivals):
                data = wire(snapshot(epoch + 2 * index * NS, 100 * index, 200 * index, storage_pid=123, wall=True,
                                     process_ticks=(10 * index, 0),
                                     aggregate_cpu=f'cpu 0 0 0 {100 * index} 0 0 0 0'))
                self.assertTrue(on_chunk('stdout', data[:-5], arrival - 100_000))
                self.assertTrue(on_chunk('stdout', data[-5:], arrival))
            return CommandResult(('fake',), 0, '', '')

        worker.client.stream_process_disk_io.side_effect = read_disk
        with patch.object(worker, '_publish', wraps=worker._publish) as published:
            self.assertEqual('incomplete_transport', worker._segment(APP.encode() + b'\0'))
        first = 'process_disk_first_window'
        rejected = 'process_disk_wall_delta_unverified'
        points = [call.args[0] for call in published.call_args_list]
        for key, value in ((READ, 50), (WRITE, 100)):
            self.assertEqual((first, value, value, rejected, value),
                             tuple(point[key]['reason_code'] or point[key]['value'] for point in points))
        self.assertEqual([10] * 4, [point[CPU_CAPACITY_KEY]['value'] for point in points[1:]])
        evidence = worker.summary()['wall_delta_rejections']
        self.assertEqual('host_perf_counter_ns', evidence['arrival_clock_domain'])
        self.assertEqual(1, evidence['count'])
        self.assertEqual(500_000_001, evidence['recent'][0]['deviation_ns'])

    def test_wall_frame_assembly_accepts_quarter_period_inclusive_and_breaks_baseline_on_overrun(self):
        worker = self.worker()
        epoch = 1_700_000_000 * NS
        assembly_times = (0, 300_000_000, 500_000_000, 500_000_001, 0, 0)

        def read_disk(*args, on_chunk, **kwargs):
            for index, assembly_ns in enumerate(assembly_times):
                arrival = (1 + 2 * index) * NS
                data = wire(snapshot(epoch + arrival, 100 * index, 200 * index, storage_pid=123, wall=True))
                self.assertTrue(on_chunk('stdout', data[:-5], arrival - assembly_ns))
                self.assertTrue(on_chunk('stdout', data[-5:], arrival))
            return CommandResult(('fake',), 0, '', '')

        worker.client.stream_process_disk_io.side_effect = read_disk
        with patch.object(worker, '_publish', wraps=worker._publish) as published:
            self.assertEqual('incomplete_transport', worker._segment(APP.encode() + b'\0'))
        first = 'process_disk_first_window'
        rejected = 'process_disk_wall_arrival_unverified'
        points = [call.args[0] for call in published.call_args_list]
        for key, value in ((READ, 50), (WRITE, 100)):
            self.assertEqual((first, value, value, rejected, first, value),
                             tuple(point[key]['reason_code'] or point[key]['value'] for point in points))
        self.assertEqual(0, worker.summary()['wall_delta_rejections']['count'])

    def test_cmdline_read_accepts_long_arguments_and_refuses_matching_prefix(self):
        name = 'org.example.游戏'
        expected = name.encode('utf-8') + b'\0'
        client = Mock()
        worker = ProcessDiskIo(client, 'SYNTHETIC', 123, name, threading.Event(), None)
        fake_cmdlines = iter((expected + b'x' * 4096 + b'\0', name.encode('utf-8') + b'X\0'))

        def read_disk(key, pid, *, cmdline_bytes, on_chunk, stop_event):
            self.assertEqual(len(expected), cmdline_bytes)
            for data in fake_cmdlines:
                if not on_chunk('stdout', wire(snapshot(NS, 80, 120, cmdline=data[:cmdline_bytes])), 0):
                    break
            return CommandResult(('fake',), 0, '', '')

        client.stream_process_disk_io.side_effect = read_disk
        self.assertEqual('target_instance_changed', worker._segment(expected))
        self.assertEqual(1, worker.summary()['invalidated'])
        worker.close()
        self.assertEqual('target_instance_changed', worker.next_observation()[0][READ]['reason_code'])

    def test_overlong_utf8_name_records_gap_without_query(self):
        client = Mock()
        worker = ProcessDiskIo(client, 'SYNTHETIC', 123, '游' * 86, threading.Event(), None)
        worker._run()
        worker.close()
        metrics, _ = worker.next_observation()
        for key in (READ, WRITE):
            self.assertIsNone(metrics[key]['value'])
            self.assertEqual('process_disk_expected_name_too_long', metrics[key]['reason_code'])
        client.stream_process_disk_io.assert_not_called()

    def test_only_device_clock_supplies_rates(self):
        worker = self.worker()
        receipts = (
            snapshot(NS, 100, 200, transport_ns=400_000_000),
            snapshot(3 * NS, 500, 600, transport_ns=900_000_000),
            snapshot(5 * NS, 900, 1000, device_clock=False),
            snapshot(7 * NS, 1290, 1390),
            snapshot(9 * NS, 1500, 1600),
        )
        expected = (
            (None, 'process_disk_first_window', 'device_proc_uptime'),
            (200, None, 'device_proc_uptime'),
            (None, 'process_disk_device_clock_unavailable', None),
            (None, 'process_disk_first_window', 'device_proc_uptime'),
            (105, None, 'device_proc_uptime'),
        )
        for receipt, (value, reason, domain) in zip(receipts, expected, strict=True):
            metrics, clock, _ = self.observe(worker, receipt)
            self.assertEqual((value, reason, domain), (
                metrics[READ]['value'], metrics[READ]['reason_code'], clock[1] if clock else None))

    def test_hidumper_requires_exact_pid_header_and_both_counters(self):
        worker = self.worker()
        invalid = (
            ('/proc/124/io\nread_bytes: 10\nwrite_bytes: 20', 'process_disk_storage_target_unverified'),
            ('read_bytes: 10\nwrite_bytes: 20', 'process_disk_storage_target_unverified'),
            ('/proc/123/io\nread_bytes: 10\n/proc/124/io\nwrite_bytes: 20',
             'process_disk_storage_target_unverified'),
            ('/proc/123/io\nread_bytes: 10\nwchar: 20', 'process_disk_storage_counters_unverified'),
            ('read_bytes: 10\n/proc/123/io\nwrite_bytes: 20', 'process_disk_storage_counters_unverified'),
            ('/proc/123/io\nread_bytes: 10\nread_bytes: 11\nwrite_bytes: 20',
             'process_disk_storage_counters_unverified'),
            ('/proc/123/io\nread_bytes: 10\nother section\nwrite_bytes: 20',
             'process_disk_storage_counters_unverified'),
        )
        for text, reason in invalid:
            with self.subTest(text=text):
                metrics, _, _ = self.observe(worker, snapshot(NS, None, None, storage_text=text))
                self.assertTrue(all(metric['value'] is None and metric['reason_code'] == reason
                                    for metric in (metrics[READ], metrics[WRITE])))
        self.observe(worker, snapshot(NS, 10, 20))
        displaced, _, _ = self.observe(worker, snapshot(3 * NS, 20, 30, storage_pid=123))
        self.assertEqual('process_disk_source_changed', displaced[READ]['reason_code'])
        observed, _, _ = self.observe(worker, snapshot(5 * NS, 30, 50, storage_pid=123))
        self.assertEqual((5, 10), (observed[READ]['value'], observed[WRITE]['value']))
        self.assertEqual('hidumper_storage', observed[READ]['counter_source'])
        self.assertEqual('/proc/<pid>/io:read_bytes', observed[READ]['source'])

    def test_wall_clock_rejects_delayed_split_coalesced_and_wall_jumps(self):
        worker = self.worker()
        epoch = 1_700_000_000 * NS

        def wall(window_s, counter):
            return wire(snapshot(epoch + window_s * NS, counter, counter, storage_pid=123, wall=True))

        def read_disk(*args, on_chunk, **kwargs):
            first = wall(1, 20)
            on_chunk('stdout', first[:-20], NS)
            on_chunk('stdout', first[-20:], NS + 10_000_000)
            on_chunk('stdout', wall(3, 60), 3 * NS)
            on_chunk('stdout', wall(30, 100), 5 * NS)
            on_chunk('stdout', wall(32, 140) + wall(34, 180), 9 * NS)
            late = wall(36, 220)
            on_chunk('stdout', late[:-20], 11 * NS)
            on_chunk('stdout', late[-20:], 12 * NS)
            on_chunk('stdout', wall(38, 260), 13 * NS)
            on_chunk('stdout', wall(40, 300), 16 * NS)
            on_chunk('stdout', wall(42, 340), 18 * NS)
            on_chunk('stdout', wall(44, 380), 20 * NS)
            return CommandResult(('fake',), 0, '', '')

        worker.client.stream_process_disk_io.side_effect = read_disk
        with patch.object(worker, '_publish', wraps=worker._publish) as published:
            self.assertEqual('incomplete_transport', worker._segment(APP.encode() + b'\0'))
        reads = [item.args[0][READ] for item in published.call_args_list]
        self.assertEqual(('process_disk_first_window', 20, 'process_disk_wall_delta_unverified',
                          'process_disk_wall_arrival_unverified', 'process_disk_wall_arrival_unverified',
                          'process_disk_wall_arrival_unverified', 'process_disk_first_window',
                          'process_disk_wall_delta_unverified', 20, 20),
                         tuple(metric['reason_code'] or metric['value'] for metric in reads))
        self.assertEqual('device_wall_epoch_ns', reads[-1]['window']['clock_domain'])
        self.assertEqual('host_monotonic_delta', reads[-1]['window']['clock_validation'])
        evidence = worker.summary()['wall_delta_rejections']
        self.assertEqual(2, evidence['count'])
        self.assertEqual({'device_delta_ns': 2 * NS, 'host_delta_ns': 3 * NS, 'deviation_ns': NS},
                         evidence['recent'][-1])
        self.assertNotIn('device_delta_ns', reads[-2]['window'])

    def test_repeated_wall_mismatch_only_anchors_adjacent_pair_and_bounds_evidence(self):
        worker = self.worker()
        epoch = 1_700_000_000 * NS
        clock_domain = 'device_wall_epoch_ns'

        def observe(device_s, host_s, value, ticks=50):
            metrics, _, _ = worker._observation(ticks, {'read_bytes': value, 'write_bytes': value},
                                               (epoch + device_s * NS, clock_domain), None, 'hidumper_storage',
                                               host_arrival_ns=host_s * NS)
            return metrics[READ]

        self.assertEqual('process_disk_first_window', observe(1, 1, 100)['reason_code'])
        for index in range(1, 21):
            rejected = observe(1 + 3 * index, 1 + 2 * index, 100 + 90 * index)
            self.assertIsNone(rejected['value'])
            self.assertEqual('process_disk_wall_delta_unverified', rejected['reason_code'])
        resumed = observe(63, 43, 1960)
        self.assertEqual(30, resumed['value'])
        self.assertEqual(2, resumed['window']['value'])
        evidence = worker.summary()['wall_delta_rejections']
        self.assertEqual((20, 16, 4), (evidence['count'], len(evidence['recent']), evidence['older_omitted']))
        self.assertTrue(all(row == {'device_delta_ns': 3 * NS, 'host_delta_ns': 2 * NS, 'deviation_ns': NS}
                            for row in evidence['recent']))
        self.assertEqual('process_disk_counter_reset', observe(70, 45, 2)['reason_code'])
        self.assertEqual(3, observe(72, 47, 8)['value'])
        self.assertEqual('target_instance_changed', observe(74, 49, 16, ticks=51)['reason_code'])

    def test_exit_zero_with_permission_denied_is_not_a_complete_segment(self):
        worker = self.worker()

        def read_disk(*args, on_chunk, **kwargs):
            on_chunk('stdout', b'partial', 0)
            on_chunk('stderr', b'Permission denied\n', 0)
            return CommandResult(('fake',), 0, 'partial', 'Permission denied\n')

        worker.client.stream_process_disk_io.side_effect = read_disk
        self.assertEqual('permission_denied', worker._segment(APP.encode() + b'\0'))
        self.assertEqual(0, worker.summary()['observed_windows'])

    def test_existing_instance_and_invalid_binding_tokens(self):
        binding = SimpleNamespace(pid=123, start_ticks=50, token='malformed')
        self.assertEqual(50, bound_start_ticks(binding, 123))
        binding.start_ticks = None
        self.assertIsNone(bound_start_ticks(binding, 123))
        binding.token = 'synthetic-boot:123:50'
        self.assertEqual(50, bound_start_ticks(binding, 123))
        self.assertIsNone(bound_start_ticks(binding, 124))
        worker = self.worker(start_ticks=bound_start_ticks(binding, 123))
        self.assertEqual('target_instance_changed', self.observe(worker, snapshot(NS, 1, 2, first=51))[2])

    def test_complete_segments_keep_baseline_through_chunking_and_rollover(self):
        worker = self.worker()
        source = worker.client.stream_process_disk_io
        total_bytes = 0

        def read_disk(key, pid, *, cmdline_bytes, on_chunk, stop_event):
            nonlocal total_bytes
            first = 0 if source.call_count == 1 else 30
            data = b''.join(wire(snapshot((2 * i + 1) * NS, 40 * i, 60 * i)) for i in range(first, first + 30))
            data += b'__pc_segment_end__\n'
            total_bytes += len(data)
            self.assertTrue(on_chunk('stdout', data[:100], 1))
            self.assertTrue(on_chunk('stdout', data[100:], 1))
            return CommandResult(('fake',), 0, '', '', observed_output_bytes=len(data))

        source.side_effect = read_disk
        with patch.object(worker, '_publish', wraps=worker._publish) as published:
            for _ in range(2):
                self.assertIsNone(worker._segment(APP.encode() + b'\0'))
            self.assertEqual(20, published.call_args_list[30].args[0][READ]['value'])
        delivery = worker.summary()
        self.assertEqual((2, 2, 60, total_bytes, 56, 4), tuple(delivery[key] for key in (
            'transport_sessions', 'completed_sessions', 'observed_windows', 'observed_output_bytes',
            'overwritten', 'unconsumed_at_stop')))
        self.assertGreater(delivery['peak_chunk_bytes'], delivery['peak_window_bytes'])

    def test_complete_window_count_without_remote_end_marker_is_interrupted(self):
        worker = self.worker()
        data = b''.join(wire(snapshot((2 * i + 1) * NS, i, i)) for i in range(30))

        def read_disk(*args, on_chunk, **kwargs):
            self.assertTrue(on_chunk('stdout', data, 0))
            return CommandResult(('fake',), 0, '', '')

        worker.client.stream_process_disk_io.side_effect = read_disk
        self.assertEqual('incomplete_transport', worker._segment(APP.encode() + b'\0'))
        self.assertEqual(30, worker.summary()['observed_windows'])
        self.assertEqual(1, worker.summary()['failed_sessions'])

    def test_tail_timeouts_reset_backoff_and_rebuild_only_disk_and_capacity_baselines(self):
        worker = self.worker()
        segments = iter((0, 0, 30, 30, 0, 0, 0, 0))
        stamp = 0

        def read_disk(*args, on_chunk, **kwargs):
            nonlocal stamp
            for _ in range(next(segments)):
                stamp += 2_350_000_000
                index = stamp // 2_350_000_000
                receipt = snapshot(stamp, 47 * index, 94 * index, process_ticks=(10 * index, 0),
                                   aggregate_cpu=f'cpu 0 0 0 {100 * index} 0 0 0 0')
                self.assertTrue(on_chunk('stdout', wire(receipt), stamp))
            return CommandResult(('fake',), -1, '', '', timed_out=True, output_complete=False,
                                 output_omission_reason='timeout', local_process_reaped=True)

        worker.client.stream_process_disk_io.side_effect = read_disk
        waits = []

        def wait(delay):
            waits.append(delay)
            return len(waits) == 8

        with (patch.object(worker.closed, 'wait', side_effect=wait),
              patch.object(worker, '_publish', wraps=worker._publish) as published):
            worker._run()
        self.assertEqual([2, 4, 2, 2, 2, 4, 8, 16], waits)
        points = [call.args[0] for call in published.call_args_list]
        for before, after in ((2, 3), (33, 34)):
            self.assertEqual(('process_disk_first_window', 'process_disk_first_window',
                              'process_cpu_capacity_first_window'),
                             tuple(points[before][key]['reason_code'] for key in (READ, WRITE, CPU_CAPACITY_KEY)))
            self.assertEqual((20, 40, 10), tuple(points[after][key]['value'] for key in (READ, WRITE, CPU_CAPACITY_KEY)))
        for index in (32, 63):
            self.assertTrue(all(metric['value'] is None and metric['reason_code'] == 'process_disk_segment_tail_timeout'
                                for metric in points[index].values()))
        summary = worker.summary()
        self.assertEqual((8, 0, 2), (summary['failed_sessions'], summary['completed_sessions'],
                                     summary['segment_tail_timeouts']))

    def test_slow_full_segment_completes_within_extended_budget(self):
        worker = self.worker()
        worker.client = HdcClient('never-launch', output_budget_bytes=65536)

        def replay(argv, timeout, budget, *, on_chunk, stop_event, idle_timeout_s, **kwargs):
            first = 500_000_000
            step = 2_350_000_000
            end = first + 29 * step + 2 * NS
            self.assertEqual(5, idle_timeout_s)
            for index in range(30):
                stamp = first + index * step
                self.assertTrue(on_chunk('stdout', wire(snapshot(stamp, index, index)), stamp))
            if end >= timeout * NS:
                return CommandResult(argv, -1, '', '', timed_out=True, output_complete=False,
                                     output_omission_reason='timeout', local_process_reaped=True)
            self.assertTrue(on_chunk('stdout', b'__pc_segment_end__\n', end))
            return CommandResult(argv, 0, '', '')

        with patch('perfcollectharmony.hdc.bounded_runner', side_effect=replay):
            self.assertIsNone(worker._segment(APP.encode() + b'\0'))
        summary = worker.summary()
        self.assertEqual((30, 1, 0), (summary['observed_windows'], summary['completed_sessions'],
                                     summary['failed_sessions']))

    def test_segment_tail_short_retry_requires_clean_transport_and_usable_windows(self):
        for variant in ('truncated_tail', 'disconnect', 'output_limited', 'bad_source', 'reused_pid'):
            with self.subTest(variant=variant):
                worker = self.worker(start_ticks=50)

                def read_disk(*args, on_chunk, **kwargs):
                    for index in range(30):
                        stamp = (2 * index + 1) * NS
                        receipt = snapshot(stamp, index, index, first=51 if index == 29 and variant == 'reused_pid' else 50,
                                           io_unavailable=index == 29 and variant == 'bad_source',
                                           aggregate_cpu=f'cpu 0 0 0 {100 * index} 0 0 0 0')
                        if not on_chunk('stdout', wire(receipt), stamp):
                            self.assertEqual('reused_pid', variant)
                            break
                    if variant == 'truncated_tail':
                        self.assertTrue(on_chunk('stdout', b'__pc_segment_', 60 * NS))
                    return CommandResult(('fake',), -1, '', 'device disconnected' if variant == 'disconnect' else '',
                                         timed_out=True, output_complete=False, output_omission_reason='timeout',
                                         local_process_reaped=True, output_limited=variant == 'output_limited')

                worker.client.stream_process_disk_io.side_effect = read_disk
                self.assertEqual('target_instance_changed' if variant == 'reused_pid' else 'timeout',
                                 worker._segment(APP.encode() + b'\0'))
                self.assertEqual(0, worker.summary()['segment_tail_timeouts'])

    def test_excess_frame_disconnect_and_retry_break_the_counter_baseline(self):
        worker = self.worker()
        source = worker.client.stream_process_disk_io
        on_failure = threading.Event()
        started = threading.Event()
        retry_args = []

        def read_disk(key, pid, *, cmdline_bytes, on_chunk, stop_event):
            if source.call_count == 1:
                self.assertTrue(started.wait(2))
                self.assertTrue(on_chunk('stdout', wire(snapshot(NS, 80, 120)), 0))
                self.assertFalse(on_chunk('stdout', b'x' * 8192, 0))
                raise RuntimeError('stream observer rejected chunk')
            self.assertEqual(2, source.call_count)
            self.assertTrue(on_chunk('stdout', wire(snapshot(3 * NS, 160, 240)), 0))
            self.assertTrue(on_chunk('stdout', wire(snapshot(5 * NS, 220, 340)), 0))
            on_failure.set()
            worker.closed.wait(2)
            return CommandResult(('fake',), -1, '', '', output_complete=False)

        source.side_effect = read_disk
        real_wait = worker.closed.wait

        def wait(delay):
            retry_args.append(delay)
            return real_wait(.01)

        with patch.object(worker.closed, 'wait', side_effect=wait):
            worker.next_observation()
            started.set()
            self.assertTrue(on_failure.wait(2))
            worker.close()
        self.assertEqual(2, retry_args[0])
        outcomes = [worker.next_observation()[0][READ] for _ in range(4)]
        self.assertEqual(('process_disk_first_window', 'output_budget_exceeded',
                          'process_disk_first_window', 30),
                         tuple(metric['reason_code'] or metric['value'] for metric in outcomes))
        delivery = worker.summary()
        self.assertEqual((2, 1, 1, 1), tuple(delivery[key] for key in (
            'transport_sessions', 'failed_sessions', 'cancelled_sessions', 'partial_windows_discarded')))

    def test_formal_app_and_wechat_deliver_only_fresh_disk_observations(self):
        for name, fallback in ((APP, False), (WECHAT_PACKAGE, False), (APP, True)):
            with self.subTest(name=name, fallback=fallback), tempfile.TemporaryDirectory() as directory:
                if name == APP:
                    recording = LocalRecording(directory)
                else:
                    recording, _ = wechat_recording(directory, include_fps=False)
                source = recording.adapter.client.stream_process_disk_io
                releases = [threading.Event(), threading.Event()]
                active = []
                seen = []
                original = ProcessDiskIo.next_observation

                def next_observation(worker):
                    if not active:
                        active.append(worker)
                    return original(worker)

                def read_disk(key, pid, *, cmdline_bytes, on_chunk, stop_event):
                    self.assertEqual(len(name.encode('utf-8')) + 1, cmdline_bytes)
                    seen.append((key, pid))
                    for index, release in enumerate(releases):
                        self.assertTrue(release.wait(2))
                        stamp = (1 + 2 * index) * NS
                        epoch_offset = 1_700_000_000 * NS if fallback else 0
                        data = wire(snapshot(stamp + epoch_offset, 100 + 300 * index, 200 + 400 * index,
                                             name=name, storage_pid=123 if fallback else None, wall=fallback,
                                             process_ticks=(3 * index, 7 * index),
                                             aggregate_cpu=f'cpu 100 0 30 {300 + 100 * index} 0 0 0 0'))
                        on_chunk('stdout', data[:-4], stamp)
                        arrival = stamp + (300_000_000 * index if fallback else 0)
                        on_chunk('stdout', data[-4:], arrival)
                    stop_event.closed.wait(2)
                    return CommandResult(('fake',), -1, '', '', timed_out=True)

                def on_sample():
                    count = sum(event['event'] == 'sample_batch' for event in recording.events)
                    if count < len(releases):
                        releases[count].set()
                        worker = active[0]
                        end = time.monotonic() + 2
                        while not worker.pending and time.monotonic() < end:
                            time.sleep(.002)
                        self.assertTrue(worker.pending)

                source.side_effect = read_disk
                data = b''.join(row(i).replace(APP.encode(), name.encode()) for i in range(5))
                with patch.object(ProcessDiskIo, 'next_observation', next_observation):
                    result = recording.collect(data, points=4, wait_for_identity=False, on_sample=on_sample)
                self.assertEqual(4, result.sample_count)
                points = [event['payload']['samples'][0] for event in recording.events if event['event'] == 'sample_batch']
                self.assertNotIn(READ, points[0]['metrics'])
                self.assertEqual('process_disk_first_window', points[1]['metrics'][READ]['reason_code'])
                self.assertEqual((150, 200), tuple(points[2]['metrics'][key]['value'] for key in (READ, WRITE)))
                expected_stamp = (1_700_000_003 if fallback else 3) * NS
                expected_domain = 'device_wall_epoch_ns' if fallback else 'device_proc_uptime'
                self.assertEqual({'value': expected_stamp, 'unit': 'ns', 'clock_domain': expected_domain},
                                 points[2]['metric_timing'][READ]['source_timestamp'])
                expected_counter_source = 'hidumper_storage' if fallback else 'procfs'
                for key, field in ((READ, 'read_bytes'), (WRITE, 'write_bytes')):
                    for point in points[1:3]:
                        metric = point['metrics'][key]
                        self.assertEqual(f'/proc/<pid>/io:{field}', metric['source'])
                        self.assertEqual(expected_counter_source, metric['counter_source'])
                        self.assertEqual(expected_counter_source, metric['window']['counter_source'])
                        self.assertEqual(expected_domain, metric['window']['clock_domain'])
                self.assertEqual(150, points[2]['native']['metrics'][READ]['value'])
                self.assertEqual(12, points[2]['metrics']['cpu_process_pct']['value'])
                capacity = points[2]['metrics'][CPU_CAPACITY_KEY]
                self.assertEqual((10, '%', 'process', 'raw_value'),
                                 (capacity['value'], capacity['unit'], capacity['scope'], capacity['quality']['status']))
                self.assertEqual(100, capacity['native_window']['device_delta_ticks'])
                self.assertNotIn(READ, points[3]['metrics'])
                self.assertNotIn(CPU_CAPACITY_KEY, points[3]['metrics'])
                self.assertEqual([('SYNTHETIC', 123)], seen)
                self.assertEqual(2, recording.terminal['process_disk_delivery']['observed_windows'])
                self.assertTrue(recording.terminal['process_disk_delivery']['worker_stopped'])

    def test_formal_timeout_keeps_cpu_and_fps_and_stop_signals_inflight_disk(self):
        with tempfile.TemporaryDirectory() as directory:
            recording = LocalRecording(directory)
            source = recording.adapter.client.stream_process_disk_io
            entered = threading.Event()
            release = threading.Event()
            cancelled = threading.Event()
            workers = []
            original = ProcessDiskIo.next_observation

            def next_observation(worker):
                if not workers:
                    workers.append(worker)
                return original(worker)

            def read_disk(key, pid, *, cmdline_bytes, on_chunk, stop_event):
                if source.call_count == 1:
                    entered.set()
                    self.assertTrue(release.wait(2))
                    on_chunk('stdout', b'partial window', 0)
                else:
                    if stop_event.closed.wait(2):
                        cancelled.set()
                return CommandResult(('fake',), -1, '', '', timed_out=True, received_host_monotonic_ns=NS)

            def on_sample():
                count = sum(event['event'] == 'sample_batch' for event in recording.events)
                if count == 0:
                    self.assertTrue(entered.wait(2))
                    release.set()
                    end = time.monotonic() + 2
                    while not workers[0].pending and time.monotonic() < end:
                        time.sleep(.002)
                    self.assertTrue(workers[0].pending)
                if count == 1:
                    end = time.monotonic() + 2
                    while source.call_count < 2 and time.monotonic() < end:
                        time.sleep(.002)
                    self.assertEqual(2, source.call_count)

            source.side_effect = read_disk
            fps_row = f"order:{len(row(0).splitlines())} fps=59\n".encode()
            data = b''.join(row(i) + fps_row for i in range(3))
            with (patch.object(ProcessDiskIo, 'next_observation', next_observation),
                  patch('perfcollectharmony.process_disk_io._MIN_RETRY_S', .01)):
                result = recording.collect(data, points=2, on_sample=on_sample)
            self.assertEqual(('cancelled', 2), (result.status, result.sample_count))
            points = [event['payload']['samples'][0] for event in recording.events if event['event'] == 'sample_batch']
            for point in points:
                self.assertEqual((12, 59), tuple(point['metrics'][key]['value'] for key in ('cpu_process_pct', 'fps')))
            self.assertEqual('timeout', points[-1]['metrics'][READ]['reason_code'])
            self.assertIsNone(points[-1]['metrics'][WRITE]['value'])
            self.assertTrue(cancelled.is_set())
            delivery = recording.terminal['process_disk_delivery']
            self.assertTrue(delivery['worker_stopped'])
            self.assertEqual(1, delivery['cancelled_sessions'])
            self.assertEqual(1, delivery['partial_windows_discarded'])

    def test_formal_stop_accounts_for_disk_window_without_resource_point(self):
        with tempfile.TemporaryDirectory() as directory:
            recording = LocalRecording(directory)
            ready = threading.Event()
            original = ProcessDiskIo.next_observation
            workers = []

            def next_observation(worker):
                workers.append(worker)
                return original(worker)

            def read_disk(*args, on_chunk, stop_event, **kwargs):
                ready.wait(2)
                on_chunk('stdout', wire(snapshot(NS, 80, 120)), 0)
                stop_event.closed.wait(2)
                return CommandResult(('fake',), 0, '', '')

            def on_sample():
                ready.set()
                end = time.monotonic() + 2
                while not workers[0].pending and time.monotonic() < end:
                    time.sleep(.002)
                self.assertTrue(workers[0].pending)

            recording.adapter.client.stream_process_disk_io.side_effect = read_disk
            with patch.object(ProcessDiskIo, 'next_observation', next_observation):
                result = recording.collect(row(0) + row(1), points=1, on_sample=on_sample)
            self.assertEqual(1, result.sample_count)
            delivery = recording.terminal['process_disk_delivery']
            self.assertEqual((1, 1, 0, 1, 0), tuple(delivery[field] for field in (
                'transport_sessions', 'produced', 'delivered', 'unconsumed_at_stop', 'inflight_at_terminal')))
            window, = delivery['terminal_only_windows']
            self.assertEqual({'value': NS, 'unit': 'ns', 'clock_domain': 'device_proc_uptime'},
                             window['source_timestamp'])
            self.assertEqual('80', window['metrics'][READ]['raw'])
