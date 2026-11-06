import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'tools'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.app_labels import AppLabelCache, parse_labels
from perfcollectharmony.battery_power import chip_power_capability
from perfcollectharmony.device_info import DeviceInfoCache
from perfcollectharmony.hdc import CommandResult, HdcClient
from perfcollectharmony.wireless import TcpConnector, ExistingTcpConfig, TcpEndpoint
from build_bridge_fixtures import fake_runner
from replay_cadence import run_case
from build_monitor_fixtures import fixture_files
from perfcollectharmony.sampling_rates import metric_timing, MAX_TRACKED_METRICS


class LabelsPowerW1Tests(unittest.TestCase):
    def test_label_json_preserves_chinese_and_rejects_unresolved_resources(self):
        self.assertEqual({'com.example.app': '测试游戏', 'com.example.other': None}, parse_labels(
            '[{"bundleName":"com.example.app","label":"测试游戏"},'
            '{"bundleName":"com.example.other","label":"$string:app_name"}]'))
        for text in ('{}', 'warning: resource not support', '[{"bundleName":"bad","label":"A"}]',
                     '[{"bundleName":"com.example.app"},{"bundleName":"com.example.app"}]', 'x'*524289):
            with self.assertRaises(ValueError):
                parse_labels(text)

    def test_labels_default_off_one_bulk_query_and_cache_locale_scope(self):
        commands = []
        def runner(argv, timeout):
            commands.append(argv[-1])
            if argv[-1] == 'bm dump -a -l':
                return CommandResult(tuple(argv), 0, '[{"bundleName":"com.example.app","label":"中文名"}]', '')
            return fake_runner('online')(argv, timeout)
        adapter = HarmonyAdapter(HdcClient('fake', runner=runner)); cache = AppLabelCache()
        self.assertEqual('label_query_not_requested', adapter.apps('PHONE')['apps'][0]['label_metadata']['reason'])
        options = dict(include_labels=True, label_cache=cache, connection_scope='one', language_scope='zh-CN', user_scope='active-user-1')
        first = adapter.apps('PHONE', **options)
        self.assertEqual(('com.example.app', '中文名'), (first['apps'][0]['package'], first['apps'][0]['label']))
        self.assertEqual('hit', adapter.apps('PHONE', **options)['label_cache_status'])
        self.assertEqual(1, commands.count('bm dump -a -l'))
        adapter.apps('PHONE', **{**options, 'language_scope': 'en-US'})
        adapter.apps('PHONE', **{**options, 'connection_scope': 'two'})
        self.assertEqual(3, commands.count('bm dump -a -l'))
        self.assertFalse(any(command.startswith('bm dump -n') for command in commands))

    def test_unsupported_labels_are_negative_cached_without_replacing_package(self):
        count = []
        def runner(argv, timeout):
            if argv[-1] == 'bm dump -a -l':
                count.append(True)
                return CommandResult(tuple(argv), 0, 'warning: dump label failed; resource not support', '')
            return fake_runner('online')(argv, timeout)
        adapter = HarmonyAdapter(HdcClient('fake', runner=runner)); cache = AppLabelCache()
        options = dict(include_labels=True, label_cache=cache, connection_scope='one', language_scope='zh-CN', user_scope='active')
        for _ in range(2):
            item = adapter.apps('PHONE', **options)['apps'][0]
            self.assertIsNone(item['label'])
            self.assertEqual('com.example.app', item['display_name'])
            self.assertEqual('label_response_unrecognized', item['label_metadata']['reason'])
        self.assertEqual(1, len(count))
        cache.invalidate('one')
        adapter.apps('PHONE', **options)
        self.assertEqual(2, len(count))

    def test_label_timeout_is_unavailable_while_app_listing_stays_usable(self):
        def runner(argv, timeout):
            if argv[-1] == 'bm dump -a -l':
                return CommandResult(tuple(argv), -1, '', '', timed_out=True)
            return fake_runner('online')(argv, timeout)
        adapter = HarmonyAdapter(HdcClient('fake', runner=runner))
        data = adapter.apps('PHONE', include_labels=True, connection_scope='one', language_scope='zh', user_scope='active')
        self.assertEqual('complete', data['status'])
        self.assertEqual('timeout', data['apps'][0]['label_metadata']['reason'])
        self.assertIn('labels', data['evidence'])

    def test_device_metadata_minimal_schema_matches_all_preparation_interfaces(self):
        adapter = HarmonyAdapter(HdcClient('fake', runner=fake_runner('online')))
        info = [adapter.discover()['devices'][0]['metadata'], adapter.preflight('PHONE')['target']['metadata'],
                adapter.apps('PHONE')['device_metadata']]
        for item in info:
            for field in ('model', 'os', 'transport'):
                self.assertTrue({'value', 'source', 'reason'} <= item[field].keys())
        fresh = adapter.preflight('PHONE', include_metadata=True)['target']['metadata']
        self.assertEqual('synthetic-model', fresh['model']['value'])

    def test_chip_power_is_closed_without_direct_counter_evidence_and_has_no_mapper(self):
        import perfcollectharmony.battery_power as power
        capability = chip_power_capability()
        self.assertFalse(capability['enabled'])
        self.assertFalse(capability['estimation'])
        self.assertFalse(capability['privileged_fallback'])
        self.assertFalse(capability['polling'])
        self.assertFalse(hasattr(power, 'PowerProtocol'))
        self.assertFalse(hasattr(power, 'map_battery_power'))

    def test_one_four_ten_hz_whole_batches_preserve_every_point_and_latency_model(self):
        for hz in (1, 4, 10):
            events, summary = run_case(hz)
            samples = [s for e in events if e['event'] == 'sample_batch' for s in e['payload']['samples']]
            self.assertEqual(list(range(20)), [s['seq'] for s in samples])
            self.assertEqual([1000+i*(1000//hz) for i in range(20)], [s['source_timestamp']['value'] for s in samples])
            self.assertEqual(20, summary['sample_count'])
            self.assertEqual(9*(1000//hz)+50, summary['modeled_delivery_delay_ms']['max'])

    def test_mixed_slow_metrics_gaps_and_stops_do_not_interpolate(self):
        events, _ = run_case(10, points=60, mixed=True)
        samples = [s for e in events if e['event'] == 'sample_batch' for s in e['payload']['samples']]
        self.assertEqual(6, sum(s['metrics']['cpu_process_pct']['value'] is not None for s in samples))
        self.assertEqual(2, sum(s['metrics']['mem_pss_kb']['value'] is not None for s in samples))
        self.assertEqual(1000, samples[10]['metric_timing']['cpu_process_pct']['effective_reported_interval_ms'])
        self.assertEqual(5000, samples[50]['metric_timing']['mem_pss_kb']['effective_reported_interval_ms'])
        self.assertTrue(all('battery_power_w' not in s['metrics'] for s in samples))
        _, gap = run_case(4, gap=True)
        self.assertEqual([7500], gap['virtual_send_periods_ms'])
        _, stopped = run_case(10, cancel=True)
        self.assertEqual((10, 'complete', 'user_stop'), (stopped['sample_count'], stopped['result']['status'], stopped['result']['reason']))
        _, lost = run_case(10, disconnect=True)
        self.assertEqual((10, 'failed'), (lost['sample_count'], lost['result']['status']))
        _, burst = run_case(10, burst=True)
        self.assertEqual([0], burst['virtual_send_periods_ms'])
        self.assertEqual(1950, burst['modeled_delivery_delay_ms']['max'])

    def config(self):
        return ExistingTcpConfig(TcpEndpoint.parse('192.0.2.50:65512'), 'connection-new')

    def test_w1_default_disabled_and_active_session_make_no_calls(self):
        client = HdcClient('fake', runner=lambda *a: self.fail('unexpected command'))
        self.assertEqual('disabled', TcpConnector(client).connect(self.config())['status'])
        self.assertEqual('rejected', TcpConnector(client, enabled=True).connect(self.config(), session_active=True)['status'])

    def test_w1_explicit_endpoint_verification_does_not_merge_usb_tcp_identity(self):
        calls = []
        def runner(argv, timeout, budget):
            calls.append(argv)
            text = 'Connect OK' if argv[-2] == 'tconn' else 'PHONE USB Connected synthetic hdc\n192.0.2.50:65512 TCP Connected synthetic hdc'
            return CommandResult(tuple(argv), 0, text, '')
        client = HarmonyAdapter.bounded('fake').client
        with patch('perfcollectharmony.hdc.bounded_runner', side_effect=runner):
            result = TcpConnector(client, enabled=True).connect(self.config())
        self.assertEqual('connected_target_observed', result['status'])
        self.assertTrue(result['new_session_required']); self.assertIsNone(result['physical_identity'])
        self.assertFalse(result['wifi_verified'])
        self.assertEqual(('fake', 'tconn', '192.0.2.50:65512'), calls[0])
        self.assertEqual(2, len(calls))

    def test_w1_timeout_auth_cancel_and_loss_invalidate_caches_without_retry(self):
        class Cache:
            def __init__(self): self.invalidated = []
            def invalidate(self, scope): self.invalidated.append(scope)
        for kind in ('timeout', 'unauthorized', 'cancel'):
            cache = Cache(); stop = threading.Event(); calls = []
            def runner(argv, timeout, budget):
                calls.append(argv)
                if kind == 'cancel': stop.set()
                return CommandResult(tuple(argv), -1 if kind == 'timeout' else 0,
                    '[Fail]Unauthorized' if kind == 'unauthorized' else 'Connect OK', '', timed_out=kind == 'timeout')
            connector = TcpConnector(HarmonyAdapter.bounded('fake').client, enabled=True, caches=(cache,))
            with patch('perfcollectharmony.hdc.bounded_runner', side_effect=runner):
                result = connector.connect(self.config(), stop)
            self.assertEqual('cancelled' if kind == 'cancel' else 'failed', result['status'])
            self.assertEqual(['connection-new'], cache.invalidated)
            self.assertEqual(1, len(calls))
            connector.observe(self.config(), {'status': 'complete', 'devices': []})
            self.assertEqual(2, len(cache.invalidated))

    def test_w1_precancel_and_unrecognized_ack_cannot_be_success(self):
        stop = threading.Event(); stop.set()
        connector = TcpConnector(HarmonyAdapter.bounded('fake').client, enabled=True)
        self.assertEqual('cancelled', connector.connect(self.config(), stop)['status'])
        with patch('perfcollectharmony.hdc.bounded_runner', return_value=CommandResult(('fake',), 0, 'arbitrary text', '')):
            self.assertEqual('failed', connector.connect(self.config())['status'])

    def test_portable_monitor_fixtures_are_repeatable_and_explicitly_synthetic(self):
        files = fixture_files()
        self.assertEqual(files, fixture_files())
        for data in files.values():
            self.assertEqual('synthetic', json.loads(data)['execution'])
        self.assertNotIn('battery-power.json', files)
        self.assertFalse(json.loads(files['chip-power-disabled.json'])['capability']['enabled'])

    def test_per_metric_history_is_bounded_and_eviction_does_not_invent_interval(self):
        seen = {}
        for index in range(MAX_TRACKED_METRICS + 10):
            metric_timing({str(index): {'value': 1}}, 1000, seen)
        self.assertEqual(MAX_TRACKED_METRICS, len(seen))
        timing = metric_timing({'0': {'value': 1}}, 2000, seen)['0']
        self.assertIsNone(timing['effective_reported_interval_ms'])
        self.assertEqual('first_observation_or_history_evicted', timing['history'])
