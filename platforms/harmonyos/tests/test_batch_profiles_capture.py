from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'tools'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.batch_profiles import profile_request, profile_description, collect_profile
from perfcollectharmony.core import CaptureRequest
from perfcollectharmony.hdc import CommandResult
from perfcollectharmony.metric_assurance import metric_assurance_catalog
from compare_batch_profiles import comparison_case, build_bundle
import capture_app_labels as label_capture


class BatchProfileCaptureTests(unittest.TestCase):
    def test_named_short_profile_is_finite_opt_in_and_default_is_unchanged(self):
        self.assertEqual(10, CaptureRequest('x', 'PHONE', 'com.example.app').chunk_rounds)
        self.assertEqual(10, profile_request('x', 'PHONE', 'com.example.app').chunk_rounds)
        request = profile_request('x', 'PHONE', 'com.example.app', profile='complete-5-experimental')
        self.assertEqual((5, 3, 0), (request.chunk_rounds, request.max_batches, request.duration_s))
        self.assertIsNone(profile_description('complete-5-experimental')['verified_actual_probe_rate_hz'])
        with self.assertRaises(ValueError):
            collect_profile(HarmonyAdapter(object()), 'x', 'PHONE', 'com.example.app', lambda event: None)
        for kwargs in ({'profile': 'complete-1'}, {'max_batches': 0}, {'max_batches': 7}, {'max_batches': True}):
            with self.assertRaises(ValueError):
                profile_request('x', 'PHONE', 'com.example.app', **kwargs)

    def test_equal_source_points_keep_identical_full_metrics_while_command_count_changes(self):
        a_events, a = comparison_case('complete-10'); b_events, b = comparison_case('complete-5-experimental')
        self.assertEqual((20, 20), (a['sample_count'], b['sample_count']))
        self.assertEqual(a['mapped_samples_sha256'], b['mapped_samples_sha256'])
        self.assertEqual((11, 17), (a['command_count'], b['command_count']))
        self.assertEqual((9000, 4000), (a['source_first_batch_span_ms'], b['source_first_batch_span_ms']))
        self.assertEqual(5, b_events[0]['payload']['capture_request']['chunk_rounds'])
        self.assertEqual(10, a_events[0]['payload']['capture_request']['chunk_rounds'])
        for event in b_events:
            if event['event'] == 'sample_batch':
                self.assertEqual(5, len(event['payload']['samples']))
                self.assertIn('SP_daemon -N 5 ', event['payload']['raw_evidence']['command'])
                self.assertIn('command exec finished!', event['payload']['raw_evidence']['result']['stdout'])

    def test_short_profile_preserves_timeout_disconnect_stop_and_emit_failure_rules(self):
        for scenario in ('timeout_second', 'disconnect_second'):
            _, result = comparison_case('complete-5-experimental', scenario)
            self.assertEqual((5, 'failed'), (result['sample_count'], result['terminal_status']))
        _, stopped = comparison_case('complete-5-experimental', 'stop_after_batch')
        self.assertEqual((5, 'complete'), (stopped['sample_count'], stopped['terminal_status']))
        _, rejected = comparison_case('complete-5-experimental', 'emit_failure')
        self.assertEqual((0, None, 'OSError'), (rejected['sample_count'], rejected['terminal_status'], rejected['raised']))

    def test_profile_bundle_is_repeatable_and_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            first = Path(temp) / 'a'
            manifest = build_bundle(first)
            self.assertEqual(manifest, build_bundle(Path(temp) / 'b'))
            with self.assertRaises(FileExistsError):
                build_bundle(first)

    def test_single_label_plan_and_no_authorization_issue_no_command_or_directory(self):
        client = HarmonyAdapter.bounded('synthetic-hdc-never-execute').client
        with tempfile.TemporaryDirectory() as temp, patch('perfcollectharmony.hdc.bounded_runner') as runner:
            out = Path(temp) / 'capture'
            self.assertEqual('plan_only', label_capture.capture_once(client, 'PHONE', out)['execution'])
            with self.assertRaises(ValueError):
                label_capture.capture_once(client, 'PHONE', out, execute=True)
            runner.assert_not_called(); self.assertFalse(out.exists())

    def test_single_label_persists_raw_before_parse_and_executes_exactly_one_bm(self):
        client = HarmonyAdapter.bounded('synthetic-hdc-never-execute').client
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / 'capture'
            original = label_capture.diagnose_label_response
            def diagnose(response):
                raw = json.loads((out / 'response.json').read_text(encoding='utf-8'))
                self.assertEqual(response.stdout, raw['evidence']['labels']['stdout'])
                return original(response)
            def runner(argv, timeout, budget):
                self.assertEqual('bm dump -a -l', argv[-1]); self.assertEqual(10, timeout)
                self.assertEqual(2097152, budget)
                return CommandResult(tuple(argv), 0, '[{"bundleName":"com.example.app","label":"$string:name"}]', '')
            with patch('perfcollectharmony.hdc.bounded_runner', side_effect=runner) as run, patch.object(label_capture, 'diagnose_label_response', side_effect=diagnose):
                result = label_capture.capture_once(client, 'PHONE', out, execute=True, authorized=True)
            self.assertEqual(1, run.call_count); self.assertTrue(result['command_ok'])
            self.assertEqual('unresolved', result['status'])
            with self.assertRaises(FileExistsError):
                label_capture.capture_once(client, 'PHONE', out, execute=True, authorized=True)

    def test_single_label_failed_transport_and_launch_are_explicit_and_not_retried(self):
        for mode in ('timeout', 'budget', 'launch'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temp:
                out = Path(temp) / 'capture'; client = HarmonyAdapter.bounded('synthetic-hdc-never-execute').client
                def runner(argv, timeout, budget):
                    if mode == 'launch': raise FileNotFoundError('synthetic missing hdc')
                    return CommandResult(tuple(argv), -1, 'prefix', '', timed_out=mode == 'timeout',
                                         output_limited=mode == 'budget', output_complete=False)
                with patch('perfcollectharmony.hdc.bounded_runner', side_effect=runner) as run:
                    result = label_capture.capture_once(client, 'PHONE', out, execute=True, authorized=True)
                self.assertEqual(1, run.call_count)
                self.assertFalse(result.get('command_ok'))
                self.assertTrue((out / ('failure.json' if mode == 'launch' else 'response.json')).is_file())

    def test_cli_defaults_to_plan_even_with_invalid_executable_and_no_files(self):
        with tempfile.TemporaryDirectory() as temp, patch('perfcollectharmony.hdc.bounded_runner') as run, redirect_stdout(io.StringIO()):
            out = Path(temp) / 'capture'
            self.assertEqual(0, label_capture.main(['--hdc', 'not-an-executable', '--connect-key', 'PHONE', '--out', str(out)]))
            run.assert_not_called(); self.assertFalse(out.exists())

    def test_unbounded_or_protected_destination_is_rejected_before_device_command(self):
        class Client:
            output_budget_bytes = None
            def app_labels(self, key): raise AssertionError('unexpected query')
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(ValueError):
                label_capture.capture_once(Client(), 'PHONE', Path(temp) / 'a', execute=True, authorized=True)
        client = HarmonyAdapter.bounded('synthetic-hdc-never-execute').client
        with patch('perfcollectharmony.hdc.bounded_runner') as run, self.assertRaises(ValueError):
            label_capture.capture_once(client, 'PHONE', ROOT / 'probe-output/new-diagnostic', execute=True, authorized=True)
        run.assert_not_called()

    def test_metric_assurance_is_pure_independent_copy_and_does_not_certify_ownership(self):
        catalog = metric_assurance_catalog()
        self.assertEqual({'fps','cpu','pss','network','temperature','gpu'}, set(catalog['groups']))
        self.assertFalse(catalog['android_numeric_equivalence'])
        self.assertTrue(all(not group['ownership_proven'] for group in catalog['groups'].values()))
        catalog['groups']['network']['mapped_units'].append('made-up')
        self.assertEqual(['unknown'], metric_assurance_catalog()['groups']['network']['mapped_units'])
        self.assertFalse(HarmonyAdapter(object()).describe()['metric_assurance']['android_numeric_equivalence'])
