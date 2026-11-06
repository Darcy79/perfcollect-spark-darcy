from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'tools'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.app_labels import AppLabelCache
from perfcollectharmony.hdc import HdcClient, CommandResult
from perfcollectharmony.label_evidence import label_query_record, LABEL_QUERY_CONTRACT, ENVELOPE_JSON_LIMIT
from build_bridge_fixtures import fake_runner
from build_platform_fixtures import clock_case, build_bundle
from analyze_batch_timing import analyze_events, interval_ms

OPTIONS = dict(include_labels=True, connection_scope='new-connection',
               language_scope='device-current-unverified', user_scope='device-current-unverified')


class PlatformEvidenceTimingTests(unittest.TestCase):
    def test_raw_response_and_bounded_envelope_have_distinct_hash_and_truncation_scopes(self):
        text = '\x00"\\中' * 40000
        response = CommandResult(('synthetic',) + (text,) * 8, -1, text, text,
            output_limited=True, output_complete=False, output_budget_bytes=2097152,
            observed_output_bytes=2097153, retained_stdout_bytes_sha256='a' * 64,
            started_host_monotonic_ns=100, received_host_monotonic_ns=900)
        record = label_query_record(connect_key=text, state='returned', response=response,
            diagnostics={'status': 'unavailable', 'reason': 'output_budget_exceeded'},
            started=90, finished=920, connection_scope=text, language_scope=text, user_scope=text)
        encoded = json.dumps(record, ensure_ascii=False).encode()
        self.assertLess(len(encoded), ENVELOPE_JSON_LIMIT)
        self.assertTrue(record['command']['stdout']['truncated'])
        self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), record['command']['stdout']['sha256'])
        self.assertEqual('a' * 64, record['command']['transport']['retained_stdout_bytes_sha256'])
        self.assertFalse(record['command']['transport']['output_complete'])
        self.assertEqual(830, record['attempt']['elapsed_host_duration_ns'])
        self.assertEqual(800, record['command']['timing']['elapsed_host_duration_ns'])
        hostile_cache = label_query_record(connect_key='PHONE', state='cache_hit', cache_origin={
            'attempt': {'started_host_monotonic_ns': text, 'finished_host_monotonic_ns': text, 'arbitrary': text},
            'failure': {'code': text, 'extra': text}, 'state': text})
        self.assertLess(len(json.dumps(hostile_cache).encode()), ENVELOPE_JSON_LIMIT)

    def test_apps_keeps_original_command_result_and_legacy_fields_without_more_queries(self):
        calls = []
        def runner(argv, timeout):
            calls.append(argv)
            if argv[-1] == 'bm dump -a -l':
                return CommandResult(tuple(argv), 0, '[{"bundleName":"com.example.app","label":"合成名称"}]', '')
            return fake_runner('online')(argv, timeout)
        adapter = HarmonyAdapter(HdcClient('synthetic', runner=runner))
        result = adapter.apps('PHONE', **OPTIONS)
        self.assertEqual(4, len(calls))
        self.assertEqual('合成名称', result['apps'][0]['display_name'])
        self.assertEqual('com.example.app', result['apps'][0]['package'])
        self.assertEqual('returned', result['label_query']['state'])
        self.assertEqual(LABEL_QUERY_CONTRACT, result['label_query']['contract_version'])
        self.assertEqual('evidence.labels', result['label_query']['evidence']['current_raw_response_path'])
        self.assertEqual(result['evidence']['labels']['stdout'], result['label_query']['command']['stdout']['text'])
        self.assertIsInstance(result['label_query']['command']['timing']['elapsed_host_duration_ns'], int)

    def test_skipped_and_not_requested_never_invent_query_duration(self):
        adapter = HarmonyAdapter(HdcClient('synthetic', runner=fake_runner('online')))
        result = adapter.apps('MISSING', **OPTIONS)
        self.assertEqual('failed', result['status'])
        self.assertEqual('skipped', result['label_query']['state'])
        self.assertIsNone(result['label_query']['attempt']['elapsed_host_duration_ns'])
        self.assertIsNone(result['label_query']['command'])
        self.assertEqual('not_requested', adapter.apps('PHONE')['label_query']['state'])

    def test_cache_hit_does_not_masquerade_as_new_response_or_new_duration(self):
        def runner(argv, timeout):
            return (CommandResult(tuple(argv), 0, '[]', '') if argv[-1] == 'bm dump -a -l' else
                    fake_runner('online')(argv, timeout))
        adapter = HarmonyAdapter(HdcClient('synthetic', runner=runner))
        cache = AppLabelCache()
        first = adapter.apps('PHONE', label_cache=cache, **OPTIONS)
        second = adapter.apps('PHONE', label_cache=cache, **OPTIONS)
        self.assertEqual('cache_hit', second['label_query']['state'])
        self.assertNotIn('labels', second['evidence'])
        self.assertIsNone(second['label_query']['command'])
        self.assertIsNone(second['label_query']['attempt']['elapsed_host_duration_ns'])
        self.assertEqual(first['label_query']['attempt'], second['label_query']['cache_origin']['attempt'])

    def test_label_launch_exception_retains_attempt_time_and_no_fabricated_raw_result(self):
        def runner(argv, timeout):
            if argv[-1] == 'bm dump -a -l':
                raise OSError('synthetic launch failure')
            return fake_runner('online')(argv, timeout)
        result = HarmonyAdapter(HdcClient('synthetic', runner=runner)).apps('PHONE', **OPTIONS)
        self.assertEqual('complete', result['status'])
        self.assertEqual('no_result', result['label_query']['state'])
        self.assertEqual('tool_unavailable', result['label_query']['failure']['code'])
        self.assertIsNone(result['label_query']['command'])
        self.assertIsInstance(result['label_query']['attempt']['elapsed_host_duration_ns'], int)

    def test_cancelled_after_label_return_preserves_returned_evidence(self):
        stop = threading.Event()
        def runner(argv, timeout):
            if argv[-1] == 'bm dump -a -l':
                stop.set()
                return CommandResult(tuple(argv), 0, '[]', '')
            return fake_runner('online')(argv, timeout)
        result = HarmonyAdapter(HdcClient('synthetic', runner=runner)).apps('PHONE', stop, **OPTIONS)
        self.assertEqual('cancelled', result['status'])
        self.assertTrue(result['label_query']['cancellation_observed'])
        self.assertIn('labels', result['evidence'])
        self.assertEqual('returned', result['label_query']['state'])

    def test_ten_point_source_span_is_separate_from_host_period_and_backpressure(self):
        _, normal = clock_case('normal'); _, slow = clock_case('host_backpressure')
        a = normal['timing_analysis']['batches']; b = slow['timing_analysis']['batches']
        self.assertEqual([9000, 9000], [row['source_span_ms'] for row in a])
        self.assertEqual(10050, a[0]['command_duration_ms'])
        self.assertEqual((10, 1010), (a[1]['host_between_commands_ms'], b[1]['host_between_commands_ms']))
        self.assertEqual((10060, 11060), (a[1]['host_command_return_period_ms'], b[1]['host_command_return_period_ms']))
        self.assertTrue(all(row['cross_clock_latency_ms'] is None for row in a + b))
        self.assertTrue(all(row['platform_received_host_monotonic_ns'] is None for row in a + b))

    def test_source_gap_and_short_requested_tail_are_preserved_without_filling_points(self):
        _, gap = clock_case('source_gap'); _, tail = clock_case('short_tail')
        self.assertEqual(6000, gap['timing_analysis']['batches'][1]['source_boundary_spacing_ms'])
        self.assertEqual([10, 5], [row['sample_count'] for row in tail['timing_analysis']['batches']])
        self.assertEqual('complete', tail['result']['status'])
        self.assertEqual(15, tail['result']['sample_count'])

    def test_timeout_disconnect_invalid_tail_stop_and_emit_failure_keep_formal_counts(self):
        for name in ('timeout_tail', 'disconnect_tail', 'invalid_tail'):
            _, detail = clock_case(name)
            self.assertEqual('failed', detail['result']['status'])
            self.assertEqual(10, detail['timing_analysis']['sample_count'])
            self.assertEqual(2, len(detail['timing_analysis']['attempts']))
        _, stopped = clock_case('stop_after_batch'); _, rejected = clock_case('emit_failure')
        self.assertEqual(('complete', 10), (stopped['result']['status'], stopped['result']['sample_count']))
        self.assertIsNone(rejected['timing_analysis']['terminal'])
        self.assertEqual(0, rejected['timing_analysis']['sample_count'])

    def test_unknown_or_conflicting_host_stamps_do_not_turn_into_zero_latency(self):
        events, _ = clock_case('normal')
        for event in events:
            if event['event'] == 'sample_batch':
                event['payload']['raw_evidence']['result']['received_host_monotonic_ns'] += 1
        result = analyze_events(events)
        self.assertTrue(all(row['command_duration_ms'] is None for row in result['batches']))
        self.assertTrue(all(row['host_time_status'] == 'conflicting_return_observations' for row in result['batches']))
        self.assertIsNone(interval_ms(None, 50)); self.assertIsNone(interval_ms(100, 50))

    def test_rollback_and_terminal_count_mismatch_are_errors(self):
        events, _ = clock_case('normal'); bad = deepcopy(events)
        batch = next(event for event in bad if event['event'] == 'sample_batch')
        batch['payload']['samples'][1]['source_timestamp']['value'] = batch['payload']['samples'][0]['source_timestamp']['value']
        with self.assertRaises(ValueError):
            analyze_events(bad)
        bad = deepcopy(events); bad[-1]['payload']['sample_count'] = 999
        with self.assertRaises(ValueError):
            analyze_events(bad)

    def test_platform_fixture_bundle_is_ui_independent_repeatable_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            first = Path(temp) / 'a'; second = Path(temp) / 'b'
            manifest = build_bundle(first)
            self.assertEqual(manifest, build_bundle(second))
            self.assertEqual(22, len(manifest['cases']))
            for relative, digest in manifest['files'].items():
                self.assertEqual(digest, hashlib.sha256((first / relative).read_bytes()).hexdigest())
            with self.assertRaises(FileExistsError):
                build_bundle(first)
