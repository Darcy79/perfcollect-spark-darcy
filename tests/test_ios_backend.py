import sys
from pathlib import Path
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'collector'))
from ios_backend import IOSBackend


class IOSBridgeTests(unittest.TestCase):
    def test_gpu_option_is_explicit_bounded_and_resets_between_plans(self):
        from platform_capture import IOS_NETWORK_PROFILE,IOS_STREAM_PROFILE
        backend=IOSBackend(self.adapter,self.request_type,capture_profile=IOS_NETWORK_PROFILE)
        self.assertFalse(backend._include_gpu)
        profile=next(p for p in backend.capture_profiles if p['id']==IOS_NETWORK_PROFILE)
        self.assertEqual(profile['options'][0]['id'],'include_gpu')
        for invalid in ({'include_gpu':1},{'include_gpu':'true'},{'other':True},None):
            with self.assertRaises(ValueError):backend.set_capture_options(invalid)
        backend.set_capture_options({'include_gpu':True})
        self.assertTrue(backend._include_gpu)
        self.assertIn('设备/引擎',backend.capture_notice)
        backend.set_capture_options({})
        self.assertFalse(backend._include_gpu)
        backend.set_capture_options({'include_gpu':True})
        backend.set_capture_profile(IOS_STREAM_PROFILE)
        self.assertFalse(backend._include_gpu)
        with self.assertRaises(ValueError):backend.set_capture_options({'include_gpu':True})

    def test_gpu_uses_existing_combined_transport_only_when_selected(self):
        from platform_capture import IOS_NETWORK_PROFILE
        backend=IOSBackend(self.adapter,self.request_type,capture_profile=IOS_NETWORK_PROFILE)
        backend._stream_injected=False;backend.configure_capture_output('synthetic/report.jsonl')
        transport=Mock();factory=Mock();factory.return_value.collect.return_value={'status':'complete'}
        with patch.dict(sys.modules,{'perfcollectios':SimpleNamespace(IOSAdapter=factory),
                'perfcollectios.combined_stream':SimpleNamespace(CombinedTransport=transport)}),patch('platform_evidence.publish_archive'):
            backend.set_capture_options({'include_gpu':True})
            backend.collect('s','d','a',Mock(),Mock())
            transport.assert_called_once_with(Path('synthetic'),include_gpu=True,max_points=72,duration_s=15,include_network=True)
            transport.reset_mock();backend.set_capture_options({})
            backend.collect('s','d','a',Mock(),Mock())
            self.assertFalse(transport.call_args.kwargs['include_gpu'])

    def test_environment_failure_blocks_all_device_calls_and_is_cached(self):
        checker = Mock(return_value={'ok': False, 'static_ready': False,
            'host': {'executable': 'fixture/python.exe'},
            'issues': [{'code': 'required_distribution_missing', 'name': 'pymobiledevice3'}]})
        backend = IOSBackend(self.adapter, self.request_type, environment_checker=checker)
        for call in (backend.devices, backend.devices, lambda: backend.apps('phone'),
                     lambda: backend.collect('s', 'phone', 'com.app', Mock(), Mock())):
            with self.assertRaisesRegex(RuntimeError, '不是未检测到手机.*pymobiledevice3'):
                call()
        checker.assert_called_once_with(additional_requirements=('openpyxl',))
        self.adapter.discover.assert_not_called()
        self.adapter.apps.assert_not_called()
        self.adapter.collect.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, 'start_perfcollect.bat'):
            backend.devices()
        snapshot = backend.environment_info()
        snapshot['ok'] = True
        self.assertFalse(backend.environment_info()['ok'])

    def test_environment_reset_and_preflight_recheck_without_readiness_promotion(self):
        checker = Mock(return_value={'ok': True, 'static_ready': True})
        backend = IOSBackend(self.adapter, self.request_type, environment_checker=checker)
        self.adapter.discover.return_value = {'ok': True, 'devices': [{'serial': 'phone', 'state': 'synthetic'}]}
        self.assertFalse(backend.devices()[0]['performance_ready'])
        checker.return_value = {'ok': False, 'static_ready': False, 'issues': [{'code': 'sdk_source_contract_failed'}]}
        with self.assertRaisesRegex(RuntimeError, 'sdk_source_contract_failed'):
            backend.prepare('phone')
        self.adapter.preflight.assert_not_called()
        backend.reset()
        self.assertIsNone(backend.environment_info())

    def setUp(self):
        self.adapter = Mock(transport=SimpleNamespace(execution='synthetic'))
        self.request_type = Mock()
        self.request_type.interactive.return_value = 'request'
        self.backend = IOSBackend(self.adapter, self.request_type)

    def test_fixture_identity_is_never_promoted_to_real_device(self):
        devices = [{'serial': 'fixture', 'state': 'synthetic', 'execution': 'synthetic'}]
        self.adapter.discover.return_value = {'ok': True, 'devices': devices}
        self.assertEqual(self.backend.devices()[0]['state'], 'synthetic')
        self.assertFalse(self.backend.devices()[0]['performance_ready'])
        self.assertEqual(self.backend.execution, 'synthetic')

    def test_unavailable_discovery_and_preflight_are_explicit_failures(self):
        failure = {'ok': False, 'code': 'tool_unavailable', 'reason': 'SDK missing'}
        self.adapter.discover.return_value = failure
        self.adapter.preflight.return_value = failure
        for call in (self.backend.devices, lambda: self.backend.prepare('fixture')):
            with self.assertRaisesRegex(RuntimeError, 'tool_unavailable: SDK missing'):
                call()

    def test_collect_maps_request_and_keeps_same_callback_and_stop(self):
        emit, stop = object(), object()
        self.backend.collect('session', 'device', 'bundle', emit, stop)
        self.request_type.interactive.assert_called_once_with('session', 'device', 'bundle', event_budget=100000,
            max_batches=10000, preflight_timeout_s=30, first_batch_timeout_s=30, read_timeout_s=30)
        self.adapter.collect.assert_called_once_with('request', emit, stop)

    def test_explicit_bounded_profile_limits_public_request_to_one_batch(self):
        backend = IOSBackend(self.adapter, self.request_type, capture_profile='sdk_standard_paced_bounded')
        backend.collect('session', 'device', 'bundle', object(), object())
        self.assertEqual(self.request_type.interactive.call_args.kwargs['max_batches'], 1)
        self.assertEqual(backend.event_capacity_profile, 'sdk_standard_paced_bounded')
        with self.assertRaises(ValueError):
            IOSBackend(self.adapter, self.request_type, capture_profile='unbounded')

    def test_stream_mode_requires_output_and_forwards_time_window_request(self):
        from unittest.mock import patch
        backend=IOSBackend(self.adapter,self.request_type,capture_profile='sdk_standard_paced_stream')
        with self.assertRaisesRegex(RuntimeError,'证据目录'):
            backend.collect('s','d','a',Mock(),Mock())
        backend.configure_capture_output('synthetic/report.jsonl')
        self.adapter.collect.return_value={'status':'complete'}
        with patch('platform_evidence.publish_archive') as publish:
            result=backend.collect('s','d','a',Mock(),Mock())
        self.assertEqual(result['status'],'complete')
        self.assertEqual(self.request_type.interactive.call_args.kwargs['max_batches'],120)
        self.assertEqual(backend.event_capacity_profile,'sdk_standard_paced_stream')
        publish.assert_called_once()

    def test_production_discovery_is_selectable_but_not_performance_ready(self):
        self.backend.execution = 'device_capture'
        self.adapter.discover.return_value = {'ok':True, 'devices':[{'device_id':'phone', 'state':'discovered'}]}
        device = self.backend.devices()[0]
        self.assertEqual(device['state'], 'device')
        self.assertEqual(device['serial'], 'phone')
        self.assertEqual(device['discovery_state'], 'discovered')
        self.assertFalse(device['performance_ready'])

    def test_discovery_reads_paired_model_without_application_lookup(self):
        self.backend.execution = 'device_capture'
        self.adapter.discover.return_value = {'ok':True, 'devices':[{'device_id':'private-key', 'state':'discovered'}]}
        runner = Mock()
        self.adapter.transport.discovery = SimpleNamespace(runner=runner)
        runner.run.return_value = {'data':{'device':{'device_id':'private-key','model':'TestPhone1,1'}}}
        for _ in range(2):
            self.assertEqual(self.backend.devices()[0]['model'], 'TestPhone1,1')
        self.assertEqual(runner.run.call_count, 1)
        self.assertEqual(runner.run.call_args.args[:3], ('trust_status','private-key',None))

    def test_public_stream_constructs_cpu_enabled_transport_without_extra_request(self):
        from unittest.mock import patch
        backend=IOSBackend(self.adapter,self.request_type,capture_profile='sdk_standard_paced_stream')
        backend._stream_injected=False
        backend.configure_capture_output('synthetic/report.jsonl')
        transport=Mock()
        live=Mock()
        live.collect.return_value={'status':'complete'}
        factory=Mock(return_value=live)
        modules={'perfcollectios':SimpleNamespace(IOSAdapter=factory),
                 'perfcollectios.stream_transport':SimpleNamespace(PersistentSysmonTransport=transport)}
        with patch.dict(sys.modules,modules), patch('platform_evidence.publish_archive'):
            backend.collect('s','d','a',Mock(),Mock())
        transport.assert_called_once_with(Path('synthetic'),max_points=120,duration_s=60,
                                           interval_ms=1000,include_cpu=True,
                                           include_process_memory=True,include_process_io=True)
        factory.assert_called_once_with(transport.return_value)
        self.assertEqual(self.request_type.interactive.call_count,1)
        self.assertIn('CPU',backend.capture_notice)
        self.assertEqual(backend.default_capture_window['rounds'],120)

    def test_preflight_metadata_and_target_gate(self):
        self.adapter.preflight.return_value = {'ok':True, 'device':{'model':'iPhone-model','os_version':'16.7'}}
        self.backend.prepare('phone')
        self.assertEqual(self.backend.device_info('phone')['system_version'], '16.7')
        self.adapter.preflight.return_value = {'ok':False, 'code':'target_not_debuggable', 'reason':'denied'}
        with self.assertRaisesRegex(RuntimeError, 'target_not_debuggable'):
            self.backend.validate_target('phone','com.test.app',None)
        self.backend.reset()
        self.assertIsNone(self.backend.device_info('phone'))

    def test_short_stream_remains_explicitly_available(self):
        backend=IOSBackend(self.adapter,self.request_type,capture_profile='sdk_standard_paced_stream',stream_window='short')
        self.assertEqual(backend.default_capture_window['rounds'],3)
        self.assertEqual(backend.default_capture_window['timeout_s'],15)
        with self.assertRaises(ValueError):
            IOSBackend(self.adapter,self.request_type,capture_profile='sdk_standard_paced_stream',stream_window='infinite')

    def test_graphics_profile_switch_preserves_short_sysmon_option(self):
        from platform_capture import IOS_GRAPHICS_PROFILE,IOS_STREAM_PROFILE
        backend=IOSBackend(self.adapter,self.request_type,capture_profile=IOS_STREAM_PROFILE,stream_window='short')
        self.assertIn('3',backend.capture_profiles[0]['start_label'])
        backend.set_capture_profile(IOS_GRAPHICS_PROFILE)
        self.assertEqual(backend.default_capture_window['duration_s'],10)
        self.assertEqual(backend.event_capacity_profile,IOS_GRAPHICS_PROFILE)
        backend.set_capture_profile(IOS_STREAM_PROFILE)
        self.assertEqual(backend.default_capture_window['rounds'],3)
        with self.assertRaises(ValueError):backend.set_capture_profile('unbounded')

    def test_graphics_context_checks_do_not_require_sysmon_preflight(self):
        from platform_capture import IOS_GRAPHICS_PROFILE
        backend=IOSBackend(self.adapter,self.request_type,capture_profile=IOS_GRAPHICS_PROFILE)
        backend._stream_injected=False
        discovery=Mock()
        discovery.preflight.return_value={'ok':True,'device':{'model':'fixture','os_version':'26'}}
        self.adapter.transport.discovery=discovery
        backend.prepare('d');backend.validate_target('d','a',Mock())
        self.assertEqual(discovery.preflight.call_count,2)
        self.adapter.preflight.assert_not_called()
        self.assertEqual(backend.device_info('d')['system_version'],'26')

    def test_graphics_constructs_own_transport_and_keeps_stream_archive(self):
        from platform_capture import IOS_GRAPHICS_PROFILE
        backend=IOSBackend(self.adapter,self.request_type,capture_profile=IOS_GRAPHICS_PROFILE)
        backend._stream_injected=False;backend.configure_capture_output('synthetic/report.jsonl')
        transport=Mock();factory=Mock();factory.return_value.collect.return_value={'status':'complete'}
        with patch.dict(sys.modules,{'perfcollectios':SimpleNamespace(IOSAdapter=factory),
                'perfcollectios.graphics_stream':SimpleNamespace(GraphicsTransport=transport)}), patch('platform_evidence.publish_archive'):
            backend.collect('s','d','a',Mock(),Mock())
        transport.assert_called_once_with(Path('synthetic'),max_points=12,duration_s=10)
        self.assertEqual(self.request_type.interactive.call_args.kwargs['max_batches'],12)
