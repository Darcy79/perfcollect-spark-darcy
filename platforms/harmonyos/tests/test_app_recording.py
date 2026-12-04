"""Direct App recording tests with synthetic local streams and shell receipts."""
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.app_recording import RecordingSinkError, _observe_collector, _observe_exit
from perfcollectharmony.hdc import CommandResult, spooled_runner
from perfcollectharmony.raw_spool import RawSpool, verify_owned_spool_archive
from perfcollectharmony.recording_lifecycle import RecordingLimits
from tools.probe_owned_n60 import synthetic_inputs

APP = 'org.example.probe'
COLLECTOR = 789


def proc_stat(ticks):
    return f'{COLLECTOR} (SP_daemon) S 1 ' + '0 ' * 17 + str(ticks)


def row(i):
    fields = {'timestamp': i+1, 'ProcId': 123, 'ProcAppName': APP,
              'ProcCpuUsage': 12, 'pss': 500, 'Battery': 32, 'cluster0': 39,
              'fpsJitters': '100000000;;300000000'}
    return ''.join(f'order:{n} {k}={v}\n' for n, (k, v) in enumerate(fields.items())).encode()


class LocalRecording:
    def __init__(self, directory, *, outcome='absent', bind=True, limits=None):
        self.path = Path(directory)/'raw'
        self.events = []
        self.stop = threading.Event()
        self.calls = []
        self.launches = []
        self.outcome = outcome
        self.bind = bind
        self.adapter = HarmonyAdapter.bounded('never-launch-hdc')
        request, self.apps, help_response = synthetic_inputs()
        self.help = replace(help_response, stdout=help_response.stdout + '-t temp\n-f fps\n-net net\n-g gpu\n')
        self.prepared = self.adapter.prepare_app_recording(self.apps, 'recording-test',
            request.connect_key, APP, help_response=self.help, connection_generation='offline',
            limits=limits, include_temperature=True, include_fps=True, include_network=True,
            include_gpu=True)
        self.adapter.client.shell = Mock(side_effect=self.shell)
        self.adapter.client.stream_process_disk_io = Mock(return_value=CommandResult(
            ('synthetic',), 1, '', 'Permission denied'))

    def shell(self, key, command, *, timeout_s):
        self.calls.append(command)
        argv = ('synthetic', command)
        if command == 'ps -ef':
            data = f'u0 123 1 0 0 0 0 {APP}\n'
            if self.calls.count(command) > 1 or self.outcome == 'competing':
                data += f'u0 {COLLECTOR} 1 0 0 0 0 SP_daemon -N 100000\n'
            return CommandResult(argv, 0, data, '')
        if 'cmdline' in command:
            if not self.bind:
                return CommandResult(argv, 1, '', 'Permission denied')
            cmdline = (b'\0'.join(part.encode() for part in self.prepared['command'].split()) + b'\0').hex(' ')
            return CommandResult(argv, 0, f'{proc_stat(50)}\n{cmdline}\n{proc_stat(50)}\n', '')
        self.assert_exit_command(command)
        if self.outcome == 'reused':
            return CommandResult(argv, 0, proc_stat(51), '')
        if self.outcome == 'denied':
            return CommandResult(argv, 1, '', 'Permission denied')
        return CommandResult(argv, 1, '', f'cat: /proc/{COLLECTOR}/stat: No such file or directory')

    @staticmethod
    def assert_exit_command(command):
        if command != f'cat /proc/{COLLECTOR}/stat':
            raise AssertionError(command)

    def collect(self, data, *, points=None, sink_failure=False, disconnect=False, natural=False,
                wait_for_identity=True, on_sample=None):
        identity_published = threading.Event()

        def transport(argv, timeout, path, **kwargs):
            self.launches.append(argv)
            if argv[:4] != ('never-launch-hdc','-t','SYNTHETIC','shell'):
                raise AssertionError(argv)
            code = f'import sys,time; sys.stdout.buffer.write({data!r}); sys.stdout.buffer.flush(); '
            code += ('time.sleep(.4); sys.stderr.write("[Fail] device disconnected\\n"); sys.stderr.flush(); '
                     if disconnect else '')
            code += 'time.sleep(.4)' if natural else 'time.sleep(30)'
            if wait_for_identity:
                observe = kwargs['on_chunk']

                def wait_for_probe(stream, data, stamp):
                    if stream == 'stdout' and not identity_published.is_set():
                        # These fixtures verify stop after binding. The live
                        # transport never delays decoding for this diagnostic.
                        observe(stream, b'', stamp)
                        deadline = time.monotonic() + 3
                        while not identity_published.is_set():
                            kwargs['on_poll']()
                            if time.monotonic() >= deadline:
                                raise AssertionError('synthetic identity observation did not settle')
                            identity_published.wait(.001)
                    observe(stream, data, stamp)

                kwargs['on_chunk'] = wait_for_probe
            return spooled_runner((sys.executable,'-c',code), timeout, path, **kwargs)

        def receive(event):
            if event.get('payload', {}).get('stage') == 'recording_collector_identity':
                identity_published.set()
            if event['event']=='sample_batch':
                samples = event['payload']['samples']
                if on_sample is not None:
                    on_sample()
                if len(samples) != 1:
                    raise AssertionError(samples)
                if sink_failure:
                    return {'durable': False}
                if samples[0]['seq']+1 == points:
                    self.stop.set()
            self.events.append(event)
            return {'durable': True}

        return self.adapter.collect_app_recording(self.prepared, receive, self.stop,
            apps_response=self.apps, help_response=self.help, spool_directory=self.path,
            authorized=True, transport=transport)

    @property
    def terminal(self):
        return self.events[-1]['payload']


class AppRecordingTests(unittest.TestCase):
    def test_logical_cpu_observation_is_delivered_once_from_one_confirmed_round(self):
        observed_fields = {field: value for index in range(14) for field, value in (
            (f'cpu{index}Usage', '23.500000'), (f'cpu{index}idleUsage', '76.500000'))}

        def encode(index, fields):
            original = row(index)
            start = original.count(b'\n')
            return original + ''.join(f'order:{offset} {key}={value}\n'
                                       for offset, (key, value) in enumerate(fields.items(), start)).encode()

        invalid = {**observed_fields, 'cpu13idleUsage': '75.000000'}
        with tempfile.TemporaryDirectory() as directory:
            recording = LocalRecording(directory)
            result = recording.collect(encode(0, invalid) + encode(1, observed_fields)
                                       + encode(2, observed_fields) + row(3), points=3)
        self.assertEqual(3, result.sample_count)
        samples = [event['payload']['samples'][0] for event in recording.events
                   if event['event'] == 'sample_batch']
        self.assertNotIn('cpu_count_observation', samples[0])
        observation = samples[1]['cpu_count_observation']
        self.assertEqual((14, 'logical_cpus', 'SP_daemon.per_core_usage_and_idle', 2),
                         tuple(observation[key] for key in ('value', 'unit', 'source', 'source_timestamp_ms')))
        self.assertNotIn('cpu_count_observation', samples[2])

    def test_recording_snapshot_uses_only_live_explicit_device_ps_and_keeps_evidence(self):
        adapter = HarmonyAdapter.bounded('test-hdc')
        response = CommandResult(('test-hdc', '-t', 'DEVICE_A', 'shell', 'ps -ef'), 0,
                                 'u0 123 1 0 0 0 0 org.example.probe\n'
                                 'u0 124 1 0 0 0 0 org.example.probe:child\n',
                                 'original stderr', received_host_monotonic_ns=time.monotonic_ns())
        adapter.client.shell = Mock(return_value=response)
        snapshot = adapter.recording_target_snapshot('DEVICE_A')
        adapter.client.shell.assert_called_once_with('DEVICE_A', 'ps -ef', timeout_s=10)
        self.assertEqual('complete', snapshot['status'])
        self.assertEqual({'processes': asdict(response)}, snapshot['evidence'])
        self.assertEqual([{'package': APP, 'pids': [123], 'foreground': None, 'source': 'ps -ef'}],
                         snapshot['apps'])
        _, _, help_response = synthetic_inputs()
        prepared = adapter.prepare_app_recording(snapshot, 'run', 'DEVICE_A', APP,
                                                  help_response=help_response, connection_generation='offline')
        self.assertEqual(123, prepared['target']['pid'])
        wrong_device = replace(response, argv=('test-hdc', '-t', 'DEVICE_B', 'shell', 'ps -ef'))
        adapter.client.shell.return_value = wrong_device
        rejected = adapter.recording_target_snapshot('DEVICE_A')
        self.assertEqual(('failed', [], asdict(wrong_device)),
                         (rejected['status'], rejected['apps'], rejected['evidence']['processes']))

    def test_recording_snapshot_preserves_failed_or_cancelled_command_evidence(self):
        adapter = HarmonyAdapter.bounded('test-hdc')
        stop = threading.Event()
        response = CommandResult(('test-hdc', '-t', 'DEVICE_A', 'shell', 'ps -ef'), 0, 'partial', '',
                                 timed_out=True)
        adapter.client.shell = Mock(return_value=response)
        stop.set()
        self.assertEqual('cancelled', adapter.recording_target_snapshot('DEVICE_A', stop)['status'])
        adapter.client.shell.assert_not_called()
        stop.clear()
        failed = adapter.recording_target_snapshot('DEVICE_A', stop)
        self.assertEqual(('failed', [], asdict(response)),
                         (failed['status'], failed['apps'], failed['evidence']['processes']))

        def stop_during_query(*args, **kwargs):
            stop.set()
            return response

        adapter.client.shell.side_effect = stop_during_query
        cancelled = adapter.recording_target_snapshot('DEVICE_A', stop)
        self.assertEqual(('cancelled', asdict(response)),
                         (cancelled['status'], cancelled['evidence']['processes']))

    def test_samples_arrive_before_identity_and_late_result_cannot_authorize_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            recording = LocalRecording(directory)
            entered, release, returned = threading.Event(), threading.Event(), threading.Event()
            main = threading.get_ident()
            normal_shell = recording.shell

            def delayed_shell(key, command, *, timeout_s):
                if 'cmdline' not in command:
                    return normal_shell(key, command, timeout_s=timeout_s)
                self.assertNotEqual(main, threading.get_ident())
                entered.set()
                if not release.wait(5):
                    raise AssertionError('test never released identity probe')
                try:
                    return normal_shell(key, command, timeout_s=timeout_s)
                finally:
                    returned.set()

            def verify_sample_before_probe():
                self.assertEqual(main, threading.get_ident())
                self.assertTrue(entered.wait(3))
                self.assertFalse(release.is_set())

            recording.adapter.client.shell.side_effect = delayed_shell
            try:
                result = recording.collect(row(0)+row(1), points=1, wait_for_identity=False,
                                           on_sample=verify_sample_before_probe)
                self.assertEqual(('failed', 'collector_exit_unverified', 1),
                                 (result.status, result.reason, result.sample_count))
                self.assertEqual('unverified', recording.terminal['remote_cleanup'])
                diagnostic = [e for e in recording.events if
                              e.get('payload', {}).get('stage') == 'recording_collector_identity']
                self.assertEqual(1, len(diagnostic))
                self.assertEqual('collector_identity_pending_at_local_stream_end',
                                 diagnostic[0]['payload']['evidence']['reason'])
                self.assertEqual(list(range(len(recording.events))),
                                 [event['event_seq'] for event in recording.events])
            finally:
                release.set()
                self.assertTrue(returned.wait(3))
            self.assertNotIn(f'cat /proc/{COLLECTOR}/stat', recording.calls)
            self.assertEqual('session_end', recording.events[-1]['event'])

    def test_native_startup_ps_receipt_is_single_use_and_recent_at_spawn(self):
        for mode, expected_ps in (('fresh', 1), ('copied', 2), ('expired', 2),
                                  ('callback_expiry', 2), ('spool_expiry', 2), ('replay', 2),
                                  ('cancelled', 1), ('fresh_conflict', 1),
                                  ('expired_pid_changed', 2), ('expired_other_collector', 2),
                                  ('expired_ps_timeout', 2)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                adapter = HarmonyAdapter.bounded('test-hdc')
                stamp = time.monotonic_ns()
                ps = ('test-hdc', '-t', 'DEVICE_A', 'shell', 'ps -ef')
                response = CommandResult(ps, 0, f'u0 123 1 0 0 0 0 {APP}\n', '',
                                         received_host_monotonic_ns=stamp)
                if mode == 'fresh_conflict':
                    response = replace(response, stdout=response.stdout+'u0 789 1 0 0 0 0 [SP_daemon]\n')
                fresh = response
                if mode == 'expired_pid_changed':
                    fresh = replace(response, stdout=f'u0 456 1 0 0 0 0 {APP}\n')
                if mode == 'expired_other_collector':
                    fresh = replace(response, stdout=response.stdout+'u0 789 1 0 0 0 0 SP_daemon\n')
                if mode == 'expired_ps_timeout':
                    fresh = replace(response, timed_out=True)
                adapter.client.shell = Mock(side_effect=[response, fresh, fresh])
                stop = threading.Event()
                snapshot = adapter.recording_target_snapshot('DEVICE_A', stop)
                _, _, help_response = synthetic_inputs()

                if mode == 'copied':
                    snapshot = deepcopy(snapshot)
                prepared = adapter.prepare_app_recording(snapshot, 'run', 'DEVICE_A', APP,
                    help_response=help_response, connection_generation='offline')
                original_popen = subprocess.Popen
                events = []

                def popen(argv, **kwargs):
                    self.assertEqual('test-hdc', argv[0])
                    return original_popen([sys.executable, '-c', 'pass'], **kwargs)

                def open_spool(*args, **kwargs):
                    spool = RawSpool(*args, **kwargs)
                    if mode == 'spool_expiry':
                        clock.monotonic_ns.return_value = stamp+1_001_000_000
                    return spool

                def receive(event):
                    events.append(event)
                    if mode == 'cancelled' and event['payload'].get('source') == 'startup_snapshot':
                        stop.set()
                    if mode == 'callback_expiry' and event['payload'].get('source') == 'startup_snapshot':
                        clock.monotonic_ns.return_value = stamp+1_001_000_000
                    return {'durable': True}

                with (patch('perfcollectharmony.app_recording.time', wraps=time) as clock,
                      patch('perfcollectharmony.raw_spool.RawSpool', side_effect=open_spool),
                      patch('perfcollectharmony.hdc.subprocess.Popen', side_effect=popen) as launch):
                    clock.monotonic_ns.return_value = stamp+(1_001_000_000 if mode.startswith('expired') else 100)
                    for i in range(2 if mode == 'replay' else 1):
                        result = adapter.collect_app_recording(prepared, receive, stop, spool_directory=Path(directory)/f'raw{i}',
                            apps_response=snapshot, help_response=help_response, authorized=True)
                expected_reason = {'cancelled': 'stop_before_start', 'fresh_conflict': 'another_collector_already_present',
                    'expired_pid_changed': 'target_mismatch',
                    'expired_other_collector': 'another_collector_already_present',
                    'expired_ps_timeout': 'collector_preflight_unavailable'}.get(mode, 'source_ended_early')
                self.assertEqual(expected_reason, result.reason)
                self.assertEqual(expected_ps, adapter.client.shell.call_count)
                expected_launches = 2 if mode == 'replay' else int(expected_reason == 'source_ended_early')
                self.assertEqual(expected_launches, launch.call_count)
                sources = [event['payload']['source'] for event in events
                           if event['payload'].get('stage') == 'recording_preflight']
                expected_sources = {'fresh': ['startup_snapshot'], 'copied': ['fresh_ps'],
                    'fresh_conflict': ['startup_snapshot'], 'cancelled': ['startup_snapshot'],
                    'callback_expiry': ['startup_snapshot', 'fresh_ps'], 'replay': ['startup_snapshot', 'fresh_ps']}
                self.assertEqual(expected_sources.get(mode,['fresh_ps']), sources)

    def test_direct_startup_timing_marks_only_observed_boundaries(self):
        valid = (row(0) + row(1).replace(b'100000000;;300000000', b'100000000;;;;300000000')
                 + row(2))
        invalid = valid.replace(b'ProcId=123', b'ProcId=456')
        for mode, stdout, stderr in (
                ('valid', valid, b''), ('invalid', invalid, b''), ('stderr_only', b'', b'warning'),
                ('spawn_failed', b'', b''), ('cancelled', b'', b''), ('preflight_failed', b'', b'')):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                recording = LocalRecording(directory, outcome='competing' if mode == 'preflight_failed' else 'absent')
                original_popen = subprocess.Popen
                observed = {}

                def popen(argv, **kwargs):
                    self.assertEqual('never-launch-hdc', argv[0])
                    observed['popen_enter'] = time.monotonic_ns()
                    if mode == 'spawn_failed':
                        raise OSError('synthetic spawn failure')
                    code = f'import sys; sys.stdout.buffer.write({stdout!r}); sys.stderr.buffer.write({stderr!r})'
                    process = original_popen([sys.executable, '-c', code], **kwargs)
                    observed['popen_exit'] = time.monotonic_ns()
                    return process

                def receive(event):
                    recording.events.append(event)
                    if event['event'] == 'session_info' and mode == 'cancelled':
                        recording.stop.set()
                    if event['payload'].get('stage') == 'recording_preflight':
                        observed['preflight_event'] = time.monotonic_ns()
                    if event['event'] == 'sample_batch' and 'sample_event' not in observed:
                        observed['sample_event'] = time.monotonic_ns()
                        observed['sample_chunk'] = event['payload']['host_received_monotonic_ns']
                    return {'durable': True}

                with patch('perfcollectharmony.hdc.subprocess.Popen', side_effect=popen):
                    result = recording.adapter.collect_app_recording(
                        recording.prepared, receive, recording.stop, spool_directory=recording.path,
                        apps_response=recording.apps, help_response=recording.help, authorized=True)

                samples = [sample for event in recording.events if event['event'] == 'sample_batch'
                           for sample in event['payload']['samples']]
                for event in recording.events:
                    self.assertNotIn('frame_intervals_ns', event['payload'])
                if mode == 'valid':
                    first, malformed = samples
                    self.assertEqual([100000000, 300000000], first['frame_intervals_ns'])
                    metric = first['metrics']['frame_intervals_ns']
                    self.assertEqual(('ns', 'unknown', 'unverified'),
                                     (metric['unit'], metric['scope'], metric['scope_status']))
                    self.assertNotIn('frame_intervals_ns', malformed)
                    self.assertEqual([100000000, 300000000], malformed['native']['frame_intervals_ns'])
                else:
                    self.assertEqual([], samples)

                timing = recording.terminal['startup_timing'].copy()
                self.assertEqual('combined_hdc_device_and_host_pipe_read', timing.pop('popen_return_to_stdout_scope'))
                preflight, call, returned, first_stdout, first_sample = (
                    timing[name + '_host_monotonic_ns'] for name in (
                        'preflight_completed', 'popen_call', 'popen_return', 'first_stdout_read',
                        'first_sample_validated'))
                if mode in ('cancelled', 'preflight_failed'):
                    self.assertEqual('stop_before_start' if mode == 'cancelled' else 'another_collector_already_present',
                                     result.reason)
                    self.assertEqual((None,) * 5, (preflight, call, returned, first_stdout, first_sample))
                    self.assertNotIn('popen_enter', observed)
                    continue

                self.assertLessEqual(preflight, observed['preflight_event'])
                self.assertLessEqual(observed['preflight_event'], call)
                self.assertLessEqual(call, observed['popen_enter'])
                if mode == 'spawn_failed':
                    self.assertEqual('local_transport_or_spool_error', result.reason)
                    self.assertEqual((None,) * 3, (returned, first_stdout, first_sample))
                    continue
                self.assertLessEqual(observed['popen_exit'], returned)
                if mode == 'stderr_only':
                    self.assertIsNone(first_stdout)
                else:
                    self.assertLessEqual(returned, first_stdout)
                if mode == 'valid':
                    self.assertLessEqual(first_stdout, observed['sample_chunk'])
                    self.assertLessEqual(observed['sample_chunk'], first_sample)
                    self.assertLessEqual(first_sample, observed['sample_event'])
                else:
                    self.assertIsNone(first_sample)
                    self.assertNotIn('sample_event', observed)

    def test_single_stream_past_60_stop_drains_tail_and_verifies_exit(self):
        data = b''.join(row(i) for i in range(66)) + b'invalid tail\norder:0 timestamp=67'
        with tempfile.TemporaryDirectory() as directory:
            recording = LocalRecording(directory)
            limits = recording.adapter.app_recording_limits()
            self.assertEqual({'max_duration_s':7200,'max_samples':10800,'max_raw_bytes':128*1024**2,
                              'idle_timeout_s':10,'max_segments':32768,'max_index_bytes':8*1024**2}, limits)
            self.assertEqual(limits, recording.prepared['limits'])
            result = recording.collect(data, points=65)
            self.assertEqual(('cancelled','user_stop',65,65),
                             (result.status,result.reason,result.sample_count,result.batch_count))
            self.assertEqual(1,len(recording.launches))
            self.assertEqual('SP_daemon -N 100000 -PID 123 -c -r -f -t -net -g',recording.launches[0][-1])
            self.assertEqual(['ps -ef','ps -ef'],recording.calls[:2])
            self.assertEqual(4,len(recording.calls))
            timeouts = [call.kwargs['timeout_s'] for call in recording.adapter.client.shell.call_args_list]
            self.assertEqual((10,3),(timeouts[0],timeouts[3]))
            self.assertTrue(all(0 < limit <= 5 for limit in timeouts[1:3]))
            self.assertEqual(50,recording.terminal['collector']['start_ticks'])
            self.assertEqual('owned_exit_observed',recording.terminal['remote_cleanup'])
            self.assertTrue(recording.terminal['transport']['local_process_reaped'])
            manifest = json.loads((recording.path/'manifest.json').read_text(encoding='utf-8'))
            self.assertEqual(limits['max_raw_bytes'], manifest['quota_bytes'])
            self.assertEqual(limits['max_segments'], manifest['quota_segments'])
            self.assertEqual(limits['max_index_bytes'], manifest['quota_index_bytes'])
            self.assertEqual(limits, recording.events[0]['payload']['limits'])
            self.assertFalse(recording.terminal['raw_complete'])
            self.assertTrue(recording.terminal['truncated_tail'])
            self.assertEqual(data,(recording.path/'raw.bin').read_bytes())
            verify_owned_spool_archive(recording.path,recording.terminal['spool_archive'],'recording-test')
            points = [e['payload']['samples'][0] for e in recording.events if e['event']=='sample_batch']
            self.assertEqual(list(range(65)),[p['seq'] for p in points])
            self.assertEqual(32,points[0]['metrics']['therm_battery_c']['value'])
            self.assertEqual(1,points[0]['metrics']['jank.sp_frame_intervals_big']['value'])
            self.assertNotIn('frame_intervals_ns', points[0])
            self.assertEqual([100000000, 300000000], points[0]['metrics']['frame_intervals_ns']['value'])

    def test_pid_reuse_and_unavailable_identity_are_distinct(self):
        for outcome,bind,status,reason in (
                ('reused',True,'cancelled','collector_pid_reused'),
                ('denied',True,'failed','collector_exit_query_failed'),
                ('absent',False,'failed','collector_identity_unbound')):
            with self.subTest(outcome=outcome,bind=bind), tempfile.TemporaryDirectory() as directory:
                recording = LocalRecording(directory,outcome=outcome,bind=bind)
                result = recording.collect(row(0)+row(1),points=1)
                self.assertEqual((status,1),(result.status,result.sample_count))
                self.assertEqual(reason,recording.terminal['collector_exit']['reason'])
                self.assertEqual('owned_exit_observed' if outcome=='reused' else 'unverified',
                                 recording.terminal['remote_cleanup'])

    def test_shell_prefixed_missing_stat_must_match_the_owned_path_and_exact_error(self):
        path = f'/proc/{COLLECTOR}/stat'
        missing = 'No such file or directory'
        cases = (
            (f'/bin/sh: cat: {path}: {missing}', True),
            (f'sh: cat: {path}: {missing}', True),
            (f'cat: {path}: {missing}', True),
            (f'/bin/sh: cat: {path}: Permission denied', False),
            (f'/bin/sh: cat: /proc/{COLLECTOR+1}/stat: {missing}', False),
            (f'/bin/sh: cat: {path}: {missing} (extra text)', False),
            (f'/bin/sh: ls: {path}: {missing}', False),
            (f'/bin/sh: cat: {path}: {missing}\nPermission denied', False),
        )
        for message, absent in cases:
            with self.subTest(message=message):
                client = Mock()
                client.shell.return_value = CommandResult(('synthetic',), 0, message+'\r\n', '')
                status, evidence = _observe_exit(client, 'SYNTHETIC', {'pid': COLLECTOR, 'start_ticks': 50})
                self.assertEqual('owned_exit_observed' if absent else 'unverified', status)
                self.assertEqual(absent, evidence['reason'] == 'collector_stat_absent')

    def test_binding_uses_remaining_budget_and_discards_late_results(self):
        ps = f'u0 {COLLECTOR} 1 0 0 0 0 SP_daemon'
        cmd = 'SP_daemon -N 100000 -PID 123 -c -r'
        cmdline = (cmd.replace(' ', '\0')+'\0').encode().hex(' ')
        stat = proc_stat(50)
        for finished, expected in ((4, 50), (7, None)):
            with self.subTest(finished=finished):
                client = Mock()
                client.shell.side_effect = [
                    CommandResult(('synthetic',), 0, ps, ''),
                    CommandResult(('synthetic',), 0, f'{stat}\n{cmdline}\n{stat}\n', ''),
                ]
                with patch('perfcollectharmony.app_recording.time') as clock:
                    clock.monotonic.side_effect = [0, 3, 3, finished]
                    owner, _ = _observe_collector(client, 'SYNTHETIC', cmd, deadline=7)
                self.assertEqual(expected, owner['start_ticks'] if owner else None)
                self.assertEqual([5,4], [call.kwargs['timeout_s'] for call in client.shell.call_args_list])

    def test_identity_probe_does_not_query_proc_after_local_stream_ends(self):
        client = Mock()
        client.shell.return_value = CommandResult(('synthetic',), 0,
            f'u0 {COLLECTOR} 1 0 0 0 0 SP_daemon', '')
        local_running = Mock(side_effect=[True, False])
        owner, evidence = _observe_collector(client, 'SYNTHETIC', 'SP_daemon',
            deadline=time.monotonic()+5, local_running=local_running)
        self.assertIsNone(owner)
        self.assertEqual('local_stream_ended_during_identity_probe', evidence['proc']['reason'])
        self.assertEqual(1, client.shell.call_count)

    def test_same_pid_and_ticks_remain_unverified(self):
        result = CommandResult(('synthetic',),0,proc_stat(50),'')
        client = Mock()
        client.shell.return_value = result
        with patch('perfcollectharmony.app_recording.time') as clock:
            clock.monotonic.side_effect = [0, 0, .01, .01, .1]
            status,evidence = _observe_exit(client,'SYNTHETIC',{'pid':COLLECTOR,'start_ticks':50},timeout=.1)
        clock.sleep.assert_called_once()
        self.assertEqual(('unverified','collector_still_present'),(status,evidence['reason']))
        self.assertEqual(1,client.shell.call_count)
        self.assertLessEqual(client.shell.call_args.kwargs['timeout_s'],.1)

    def test_stop_before_start_and_competing_collector_do_not_launch(self):
        for pre_stopped,reason in ((True,'stop_before_start'),(False,'another_collector_already_present')):
            with self.subTest(pre_stopped=pre_stopped), tempfile.TemporaryDirectory() as directory:
                recording = LocalRecording(directory,outcome='competing')
                if pre_stopped:
                    recording.stop.set()
                result = recording.collect(b'')
                self.assertEqual((reason,0),(result.reason,result.sample_count))
                self.assertEqual([],recording.launches)
                self.assertFalse(recording.path.exists())
                if pre_stopped:
                    self.assertEqual([],recording.calls)

    def test_source_disconnect_and_early_exit_keep_acknowledged_prefix(self):
        for disconnect,reason in ((True,'device_disconnected'),(False,'source_ended_early')):
            with self.subTest(disconnect=disconnect), tempfile.TemporaryDirectory() as directory:
                recording = LocalRecording(directory)
                result = recording.collect(row(0)+row(1),disconnect=disconnect,natural=not disconnect)
                self.assertEqual(('failed',reason,1),(result.status,result.reason,result.sample_count))
                verify_owned_spool_archive(recording.path,recording.terminal['spool_archive'],'recording-test')

    def test_negative_ack_stops_without_fabricating_terminal(self):
        with tempfile.TemporaryDirectory() as directory:
            recording = LocalRecording(directory)
            with self.assertRaisesRegex(RecordingSinkError,'sink_failure') as ctx:
                recording.collect(row(0)+row(1),sink_failure=True)
            self.assertEqual(0,ctx.exception.sample_count)
            self.assertEqual('owned_exit_observed',ctx.exception.remote_cleanup)
            self.assertNotIn('session_end',{e['event'] for e in recording.events})
            self.assertTrue((recording.path/'manifest.json').is_file())

    def test_sample_limit_is_a_safety_completion(self):
        with tempfile.TemporaryDirectory() as directory:
            recording = LocalRecording(directory,limits=RecordingLimits(8,1,65536,5))
            result = recording.collect(row(0)+row(1)+row(2))
            self.assertEqual(('complete','max_samples',1),(result.status,result.reason,result.sample_count))
            self.assertFalse(recording.stop.is_set())
            self.assertEqual('owned_exit_observed',recording.terminal['remote_cleanup'])

    def test_raw_quota_stops_locally_and_reports_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            recording = LocalRecording(directory,limits=RecordingLimits(8,3600,65536,5))
            # Create large output inside the child instead of putting it in a Windows argv.
            original = spooled_runner
            def transport(argv, timeout, path, **kwargs):
                code = (f'import sys,time; sys.stdout.buffer.write({(row(0)+row(1))!r}+b"\\n"*70000); '
                        'sys.stdout.buffer.flush(); time.sleep(30)')
                return original((sys.executable,'-c',code),timeout,path,**kwargs)
            def sink(event):
                recording.events.append(event)
                return {'durable':True}
            result = recording.adapter.collect_app_recording(recording.prepared,sink,recording.stop,
                apps_response=recording.apps,help_response=recording.help,authorized=True,
                spool_directory=recording.path,transport=transport)
            self.assertEqual(('failed','raw_quota_exceeded',1),(result.status,result.reason,result.sample_count))
            self.assertLessEqual((recording.path/'raw.bin').stat().st_size,65536)
            self.assertFalse(recording.terminal['raw_complete'])
            self.assertEqual('max_raw_bytes', recording.terminal['transport']['exceeded_quota'])

    def test_formal_segment_quota_reaps_and_archives_indexed_prefix(self):
        from perfcollectharmony.hdc import _available_pipe_bytes

        def small_chunks(pipe):
            return min(_available_pipe_bytes(pipe), 48)

        with tempfile.TemporaryDirectory() as directory:
            recording = LocalRecording(directory, limits=RecordingLimits(8, 10, 65536, 5, max_segments=2))
            with patch('perfcollectharmony.hdc._available_pipe_bytes', side_effect=small_chunks):
                result = recording.collect(row(0) + row(1), wait_for_identity=False)
            self.assertEqual(('failed', 'raw_quota_exceeded'), (result.status, result.reason))
            transport = recording.terminal['transport']
            self.assertTrue(transport['local_process_reaped'])
            self.assertEqual((2, 'max_segments'), (transport['segment_count'], transport['exceeded_quota']))
            self.assertGreater(transport['unpersisted_observed_bytes'], 0)
            verify_owned_spool_archive(recording.path, recording.terminal['spool_archive'], 'recording-test')



if __name__ == '__main__':
    unittest.main()
