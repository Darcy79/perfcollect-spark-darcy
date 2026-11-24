"""Replay the same explicit selection in preparation and the continuous worker."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from perfcollectios.activity_frame_probe import validate_capture
from perfcollectios.dvt_api import open_continuous_dvt
from perfcollectios.pmd_api import perform_operation
from perfcollectios.pmd_worker import dispatch
from perfcollectios.rsd_route import DVT_SERVICE
from perfcollectios.transport import TransportError
from test_pmd_transport import APPS, SERIAL
from test_workspace_apps import WorkspaceSDK


class RouteSDK(WorkspaceSDK):
    def __init__(self, routes):
        super().__init__()
        self.routes = routes
        self.client.get_developer_mode_status = AsyncMock(return_value=True)
        self.client.all_values.update(DeviceClass='iPhone', ProductVersion='26.0')
        self.rsd = SimpleNamespace(udid=SERIAL, is_in_process_tunnel=True, peer_info={
            'Properties': {'UniqueDeviceID': SERIAL, 'OSVersion': '26.0',
                           'BuildVersion': 'fake', 'ProductType': 'FAKE-MODEL'},
            'Services': {DVT_SERVICE: {'Port': 1234}},
        })
        self.owner = SimpleNamespace(aopen=AsyncMock(return_value=self.rsd), aclose=AsyncMock())
        self.provider = SimpleNamespace(connect=AsyncMock(), close=AsyncMock())
        self.rsd_owner = Mock(return_value=self.owner)
        self.dvt = Mock(return_value=self.provider)
        self.reported_route = None

    async def list_devices(self):
        return [SimpleNamespace(serial=SERIAL, connection_type=route) for route in self.routes]

    async def connect(self, **selection):
        self.calls.append(('connect', selection))
        if selection['serial'] != SERIAL or selection['connection_type'] not in self.routes:
            raise TransportError('device_unavailable', 'Selected usbmux route disappeared')
        self.client.service.mux_device.connection_type = self.reported_route or selection['connection_type']
        return self.client


class OwnedWorkerRouteTests(unittest.IsolatedAsyncioTestCase):
    async def open(self, sdk, **selection):
        resources = []
        self.stages = []

        async def call(coro, stage):
            self.assertEqual(self.stages[-1], stage)
            return await coro

        try:
            return await open_continuous_dvt(sdk, serial=SERIAL, call=call,
                                             resources=resources, set_stage=self.stages.append, **selection)
        finally:
            self.cleanup_order = []
            for name, action in reversed(resources):
                self.cleanup_order.append(name)
                await action()

    def assert_calls(self, sdk, connection_type, count):
        expected = {'serial': SERIAL, 'connection_type': connection_type, 'autopair': False, 'pair_timeout': 0}
        self.assertEqual([call for call in sdk.calls if isinstance(call, tuple) and call[0] == 'connect'],
                         [('connect', expected)] * count)

    async def test_network_discovery_workspace_and_continuous_use_same_route(self):
        for routes in (('USB', 'Network'), ('Network',)):
            with self.subTest(routes=routes):
                sdk = RouteSDK(routes)
                discovered = await dispatch({'operation': 'discover', 'connection_type': 'Network'}, sdk)
                self.assertTrue(discovered['ok'])
                inventory = discovered['data']
                self.assertEqual([(row['device_id'], row['transport']) for row in inventory['devices']],
                                 [(SERIAL, 'network')])
                for operation in ('prepare_workspace', 'prepare_device'):
                    prepared = await dispatch({'operation': operation, 'device_id': SERIAL,
                                               'connection_type': 'Network'}, sdk)
                    self.assertTrue(prepared['ok'])
                    result = prepared['data']
                    self.assertEqual(result['device']['transport'], 'network')
                    if operation == 'prepare_workspace':
                        self.assertEqual(result['app_catalog']['lookup_result'], APPS)
                dvt, client, route = await self.open(sdk, connection_type='Network')
                self.assertIs(dvt, sdk.provider)
                self.assertIs(client, sdk.client)
                self.assertEqual(route['route'], 'windows_network_rsd_coredevice')
                self.assertEqual(route['support_status'], 'experimental_device_unverified')
                sdk.rsd_owner.assert_called_once_with(client, connection_type='Network')
                sdk.dvt.assert_called_once_with(sdk.rsd)
                self.assertEqual(self.cleanup_order, ['dvt', 'rsd', 'lockdown'])
                self.assert_calls(sdk, 'Network', 3)

    async def test_missing_route_never_retries_other_connection_type(self):
        for wanted, remaining in (('Network', 'USB'), ('USB', 'Network')):
            with self.subTest(wanted=wanted):
                sdk = RouteSDK((wanted, remaining))
                await perform_operation({'operation': 'discover', 'connection_type': wanted}, sdk)
                sdk.routes = (remaining,)
                with self.assertRaises(TransportError) as inventory_error:
                    await perform_operation({'operation': 'prepare_workspace', 'device_id': SERIAL,
                                             'connection_type': wanted}, sdk)
                with self.assertRaises(TransportError) as capture_error:
                    await self.open(sdk, **({'connection_type': wanted} if wanted == 'Network' else {}))
                self.assertEqual(inventory_error.exception.code, 'device_unavailable')
                self.assertEqual(capture_error.exception.code, 'device_unavailable')
                sdk.rsd_owner.assert_not_called()
                self.assert_calls(sdk, wanted, 2)

    async def test_mismatched_or_unpaired_lockdown_stops_before_opening_services(self):
        for failure, code in (('udid', 'device_unavailable'), ('mux_serial', 'device_unavailable'),
                              ('route', 'device_unavailable'), ('paired', 'unauthorized')):
            with self.subTest(failure=failure):
                sdk = RouteSDK(('USB', 'Network'))
                if failure == 'udid':
                    sdk.client.udid = 'other'
                elif failure == 'mux_serial':
                    sdk.client.service.mux_device.serial = 'other'
                elif failure == 'route':
                    sdk.reported_route = 'USB'
                else:
                    sdk.client.paired = False
                with self.assertRaises(TransportError) as inventory_error:
                    await perform_operation({'operation': 'prepare_workspace', 'device_id': SERIAL,
                                             'connection_type': 'Network'}, sdk)
                with self.assertRaises(TransportError) as capture_error:
                    await self.open(sdk, connection_type='Network')
                self.assertEqual(inventory_error.exception.code, code)
                self.assertEqual(capture_error.exception.code, code)
                self.assertEqual(self.cleanup_order, ['lockdown'])
                self.assertNotIn('service_connect', sdk.calls)
                sdk.client.get_developer_mode_status.assert_not_awaited()
                sdk.rsd_owner.assert_not_called()
                self.assert_calls(sdk, 'Network', 2)

    async def test_network_rsd_identity_must_match_before_dvt(self):
        sdk = RouteSDK(('USB', 'Network'))
        sdk.rsd.peer_info['Properties']['UniqueDeviceID'] = 'different peer'
        with self.assertRaises(TransportError) as captured:
            await self.open(sdk, connection_type='Network')
        self.assertEqual(captured.exception.code, 'device_unavailable')
        self.assertEqual(self.stages[-1], 'rsd_identity')
        sdk.dvt.assert_not_called()
        self.assertEqual(self.cleanup_order, ['rsd', 'lockdown'])
        self.assert_calls(sdk, 'Network', 1)

    async def test_default_usb_preserves_legacy_and_coredevice_provider_paths(self):
        for version, route_id in (('16.7', 'windows_usb_ios16'), ('26.0', 'windows_usb_rsd_coredevice')):
            with self.subTest(version=version):
                sdk = RouteSDK(('Network', 'USB'))
                sdk.client.all_values['ProductVersion'] = version
                _, client, route = await self.open(sdk)
                self.assertEqual(route['route'], route_id)
                if version == '16.7':
                    sdk.rsd_owner.assert_not_called()
                    sdk.dvt.assert_called_once_with(client)
                else:
                    sdk.rsd_owner.assert_called_once_with(client)
                    sdk.dvt.assert_called_once_with(sdk.rsd)
                self.assert_calls(sdk, 'USB', 1)

    async def test_network_has_no_legacy_provider_or_implicit_selection(self):
        sdk = RouteSDK(('USB', 'Network'))
        with self.assertRaises(TransportError) as invalid:
            await self.open(sdk, connection_type='network')
        self.assertEqual(invalid.exception.code, 'protocol_error')
        self.assert_calls(sdk, 'Network', 0)
        sdk.client.all_values['ProductVersion'] = '16.7'
        with self.assertRaises(TransportError) as legacy:
            await self.open(sdk, connection_type='Network')
        self.assertEqual(legacy.exception.code, 'unsupported_version')
        sdk.rsd_owner.assert_not_called()
        sdk.dvt.assert_not_called()

    def test_diagnostic_entry_still_rejects_network_transport(self):
        config = {'execute': True, 'allow_all_process': True, 'review': 'synthetic-route-test',
                  'app_id': 'example.fixture', 'pid': 42, 'output': 'unused',
                  'transport': {'kind': 'network', 'serial': SERIAL}}
        with self.assertRaises(ValueError):
            validate_capture(config)
        validate_capture(config, owned=True)
        config['transport'].pop('serial')
        with self.assertRaises(ValueError):
            validate_capture(config, owned=True)
