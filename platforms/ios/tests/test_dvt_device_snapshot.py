import asyncio
import json
from pathlib import Path
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from probe_dvt_device_info import read_device_info_snapshot, worker_command


async def passthrough(awaitable):
    return await awaitable


class DeviceInfoSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_selectors_called_once_and_private_values_are_not_projected(self):
        calls = []

        class DeviceInfo:
            async def network_information(self):
                calls.append('network')
                return {'en0': 'Wi-Fi', 'en1': 'Ethernet Adaptor (en1)', 'pdp_ip0': '10.1.2.3',
                        'PrivateSSID': 'PrivateSSID', 'lo0': 'Loopback'}

            async def hardware_information(self):
                calls.append('hardware')
                return {'CPUCount': 6, 'numberOfCpus': 8, 'numberOfPhysicalCpus': 6,
                        'MemorySize': 1234, 'PrivateCPUName': 'PRIVATE',
                        'SerialNumber': 'SENSITIVE', 'ProductType': 'iPhone17,3', 'PageSize': True}

            async def system_information(self):
                calls.append('system')
                return {'ProductVersion': '26.6.1', 'BuildVersion': '23G83', 'DeviceName': 'PRIVATE'}

        result = await read_device_info_snapshot(DeviceInfo(), passthrough, include_system=True)
        self.assertEqual(calls, ['network', 'hardware', 'system'])
        network, hardware, system = (row['projection'] for row in result)
        self.assertEqual(network['interfaces'], [{'interface': name, 'reported_kind': kind}
                         for name, kind in (('en0', 'wifi'), ('en1', 'ethernet'), ('lo0', 'loopback'), ('pdp_ip0', 'unknown'))])
        self.assertEqual(hardware['native_fields']['MemorySize']['unit_status'], 'unverified')
        self.assertEqual(hardware['native_fields']['CPUCount']['native_value'], 6)
        self.assertEqual(hardware['native_fields']['numberOfCpus']['native_value'], 8)
        self.assertEqual(hardware['native_fields']['numberOfPhysicalCpus']['native_value'], 6)
        self.assertNotIn('PageSize', hardware['native_fields'])
        self.assertEqual(system['native_fields'], {'ProductVersion': '26.6.1', 'BuildVersion': '23G83'})
        for secret in ('10.1.2.3', 'PrivateSSID', '"PRIVATE"', 'SENSITIVE'):
            self.assertNotIn(secret, json.dumps(result))

    async def test_device_info_cpu_count_keys_require_exact_names_and_positive_ints(self):
        class DeviceInfo:
            async def network_information(self):
                return {}

            async def hardware_information(self):
                return {'numberOfCpus': True, 'numberOfPhysicalCpus': 4097, 'numberOfCPUs': 8}

        result = await read_device_info_snapshot(DeviceInfo(), passthrough)
        self.assertEqual(result[1]['projection']['native_fields'], {})

    async def test_timeout_stops_remaining_calls_without_retry(self):
        calls = []

        class DeviceInfo:
            async def network_information(self):
                calls.append('network')
                await asyncio.sleep(1)

            async def hardware_information(self):
                calls.append('hardware')

        result = await read_device_info_snapshot(DeviceInfo(), passthrough, timeout=.01)
        self.assertEqual(calls, ['network'])
        self.assertEqual([row['status'] for row in result], ['timeout', 'skipped'])

    async def test_oversized_shape_does_not_prevent_other_selector(self):
        class DeviceInfo:
            async def network_information(self):
                return {f'en{i}': 'Wi-Fi' for i in range(129)}

            async def hardware_information(self):
                return {'CPUCount': 6}

        result = await read_device_info_snapshot(DeviceInfo(), passthrough)
        self.assertEqual(result[0]['reason'], 'reply_field_budget')
        self.assertEqual(result[1]['status'], 'observed')


class DeviceInfoProbeTests(unittest.TestCase):
    def test_actual_worker_bootstrap_can_load_the_standalone_probe_without_device(self):
        command, env = worker_command(['--include-system'])
        result = subprocess.run(command, env=env, capture_output=True, check=True, timeout=20)
        report = json.loads(result.stdout)
        self.assertFalse(report['device_commands'])
        self.assertEqual(report['queries'], ['networkInformation', 'hardwareInformation', 'systemInformation'])
