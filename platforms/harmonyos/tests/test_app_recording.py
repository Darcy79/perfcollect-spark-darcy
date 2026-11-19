"""Direct App recording tests with synthetic local streams and shell receipts."""
from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.app_recording import RecordingSinkError, _observe_collector, _observe_exit
from perfcollectharmony.hdc import CommandResult, spooled_runner
from perfcollectharmony.raw_spool import verify_owned_spool_archive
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

    def collect(self, data, *, points=None, sink_failure=False, disconnect=False, natural=False):
        def transport(argv, timeout, path, **kwargs):
            self.launches.append(argv)
            if argv[:4] != ('never-launch-hdc','-t','SYNTHETIC','shell'):
                raise AssertionError(argv)
            code = f'import sys,time; sys.stdout.buffer.write({data!r}); sys.stdout.buffer.flush(); '
            code += ('time.sleep(.4); sys.stderr.write("[Fail] device disconnected\\n"); sys.stderr.flush(); '
                     if disconnect else '')
            code += 'time.sleep(.4)' if natural else 'time.sleep(30)'
            return spooled_runner((sys.executable,'-c',code), timeout, path, **kwargs)

        def receive(event):
            if event['event']=='sample_batch':
                samples = event['payload']['samples']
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
    def test_single_stream_past_60_stop_drains_tail_and_verifies_exit(self):
        data = b''.join(row(i) for i in range(66)) + b'invalid tail\norder:0 timestamp=67'
        with tempfile.TemporaryDirectory() as directory:
            recording = LocalRecording(directory)
            self.assertEqual({'max_duration_s':3600,'max_samples':3600,'max_raw_bytes':64*1024**2,
                              'idle_timeout_s':10},recording.prepared['limits'])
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
            self.assertFalse(recording.terminal['raw_complete'])
            self.assertTrue(recording.terminal['truncated_tail'])
            self.assertEqual(data,(recording.path/'raw.bin').read_bytes())
            verify_owned_spool_archive(recording.path,recording.terminal['spool_archive'],'recording-test')
            points = [e['payload']['samples'][0] for e in recording.events if e['event']=='sample_batch']
            self.assertEqual(list(range(65)),[p['seq'] for p in points])
            self.assertEqual(32,points[0]['metrics']['therm_battery_c']['value'])
            self.assertEqual(1,points[0]['metrics']['jank.sp_frame_intervals_big']['value'])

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


if __name__ == '__main__':
    unittest.main()
