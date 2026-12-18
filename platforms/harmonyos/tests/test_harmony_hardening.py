from dataclasses import replace
import json
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'tools'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony import hdc
from perfcollectharmony.core import CaptureHooks, CaptureRequest
from perfcollectharmony.failures import classify_failure
from perfcollectharmony.hdc import CommandResult, HdcClient, bounded_runner
from perfcollectharmony.provenance import command_evidence
from build_contract_fixtures import fixture_files
from runner_clock import RunnerClock
from test_session import chunk, ok_result, FakeClient


class HarmonyHardeningTests(unittest.TestCase):
    def request(self):
        return CaptureRequest('h2-test', 'PHONE', 'com.example.app', duration_s=0,
                              chunk_rounds=2, max_batches=1)

    def test_bounded_transport_preserves_complete_two_streams(self):
        source = "import os; os.write(1, ' \\n原文\\n '.encode()); os.write(2,b' err\\n')"
        result = bounded_runner((sys.executable, '-c', source), 5, 2048)
        self.assertTrue(result.ok)
        self.assertEqual((' \n原文\n ', ' err\n'), (result.stdout, result.stderr))
        self.assertTrue(result.output_complete); self.assertTrue(result.local_process_reaped)

    def test_budget_terminates_flood_without_accepting_partial_batch(self):
        result = bounded_runner((sys.executable, '-c',
            "import os;\nwhile True: os.write(1,b'x'*65536); os.write(2,b'y'*65536)"), 5, 8192)
        self.assertTrue(result.output_limited); self.assertFalse(result.ok)
        self.assertLessEqual(len(result.stdout.encode()) + len(result.stderr.encode()), 8192)
        self.assertGreater(result.observed_output_bytes, 8192)
        self.assertFalse(result.output_complete); self.assertTrue(result.local_process_reaped)
        events = []
        adapter = HarmonyAdapter(FakeClient([result]))
        self.assertEqual('failed', adapter.collect(self.request(), events.append).status)
        self.assertFalse(any(e['event'] == 'sample_batch' for e in events))
        self.assertEqual('output_budget_exceeded', events[-1]['payload']['failure']['code'])

    def test_timeout_keeps_prefix_and_reaps_only_local_process(self):
        clock = RunnerClock()
        prefix = bytearray()
        prefix_received = None
        timeout_s = 5

        def on_chunk(stream, data, _stamp):
            nonlocal prefix_received
            if stream == 'stdout':
                prefix.extend(data)
                if prefix == b'partial':
                    prefix_received = time.monotonic()
                    clock.advance(timeout_s + 1)

        started = time.monotonic()
        with patch.object(hdc, 'time', clock):
            result = bounded_runner((sys.executable, '-c',
                "import os,time; os.write(1,b'partial'); time.sleep(20)"), timeout_s, 1024, on_chunk=on_chunk)
        finished = time.monotonic()
        detail = f'elapsed={finished - started:.3f}s, observed_prefix={bytes(prefix)!r}, result={result!r}'
        self.assertIsNotNone(prefix_received, detail)
        self.assertTrue(result.timed_out, detail)
        self.assertFalse(result.ok, detail)
        self.assertEqual('partial', result.stdout, detail)
        self.assertTrue(result.local_process_reaped, detail)
        self.assertLess(finished - prefix_received, 4, detail)
        self.assertLess(finished - started, 8, detail)

    def test_classification_matrix_is_explicit_and_not_accuracy_certification(self):
        cases = [({'exception': FileNotFoundError('hdc')}, 'tool_missing'),
                 ({'exception': OSError('cannot launch')}, 'tool_unavailable'),
                 ({'state': 'unauthorized'}, 'device_unauthorized'),
                 ({'state': 'offline'}, 'device_unavailable'),
                 ({'reason': 'No such process'}, 'target_disappeared'),
                 ({'reason': 'Permission denied'}, 'permission_denied'),
                 ({'result': CommandResult(('hdc',), -1, '', '', timed_out=True)}, 'timeout')]
        for args, code in cases:
            failure = classify_failure(**args)
            self.assertEqual(code, failure['code']); self.assertEqual('unverified', failure['semantic_status'])
        self.assertFalse(CommandResult(('hdc',), 0, 'Permission denied', '').ok)

    def test_programmatic_discovery_preflight_apps_never_switch_target(self):
        def runner(argv, timeout):
            if argv[-3:] == ('list', 'targets', '-v'):
                return CommandResult(tuple(argv), 0, 'PHONE USB Connected\nLOCK USB Unauthorized', '')
            text = ('u0 123 1 0 0 0 0 com.example.app' if argv[-1] == 'ps -ef' else '')
            return CommandResult(tuple(argv), 0, text, '')
        adapter = HarmonyAdapter(HdcClient('not-executed', runner=runner))
        self.assertEqual('complete', adapter.discover()['status'])
        self.assertEqual('device_unauthorized', adapter.preflight('LOCK')['failure']['code'])
        self.assertEqual('failed', adapter.preflight('MISSING')['status'])
        self.assertEqual('com.example.app', adapter.apps('PHONE')['apps'][0]['package'])
        stop = threading.Event(); stop.set()
        self.assertEqual('cancelled', adapter.apps('PHONE', stop)['status'])
        self.assertEqual('stop_waiting', adapter.stop_status(stop, command_inflight=True)['code'])

    def test_bounded_factory_and_describe_are_pure_and_limits_are_honest(self):
        adapter = HarmonyAdapter.bounded('not-executed', output_budget_bytes=10000)
        desc = adapter.describe(); json.dumps(desc, allow_nan=False)
        self.assertTrue(desc['transport_limits']['bounded_transport_enabled'])
        self.assertEqual(10000, desc['transport_limits']['output_budget_bytes'])
        self.assertIsNone(desc['refresh']['source_period_ms'])
        self.assertIsNone(desc['stop']['normal_upper_bound_seconds'])
        self.assertFalse(HarmonyAdapter(object()).describe()['transport_limits']['bounded_transport_enabled'])

    def test_failure_and_repeat_call_dont_retain_old_error_or_identity(self):
        client = FakeClient([replace(ok_result(''), timed_out=True), ok_result(chunk(1000, 2))])
        adapter = HarmonyAdapter(client); first = []; second = []
        adapter.collect(self.request(), first.append)
        adapter.collect(replace(self.request(), session_id='h2-second'), second.append)
        self.assertEqual('timeout', first[-1]['payload']['failure']['code'])
        self.assertEqual('complete', second[-1]['payload']['status'])
        self.assertNotIn('failure', second[-1]['payload'])
        self.assertEqual(0, second[0]['event_seq'])

    def test_event_budget_failure_runs_finally_and_does_not_emit_success(self):
        closed = []; events = []
        hooks = CaptureHooks(read_device=lambda *args: {'oversized': 'x' * (8 * 1024 * 1024)},
                             cleanup=lambda: closed.append(True))
        adapter = HarmonyAdapter(FakeClient([ok_result(chunk(1000, 2))]), hooks=hooks)
        with self.assertRaisesRegex(ValueError, 'byte budget'):
            adapter.collect(self.request(), events.append)
        self.assertEqual([True], closed)
        self.assertFalse(any(e['event'] == 'session_end' for e in events))

    def test_exact_retransmission_is_identical_and_new_sequence_duplicate_is_rejected(self):
        files = fixture_files(); manifest = json.loads(files['manifest.json'])
        case = manifest['cases']['exact_event_retransmission']
        events = [json.loads(line) for line in files[case['path']].splitlines()]
        self.assertEqual(events[-3], events[-2])
        self.assertIn('reject', manifest['cases']['same_batch_replay']['expected_receiver_outcome'])
        conflict = manifest['cases']['same_event_seq_different_contents']
        changed = [json.loads(line) for line in files[conflict['path']].splitlines()]
        self.assertEqual(changed[-3]['event_seq'], changed[-2]['event_seq'])
        self.assertNotEqual(changed[-3], changed[-2])

    def test_launch_missing_tool_is_classified_in_failed_terminal(self):
        def missing(*args):
            raise FileNotFoundError('missing hdc')
        hooks = CaptureHooks(read_chunk=missing)
        events = []
        result = HarmonyAdapter(FakeClient([]), hooks=hooks).collect(self.request(), events.append)
        self.assertEqual('failed', result.status)
        self.assertEqual('tool_missing', events[-1]['payload']['failure']['code'])

    def test_preparation_failure_runs_cleanup_and_has_no_success_batch(self):
        closed = []; events = []
        def missing(*args):
            raise FileNotFoundError('hdc')
        hooks = CaptureHooks(read_device=missing, cleanup=lambda: closed.append(True))
        result = HarmonyAdapter(object(), hooks=hooks).collect(self.request(), events.append)
        self.assertEqual(('failed', 0), (result.status, result.sample_count))
        self.assertEqual([True], closed)
        self.assertEqual('tool_missing', events[-1]['payload']['failure']['code'])

    def test_evidence_does_not_claim_prefix_hash_is_full_original_output(self):
        import hashlib
        result = bounded_runner((sys.executable, '-c', "import os; os.write(1,b'x'*10000)"), 5, 32)
        evidence = command_evidence(result)
        self.assertEqual(hashlib.sha256(b'x'*32).hexdigest(), result.retained_stdout_bytes_sha256)
        self.assertFalse(evidence['transport']['output_complete'])
        self.assertIn('full original hash are unknown', evidence['transport']['hash_scope'])
        self.assertEqual('output_budget_exceeded', evidence['transport']['omission_reason'])
