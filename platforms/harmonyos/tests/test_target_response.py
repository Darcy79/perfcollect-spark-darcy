from private_recordings import LocalRecording, fixture_pid, fixture_pid_text
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src')); sys.path.insert(0, str(ROOT / 'tools'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.core import CaptureRequest, parse_complete_chunk
from perfcollectharmony.failures import classify_failure
from perfcollectharmony.hosted_target import HostedLifecycle, select_host_binding, collect_hosted
from perfcollectharmony.observability import CaptureObservation
from perfcollectharmony.target_response import inspect_first_target
from build_reliability_fixtures import FakeTransport
from analyze_target_failure import analyze

FIXTURE = LocalRecording('real_wechat_wrong_target_20261021.json')


def replay(*, timed_out=False):
    stop = threading.Event(); observation = CaptureObservation(); fake = FakeTransport('normal', stop, observation)
    def runner(argv, timeout, budget):
        result = fake(argv, timeout, budget)
        if argv[-1] == 'ps -ef':
            return replace(result, stdout=fixture_pid_text('u0 <other> 570 0 0 0 0 com.tencent.wechat:remoteNotification\nu0 <host> 570 0 0 0 0 com.tencent.wechat\nu0 <worker_a> 570 0 0 0 0 com.tencent.wechat:Native_libxwebcore0'))
        if argv[-1].startswith('SP_daemon -N '):
            values = {key: FIXTURE[key] for key in
                ('stdout', 'stderr', 'returncode', 'timed_out', 'output_complete', 'output_limited')}
            if timed_out:
                values.update(timed_out=True, output_complete=False)
            return replace(result, **values)
        return result
    events = []
    with patch('perfcollectharmony.hdc.bounded_runner', side_effect=runner):
        adapter = HarmonyAdapter.bounded('synthetic-hdc-never-execute')
        apps = adapter.apps('PHONE')
        binding = select_host_binding(apps, 'real-response-offline', 'PHONE', 'com.tencent.wechat')
        result = collect_hosted(adapter, CaptureRequest('real-response-offline', 'PHONE', 'com.tencent.wechat',
            duration_s=0, max_batches=2), binding, HostedLifecycle('caller-only'), events.append, stop, observation=observation)
    return result, events, observation.snapshot(), fake.commands


class TargetResponseTests(unittest.TestCase):
    def test_exact_recorded_bytes_parse_ten_rounds_of_different_process(self):
        self.assertEqual(FIXTURE['stdout_sha256'], hashlib.sha256(FIXTURE['stdout'].encode()).hexdigest())
        from perfcollectharmony.hdc import CommandResult
        rounds = parse_complete_chunk(CommandResult(('recorded',), 0, FIXTURE['stdout'], ''), 10)
        self.assertEqual(10, len(rounds))
        self.assertEqual({(fixture_pid_text('<other>'), 'com.tencent.wechat:remoteNotification')},
                         {(r['ProcId'], r['ProcAppName']) for r in rounds})
        diagnosis = inspect_first_target(rounds, 'com.tencent.wechat')
        self.assertEqual(('mismatch', fixture_pid('other'), 'not_proven'),
                         (diagnosis['status'], diagnosis['reported_pid'], diagnosis['requested_process_disappeared']))
        self.assertTrue(all(fixture_pid_text('<host>') in row['ChildProcId'] for row in rounds))

    def test_real_response_through_bounded_adapter_is_rejected_without_fallback(self):
        result, events, trace, commands = replay()
        self.assertEqual(('failed', 0, 0), (result.status, result.sample_count, result.batch_count))
        self.assertFalse(any(e['event'] == 'sample_batch' for e in events))
        failure = events[-1]['payload']['failure']
        self.assertEqual(('target_mismatch', 'unknown'), (failure['code'], failure['availability']))
        self.assertEqual('com.tencent.wechat:remoteNotification', failure['target_resolution']['reported_name'])
        self.assertEqual(fixture_pid('host'), events[-1]['payload']['hosted_target']['host_binding']['selected_pid'])
        first = next(e['payload'] for e in events if e['payload'].get('stage') == 'first_response')
        self.assertEqual(FIXTURE['stdout'], first['result']['stdout'])
        self.assertEqual(1, sum(c['argv'][-1].startswith('SP_daemon -N ') for c in commands))
        self.assertFalse(any('-PID' in c['argv'][-1] for c in commands))
        self.assertIn(trace['cleanup_status'], ('completed', 'completed_no_custom_resources'))

    def test_timeout_does_not_become_target_mismatch_despite_valid_looking_stdout(self):
        result, events, _, _ = replay(timed_out=True)
        self.assertEqual((0, 'timeout'), (result.sample_count, events[-1]['payload']['failure']['code']))
        self.assertNotIn('target_resolution', events[-1]['payload']['failure'])

    def test_missing_identity_is_unknown_without_disappearance_claim(self):
        for row in ({}, {'ProcId': '0', 'ProcAppName': 'com.tencent.wechat'}, {'ProcId': '7'}):
            value = inspect_first_target([row], 'com.tencent.wechat')
            self.assertEqual('unresolved', value['status'])
            self.assertEqual('not_proven', value['requested_process_disappeared'])
        failure = classify_failure(reason='采集响应目标身份缺失或无效；不能证明目标进程消失；整批拒绝')
        self.assertEqual(('target_unresolved', 'unknown'), (failure['code'], failure['availability']))
        self.assertEqual('target_disappeared', classify_failure(reason='No such process')['code'])

    def test_matching_first_identity_does_not_certify_metric_ownership(self):
        value = inspect_first_target([{'ProcId': fixture_pid_text('<host>'), 'ProcAppName': 'com.tencent.wechat'}], 'com.tencent.wechat')
        self.assertEqual('matched', value['status'])
        self.assertEqual('unverified', value['tool_selection_algorithm'])
        large = inspect_first_target([{'ProcId': '1', 'ProcAppName': 'x' * 1000}], 'com.tencent.wechat')
        self.assertTrue(large['reported_name_truncated']); self.assertLessEqual(len(large['reported_name'].encode()), 512)

    def test_report_audit_separates_command_duration_source_spacing_and_target(self):
        info = {'event': 'session_info', 'payload': {'capture_request': {'package': 'com.tencent.wechat', 'chunk_rounds': 10}}}
        first = {'event': 'diagnostic', 'payload': {'stage': 'first_response', 'result': {
            **{key: FIXTURE[key] for key in ('stdout', 'stderr', 'returncode', 'timed_out', 'output_complete', 'output_limited')},
            'argv': ['recorded'], 'started_host_monotonic_ns': 1000000000, 'received_host_monotonic_ns': 13000000000}}}
        summary = analyze([info, first])
        self.assertEqual(('target_mismatch', 10, 12000),
            (summary['recommended_failure_code'], summary['complete_rounds'], summary['host_command_duration_ms']))
        self.assertEqual([2622, 357, 369, 978, 1029, 987, 990, 993, 1029], summary['source_timing']['gaps_ms'])
        self.assertFalse(summary['incremental_delivery_observed'])
        self.assertIsNone(summary['source_timing']['per_metric_probe_rate_hz'])
