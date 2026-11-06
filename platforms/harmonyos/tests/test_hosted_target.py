from dataclasses import asdict, replace
import hashlib
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'tools'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.core import CaptureRequest
from perfcollectharmony.hdc import CommandResult
from perfcollectharmony.hosted_target import (HostedLifecycle, host_process_snapshot,
    select_host_binding, collect_hosted, TRANSITIONS)
from build_hosted_fixtures import hosted_case, build_bundle, PACKAGE


def apps(rows=None):
    rows = rows or ('u0 123 1 0 0 0 0 ' + PACKAGE + '\n' +
                    'u0 124 999 0 0 0 0 ' + PACKAGE + ':Native_libxwebcore0')
    pids = sorted({int(line.split()[1]) for line in rows.splitlines() if line.split()[-1] == PACKAGE})
    return {'status': 'complete', 'connect_key': 'PHONE',
            'apps': [{'package': PACKAGE, 'pids': pids}],
            'evidence': {'processes': asdict(CommandResult(('fake', 'ps -ef'), 0, rows, '',
                                                        received_host_monotonic_ns=1000000000))}}


def batches(events):
    return [e for e in events if e['event'] == 'sample_batch']


class HostedTargetTests(unittest.TestCase):
    def test_exact_host_selection_does_not_attribute_prefixed_process(self):
        response = apps(); snapshot = host_process_snapshot(response, PACKAGE)
        self.assertEqual('observed', snapshot['status'])
        self.assertEqual([123], snapshot['host_pids'])
        self.assertEqual('name_prefix_only', snapshot['related_processes'][1]['relationship'])
        self.assertIsNone(snapshot['render_target'])
        binding = select_host_binding(response, 's', 'PHONE', PACKAGE, now_ns=1000000000)
        self.assertEqual(123, binding.selected_pid)
        for pid in (124, True, 456):
            with self.assertRaises(ValueError):
                select_host_binding(response, 's', 'PHONE', PACKAGE, selected_pid=pid, now_ns=1000000000)

    def test_multiple_main_processes_require_explicit_pid_and_device(self):
        response = apps('u0 123 1 0 0 0 0 ' + PACKAGE + '\nu0 126 1 0 0 0 0 ' + PACKAGE)
        with self.assertRaises(ValueError):
            select_host_binding(response, 's', 'PHONE', PACKAGE, now_ns=1000000000)
        binding = select_host_binding(response, 's', 'PHONE', PACKAGE, selected_pid=126, now_ns=1000000000)
        self.assertEqual(126, binding.selected_pid)
        with self.assertRaises(ValueError):
            select_host_binding(response, 's', 'OTHER', PACKAGE, now_ns=1000000000)

    def test_failed_incomplete_missing_raw_and_projection_mismatch_are_rejected(self):
        for change, reason in (({'timed_out': True}, 'process_command_failed_or_incomplete'),
                ({'output_complete': False}, 'process_command_failed_or_incomplete'),
                ({'stdout': ''}, 'host_not_running_in_snapshot')):
            response = apps(); response['evidence']['processes'].update(change)
            self.assertEqual(reason, host_process_snapshot(response, PACKAGE)['reason'])
        response = apps(); del response['evidence']['processes']['output_complete']
        self.assertEqual('complete_process_command_evidence_required', host_process_snapshot(response, PACKAGE)['reason'])
        response = apps(); response['apps'][0]['pids'] = [999]
        self.assertEqual('running_app_projection_mismatch', host_process_snapshot(response, PACKAGE)['reason'])

    def test_binding_checks_freshness_session_and_exact_bundle_before_any_capture(self):
        binding = select_host_binding(apps(), 's', 'PHONE', PACKAGE, now_ns=1000000000)
        request = CaptureRequest('s', 'PHONE', PACKAGE)
        for stamp in (-30000000001, 31000000001, None):
            with self.assertRaises(ValueError):
                replace(binding, snapshot_received_host_monotonic_ns=stamp).validate_request(request, now_ns=1000000000)
        for request in (replace(request, session_id='other'), replace(request, package='com.other.app')):
            with self.assertRaises(ValueError): binding.validate_request(request, now_ns=1000000000)
        with self.assertRaises(ValueError):
            host_process_snapshot(apps(), PACKAGE + ':child')

    def test_scene_reference_is_pinned_at_begin_and_markers_only_declare(self):
        life = HostedLifecycle('A'); stop = threading.Event()
        life.mark('enter_mini_program', 'A'); life.begin(stop)
        self.assertFalse(stop.is_set())
        life.mark('switch_mini_program', 'B')
        value = life.snapshot(include_markers=True)
        self.assertTrue(stop.is_set()); self.assertTrue(value['new_session_required'])
        self.assertEqual(('A', 'B', 'unknown'), (value['requested_scene_ref'], value['latest_declared_scene_ref'], value['mini_program_attribution']))
        life.mark('return_to_host'); self.assertIsNone(life.snapshot()['latest_declared_scene_ref'])
        life.close()
        with self.assertRaises(ValueError): life.mark('enter_mini_program')
        with self.assertRaises(ValueError): life.begin(threading.Event())

    def test_marker_budget_and_input_validation(self):
        life = HostedLifecycle()
        for _ in range(70): life.mark('enter_mini_program')
        value = life.snapshot(include_markers=True)
        self.assertEqual((64, 6), (len(value['markers']), value['markers_omitted']))
        with self.assertRaises(ValueError): life.mark('guess_from_process_name')
        with self.assertRaises(ValueError): HostedLifecycle('x' * 257)

    def test_wrapper_preserves_all_native_metrics_and_adds_no_queries(self):
        events, result = hosted_case()
        plain, native = hosted_case(wrapped=False)
        self.assertEqual((20, 'complete'), (result['sample_count'], result['terminal_status']))
        self.assertEqual(native['mapped_samples_sha256'], result['mapped_samples_sha256'])
        self.assertEqual(native['capture_commands'], result['capture_commands'])
        for event in batches(events):
            for sample in event['payload']['samples']:
                self.assertEqual(PACKAGE, sample['target']['app_id'])
                self.assertEqual(123, sample['target']['process_id'])
                self.assertEqual('unknown', sample['hosted_target']['mini_program_attribution'])
                self.assertIsNone(sample['hosted_target']['mini_program_render_target'])
                self.assertEqual(event['payload']['hosted_target'], sample['hosted_target'])

    def test_all_declared_boundaries_keep_valid_host_tail_and_stop_next_batch(self):
        for transition in TRANSITIONS:
            with self.subTest(transition=transition):
                events, result = hosted_case(transition)
                self.assertEqual((10, 'complete'), (result['sample_count'], result['terminal_status']))
                context = events[-1]['payload']['hosted_target']
                self.assertTrue(context['new_session_required'])
                self.assertEqual('caller-scene-A', context['requested_scene_ref'])
                self.assertEqual(1, len(context['markers']))
                commands = result['capture_commands']
                self.assertEqual(1, sum(c['argv'][-1].startswith('SP_daemon -N ') for c in commands))

    def test_entered_before_start_is_annotation_without_false_boundary(self):
        events, result = hosted_case('entered_before_start')
        self.assertEqual(20, result['sample_count'])
        context = events[-1]['payload']['hosted_target']
        self.assertFalse(context['new_session_required'])
        self.assertEqual('caller_declared_mini_program', context['latest_declared_state'])
        self.assertEqual('unknown', context['mini_program_attribution'])

    def test_first_pid_mismatch_rejects_whole_batch_and_terminal_follows_cleanup(self):
        events, result = hosted_case('first_pid_mismatch', normalize=False)
        self.assertEqual((0, 'failed'), (result['sample_count'], result['terminal_status']))
        self.assertTrue(events[-1]['payload']['binding_guard_rejected'])
        self.assertEqual(list(range(len(events))), [e['event_seq'] for e in events])
        trace = result['capture_observation']
        self.assertIn(trace['cleanup_status'], ('completed', 'completed_no_custom_resources'))
        self.assertLessEqual(trace['cleanup_finished_host_monotonic_ns'], trace['adapter_raised_host_monotonic_ns'])

    def test_later_pid_or_same_pid_instance_change_rejects_entire_later_batch(self):
        for scenario in ('later_pid_change', 'same_pid_restart'):
            events, result = hosted_case(scenario)
            self.assertEqual((10, 'failed'), (result['sample_count'], result['terminal_status']))
            self.assertEqual(1, len(batches(events)))

    def test_timeout_disconnect_and_emit_failures_do_not_become_success(self):
        for scenario in ('timeout_second', 'disconnect_second'):
            _, result = hosted_case(scenario)
            self.assertEqual((10, 'failed'), (result['sample_count'], result['terminal_status']))
        for scenario in ('emit_failure', 'emit_false'):
            events, result = hosted_case(scenario)
            self.assertEqual((0, None), (result['sample_count'], result['terminal_status']))
            self.assertIsNotNone(result['raised'])
            self.assertFalse(batches(events))

    def test_stop_and_optional_five_round_tail_use_original_policy(self):
        _, before = hosted_case('stop_before_start')
        _, after = hosted_case('stop_after_batch')
        events, short = hosted_case('switch_mini_program', profile='complete-5-experimental')
        self.assertEqual((0, 10, 5), (before['sample_count'], after['sample_count'], short['sample_count']))
        self.assertEqual(5, events[0]['payload']['capture_request']['chunk_rounds'])
        self.assertEqual('unknown', batches(events)[0]['payload']['samples'][0]['hosted_target']['mini_program_attribution'])

    def test_descriptor_explicitly_refuses_automatic_mini_binding(self):
        capability = HarmonyAdapter(object()).describe()['hosted_target']
        self.assertEqual('unverified', capability['mini_program_render_binding'])
        self.assertEqual('unavailable', capability['automatic_scene_detection'])
        self.assertEqual(0, capability['device_queries_added_by_wrapper'])

    def test_annotation_does_not_bypass_final_event_byte_budget(self):
        response = apps()
        response['evidence']['processes']['received_host_monotonic_ns'] = time.monotonic_ns()
        binding = select_host_binding(response, 's', 'PHONE', PACKAGE)
        delivered = []
        class Adapter:
            client = type('Client', (), {'output_budget_bytes': 2097152})()
            def collect(self, request, emit, stop, **kwargs):
                emit({'event': 'session_info', 'event_seq': 0, 'payload': {'large': 'x' * 8388608}})
        life = HostedLifecycle()
        with self.assertRaisesRegex(ValueError, 'byte budget'):
            collect_hosted(Adapter(), CaptureRequest('s', 'PHONE', PACKAGE), binding, life, delivered.append)
        self.assertEqual([], delivered)
        with self.assertRaises(ValueError): life.mark('return_to_host')

    def test_fixture_bundle_repeatable_hashes_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            first = Path(temp) / 'a'; second = Path(temp) / 'b'
            manifest = build_bundle(first)
            self.assertEqual(manifest, build_bundle(second))
            for name, digest in manifest['files'].items():
                self.assertEqual(digest, hashlib.sha256((first / name).read_bytes()).hexdigest())
            with self.assertRaises(FileExistsError): build_bundle(first)
