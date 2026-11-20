"""Offline SDK and transport checks for the combined workspace preparation."""
import asyncio
import json
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from perfcollectios import network_state_sidecar, pcapd_sample
from perfcollectios.pmd_api import APP_ATTRIBUTES, MAX_IPC_BYTES, perform_operation
from perfcollectios.pmd_transport import PymobiledeviceTransport
from perfcollectios.pmd_worker import response_bytes
from test_pcapd_cellular_probe import Connection, framed, packet
from test_pmd_transport import APP, APPS, SERIAL, FakeSDK


UNASSOCIATED = {'IO80211InterfaceRole': 'Infrastructure', 'IO80211RSNDone': False}


class WorkspaceSDK(FakeSDK):
    def __init__(self, *, wifi_replies=None, **options):
        super().__init__(**options)
        self.wifi_replies = iter(wifi_replies) if wifi_replies is not None else None

    def diagnostics(self, client):
        assert client is self.client
        owner = self

        class Diagnostics:
            async def connect(self):
                owner.calls.append('diagnostics_connect')

            async def ioregistry(self, **kwargs):
                owner.calls.append('ram_read')
                return {'dram-size': 8 << 30}

            async def get_wifi(self):
                owner.calls.append('wifi_read')
                return next(owner.wifi_replies) if owner.wifi_replies is not None else {'IOLinkStatus': 3}

            async def close(self):
                owner.calls.append('diagnostics_close')

        return Diagnostics()

    def proxy(self, client):
        assert client is self.client
        return super().proxy(client)


class WorkspaceOperationTests(unittest.IsolatedAsyncioTestCase):
    async def run_prepare(self, sdk, operation='prepare_workspace', connection_type='USB'):
        return await perform_operation({'operation': operation, 'device_id': SERIAL,
                                        'connection_type': connection_type}, sdk)

    async def test_metadata_and_user_lookup_share_one_owned_lockdown(self):
        sdk = WorkspaceSDK()
        result = await self.run_prepare(sdk)
        self.assertTrue(result['paired'])
        self.assertEqual(result['device']['ram_total_bytes'], 8 << 30)
        self.assertEqual(result['device']['network_status'], 'wifi_link_active')
        self.assertEqual(result['app_catalog']['lookup_result'], APPS)
        self.assertEqual(sum(isinstance(call, tuple) and call[0] == 'connect' for call in sdk.calls), 1)
        self.assertIn(('lookup', {'ApplicationType': 'User',
                                  'ReturnAttributes': list(APP_ATTRIBUTES)}), sdk.calls)
        self.assertEqual(sdk.calls.count('diagnostics_close'), 2)
        self.assertEqual(sdk.calls[-2:], ['service_close', 'client_close'])

        metadata_only = WorkspaceSDK()
        previous = await self.run_prepare(metadata_only, 'prepare_device')
        self.assertEqual(previous['device']['ram_total_bytes'], result['device']['ram_total_bytes'])
        self.assertNotIn('app_catalog', previous)
        self.assertNotIn('service_connect', metadata_only.calls)
        self.assertEqual(metadata_only.calls[-1], 'client_close')

    async def test_paired_usb_cellular_is_confirmed_before_application_lookup(self):
        sdk = WorkspaceSDK(wifi_replies=[UNASSOCIATED, UNASSOCIATED])
        stamps = {}
        proxy = sdk.proxy

        def proxy_after_confirmation(client):
            stamps['apps_start'] = time.perf_counter_ns()
            return proxy(client)

        class Pcap:
            def __init__(self, client):
                assert client is sdk.client
                self.service = Connection(framed(packet(255)))

            async def connect(self):
                sdk.calls.append('pcap_open')

            async def close(self):
                sdk.calls.append('pcap_close')
                stamps['pcap_closed'] = time.perf_counter_ns()

        with patch.object(pcapd_sample, 'preflight', return_value=Pcap), patch.object(
                sdk, 'proxy', proxy_after_confirmation):
            result = await self.run_prepare(sdk)
        field = result['device']['fields']['network_status']
        self.assertEqual((field['value'], field['semantics'], field['availability']),
                         ('cellular', network_state_sidecar.CELLULAR_BASIS, 'supported'))
        self.assertEqual(result['device']['network_status'], 'cellular')
        clock = field['observed_at']
        self.assertEqual((clock['clock_domain'], clock['unit']), ('host.perf_counter', 'ns'))
        self.assertLess(stamps['pcap_closed'], clock['value'])
        self.assertLess(clock['value'], stamps['apps_start'])
        self.assertEqual([call for call in sdk.calls if isinstance(call, str) and
                          call in {'wifi_read', 'pcap_open', 'pcap_close', 'service_connect'}],
                         ['wifi_read', 'pcap_open', 'pcap_close', 'wifi_read', 'service_connect'])
        self.assertEqual(result['app_catalog']['lookup_result'], APPS)

    async def test_cellular_miss_failure_or_wifi_reassociation_preserves_first_wifi_fact(self):
        for probe_options, wifi in [
                ({'return_value': ('cellular_probe_scan_packet_limit', {})}, [UNASSOCIATED]),
                ({'side_effect': TimeoutError}, [UNASSOCIATED]),
                ({'return_value': ('cellular_observed', {})}, [UNASSOCIATED, {'IOLinkStatus': 3}])]:
            with self.subTest(probe_options=probe_options):
                sdk = WorkspaceSDK(wifi_replies=wifi)
                with patch.object(network_state_sidecar, '_probe_cellular', new_callable=AsyncMock,
                                  **probe_options) as probe:
                    result = await self.run_prepare(sdk)
                probe.assert_awaited_once_with(sdk.client, None, [], prioritize=True)
                self.assertEqual(result['device']['network_status'], 'wifi_not_associated')
                field = result['device']['fields']['network_status']
                self.assertEqual(field['semantics'], 'wifi_association_only')
                self.assertEqual(result['app_catalog']['lookup_result'], APPS)
                self.assertEqual(sdk.calls[-2:], ['service_close', 'client_close'])

    async def test_workspace_pcap_requires_explicit_usb_and_unassociated_wifi(self):
        for operation, route, wifi in [
                ('prepare_device', 'USB', UNASSOCIATED),
                ('prepare_workspace', 'USB', {'IOLinkStatus': 1}),
                ('prepare_workspace', 'USB', {'IOLinkStatus': 3, **UNASSOCIATED})]:
            with self.subTest(operation=operation, route=route, wifi=wifi):
                sdk = WorkspaceSDK(wifi_replies=[wifi])
                sdk.client.service.mux_device.connection_type = route
                with patch.object(network_state_sidecar, '_probe_cellular', new_callable=AsyncMock) as probe:
                    result = await self.run_prepare(sdk, operation, route)
                probe.assert_not_awaited()
                self.assertNotEqual(result['device']['network_status'], 'cellular')

    async def test_verified_network_route_reports_wifi_without_wifi_or_pcap_queries(self):
        for operation in ('prepare_device', 'prepare_workspace'):
            with self.subTest(operation=operation):
                sdk = WorkspaceSDK()
                sdk.client.service.mux_device.connection_type = 'Network'
                with patch('perfcollectios.device_network.prepare_network', new_callable=AsyncMock) as wifi, patch.object(
                        network_state_sidecar, '_probe_cellular', new_callable=AsyncMock) as cellular:
                    result = await self.run_prepare(sdk, operation, 'Network')
                wifi.assert_not_awaited()
                cellular.assert_not_awaited()
                self.assertFalse(result['performance_ready'])
                field = result['device']['fields']['network_status']
                self.assertEqual((field['value'], field['semantics'], field['availability']),
                                 ('wifi', 'paired_usbmux_network_transport', 'supported'))
                self.assertEqual(field['observed_at']['clock_domain'], 'host.perf_counter')
                self.assertEqual(result['device']['network_status'], 'wifi')
                self.assertEqual('app_catalog' in result, operation == 'prepare_workspace')
                self.assertIn('ram_read', sdk.calls)

    async def test_directory_open_lookup_or_close_failure_keeps_device_success(self):
        for options in ({'fail': 'connect'}, {'fail': 'lookup'}, {'close_fail': True}):
            with self.subTest(options=options):
                sdk = WorkspaceSDK(**options)
                result = await self.run_prepare(sdk)
                self.assertTrue(result['paired'])
                self.assertEqual(result['device']['device_id'], SERIAL)
                self.assertNotIn('app_catalog', result)
                self.assertTrue(result['apps_error']['code'])
                self.assertEqual(sdk.calls[-2:], ['service_close', 'client_close'])

    async def test_directory_timeout_reaches_both_finalizers(self):
        sdk = WorkspaceSDK()
        proxy = sdk.proxy(sdk.client)

        async def pending(**kwargs):
            await asyncio.Event().wait()

        proxy.lookup = pending
        sdk.proxy = lambda _: proxy
        with patch('perfcollectios.pmd_api.WORKSPACE_APPS_TIMEOUT_S', .01):
            result = await self.run_prepare(sdk)
        self.assertEqual(result['apps_error']['code'], 'timeout')
        self.assertEqual(sdk.calls[-2:], ['service_close', 'client_close'])

    async def test_catalog_serialization_failure_or_oversize_keeps_metadata_within_ipc(self):
        base = await self.run_prepare(WorkspaceSDK())
        for value, expected in (('大' * (MAX_IPC_BYTES // 2), 'budget_exceeded'),
                                (object(), 'protocol_error')):
            with self.subTest(expected=expected):
                result = {'ok': True, 'provenance': 'synthetic', 'source_version': 'fixture',
                          'data': {**base, 'app_catalog': {'lookup_result': {APP: value}}}}
                encoded = response_bytes(result, MAX_IPC_BYTES, workspace=True)
                self.assertLess(len(encoded), MAX_IPC_BYTES)
                decoded = json.loads(encoded)
                self.assertTrue(decoded['ok'])
                self.assertEqual(decoded['data']['device']['device_id'], SERIAL)
                self.assertNotIn('app_catalog', decoded['data'])
                self.assertEqual(decoded['data']['apps_error']['code'], expected)
                self.assertFalse(json.loads(response_bytes(result, MAX_IPC_BYTES))['ok'])


def fake_catalog(label):
    return {'lookup_options': {'ApplicationType': 'User'},
            'lookup_result': {APP: {'CFBundleDisplayName': label}}}


class WorkspaceCacheTests(unittest.TestCase):
    def setUp(self):
        self.stop = threading.Event()
        self.runner = Mock(execution='synthetic', connection_type='USB')
        self.runner.run.side_effect = self.reply
        self.transport = PymobiledeviceTransport(self.runner)
        self.catalog_failure = False

    def reply(self, operation, device, app, stop, timeout):
        metadata = {'device': {'device_id': device, 'transport': 'usb'}, 'paired': True}
        if operation == 'prepare_workspace':
            data = {**metadata, 'apps_error': {'code': 'service_unavailable', 'reason': 'fixture'}} if self.catalog_failure else {
                **metadata, 'app_catalog': fake_catalog(f'prepared-{device}')}
        else:
            data = {**metadata, **fake_catalog(f'queried-{device}')}
        return {'ok': True, 'data': data}

    def test_prepared_cache_is_device_scoped_and_expires_after_30_seconds(self):
        with patch('perfcollectios.pmd_transport.time.monotonic', return_value=100) as clock:
            self.assertTrue(self.transport.prepare_workspace('A', self.stop, 30)['ok'])
            clock.return_value = 129
            hit = self.transport.apps('A', self.stop, 15)
            self.assertEqual(hit['cache']['ttl_s'], 30)
            self.assertTrue(hit['cache']['hit'])
            self.assertEqual(hit['apps'][0]['label'], 'prepared-A')
            hit['apps'][0]['label'] = 'mutated caller view'
            self.assertEqual(self.transport.apps('A', self.stop, 15)['apps'][0]['label'], 'prepared-A')
            self.assertEqual(self.transport.apps('B', self.stop, 15)['apps'][0]['label'], 'queried-B')
            clock.return_value = 130
            miss = self.transport.apps('A', self.stop, 15)
            self.assertFalse(miss['cache']['hit'])
            self.assertEqual(miss['cache']['ttl_s'], 2)
        self.assertEqual([call.args[:2] for call in self.runner.run.call_args_list],
                         [('prepare_workspace', 'A'), ('apps', 'B'), ('apps', 'A')])

    def test_failed_prepare_does_not_publish_old_catalog_or_empty_success(self):
        self.transport.prepare_workspace('A', self.stop, 30)
        self.catalog_failure = True
        result = self.transport.prepare_workspace('A', self.stop, 30)
        self.assertTrue(result['ok'])
        self.assertEqual(result['apps_error']['code'], 'service_unavailable')
        self.assertNotIn('apps', result)
        self.assertEqual(self.transport.apps('A', self.stop, 15)['apps'][0]['label'], 'queried-A')

    def test_refresh_supersedes_older_prepare_and_forces_lookup(self):
        entered = threading.Event()
        release = threading.Event()
        results = []

        def delayed(operation, device, app, stop, timeout):
            if operation == 'prepare_workspace':
                entered.set()
                if not release.wait(5):
                    raise AssertionError('Prepared catalog was not released')
            return self.reply(operation, device, app, stop, timeout)

        self.runner.run.side_effect = delayed
        thread = threading.Thread(target=lambda: results.append(self.transport.prepare_workspace('A', self.stop, 30)))
        thread.start()
        try:
            self.assertTrue(entered.wait(5))
            result = self.transport.apps('A', self.stop, 15, force=True)
            self.assertFalse(result['cache']['hit'])
            self.assertEqual(result['apps'][0]['label'], 'queried-A')
        finally:
            release.set()
            thread.join(5)
        self.assertTrue(results[0]['ok'])
        self.assertEqual(self.transport.apps('A', self.stop, 15)['apps'][0]['label'], 'queried-A')
        self.assertEqual(self.runner.run.call_count, 2)
