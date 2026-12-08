"""Reliability boundaries through production adapter/client with fake argv only."""
import hashlib
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'tools'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.core import CaptureRequest
from perfcollectharmony.observability import CaptureObservation
from build_bridge_fixtures import stable_preparation_order
from build_reliability_fixtures import FakeTransport, SCENARIOS, run_scenario, build_bundle, batch_comparison, stable_command_log


class ReliabilityContractTests(unittest.TestCase):
    def test_v166_sequence_uses_default_hooks_and_exact_bounded_command_cost(self):
        data, _ = run_scenario('normal')
        self.assertEqual(('complete', 'ready', 'complete'), tuple(data[k]['status'] for k in ('discover', 'preflight', 'apps')))
        self.assertEqual('合成测试大厅', data['apps']['apps'][0]['display_name'])
        self.assertEqual('com.example.app', data['apps']['apps'][0]['package'])
        self.assertFalse(data['apps']['apps'][0]['label_metadata']['device_language_verified'])
        self.assertEqual((20, 'complete'), (data['expected']['sample_count'], data['expected']['terminal_status']))
        for phase, count in (('discover', 1), ('preflight', 10), ('apps', 4), ('collect', 11)):
            self.assertEqual(count, sum(c['phase'] == phase for c in data['commands']), phase)
        self.assertEqual([('preflight', 2)], [(c['phase'], c['timeout_s']) for c in data['commands']
                                              if c['argv'][-1] == 'hidumper -s NetsysNative'])
        self.assertEqual({128, 65536, 2097152}, {c['output_budget_bytes'] for c in data['commands']})
        nominal, = [c for c in data['commands'] if c['argv'][-1].startswith('{ hidumper -c base ')]
        self.assertEqual(('preflight', 2, 128),
                         (nominal['phase'], nominal['timeout_s'], nominal['output_budget_bytes']))
        samples = [s for e in data['collect_events'] if e['event'] == 'sample_batch' for s in e['payload']['samples']]
        self.assertTrue(all(s['target']['process_instance']['value'] for s in samples))
        self.assertEqual('completed_no_custom_resources', data['observation']['cleanup_status'])

    def test_nominal_metadata_interleaving_has_stable_order_and_keeps_command_budgets(self):
        def entry(command, timeout, budget=65536, phase='preflight'):
            return {'argv': ['fake', '-t', 'PHONE', 'shell', command], 'phase': phase,
                    'timeout_s': timeout, 'output_budget_bytes': budget}

        model = entry('param get const.product.model', 9.9)
        os_version = entry('param get const.ohos.fullname', 9.8)
        memory = entry('cat /proc/meminfo', 1.9)
        cpu = entry('cat /sys/devices/system/cpu/present', 1.8)
        nominal = entry('{ hidumper -c base 2>/dev/null; } | project ohos.boot.vendor.ddrsize', 1.7, 128)
        fallback = entry('SP_daemon -deviceinfo', 3)
        collect = [entry(cpu['argv'][-1], 1.1, phase='collect'),
                   entry(nominal['argv'][-1], 1.2, 128, phase='collect')]
        first = [model, os_version, memory, cpu, nominal, fallback, *collect]
        second = [nominal, memory, os_version, model, cpu, fallback, *collect]
        command = lambda row: row['argv'][-1]
        self.assertEqual(first[:-2], stable_preparation_order(second[:-2], 'preflight', command))
        stable = stable_command_log(second)
        self.assertEqual(stable_command_log(first), stable)
        self.assertEqual([10, 10, 2, 2, 2, 3], [row['timeout_s'] for row in stable[:6]])
        self.assertEqual([65536, 65536, 65536, 65536, 128, 65536],
                         [row['output_budget_bytes'] for row in stable[:6]])
        self.assertEqual(collect, stable[6:])

    def test_failed_discovery_does_not_masquerade_as_empty_success_or_switch_target(self):
        for name, code in (('offline', 'device_unavailable'), ('unauthorized', 'device_unauthorized'),
                           ('wrong_target', 'device_unavailable'), ('empty', 'device_unavailable'),
                           ('list_failure', 'unknown_failure')):
            with self.subTest(name=name):
                data, _ = run_scenario(name)
                self.assertEqual('failed', data['preflight']['status'])
                self.assertEqual(code, data['preflight']['failure']['code'])
                self.assertTrue(data['collect_skipped'])
                self.assertFalse(any(c['argv'][-1].startswith('SP_daemon -N') for c in data['commands']))
        self.assertEqual('failed', run_scenario('list_failure')[0]['discover']['status'])
        self.assertEqual('complete', run_scenario('empty')[0]['discover']['status'])

    def test_uart_is_explicit_only_and_process_query_failure_is_not_empty_success(self):
        uart, _ = run_scenario('uart')
        target = uart['discover']['devices'][0]
        self.assertFalse(target['auto_selectable'])
        self.assertEqual('uart', target['transport'])
        self.assertEqual('COM7', uart['preflight']['target']['connect_key'])
        failed, _ = run_scenario('process_failure')
        self.assertEqual('failed', failed['apps']['status'])
        self.assertIn('processes', failed['apps']['evidence'])
        self.assertTrue(failed['collect_skipped'])

    def test_optional_ability_launch_failure_preserves_known_packages_and_reason(self):
        data, _ = run_scenario('abilities_exception')
        self.assertEqual('complete', data['apps']['status'])
        self.assertEqual(2, len(data['apps']['apps']))
        self.assertTrue(all(a['foreground'] is None for a in data['apps']['apps']))
        self.assertEqual('abilities', data['apps']['warning']['stage'])
        self.assertEqual('command_did_not_return_a_result', data['apps']['warning']['evidence_unavailable_reason'])
        self.assertEqual('complete', data['collect_result']['status'])

    def test_optional_labels_keep_packages_on_unsupported_timeout_bad_json_or_launch_failure(self):
        for name, reason in (('label_unsupported', 'unknown_failure'), ('label_timeout', 'timeout'),
                             ('label_malformed', 'label_response_unrecognized'), ('label_exception', 'tool_unavailable')):
            with self.subTest(name=name):
                data, _ = run_scenario(name)
                self.assertEqual('complete', data['apps']['status'])
                self.assertEqual(2, len(data['apps']['apps']))
                for app in data['apps']['apps']:
                    self.assertEqual(app['package'], app['display_name'])
                    self.assertEqual(reason, app['label_metadata']['reason'])
                self.assertEqual(1, sum(c['argv'][-1] == 'bm dump -a -l' for c in data['commands']))
                self.assertEqual('complete', data['collect_result']['status'])

    def test_optional_metadata_failure_does_not_block_usable_device_or_capture(self):
        for name, reason in (('metadata_exception', 'tool_unavailable'), ('metadata_timeout', 'timeout')):
            with self.subTest(name=name):
                data, _ = run_scenario(name)
                self.assertEqual('ready', data['preflight']['status'])
                self.assertIsNone(data['preflight']['target']['metadata']['model']['value'])
                self.assertEqual('complete', data['collect_result']['status'])
                meta = next(e['payload']['native_meta'] for e in data['collect_events']
                            if e['event'] == 'diagnostic' and e['payload']['stage'] == 'preflight_resolved')
                self.assertEqual('unknown', meta['device']['model'])
                self.assertEqual(reason, meta['device']['model_reason'])
                self.assertIn('model', meta['device']['metadata_evidence'])

    def test_cancellation_before_capture_metadata_or_provenance_avoids_sp_launch(self):
        for name, count in (('stop_before_start', 0), ('stop_during_metadata', 1), ('stop_during_provenance', 3)):
            with self.subTest(name=name):
                data, _ = run_scenario(name)
                self.assertEqual(('cancelled', 0), (data['collect_result']['status'], data['expected']['sample_count']))
                self.assertEqual(count, sum(c['phase'] == 'collect' for c in data['commands']))
                self.assertEqual('completed_no_custom_resources', data['observation']['cleanup_status'])

    def test_stopped_valid_inflight_and_postbatch_both_retain_whole_tail(self):
        for name in ('stop_during_first', 'stop_after_batch'):
            data, _ = run_scenario(name)
            self.assertEqual((10, 'complete', 'user_stop'), (data['expected']['sample_count'],
                data['collect_result']['status'], data['collect_result']['reason']))
            self.assertEqual(1, sum(c['argv'][-1].startswith('SP_daemon -N') for c in data['commands']))
            self.assertIsNone(data['observation']['verified_stop_upper_bound_seconds'])
            self.assertEqual('unverified', data['observation']['remote_cleanup'])
        self.assertTrue(run_scenario('stop_during_first')[0]['inflight_stop_observed_inside_fake'])

    def test_rejected_tail_timeout_disconnect_and_invalid_round_keep_only_prior_batch(self):
        for name, expected, code in (('timeout_first', 0, 'timeout'), ('timeout_second', 10, 'timeout'),
                                      ('disconnect_second', 10, 'device_unavailable'), ('invalid_tail', 10, 'invalid_batch')):
            with self.subTest(name=name):
                data, _ = run_scenario(name)
                self.assertEqual(expected, data['expected']['sample_count'])
                self.assertEqual('failed', data['collect_result']['status'])
                self.assertEqual(code, data['collect_events'][-1]['payload']['failure']['code'])

    def test_emit_failure_has_external_cleanup_trace_and_no_fake_terminal(self):
        data, _ = run_scenario('emit_failure')
        self.assertEqual('OSError', data['collect_raised']['type'])
        self.assertIsNone(data['expected']['terminal_status'])
        self.assertEqual(0, data['expected']['sample_count'])
        self.assertEqual('raised', data['observation']['outcome'])
        self.assertEqual('completed_no_custom_resources', data['observation']['cleanup_status'])
        self.assertTrue(data['command_cleanup_exit_order_verified'])

    def test_smaller_batches_increase_calls_for_same_source_points(self):
        rows = batch_comparison()
        self.assertEqual([65, 35, 17, 11], [row['command_count'] for row in rows])
        self.assertTrue(all(row['sample_count'] == 20 for row in rows))
        self.assertTrue(all(row['verified_live_first_point_delay_ms'] is None for row in rows))

    def test_stop_does_not_return_while_synchronous_runner_is_blocked(self):
        stop = threading.Event(); entered = threading.Event(); release = threading.Event(); done = threading.Event()
        observation = CaptureObservation(); fake = FakeTransport('normal', stop, observation)
        fake.phase = 'collect'
        errors = []; results = []; events = []
        def runner(argv, timeout, budget):
            if argv[-1].startswith('SP_daemon -N'):
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('test gate was not released')
            return fake(argv, timeout, budget)
        def collect():
            try:
                results.append(HarmonyAdapter.bounded('synthetic-hdc-never-execute').collect(
                    CaptureRequest('blocked', 'PHONE', 'com.example.app', duration_s=0),
                    events.append, stop, observation=observation))
            except BaseException as exc:
                errors.append(exc)
            finally:
                done.set()
        with patch('perfcollectharmony.hdc.bounded_runner', side_effect=runner):
            thread = threading.Thread(target=collect)
            thread.start()
            try:
                self.assertTrue(entered.wait(5))
                observation.request_stop(stop)
                self.assertTrue(observation.snapshot()['command_inflight'])
                self.assertFalse(done.wait(0.05))
                self.assertFalse(any(e['event'] == 'sample_batch' for e in events))
            finally:
                release.set(); thread.join(5)
        self.assertFalse(thread.is_alive()); self.assertEqual([], errors)
        self.assertEqual(10, results[0].sample_count)
        trace = observation.snapshot()
        self.assertLessEqual(trace['stop_requested_host_monotonic_ns'], trace['cleanup_finished_host_monotonic_ns'])
        self.assertLessEqual(trace['cleanup_finished_host_monotonic_ns'], trace['adapter_return_ready_host_monotonic_ns'])

    def test_current_bundle_is_portable_repeatable_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            first = Path(temp) / 'first'; second = Path(temp) / 'second'
            a = build_bundle(first, points=10); b = build_bundle(second, points=10)
            self.assertEqual(a, b)
            self.assertEqual(len(SCENARIOS) + 8, len(a['cases']))
            for name, digest in a['files'].items():
                self.assertEqual(digest, hashlib.sha256((first / name).read_bytes()).hexdigest())
            self.assertFalse(a['chip_power']['enabled'])
            with self.assertRaises(FileExistsError):
                build_bundle(first, points=10)
