"""Offline SDK and transport checks for the combined workspace preparation."""
import asyncio
import json
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from perfcollectios.pmd_api import APP_ATTRIBUTES, MAX_IPC_BYTES, perform_operation
from perfcollectios.pmd_transport import PymobiledeviceTransport
from perfcollectios.pmd_worker import response_bytes
from test_pmd_transport import APP, APPS, SERIAL, FakeSDK


class WorkspaceSDK(FakeSDK):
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
                return {'IOLinkStatus': 3}

            async def close(self):
                owner.calls.append('diagnostics_close')

        return Diagnostics()

    def proxy(self, client):
        assert client is self.client
        return super().proxy(client)


class WorkspaceOperationTests(unittest.IsolatedAsyncioTestCase):
    async def run_prepare(self, sdk, operation='prepare_workspace'):
        return await perform_operation({'operation': operation, 'device_id': SERIAL}, sdk)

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
