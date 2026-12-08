from dataclasses import replace
import hashlib
import json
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
from perfcollectharmony.core import CaptureHooks, CaptureRequest
from perfcollectharmony.device_info import DeviceInfoCache
from perfcollectharmony.hdc import HdcClient, CommandResult, parse_targets
from perfcollectharmony.observability import CaptureObservation, CURRENT_OBSERVATION
from perfcollectharmony.provenance import session_provenance, process_identity
from perfcollectharmony.wireless import TcpEndpoint, ExistingTcpConfig, assess_existing_tcp
from build_bridge_fixtures import bridge_fixture_files, fake_runner, build_bundle


def hooks(**kwargs):
    return replace(CaptureHooks(provenance=lambda c, k, s: session_provenance(object(), k, s),
        identity=lambda c, k, p: process_identity(object(), k, p)), **kwargs)


def request(**kwargs):
    return replace(CaptureRequest('bridge-test', 'PHONE', 'com.example.app',
        duration_s=0, chunk_rounds=2, max_batches=1), **kwargs)


class BridgeObservabilityTests(unittest.TestCase):
    def test_fixture_reproducibility_failure_mapping_and_plain_json(self):
        files = bridge_fixture_files()
        self.assertEqual(files, bridge_fixture_files())
        manifest = json.loads(files['manifest.json'])
        lifecycle = json.loads(files['lifecycle.json'])
        self.assertTrue(all(case['ordering_checked'] for case in lifecycle.values()))
        self.assertTrue(lifecycle['normal_stop']['session_end_emitted'])
        self.assertFalse(lifecycle['emit_failure']['session_end_emitted'])
        self.assertFalse(lifecycle['cleanup_failure']['session_end_emitted'])
        self.assertEqual('failed', lifecycle['timeout_after_stop']['result']['status'])
        for case in manifest['cases'].values():
            self.assertEqual(case['sha256'], hashlib.sha256(files[case['path']]).hexdigest())
            data = json.loads(files[case['path']])
            for phase in ('discover', 'preflight', 'apps'):
                self.assertIsInstance(data[phase]['evidence'], dict)
                if data[phase]['status'] == 'failed':
                    self.assertEqual(case['expected_failure_code'], data[phase]['failure']['code'])
            if case['expected_failure_code'] is not None:
                self.assertEqual(case['expected_failure_code'], data['collect_events'][-1]['payload']['failure']['code'])
                self.assertEqual(0, data['collect_result']['sample_count'])
        with tempfile.TemporaryDirectory() as temp:
            output = build_bundle(Path(temp) / 'bundle')
            with self.assertRaises(FileExistsError):
                build_bundle(output)

    def test_bounded_factory_shared_client_used_for_all_phases(self):
        calls = []
        def runner(argv, timeout, budget, *, stop_event=None):
            calls.append((argv, budget))
            return fake_runner('online')(argv, timeout)
        with patch('perfcollectharmony.hdc.bounded_runner', side_effect=runner):
            adapter = HarmonyAdapter.bounded('not-executed')
            adapter.hooks = hooks()
            adapter.discover(); adapter.preflight('PHONE', include_metadata=True); adapter.apps('PHONE')
            adapter.collect(request(), lambda event: None)
        self.assertTrue(calls)
        self.assertEqual({128, 65536, 2097152}, {budget for _, budget in calls})
        self.assertTrue(any(argv[-1].startswith('SP_daemon -N') for argv, _ in calls))
        self.assertTrue(any(argv[-1] == 'ps -ef' for argv, _ in calls))

    def test_transport_is_reported_not_inferred_from_key_or_state(self):
        targets = parse_targets('192.0.2.5:65512\nPHONE Connected\nPHONE2 USB Connected')
        self.assertEqual(['unknown', 'unknown', 'usb'], [t.transport for t in targets])
        adapter = HarmonyAdapter(HdcClient('fake', runner=lambda a, t: CommandResult(tuple(a), 0, '192.0.2.5:65512', '')))
        metadata = adapter.discover()['devices'][0]['metadata']
        self.assertIsNone(metadata['transport']['value'])
        self.assertIsNotNone(metadata['physical_identity']['reason'])

    def test_metadata_cache_only_reuses_display_data_and_invalidates_on_loss(self):
        calls = []; now = [0.0]; state = ['online']
        def runner(argv, timeout):
            calls.append(argv)
            return fake_runner(state[0])(argv, timeout)
        adapter = HarmonyAdapter(HdcClient('fake', runner=runner))
        cache = DeviceInfoCache(clock=lambda: now[0])
        options = dict(include_metadata=True, metadata_cache=cache, connection_scope='connection-1')
        first = adapter.preflight('PHONE', **options)
        self.assertEqual('synthetic-model', first['target']['metadata']['model']['value'])
        self.assertEqual('usb', first['target']['metadata']['transport']['value'])
        second = adapter.preflight('PHONE', **options)
        self.assertEqual('hit', second['target']['metadata']['cache']['status'])
        self.assertEqual(2, len([a for a in calls if a[-3:] == ('list', 'targets', '-v')]))
        self.assertEqual(3, len([a for a in calls if a[-1].startswith('param get')]))
        state[0] = 'offline'
        self.assertEqual('failed', adapter.preflight('PHONE', **options)['status'])
        state[0] = 'online'
        self.assertEqual('fresh', adapter.preflight('PHONE', **options)['target']['metadata']['cache']['status'])
        now[0] = 100
        self.assertEqual('fresh', adapter.preflight('PHONE', **options)['target']['metadata']['cache']['status'])

    def test_cache_scope_is_required_and_different_generation_is_fresh(self):
        adapter = HarmonyAdapter(HdcClient('fake', runner=fake_runner('online')))
        cache = DeviceInfoCache(max_entries=1)
        with self.assertRaises(ValueError):
            adapter.preflight('PHONE', include_metadata=True, metadata_cache=cache)
        for scope in ('one', 'two'):
            result = adapter.preflight('PHONE', include_metadata=True, metadata_cache=cache, connection_scope=scope)
            self.assertEqual('fresh', result['target']['metadata']['cache']['status'])
        self.assertEqual(1, len(cache._entries))

    def test_metadata_missing_value_has_reason_and_is_not_cached(self):
        def runner(argv, timeout):
            if argv[-1].startswith('param get'):
                return CommandResult(tuple(argv), 0, '', '')
            return fake_runner('online')(argv, timeout)
        adapter = HarmonyAdapter(HdcClient('fake', runner=runner)); cache = DeviceInfoCache()
        info = adapter.preflight('PHONE', include_metadata=True, metadata_cache=cache, connection_scope='one')
        self.assertEqual('ready', info['status'])
        self.assertEqual('empty_response', info['target']['metadata']['model']['reason'])
        self.assertEqual(0, len(cache._entries))

    def test_recorded_stop_waits_for_inflight_command_then_cleanup_and_return(self):
        observation = CaptureObservation(); stop = threading.Event(); mid = []
        def runner(argv, timeout):
            if argv[-1].startswith('SP_daemon -N'):
                observation.request_stop(stop)
                mid.append(observation.snapshot())
            return fake_runner('online')(argv, timeout)
        adapter = HarmonyAdapter(HdcClient('fake', runner=runner), hooks=hooks())
        events = []
        result = adapter.collect(request(max_batches=None), events.append, stop, observation=observation)
        trace = observation.snapshot()
        self.assertTrue(mid[0]['command_inflight'])
        last = trace['commands'][-1]
        self.assertLessEqual(trace['stop_requested_host_monotonic_ns'], last['finished_host_monotonic_ns'])
        self.assertLessEqual(last['finished_host_monotonic_ns'], trace['cleanup_finished_host_monotonic_ns'])
        self.assertLessEqual(trace['cleanup_finished_host_monotonic_ns'], trace['adapter_return_ready_host_monotonic_ns'])
        self.assertEqual(('complete', 'user_stop'), (result.status, result.reason))
        self.assertEqual('unverified', trace['remote_cleanup'])
        self.assertIsNone(events[-1]['payload']['backend_observation']['adapter_return_ready_host_monotonic_ns'])
        self.assertIsNone(CURRENT_OBSERVATION.get())

    def test_unrecorded_event_set_is_not_backdated_to_request_time(self):
        observation = CaptureObservation(); stop = threading.Event(); stop.set()
        adapter = HarmonyAdapter(HdcClient('fake', runner=fake_runner('online')), hooks=hooks())
        result = adapter.collect(request(), lambda event: None, stop, observation=observation)
        trace = observation.snapshot()
        self.assertEqual('cancelled', result.status)
        self.assertIsNone(trace['stop_requested_host_monotonic_ns'])
        self.assertIsNotNone(trace['stop_observed_host_monotonic_ns'])
        self.assertEqual(0, trace['command_count'])

    def test_emit_failure_retains_external_trace_and_never_sends_success(self):
        observation = CaptureObservation(); events = []; closed = []
        def emit(event):
            events.append(event)
            if event['event'] == 'sample_batch':
                raise OSError('synthetic storage failure')
        adapter = HarmonyAdapter(HdcClient('fake', runner=fake_runner('online')),
                                 hooks=hooks(cleanup=lambda: closed.append(True)))
        with self.assertRaises(OSError):
            adapter.collect(request(), emit, observation=observation)
        trace = observation.snapshot()
        self.assertEqual([True], closed)
        self.assertEqual('completed', trace['cleanup_status'])
        self.assertEqual('raised', trace['outcome'])
        self.assertIsNotNone(trace['adapter_raised_host_monotonic_ns'])
        self.assertIsNone(trace['adapter_return_ready_host_monotonic_ns'])
        self.assertFalse(any(e['event'] == 'session_end' for e in events))

    def test_cleanup_failure_is_recorded_and_fresh_call_does_not_reuse_trace(self):
        observation = CaptureObservation()
        def fail():
            raise OSError('synthetic cleanup failure')
        client = HdcClient('fake', runner=fake_runner('online'))
        adapter = HarmonyAdapter(client, hooks=hooks(cleanup=fail))
        with self.assertRaises(OSError):
            adapter.collect(request(), lambda event: None, observation=observation)
        self.assertEqual('failed', observation.snapshot()['cleanup_status'])
        adapter.hooks = hooks(); fresh = CaptureObservation()
        self.assertEqual('complete', adapter.collect(request(session_id='other'), lambda e: None, observation=fresh).status)
        with self.assertRaises(ValueError):
            adapter.collect(request(), lambda e: None, observation=observation)
        self.assertEqual('complete', fresh.snapshot()['outcome'])

    def test_command_summary_budget_and_launch_exception_remain_observable(self):
        observation = CaptureObservation(max_commands=1)
        adapter = HarmonyAdapter(HdcClient('fake', runner=fake_runner('online')), hooks=hooks())
        adapter.collect(request(), lambda e: None, observation=observation)
        trace = observation.snapshot()
        self.assertEqual(1, len(trace['commands']))
        self.assertEqual(trace['command_count'] - 1, trace['commands_omitted'])
        missing = CaptureObservation()
        adapter = HarmonyAdapter(HdcClient('fake', runner=fake_runner('tool_missing')), hooks=hooks())
        adapter.collect(request(), lambda e: None, observation=missing)
        self.assertEqual('tool_missing', missing.snapshot()['commands'][0]['failure']['code'])

    def test_w0_endpoint_validation_does_not_accept_commands_or_default_ports(self):
        self.assertEqual('192.0.2.50:65512', TcpEndpoint.parse('192.0.2.50:65512').connect_key)
        self.assertEqual('[2001:db8::1]:65512', TcpEndpoint.parse('[2001:db8::1]:65512').connect_key)
        for text in ('host:123', '192.0.2.5', '192.0.2.5:0', '192.0.2.5:65536',
                     '192.0.2.5:1;reboot', ' 192.0.2.5:12', '[fe80::1%eth0]:12'):
            with self.assertRaises(ValueError, msg=text):
                TcpEndpoint.parse(text)

    def test_w0_existing_tcp_snapshot_never_proves_wifi_or_reconnects(self):
        calls = []
        def runner(argv, timeout):
            calls.append(argv)
            return CommandResult(tuple(argv), 0, '192.0.2.50:65512 TCP Connected synthetic hdc', '')
        adapter = HarmonyAdapter(HdcClient('fake', runner=runner))
        config = ExistingTcpConfig(TcpEndpoint.parse('192.0.2.50:65512'), 'one')
        discovery = adapter.discover(); result = assess_existing_tcp(config, discovery)
        self.assertEqual('existing_target_observed', result['status'])
        self.assertIsNone(result['physical_link']); self.assertFalse(result['auto_reconnect'])
        self.assertEqual([('fake', 'list', 'targets', '-v')], calls)
        self.assertEqual('new_session_required', assess_existing_tcp(config, discovery, previous_scope='old')['status'])
        discovery['devices'][0]['transport'] = 'unknown'
        self.assertEqual('rejected', assess_existing_tcp(config, discovery)['status'])

    def test_w0_loss_duplicate_target_and_unknown_identity_never_merge(self):
        config = ExistingTcpConfig(TcpEndpoint.parse('192.0.2.50:65512'), 'one')
        self.assertEqual('unavailable', assess_existing_tcp(config, {'status': 'complete', 'devices': []})['status'])
        target = {'connect_key': config.endpoint.connect_key, 'transport': 'tcp', 'state': 'connected'}
        duplicate = {'status': 'complete', 'devices': [target, target]}
        self.assertEqual('ambiguous_duplicate_connect_key', assess_existing_tcp(config, duplicate)['reason'])

    def test_timeout_with_stop_request_reports_failure_not_an_immediate_stop(self):
        observation = CaptureObservation(); stop = threading.Event()
        def runner(argv, timeout):
            if argv[-1].startswith('SP_daemon -N'):
                observation.request_stop(stop)
                return fake_runner('timeout')(argv, timeout)
            return fake_runner('online')(argv, timeout)
        adapter = HarmonyAdapter(HdcClient('fake', runner=runner), hooks=hooks())
        result = adapter.collect(request(), lambda e: None, stop, observation=observation)
        trace = observation.snapshot(); last = trace['commands'][-1]
        self.assertEqual('failed', result.status)
        self.assertEqual('timeout', last['failure']['code'])
        self.assertLessEqual(trace['stop_requested_host_monotonic_ns'], last['finished_host_monotonic_ns'])
        self.assertIsNone(trace['verified_stop_upper_bound_seconds'])

    def test_concurrent_calls_share_client_without_sharing_observation_context(self):
        barrier = threading.Barrier(2); errors = []; traces = []
        def runner(argv, timeout):
            barrier.wait(3)
            return fake_runner('online')(argv, timeout)
        adapter = HarmonyAdapter(HdcClient('fake', runner=runner), hooks=hooks(read_device=lambda *a: {}))
        def capture(session):
            observation = CaptureObservation()
            try:
                adapter.collect(request(session_id=session), lambda e: None, observation=observation)
                traces.append(observation.snapshot())
            except BaseException as exc:
                errors.append(exc)
        workers = [threading.Thread(target=capture, args=(name,)) for name in ('one', 'two')]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(5)
        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertEqual([], errors)
        self.assertEqual({'one', 'two'}, {t['session_id'] for t in traces})
        self.assertEqual([1, 1], [t['command_count'] for t in traces])
        self.assertIsNone(CURRENT_OBSERVATION.get())

    def test_precapture_stop_request_cannot_be_reused_with_another_event(self):
        observation = CaptureObservation(); stop = threading.Event()
        observation.request_stop(stop)
        adapter = HarmonyAdapter(HdcClient('fake', runner=fake_runner('online')), hooks=hooks())
        with self.assertRaises(ValueError):
            adapter.collect(request(), lambda e: None, threading.Event(), observation=observation)
        result = adapter.collect(request(), lambda e: None, stop, observation=observation)
        self.assertEqual('cancelled', result.status)
        with self.assertRaises(RuntimeError):
            observation.request_stop(stop)
