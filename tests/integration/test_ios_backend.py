import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from perfcollect.adapters.ios.ios_backend import IOSBackend


class IOSDeviceSpecificationTests(unittest.TestCase):
    def test_nominal_ram_catalog_stays_local(self):
        from perfcollect.adapters.ios.ios_device_specs import nominal_ram, _RAM_GB
        # 型号表默认留空：不写具体机型，也不暴露素材来源设备。
        self.assertEqual(_RAM_GB, {})
        for model in (None, {}, 'unknown', 'synthetic,1', ' synthetic,1'):
            self.assertEqual(nominal_ram(model), {})


class IOSBridgeTests(unittest.TestCase):
    def test_known_wifi_endpoint_recovers_on_next_scan_after_identity_timeout(self):
        from contextlib import nullcontext
        import perfcollect.adapters.ios.ios_wireless_workspace as wireless
        from platform_paths import platform_root, use_backend_source
        use_backend_source(platform_root('ios'), 'perfcollectios')
        workspace = wireless.IOSWirelessWorkspace()
        workspace.next_discovery = float('inf')
        transport = Mock()
        transport.revalidate_connection.side_effect = [
            {'ok': False, 'code': 'timeout'},
            {'ok': True, 'paired': True, 'device': {'device_id': 'phone', 'model': 'test'}}]
        backend = Mock()
        backend.adapter.transport = transport
        with patch.object(wireless, 'known_endpoints', return_value={'phone': {'host': 'localhost', 'port': 1234}}), \
             patch.object(wireless.socket, 'create_connection', return_value=nullcontext()), \
             patch.object(wireless, 'remote_backend', return_value=backend), patch.object(wireless, 'remember_endpoint'):
            self.assertEqual(workspace._devices(), [])
            self.assertEqual(workspace._devices()[0]['identity'], 'phone')
            self.assertEqual(workspace._devices()[0]['identity'], 'phone')
        self.assertEqual(transport.revalidate_connection.call_count, 2)


    def test_environment_failure_blocks_all_device_calls_and_is_cached(self):
        checker = Mock(return_value={'ok': False, 'static_ready': False,
            'host': {'executable': 'fixture/python.exe'},
            'issues': [{'code': 'required_distribution_missing', 'name': 'pymobiledevice3'}]})
        backend = IOSBackend(self.adapter, environment_checker=checker)
        for call in (backend.devices, backend.devices, lambda: backend.apps('phone'),
                     lambda: backend.validate_target('phone','com.app',Mock())):
            with self.assertRaisesRegex(RuntimeError, '不是未检测到手机.*pymobiledevice3'):
                call()
        checker.assert_called_once_with(additional_requirements=('openpyxl',))
        self.adapter.discover.assert_not_called()
        self.adapter.apps.assert_not_called()
        self.adapter.collect.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, 'PerfCollect.exe'):
            backend.devices()
        snapshot = backend.environment_info()
        snapshot['ok'] = True
        self.assertFalse(backend.environment_info()['ok'])

    def test_environment_reset_and_preflight_recheck_without_readiness_promotion(self):
        checker = Mock(return_value={'ok': True, 'static_ready': True})
        backend = IOSBackend(self.adapter, environment_checker=checker)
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
        self.backend = IOSBackend(self.adapter)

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

    def test_only_host_mux_failure_suggests_apple_devices(self):
        evidence = {'worker_error_type': 'ConnectionFailedToUsbmuxdError'}
        self.adapter.discover.return_value = {'ok': False, 'code': 'device_unavailable',
                                              'reason': 'connection failed', 'evidence': evidence}
        with self.assertRaisesRegex(RuntimeError, 'Apple 设备服务'):
            self.backend.devices()
        evidence['worker_error_type'] = 'ConnectionFailedError'
        with self.assertRaisesRegex(RuntimeError, 'device_unavailable: connection failed'):
            self.backend.devices()
        self.adapter.discover.return_value = {'ok': True, 'devices': []}
        self.assertEqual(self.backend.devices(), [])


    def test_production_discovery_is_selectable_but_not_performance_ready(self):
        self.backend.execution = 'device_capture'
        self.adapter.discover.return_value = {'ok':True, 'devices':[{'device_id':'phone', 'state':'discovered'}]}
        device = self.backend.devices()[0]
        self.assertEqual(device['state'], 'device')
        self.assertEqual(device['serial'], 'phone')
        self.assertEqual(device['discovery_state'], 'discovered')
        self.assertEqual(device['identity'], 'phone')
        self.adapter.discover.return_value = {'ok': True, 'devices': [
            {'device_id': 'phone', 'connection_key': key, 'transport': kind,
             'state': 'discovered', 'model': 'iPhone'}
            for kind, key in [('usb', 'usb-key'), ('wifi', 'wifi-key')]]}
        endpoints = self.backend.devices()
        self.assertEqual([row['identity'] for row in endpoints], ['phone', 'phone'])
        self.assertEqual([row['serial'] for row in endpoints], ['usb-key', 'wifi-key'])
        self.assertFalse(device['performance_ready'])

    def test_discovery_reads_paired_model_without_application_lookup(self):
        self.backend.execution = 'device_capture'
        self.adapter.discover.return_value = {'ok':True, 'devices':[{'device_id':'private-key', 'state':'discovered'}]}
        runner = Mock()
        self.adapter.transport.discovery = SimpleNamespace(runner=runner)
        def paired_model(operation, serial, app, stop, timeout):
            if timeout < 4:
                raise TimeoutError('Cold model lookup exceeded deadline')
            return {'data':{'device':{'device_id':serial,'model':'TestPhone1,1'}}}
        runner.run.side_effect = paired_model
        for _ in range(2):
            self.assertEqual(self.backend.devices()[0]['model'], 'TestPhone1,1')
        self.assertEqual(runner.run.call_count, 1)
        self.assertEqual(runner.run.call_args.args[:3], ('trust_status','private-key',None))

    def test_revalidate_connection_preserves_selected_network_and_metadata(self):
        from platform_paths import platform_root, use_backend_source
        use_backend_source(platform_root('ios'), 'perfcollectios')
        from perfcollectios.pmd_transport import PymobiledeviceTransport
        runner = Mock(connection_type='Network', execution='synthetic')
        device = {'device_id': 'phone', 'transport': 'network', 'paired': True}
        runner.run.return_value = {'data': {'device': device, 'paired': True}}
        self.adapter.transport = PymobiledeviceTransport(runner, connection_type='Network')
        self.backend._device_info['phone'] = {'ram_total_bytes': 8 << 30, 'metadata': device}
        before = self.backend.device_info('phone')
        self.assertEqual(self.backend.revalidate_connection('phone'), 'phone')
        self.assertEqual(runner.run.call_args.args[:3], ('trust_status', 'phone', None))
        self.assertEqual(self.backend.device_info('phone'), before)
        self.adapter.preflight.assert_not_called()
        self.adapter.apps.assert_not_called()
        for change in ({'transport': 'usb'}, {'device_id': 'other'}, {'paired': False}):
            runner.run.return_value = {'data': {'device': device | change, 'paired': True}}
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.backend.revalidate_connection('phone')
            self.assertEqual(self.backend.device_info('phone'), before)
        self.adapter.transport.connection_type = 'USB'
        runner.run.reset_mock()
        with self.assertRaisesRegex(RuntimeError, '连接方式已变更'):
            self.backend.revalidate_connection('phone')
        runner.run.assert_not_called()

    def test_prepare_copies_only_current_devices_ram_and_preserves_unknown(self):
        self.backend._adapter_injected=False
        prepare=Mock()
        self.adapter.transport.prepare_workspace=prepare
        for size in (8 << 30,None):
            device={'device_id':'example','ram_total_bytes':size,'cpu_count':6,'screen_resolution':'1000x2000',
                'fields':{'ram_total_bytes':{'value':size,'availability':'supported' if size else 'unknown'},
                          'network_status':{'value':'wifi_link_active','availability':'supported' if size else 'unknown',
                                            'semantics':'wifi_link_state_only'}}}
            prepare.return_value={'ok':True,'paired':True,'device':device,
                'apps_error':{'code':'service_unavailable','reason':'catalog unavailable'}}
            with patch.object(self.backend,'_check_environment'), patch('perfcollect.adapters.ios.ios_backend.nominal_ram', return_value={'ram_nominal_gb':8,'ram_nominal_source':'https://example.test/spec'}):
                self.assertEqual(self.backend.prepare('example'),'example')
            self.assertEqual(prepare.call_args.args[0],'example')
            self.assertEqual(self.backend.device_info('example')['apps_error']['code'],'service_unavailable')
            self.assertEqual(self.backend.device_info('example')['ram_total_bytes'],size)
            self.assertEqual(self.backend.device_info('example')['ram_nominal_gb'],8)
            self.assertEqual(self.backend.device_info('example')['cpu_count'],6)
            self.assertEqual(self.backend.device_info('example')['screen_resolution'],'1000x2000')
            self.assertEqual(self.backend.device_info('example')['network_state']['state'],
                             'wifi_link_active' if size else 'unknown')
            if size:self.assertEqual(self.backend.device_info('example')['network_state']['display_label'],'Wi-Fi 链路已连接')
        self.assertEqual(prepare.call_count,2)
        for value,semantics,expected in (
                ('cellular','cellular_traffic_with_wifi_unassociated','移动网络'),
                ('wifi_associated','wifi_association_only','Wi-Fi 已连接'),
                ('wifi_not_associated','wifi_association_only','Wi-Fi 未连接'),
                ('wifi','paired_usbmux_network_transport','Wi-Fi'),
                ('wifi_associated','driver_properties_only','网络未获取')):
            device['fields']['network_status']={'value':value,'semantics':semantics,'availability':'supported'}
            with patch.object(self.backend,'_check_environment'):
                self.backend.prepare('example')
            info=self.backend.device_info('example')
            self.assertEqual(info.get('network_state',{}).get('display_label'),expected)
            self.assertNotIn('radio_technology',info.get('network_state',{}))

    def test_preparation_uses_usb_and_direct_app_prompt(self):
        from perfcollect.adapters.ios.ios_workspace import IOS_CAPTURE_POLICY
        self.assertEqual(IOS_CAPTURE_POLICY.connection_label,'USB')
        self.assertEqual(IOS_CAPTURE_POLICY.target_prompt,'请选择应用，并保持被测场景在手机前台。')
