"""Exercise the public iOS parent against a synthetic IPC child."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from contextlib import nullcontext

from perfcollect.adapters.ios.ios_backend import IOSWorkerDeadline, run_worker
from perfcollect.adapters.ios.ios_continuous_backend import request_for
from perfcollect.adapters.ios.ios_public_sidecars import SidecarTail


CHILD = r'''
import json
import os
from pathlib import Path
import sys
import time

request = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
scenario = sys.argv[2]
policy = request['continuous_request']['continuous']
assert policy['duration_s'] is None
assert policy['stop_policy'] == 'manual'
def send(message):
    print(json.dumps(message), flush=True)
def control():
    return json.loads(sys.stdin.readline())

if scenario == 'startup':
    assert control() == {'stop': True}
else:
    send({'owned_target': {'pid': 1}})
    assert control() == {'target_ack': True}
    # Sysmon may publish while the optional sources are still starting.
    send({'point': {'index': 0, 'pid': os.getpid()}, 'seq': 0})
    assert control() == {'ack': 0}
    send({'ready': {'format': 'ios-continuous-ready-v1', 'run_id': policy['run_id'],
                    'required_sources': ['sysmon']}})
    assert control() == {'ready_ack': True}
    if scenario in ('running', 'hung_stop'):
        # Cross the startup deadline after readiness, without assuming Python
        # can boot and complete the IPC handshake within one second on Windows.
        time.sleep(policy['startup_timeout_s'] + .2)
        send({'point': {'index': 1}, 'seq': 1})
        seen = [control(), control()]
        assert {'ack': 1} in seen and {'stop': True} in seen, seen
        if scenario == 'hung_stop':
            time.sleep(60)
    else:
        assert control() == {'stop': True}

result = {'status': 'returned', 'cleanup': [], 'result': {'continuous': {
    'status': 'stopped', 'stop_reason': 'user_requested'}}}
Path(request['result_file']).write_text(json.dumps(result), encoding='utf-8')
send({'finished': True})
'''


class ManualParentTests(unittest.TestCase):
    def run_case(self, scenario, *, lagging_journal=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'child.py'
            script.write_text(CHILD, encoding='utf-8')
            stop = threading.Event()
            points = []
            processes = []
            reading = threading.Event()
            release = threading.Event()
            temperatures = []

            class Reader:
                Cursor = int

                def read_committed_points(self, directory, cursor, through=None):
                    reading.set()
                    if not release.wait(12):
                        raise TimeoutError('Primary stream failed to release test journal')
                    return (1, [{'point_seq': 0}]) if cursor == 0 else (1, [])

                def verify_seal(self, directory):
                    return {}, 1
            policy = request_for('offline-manual', coreprofile=True)
            policy['continuous'].update(startup_timeout_s=1 if scenario == 'startup' else 5, progress_timeout_s=3,
                stop_grace_s=1, derive_grace_s=1, finalize_grace_s=1, parent_reap_grace_s=1)

            def point(value):
                points.append(value['index'])
                if value['index'] == 0:
                    self.assertEqual(value['pid'], processes[0].pid)
                if value['index'] == 1:
                    if lagging_journal:
                        self.assertTrue(reading.is_set())
                        self.assertFalse(temperatures)
                        release.set()
                    stop.set()
                return True

            popen = subprocess.Popen

            def spawn(argv, **kwargs):
                process = popen([argv[0], '-B', str(script), argv[-1], scenario], **kwargs)
                processes.append(process)
                return process

            def temperature(point):
                temperatures.append(point['point_seq'])
                return True

            tails = patch('perfcollect.adapters.ios.ios_backend.public_tails', return_value=[
                SidecarTail('temperature', Reader(), root, temperature)
            ]) if lagging_journal else nullcontext()
            with tails, patch('perfcollect.adapters.ios.ios_backend.verify_sources'), patch('perfcollect.adapters.ios.ios_backend.subprocess.Popen', side_effect=spawn):
                try:
                    result = run_worker(root, 'offline', 'com.synthetic.app', root / 'capture', stop,
                        continuous_request=policy, on_point=point, on_selected=lambda _: True,
                        on_temperature=temperature if lagging_journal else None)
                except Exception as exc:
                    diagnostics = root / 'capture' / 'stderr.log'
                    if diagnostics.is_file():
                        exc.add_note('Synthetic worker stderr:\n' +
                                     diagnostics.read_text(encoding='utf-8', errors='replace')[-8192:])
                    raise
                finally:
                    self.assertIsNotNone(processes[0].poll())
            if lagging_journal:
                self.assertEqual(temperatures, [0])
            return result, points

    def test_ready_and_early_points_preserve_live_progress_until_user_stop(self):
        receipt, points = self.run_case('running', lagging_journal=True)
        self.assertEqual(points, [0, 1])
        self.assertIsNone(receipt['public_owner_error'])
        self.assertEqual(receipt['result']['continuous']['stop_reason'], 'user_requested')

    def test_startup_timeout_uses_cooperative_stop_without_reporting_user_stop(self):
        receipt, points = self.run_case('startup')
        self.assertEqual(points, [])
        self.assertIn('启动超时', receipt['public_owner_error'])
        self.assertEqual(receipt['public_owner_stop_reason'], 'startup_timeout')

    def test_unresponsive_worker_is_reaped_after_stop_grace(self):
        with self.assertRaises(IOSWorkerDeadline) as failure:
            self.run_case('hung_stop')
        self.assertEqual(failure.exception.stop_reason, 'worker_stop_timeout')

    def test_ready_worker_without_progress_gets_bounded_cooperative_stop(self):
        receipt, points = self.run_case('idle')
        self.assertEqual(points, [0])
        self.assertIn('未继续确认新样本', receipt['public_owner_error'])
        self.assertEqual(receipt['public_owner_stop_reason'], 'worker_progress_timeout')
