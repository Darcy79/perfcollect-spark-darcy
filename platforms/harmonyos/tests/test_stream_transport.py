from private_recordings import local_recording, fixture_pid
from runner_clock import RunnerClock
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony import hdc
from perfcollectharmony.hdc import bounded_runner
from perfcollectharmony.testing_stream import TestingPreviewSession
from perfcollectharmony.incremental import IncrementalRounds
from perfcollectharmony.target_response import inspect_first_target

def fixture_path():
    return local_recording('real_testing_first2_20261021.json')


class StreamTransportTests(unittest.TestCase):
    def test_native_sp_round_identity_gate_also_rejects_before_process_end(self):
        fixture = local_recording('real_wechat_wrong_target_20261021.json')
        decoder = IncrementalRounds(); stop = threading.Event(); gates = []; raw = []
        def observe(stream, data, stamp):
            self.assertEqual('stdout', stream); raw.append(data)
            for item in decoder.feed(data):
                gate = inspect_first_target([item['fields']], 'com.tencent.wechat'); gates.append(gate)
                if gate['status'] != 'matched' or gate['reported_pid'] != fixture_pid('host'):
                    stop.set(); break
        code = "import os,json,time,sys; b=json.load(open(sys.argv[1],encoding='utf-8'))['stdout'].encode(); os.write(1,b); time.sleep(30)"
        result = bounded_runner((sys.executable, '-c', code, str(fixture)), 3, on_chunk=observe, stop_event=stop)
        self.assertEqual('mismatch', gates[0]['status']); self.assertEqual(fixture_pid('other'), gates[0]['reported_pid'])
        self.assertEqual('stop_requested', result.output_omission_reason)
        self.assertFalse(result.output_complete); self.assertTrue(result.local_process_reaped)
        self.assertEqual(result.stdout.encode(), b''.join(raw))

    def test_stream_is_observed_before_exit_and_wrong_pid_stops_local_child(self):
        stop = threading.Event(); raw = []; frames = []
        session = TestingPreviewSession(fixture_pid('host'), raw_sink=raw.append, on_frame=frames.append, start_ns=time.monotonic_ns())
        def observe(stream, data, stamp):
            self.assertEqual('stdout', stream)
            if session.step(data, now_ns=stamp)['status'] == 'failed': stop.set()
        code = "import os,json,time,sys; b=json.load(open(sys.argv[1],encoding='utf-8'))['text'].encode(); os.write(1,b); time.sleep(30)"
        result = bounded_runner((sys.executable, '-c', code, str(fixture_path())), 3, on_chunk=observe, stop_event=stop)
        self.assertEqual('target_mismatch', session.outcome['reason'])
        self.assertEqual([], frames); self.assertEqual(0, session.outcome['production_sample_count'])
        self.assertEqual('stop_requested', result.output_omission_reason)
        self.assertTrue(result.local_process_reaped); self.assertFalse(result.output_complete)
        self.assertEqual(result.stdout.encode(), b''.join(raw))

    def test_idle_timeout_retains_received_bytes_and_reaps_local_child(self):
        clock = RunnerClock()
        idle_timeout_s = 5
        seen = bytearray()

        def on_chunk(stream, data, _stamp):
            if stream == 'stdout':
                seen.extend(data)
                if seen == b'prefix':
                    clock.advance(idle_timeout_s + 0.1)

        with patch.object(hdc, 'time', clock):
            result = bounded_runner((sys.executable, '-c',
                "import os,time; os.write(1,b'prefix'); time.sleep(30)"),
                15, on_chunk=on_chunk, idle_timeout_s=idle_timeout_s)
        self.assertEqual(b'prefix', bytes(seen), result)
        self.assertEqual('prefix', result.stdout)
        self.assertTrue(result.timed_out)
        self.assertEqual('idle_timeout', result.output_omission_reason)
        self.assertTrue(result.local_process_reaped)
        self.assertFalse(result.output_complete)

    def test_observer_failure_reaps_and_closes_both_pipes(self):
        processes = []; original = subprocess.Popen
        def spawn(*args, **kwargs):
            process = original(*args, **kwargs); processes.append(process); return process
        def reject(*args): raise OSError('synthetic raw sink failure')
        with patch('perfcollectharmony.hdc.subprocess.Popen', side_effect=spawn):
            with self.assertRaisesRegex(OSError, 'raw sink'):
                bounded_runner((sys.executable, '-c', "import os,time; os.write(1,b'x'); time.sleep(30)"), 3, on_chunk=reject)
        self.assertIsNotNone(processes[0].poll())
        self.assertTrue(processes[0].stdout.closed and processes[0].stderr.closed)

    def test_pre_stop_never_launches_and_budget_caps_observed_prefix(self):
        stop = threading.Event(); stop.set()
        with patch('perfcollectharmony.hdc.subprocess.Popen') as spawn:
            result = bounded_runner(('not-a-tool',), 1, stop_event=stop)
            spawn.assert_not_called(); self.assertFalse(result.output_complete)
            self.assertEqual('stop_requested_before_launch', result.output_omission_reason)
        seen = []
        result = bounded_runner((sys.executable, '-c', "import os; os.write(1,b'x'*1000)"),
            3, 16, on_chunk=lambda stream, data, stamp: seen.append(data))
        self.assertEqual(16, len(b''.join(seen))); self.assertTrue(result.output_limited)
        self.assertFalse(result.output_complete); self.assertTrue(result.local_process_reaped)
