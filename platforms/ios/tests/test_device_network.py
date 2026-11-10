import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from perfcollectios.device_network import wifi_link_state
from perfcollectios.pmd_api import perform_operation
from test_pmd_transport import FakeSDK, SERIAL


class NetworkStateTests(unittest.IsolatedAsyncioTestCase):
    def test_measured_rsn_association_with_redacted_bssid_and_mixed_evidence(self):
        connected = {'IO80211RSNDone': True, 'IO80211SSID': 'PRIVATE',
                     'IO80211BSSID': b'\x02\0\0\0\0\0', 'IO80211Channel': 36,
                     'IO80211InterfaceRole': 'Infrastructure'}
        row = wifi_link_state(connected, 42)
        self.assertEqual((row['value'], row['semantics']), ('wifi_associated', 'wifi_association_only'))
        observed = row['wifi_association_indicators']
        self.assertEqual(observed['summary'], 'infrastructure_rsn_completion_reported')
        self.assertFalse(observed['bssid_valid_shape'])
        self.assertEqual(observed['observed_at']['value'], 42)
        self.assertNotIn('PRIVATE', json.dumps(row))
        disconnected = {**connected, 'IO80211RSNDone': False, 'IO80211SSID': '', 'IO80211Channel': 0}
        self.assertEqual(wifi_link_state(disconnected, 42)['value'], 'wifi_not_associated')
        for mixed in ({**connected, 'IO80211RSNDone': False}, {**disconnected, 'IO80211Channel': 36},
                      {**connected, 'IO80211InterfaceRole': 'AWDL'}, {**disconnected, 'IO80211RSNDone': None}):
            self.assertIsNone(wifi_link_state(mixed, 42)['value'])
        self.assertEqual(wifi_link_state({**connected, 'IOLinkStatus': 1}, 42)['value'], 'wifi_link_inactive')

    def test_interface_existence_and_active_without_valid_do_not_imply_connectivity(self):
        for reply in ({'SSID': 'private'}, {'IOLinkStatus': 2}, {'IOLinkStatus': True},
                      {'IOLinkStatus': '3'}, {'IOLinkStatus': 2**32}):
            self.assertIsNone(wifi_link_state(reply, 0)['value'])
        self.assertEqual(wifi_link_state({'IOLinkStatus': 1}, 0)['value'], 'wifi_link_inactive')

    async def test_prepare_device_reads_state_only_and_closes_owned_service(self):
        sdk = FakeSDK()
        ram = SimpleNamespace(connect=AsyncMock(), close=AsyncMock(),
                              ioregistry=AsyncMock(return_value={'dram-size': 4 * 1024**3}))
        network = SimpleNamespace(connect=AsyncMock(), close=AsyncMock(),
                                  get_wifi=AsyncMock(return_value={'IOLinkStatus': 3, 'SSID': 'PRIVATE'}))
        services = iter((ram, network))
        sdk.diagnostics = lambda client: next(services)
        trust = await perform_operation({'operation': 'trust_status', 'device_id': SERIAL}, sdk)
        self.assertIsNone(trust['device']['network_status'])
        reply = await perform_operation({'operation': 'prepare_device', 'device_id': SERIAL}, sdk)
        result = reply['device']
        self.assertEqual(result['network_status'], 'wifi_link_active')
        self.assertEqual(result['transport'], 'usb')
        self.assertEqual(result['fields']['network_status']['semantics'], 'wifi_link_state_only')
        self.assertEqual(result['fields']['network_status']['native_flags'], 3)
        self.assertNotIn('PRIVATE', json.dumps(result))
        network.get_wifi.assert_awaited_once()
        network.close.assert_awaited_once()
