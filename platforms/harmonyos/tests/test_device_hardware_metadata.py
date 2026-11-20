"""Synthetic-only hardware metadata regression; fake runner never opens HDC."""
from dataclasses import replace
from pathlib import Path
import sys
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.device_info import HARDWARE_FIELDS, DeviceInfoCache
from perfcollectharmony.hdc import CommandResult, HdcClient


def section(name, text, rc=0):
    return f'__PCH_META_{name}_BEGIN__\n{text}\n__PCH_META_{name}_END__:{rc}\n'


def hardware(mem='MemTotal: 12000000 kB', cpu='Hardware\t: synthetic-chip',
             screen='activeMode: 1260x2720, refreshrate=120', mem_rc=0):
    return section('meminfo', mem, mem_rc) + section('cpuinfo', cpu) + section('screen', screen)


def adapter_for(response=None, exception=None, stop=None, *, routes=None, transport='USB'):
    calls = []
    def runner(argv, timeout):
        calls.append((tuple(argv), timeout))
        if argv[-3:] == ('list', 'targets', '-v'):
            return CommandResult(tuple(argv), 0, f'PHONE {transport} Connected', '')
        if argv[-1].startswith('param get'):
            if stop is not None:
                stop.set()
            return CommandResult(tuple(argv), 0, 'synthetic-model', '')
        if argv[-1] == 'ip route show table all':
            if isinstance(routes, Exception):
                raise routes
            if isinstance(routes, CommandResult):
                return routes
            return CommandResult(tuple(argv), 0, routes or '', '')
        if exception:
            raise exception
        return response or CommandResult(tuple(argv), 0, hardware(), '')
    return HarmonyAdapter(HdcClient('synthetic-never-execute', runner=runner)), calls


class HardwareMetadataTests(unittest.TestCase):
    def test_values_units_sources_and_raw_evidence(self):
        adapter, calls = adapter_for()
        result = adapter.preflight('PHONE', include_metadata=True)
        self.assertEqual('ready', result['status'])
        info = result['target']['metadata']
        self.assertEqual(12288000000, info['ram_total_bytes']['value'])
        self.assertIs(type(info['ram_total_bytes']['value']), int)
        self.assertEqual('/proc/meminfo:MemTotal', info['ram_total_bytes']['source'])
        self.assertEqual('synthetic-chip', info['cpu_hardware']['value'])
        self.assertEqual('1260×2720', info['screen_resolution']['value'])
        self.assertEqual('usb', info['transport']['value'])
        self.assertEqual(hardware(), result['evidence']['metadata.hardware']['stdout'])
        self.assertEqual(5, len(calls))  # discover, model, OS, hardware and routes
        self.assertEqual(3, calls[-2][1])
        command = calls[-2][0][-1]
        for query in ('cat /proc/meminfo', 'cat /proc/cpuinfo', 'SP_daemon -screen'):
            self.assertEqual(1, command.count(query))
        self.assertIn('pch_meta_rc=$?', command)
        self.assertNotIn('hidumper', command)

    def test_usb_preflight_reports_only_an_observed_default_route(self):
        wifi = 'default via 192.0.2.1 dev wlan12 table 1002 proto static'
        cell = 'default dev rmnet_data0 table 1004 scope link'
        for raw, expected in (
                (wifi, ('wifi_associated', 'Wi-Fi')),
                (cell + '\n' + wifi, ('wifi_associated', 'Wi-Fi')),
                (cell, ('cellular', '移动网络')),
                ('default dev ccmni0 table 1004', ('cellular', '移动网络')),
                ('default dev pdp0 table 1004', ('cellular', '移动网络')),
                (wifi + ' linkdown\n' + cell, ('cellular', '移动网络')),
                ('192.0.2.0/24 dev wlan0\ndefault dev tun0\nunreachable default dev rmnet0', None),
                ('default dev wlan0 linkdown\ndefault dev\ndefault dev eth0', None),
                ('', None)):
            with self.subTest(raw=raw):
                adapter, calls = adapter_for(routes=raw)
                result = adapter.preflight('PHONE', include_metadata=True)
                self.assertEqual('ready', result['status'])
                metadata = result['target']['metadata']
                self.assertEqual('usb', metadata['transport']['value'])
                if expected is None:
                    self.assertNotIn('network_state', metadata)
                else:
                    self.assertEqual(dict(zip(('state', 'display_label'), expected)), metadata['network_state'])
                self.assertEqual([(('synthetic-never-execute', '-t', 'PHONE', 'shell',
                                    'ip route show table all'), 2)],
                                 [call for call in calls if call[0][-1] == 'ip route show table all'])

    def test_route_failure_never_uses_partial_data_or_blocks_preparation(self):
        response = CommandResult(('fake',), 0, 'default dev wlan0', '')
        for routes in (replace(response, timed_out=True), replace(response, output_complete=False),
                       replace(response, output_limited=True), replace(response, returncode=1),
                       replace(response, stderr='Permission denied'), OSError('synthetic startup failure')):
            with self.subTest(routes=routes):
                adapter, calls = adapter_for(routes=routes)
                result = adapter.preflight('PHONE', include_metadata=True)
                self.assertEqual('ready', result['status'])
                self.assertNotIn('network_state', result['target']['metadata'])
                self.assertEqual(5, len(calls))

    def test_non_usb_and_lightweight_preflight_skip_route_query(self):
        for transport, include_metadata in (('TCP', True), ('UART', True), ('Wi-Fi', True), ('USB', False)):
            with self.subTest(transport=transport, include_metadata=include_metadata):
                adapter, calls = adapter_for(transport=transport, routes='default dev wlan0')
                result = adapter.preflight('PHONE', include_metadata=include_metadata)
                self.assertEqual('ready', result['status'])
                self.assertNotIn('network_state', result['target']['metadata'])
                self.assertFalse(any(argv[-1] == 'ip route show table all' for argv, _ in calls))

    def test_not_requested_is_uniform_and_does_not_query(self):
        adapter, calls = adapter_for()
        result = adapter.preflight('PHONE')
        self.assertEqual(1, len(calls))
        for name in HARDWARE_FIELDS:
            self.assertEqual({'value': None, 'source': None, 'reason': 'metadata_not_requested'},
                             result['target']['metadata'][name])

    def test_storage_model_abi_and_refresh_are_not_hardware_evidence(self):
        cases = [hardware('diskTotal: 512000000 kB', 'model name: ARMv8\nProcessor: AArch64',
                          'refreshrate=120'),
                 hardware('MemTotal: 0 kB', 'Hardware: unknown', 'activeMode: 0x2720'),
                 hardware('MemTotal: 12 GB', 'Hardware: default', 'activeMode: -1x2720'),
                 hardware('MemTotal: 12 kB\nMemTotal: 13 kB', 'Hardware: chip1\nHardware: chip2',
                          'activeMode: 1x2\nactiveMode: 2x1')]
        for raw in cases:
            with self.subTest(raw=raw):
                adapter, _ = adapter_for(CommandResult(('fake',), 0, raw, ''))
                info = adapter.preflight('PHONE', include_metadata=True)['target']['metadata']
                for name in HARDWARE_FIELDS:
                    self.assertIsNone(info[name]['value'])
                    self.assertTrue(info[name]['reason'])

    def test_failed_section_preserves_other_valid_values(self):
        adapter, _ = adapter_for(CommandResult(('fake',), 0, hardware(mem_rc=1), ''))
        result = adapter.preflight('PHONE', include_metadata=True)
        info = result['target']['metadata']
        self.assertEqual('ready', result['status'])
        self.assertIsNone(info['ram_total_bytes']['value'])
        self.assertEqual('metadata_section_failed', info['ram_total_bytes']['reason'])
        self.assertEqual('synthetic-chip', info['cpu_hardware']['value'])
        self.assertEqual('1260×2720', info['screen_resolution']['value'])

    def test_transport_failure_truncation_and_timeout_do_not_block_preflight(self):
        good = CommandResult(('fake',), 0, hardware(), '')
        for response in (replace(good, timed_out=True), replace(good, output_complete=False),
                         replace(good, output_limited=True), replace(good, returncode=1),
                         replace(good, stderr='Permission denied'), replace(good, stdout='')):
            with self.subTest(response=response):
                adapter, calls = adapter_for(response)
                result = adapter.preflight('PHONE', include_metadata=True)
                self.assertEqual('ready', result['status'])
                for name in HARDWARE_FIELDS:
                    self.assertIsNone(result['target']['metadata'][name]['value'])
                self.assertEqual(5, len(calls))
        adapter, _ = adapter_for(exception=OSError('synthetic startup failure'))
        self.assertEqual('ready', adapter.preflight('PHONE', include_metadata=True)['status'])

    def test_cancel_during_model_query_skips_hardware(self):
        stop = threading.Event()
        adapter, calls = adapter_for(stop=stop)
        result = adapter.preflight('PHONE', stop, include_metadata=True)
        self.assertEqual('cancelled', result['status'])
        self.assertEqual(2, len(calls))
        for name in HARDWARE_FIELDS:
            self.assertIsNone(result['target']['metadata'][name]['value'])
            self.assertEqual('metadata_response_not_returned', result['target']['metadata'][name]['reason'])

    def test_static_metadata_cache_does_not_cache_routes(self):
        adapter, calls = adapter_for()
        opts = dict(include_metadata=True, metadata_cache=DeviceInfoCache(), connection_scope='one')
        first = adapter.preflight('PHONE', **opts)
        second = adapter.preflight('PHONE', **opts)
        self.assertEqual(7, len(calls))
        self.assertEqual(2, sum(argv[-1] == 'ip route show table all' for argv, _ in calls))
        self.assertEqual('hit', second['target']['metadata']['cache']['status'])
        for name in HARDWARE_FIELDS:
            self.assertEqual(first['target']['metadata'][name], second['target']['metadata'][name])


if __name__ == '__main__':
    unittest.main()
