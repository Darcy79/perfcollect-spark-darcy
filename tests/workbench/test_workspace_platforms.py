import os
import unittest
from unittest.mock import Mock

from perfcollect.workbench.workspace import Preparation
from perfcollect.adapters.workspace_platforms import WorkspacePlatform, PreparationCapabilities


class WorkspacePlatformTests(unittest.TestCase):
    def test_ios_wireless_setup_releases_prepared_lease_if_endpoint_cannot_be_saved(self):
        from unittest.mock import patch
        import perfcollect.adapters.ios.ios_wireless_workspace as wireless
        endpoint = {'host': '192.0.2.12', 'port': 50100}
        with patch.object(wireless, 'wireless_python', return_value=Mock(is_file=lambda: True)), \
             patch.object(wireless, 'known_endpoints', return_value={'phone': endpoint}), \
             patch.object(wireless, 'verified_device', return_value={'device_id': 'phone'}), \
             patch.object(wireless, 'remote_backend') as factory, \
             patch.object(wireless, 'remember_endpoint', side_effect=OSError('cache')):
            with self.assertRaisesRegex(OSError, 'cache'):
                wireless.IOSWirelessWorkspace().setup('phone', 'phone')
            factory.return_value.prepare.assert_called_once_with('phone')
            factory.return_value.close_warmup.assert_called_once_with()

    def test_usb_attachment_refreshes_ios_once_and_discards_detached_result(self):
        from threading import Event
        from unittest.mock import patch
        import perfcollect.adapters.ios.ios_wireless_workspace as wireless
        workspace = wireless.IOSWirelessWorkspace()
        row = {'serial': 'phone', 'transport': 'usb', 'state': 'device'}
        release = Event()
        endpoint = {'host': '192.0.2.10', 'port': 50000}
        def observe(serial):
            self.assertTrue(release.wait(2))
            return {serial: endpoint}
        with patch.object(wireless, 'wireless_python', return_value=Mock(is_file=lambda: True)), \
             patch.object(wireless, 'discover_routes', side_effect=observe) as discover, \
             patch.object(wireless, 'remember_endpoint') as remember:
            workspace.observe_usb([row])
            first = workspace.usb_observations['phone']
            workspace.observe_usb([row])
            self.assertIs(workspace.usb_observations['phone'], first)
            workspace.observe_usb([])
            release.set()
            first.result(timeout=2)
            remember.assert_not_called()
            workspace.observe_usb([row])
            workspace.usb_observations['phone'].result(timeout=2)
            remember.assert_called_once_with('phone', endpoint)
            self.assertEqual(discover.call_count, 2)

    def test_harmony_usb_setup_prepares_verified_wireless_target(self):
        from perfcollect.adapters.builtin_platforms import BuiltinBackends, builtin_platforms
        backend = Mock()
        registry = builtin_platforms(BuiltinBackends(harmony_factory=lambda: backend))
        backend.prepare_usb_wireless.return_value = '192.0.2.2:50000'
        registry['harmonyos'].prepare('USB', True, 'identity')
        backend.prepare_usb_wireless.assert_called_once_with('USB', 'identity')
        backend.prepare.assert_called_once_with('192.0.2.2:50000', expected_identity='identity')
        backend.connect_endpoint.assert_not_called()

    def test_ios_scans_both_transports_and_returns_usb_while_wifi_is_pending(self):
        from threading import Event
        from unittest.mock import patch
        from perfcollect.adapters.builtin_platforms import BuiltinBackends, builtin_platforms
        import perfcollect.adapters.ios.ios_wireless_workspace as wireless

        wifi_started, finish_wifi = Event(), Event()
        usb = {'serial': 'test-phone', 'transport': 'usb'}
        wifi = {'serial': 'remote-pairing:test-phone', 'transport': 'wifi'}
        def scan_wifi():
            wifi_started.set()
            if not finish_wifi.wait(3):
                raise AssertionError('USB discovery was blocked by Wi-Fi')
            return [wifi]
        def scan_usb():
            self.assertTrue(wifi_started.wait(3))
            return [usb]
        backends = BuiltinBackends()
        backends.ios = Mock()
        backends.ios.devices.side_effect = scan_usb
        router = wireless.IOSWirelessWorkspace()
        with patch.object(wireless, 'IOSWirelessWorkspace', return_value=router), \
             patch.object(wireless, 'wireless_python', return_value=Mock(is_file=lambda: True)), \
             patch.object(router, '_devices', side_effect=scan_wifi) as scan:
            registry = builtin_platforms(backends)
            try:
                self.assertEqual(registry['ios'].devices(), [usb])
                pending = router.start_probe()
                self.assertEqual(scan.call_count, 1)
            finally:
                finish_wifi.set()
            self.assertEqual(pending.result(timeout=3), [wifi])
            self.assertEqual(router.recent_rows(), [wifi])
            backends.ios.devices.side_effect = lambda: []
            self.assertEqual(registry['ios'].devices(), [wifi])

    def test_application_scenes_are_platform_owned_and_snapshots_are_isolated(self):
        prep = Preparation(Mock())
        snapshot = prep.snapshot()
        scenes = snapshot['platforms']['android']['application_scenes']
        self.assertEqual(scenes[0]['process_pattern'], 'appbrand')
        self.assertEqual(snapshot['platforms']['harmonyos']['application_scenes'][0]['kind'], 'auto_game')
        self.assertIn('process', snapshot['platforms']['harmonyos']['target_modes'])
        self.assertEqual(snapshot['platforms']['ios']['application_scenes'], [])
        self.assertEqual(snapshot['platforms']['ios']['target_modes'], ['application'])
        scenes[0]['package'] = 'changed'
        self.assertEqual(prep.snapshot()['platforms']['android']['application_scenes'][0]['package'], 'com.tencent.mm')
        with self.assertRaises(ValueError):
            PreparationCapabilities(application_scenes=(('com.app', 'App', '', 'guessed'),))

    def test_empty_device_guidance_only_asks_for_the_current_device_action(self):
        prep = Preparation(Mock())
        online = {'serial': 'ready', 'state': 'device'}
        locked = {'serial': 'locked', 'state': 'unauthorized'}
        for platform, registration in prep.platforms.items():
            with self.subTest(platform=platform):
                self.assertEqual(registration.discovery_message([]), registration.connection_prompt)
                self.assertEqual(registration.discovery_message([locked]), registration.connection_prompt)
                self.assertEqual(registration.discovery_message([locked, online]), registration.discovery_message([online]))
                self.assertNotEqual(registration.discovery_message([online]), registration.connection_prompt)
        for platform in ('android', 'harmonyos'):
            prompt = prep.platforms[platform].connection_prompt
            self.assertIn('USB 调试', prompt)
            self.assertIn('允许', prompt)
        ios = prep.platforms['ios']
        for word in ('iPhone', 'iPad', '解锁', '信任'):
            self.assertIn(word, ios.connection_prompt)
        self.assertNotIn('开发者模式', ios.connection_prompt)
        self.assertNotIn('信任', ios.discovery_message([online]))
        self.assertTrue(prep.set_platform('ios')[0])
        self.assertTrue(prep.set_platform('android')[0])
        prep.backends.android_instance = Mock()
        prep.backends.android_instance.devices.side_effect = [[], [locked], [locked, online], []]
        for expected in (False, False, True, False):
            prep.refresh()
            snapshot = prep.snapshot()
            self.assertFalse(snapshot['discovery_pending'])
            self.assertEqual(snapshot['message'], '请选择Android设备。' if expected else snapshot['connection_prompt'])

    def test_ios_registration_uses_own_backend_and_common_capture(self):
        backend = Mock()
        backend.devices.return_value = [{'serial': 'IOS-FIXTURE', 'state': 'device'}]
        backend.prepare.return_value = 'IOS-FIXTURE'
        factory = Mock(return_value=backend)
        prep = Preparation(Mock(), ios_factory=factory)
        factory.assert_not_called()
        self.assertTrue(prep.set_platform('ios')[0])
        prep.refresh()
        self.assertEqual(prep.snapshot()['devices'][0]['serial'], 'IOS-FIXTURE')
        factory.assert_called_once_with()
        self.assertIsNone(prep.backends.android_instance)
        self.assertIsNone(prep.platforms['ios'].prepare_error(True))
        self.assertTrue(prep.choose('IOS-FIXTURE')[0])
        self.assertTrue(prep.ready.wait(2))
        from unittest.mock import patch
        with patch('perfcollect.adapters.platform_workspace.run_platform_capture') as capture:
            prep.platforms['ios'].capture(prep.web, prep.serial, Mock())
        self.assertEqual(capture.call_args.kwargs['platform'], 'ios')
        self.assertIs(capture.call_args.args[2], backend)

    def test_platform_switch_wakes_discovery_without_device_io(self):
        registration = self.registration()
        prep = Preparation(Mock(), platforms={'demo': registration})
        self.assertFalse(prep.discovery_wake.is_set())
        self.assertTrue(prep.set_platform('demo')[0])
        self.assertTrue(prep.discovery_wake.is_set())
        registration.devices.assert_not_called()

    def registration(self):
        return WorkspacePlatform(devices=Mock(return_value=[{'serial': 'FAKE'}]),
            prepare=Mock(return_value='READY'), reset=Mock(), capture=Mock(),
            discovery_message=lambda devices: 'registered devices', wireless_error='unsupported transport')

    def test_injected_registry_discovers_and_prepares_without_android(self):
        registration = self.registration()
        prep = Preparation(Mock(), platforms={'demo': registration})
        self.assertTrue(prep.set_platform('demo')[0])
        prep.refresh()
        self.assertEqual(prep.snapshot()['devices'], [{'serial': 'FAKE'}])
        self.assertEqual(prep.snapshot()['message'], 'registered devices')
        self.assertTrue(prep.choose('FAKE', expected_identity='identity')[0])
        self.assertTrue(prep.ready.wait(2))
        registration.prepare.assert_called_once_with('FAKE', False, 'identity')
        self.assertEqual(prep.serial, 'READY')
        self.assertIsNone(prep.backends)

    def test_transport_rejected_by_registration_before_preparation(self):
        registration = self.registration()
        prep = Preparation(Mock(), platforms={'demo': registration})
        prep.set_platform('demo')
        self.assertEqual(prep.choose('FAKE', wireless=True), (False, 'unsupported transport'))
        registration.prepare.assert_not_called()
        self.assertFalse(prep.busy)

    def test_registry_controls_available_platforms(self):
        prep = Preparation(Mock(), platforms={'android': self.registration()})
        self.assertFalse(prep.set_platform('harmonyos')[0])
        self.assertIsNone(prep.backends)

    def test_capabilities_describe_builtins_without_loading_devices(self):
        prep = Preparation(Mock())
        snapshot = prep.snapshot()
        self.assertEqual(snapshot['capabilities']['connection_modes'], ['usb', 'wifi_setup'])
        self.assertEqual(snapshot['platforms']['harmonyos']['connection_modes'], ['usb', 'wifi', 'wifi_setup', 'wifi_endpoint'])
        self.assertEqual(snapshot['platforms']['ios']['connection_modes'], ['usb', 'wifi', 'wifi_setup'])
        self.assertIsNone(prep.backends.ios)
        self.assertIsNone(prep.backends.android_instance)
        self.assertIsNone(prep.backends.harmony)
        snapshot['capabilities']['connection_modes'].clear()
        self.assertEqual(prep.snapshot()['capabilities']['connection_modes'], ['usb', 'wifi_setup'])

    def test_wireless_permission_comes_from_capability_not_error_text(self):
        from dataclasses import replace
        registration = replace(self.registration(), wireless_error=None)
        self.assertIsNotNone(registration.prepare_error(True))
        registration = replace(registration, capabilities=PreparationCapabilities(('usb', 'wifi_setup')))
        self.assertIsNone(registration.prepare_error(True))

    def test_custom_platform_prompt_and_invalid_capabilities(self):
        from dataclasses import replace
        registration = replace(self.registration(), connection_prompt='Connect test device')
        prep = Preparation(Mock(), platforms={'demo': registration})
        prep.reset()
        self.assertEqual(prep.snapshot()['message'], 'Connect test device')
        for modes in ((), ('invalid',)):
            with self.subTest(modes=modes), self.assertRaises(ValueError):
                PreparationCapabilities(connection_modes=modes)
