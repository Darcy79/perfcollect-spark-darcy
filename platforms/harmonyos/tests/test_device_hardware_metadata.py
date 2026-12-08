"""Synthetic-only hardware metadata regression; fake runner never opens HDC."""
from dataclasses import replace
from pathlib import Path
import sys
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.device_info import CPU_PRESENT_PATH, HARDWARE_FIELDS, DeviceInfoCache, _count_present_cpus
from perfcollectharmony.hdc import CommandResult, HdcClient


CPU_QUERY = f'cat {CPU_PRESENT_PATH}'
NOMINAL_KEY = 'ohos.boot.vendor.ddrsize'


def hardware(mem='MemTotal: 12000000 kB', cpu='synthetic-chip',
             screen='activeMode: 1260x2720, refreshRate=120'):
    return {'cat /proc/meminfo': mem, CPU_QUERY: '0-7\n',
            'param get const.product.soc_model': cpu, 'SP_daemon -screen': screen}


def adapter_for(response=None, exception=None, stop=None, *, netsys=None, transport='USB'):
    calls = []
    def runner(argv, timeout):
        calls.append((tuple(argv), timeout))
        command = argv[-1]
        if argv[-3:] == ('list', 'targets', '-v'):
            return CommandResult(tuple(argv), 0, f'PHONE {transport} Connected', '')
        if command in ('param get const.product.model', 'param get const.ohos.fullname'):
            if stop is not None:
                stop.set()
            return CommandResult(tuple(argv), 0, 'synthetic-model', '')
        if command == 'hidumper -s NetsysNative':
            value = netsys or ''
        elif exception:
            raise exception
        elif isinstance(response, CommandResult):
            return response
        else:
            value = (response or hardware()).get(NOMINAL_KEY if 'hidumper -c base' in command else command, '')
        if isinstance(value, Exception):
            raise value
        if isinstance(value, CommandResult):
            return value
        return CommandResult(tuple(argv), 0, value, '')
    return HarmonyAdapter(HdcClient('synthetic-never-execute', runner=runner)), calls


class HardwareMetadataTests(unittest.TestCase):
    def test_nominal_ram_requires_single_exact_value_and_memtotal_agreement(self):
        cases = (
            ('12', 'MemTotal: 12000000 kB', 12, None),
            ('12', f'MemTotal: {12 * 1024**2} kB', 12, None),
            ('12', f'MemTotal: {12 * 1024**2 + 1} kB', None, 'nominal_ram_inconsistent_with_memtotal'),
            ('12', f'MemTotal: {8 * 1024**2} kB', None, 'nominal_ram_inconsistent_with_memtotal'),
            ('12', f'MemTotal: {8 * 1024**2 + 1} kB', 12, None),
            ('64', '', 64, None),
            ('1', '', 1, None),
            ('65', '', None, 'field_missing_invalid_or_ambiguous'),
            ('12GB', '', None, 'field_missing_invalid_or_ambiguous'),
            ('12\n' + NOMINAL_KEY + '=12', '', None, 'field_missing_invalid_or_ambiguous'),
        )
        for raw, memory, expected, reason in cases:
            with self.subTest(raw=raw, memory=memory):
                adapter, _ = adapter_for({**hardware(memory), NOMINAL_KEY: f'{NOMINAL_KEY}={raw}\n'})
                field = adapter.preflight('PHONE', include_metadata=True)['target']['metadata']['ram_nominal_gb']
                self.assertEqual((expected, reason, f'hidumper -c base:{NOMINAL_KEY}'),
                                 (field['value'], field['reason'], field['source']))

    def test_nominal_ram_timeout_is_cached_as_optional_missing(self):
        timeout = CommandResult(('fake',), -1, '', '', timed_out=True)
        for response, expected, reason in (
                (timeout, None, 'timeout'), (f'{NOMINAL_KEY}=12\n', 12, None)):
            adapter, calls = adapter_for({**hardware(), NOMINAL_KEY: response})
            options = dict(include_metadata=True, metadata_cache=DeviceInfoCache(), connection_scope='one')
            first, second = (adapter.preflight('PHONE', **options)['target']['metadata'] for _ in range(2))
            self.assertEqual((expected, reason, 12288000000),
                             (first['ram_nominal_gb']['value'], first['ram_nominal_gb']['reason'],
                              first['ram_total_bytes']['value']))
            self.assertEqual(first['ram_nominal_gb'], second['ram_nominal_gb'])
            self.assertEqual('hit', second['cache']['status'])
            query, = [item for item in calls if 'hidumper -c base' in item[0][-1]]
            self.assertEqual(2, query[1])

    def test_present_cpu_list_is_strict_and_counts_sparse_ids(self):
        for text, expected in (('0', 1), ('0-7\n', 8), ('0-2,4,7-8\r\n', 6), ('5,9', 2), ('0-8191', 8192)):
            with self.subTest(text=text):
                self.assertEqual(expected, _count_present_cpus(text))
        for text in ('', ' ', '0\n1\n', '0-3\n\n', '1-0', '0,0', '0-3,2-4', '3,2', '0-0', '00',
                     '0,,3', '0, 2', '0,', '+0', '-1', '０-３', '0-8192', '9999999999', 'present: 0-7'):
            with self.subTest(text=text):
                self.assertIsNone(_count_present_cpus(text))

    def test_cpu_count_is_cached_on_selected_usb_and_tcp(self):
        for transport in ('USB', 'TCP'):
            with self.subTest(transport=transport):
                adapter, calls = adapter_for(transport=transport)
                opts = dict(include_metadata=True, metadata_cache=DeviceInfoCache(), connection_scope='one')
                first = adapter.preflight('PHONE', **opts)
                second = adapter.preflight('PHONE', **opts)
                count = first['target']['metadata']['cpu_count']
                self.assertEqual((8, CPU_PRESENT_PATH, 'logical_cpus', 'device', None),
                                 tuple(count[key] for key in ('value', 'source', 'unit', 'scope', 'reason')))
                self.assertEqual(count, second['target']['metadata']['cpu_count'])
                self.assertEqual('hit', second['target']['metadata']['cache']['status'])
                self.assertEqual([(('synthetic-never-execute', '-t', 'PHONE', 'shell', CPU_QUERY), 2)],
                                 [(argv, timeout) for argv, timeout in calls if argv[-1] == CPU_QUERY])

    def test_bad_present_cpu_receipt_preserves_other_hardware(self):
        good = CommandResult(('fixture',), 0, '0-7\n', '')
        for response, reason in (
                ('', 'field_missing_invalid_or_ambiguous'),
                (replace(good, timed_out=True), 'timeout'),
                (replace(good, output_limited=True), 'output_budget_exceeded'),
                (replace(good, output_complete=False), 'incomplete_transport'),
                (replace(good, returncode=1, stderr='Permission denied'), 'permission_denied')):
            with self.subTest(reason=reason):
                adapter, _ = adapter_for({**hardware(), CPU_QUERY: response})
                metadata = adapter.preflight('PHONE', include_metadata=True)['target']['metadata']
                self.assertIsNone(metadata['cpu_count']['value'])
                self.assertEqual(reason, metadata['cpu_count']['reason'])
                self.assertEqual(12288000000, metadata['ram_total_bytes']['value'])

    def test_basic_metadata_at_most_two_workers_keeps_independent_failure_and_fallback(self):
        paired = threading.Barrier(2)
        lock = threading.Lock()
        active = peak = 0
        calls = []
        model = 'param get const.product.model'
        system = 'param get const.ohos.fullname'
        memory = 'cat /proc/meminfo'
        deviceinfo = 'SP_daemon -deviceinfo'

        def runner(argv, timeout):
            nonlocal active, peak
            command = argv[-1]
            with lock:
                calls.append((command, timeout))
                active += 1
                peak = max(peak, active)
            try:
                self.assertEqual(('-t', 'DEVICE', 'shell'), argv[1:4])
                if command in (model, system):
                    paired.wait(timeout=2)
                if command == system:
                    return CommandResult(argv, -1, 'partial-system', '', timed_out=True, output_complete=False)
                text = {model: 'synthetic-model', memory: 'MemTotal: 50 kB', CPU_QUERY: '0-3', NOMINAL_KEY: '',
                        deviceinfo: 'deviceTypeName: Synthetic SoC\nactiveMode: 10x20'}[
                            NOMINAL_KEY if 'hidumper -c base' in command else command]
                return CommandResult(argv, 0, text, '')
            finally:
                with lock:
                    active -= 1

        results = HdcClient('unused', runner=runner).device_metadata('DEVICE')
        self.assertEqual(2, peak)
        self.assertEqual((deviceinfo, 3), calls[-1])
        basic = [(NOMINAL_KEY if 'hidumper -c base' in command else command, timeout)
                 for command, timeout in calls[:-1]]
        maximum = {model: 10, system: 10, memory: 2, CPU_QUERY: 2, NOMINAL_KEY: 2}
        self.assertCountEqual(maximum.keys(), [command for command, _ in basic])
        self.assertTrue(all(0 < timeout <= maximum[command] for command, timeout in basic))
        self.assertEqual('synthetic-model', results['model'].stdout)
        self.assertEqual('MemTotal: 50 kB', results['ram_total_bytes'].stdout)
        self.assertTrue(results['os'].timed_out)
        self.assertFalse(results['os'].output_complete)
        self.assertEqual('partial-system', results['os'].stdout)
        self.assertEqual('Synthetic SoC', results['cpu_hardware'].stdout)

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
        self.assertEqual('const.product.soc_model', info['cpu_hardware']['source'])
        self.assertEqual(hardware()['SP_daemon -screen'], result['evidence']['metadata.screen_resolution']['stdout'])
        self.assertEqual(10, len(calls))
        for query, budget in (('cat /proc/meminfo', 2), ('param get const.product.soc_model', 2),
                              ('SP_daemon -deviceinfo', 3), ('SP_daemon -screen', 3)):
            self.assertEqual([budget], [timeout for argv, timeout in calls if argv[-1] == query])

    def test_usb_preflight_resolves_only_the_netsys_default_id(self):
        manager = 'Netsys connect manager :\n'
        wifi = '  NetId:10  interfaces: {wlan12, }\n'
        cell = '  NetId:101  interfaces: {rmnet0, }\n'
        dns = '  NetId: 101\n DNS test-only: 192.0.2.53\n'
        for raw, expected in (
                (manager + '  default NetId: 10\n' + wifi + cell, ('wifi_associated', 'Wi-Fi')),
                (manager + '  default NetId: 101\n' + wifi + cell + dns, ('cellular', '移动网络')),
                (manager + '  default NetId: 101\n' + cell * 2, None),
                (manager + '  default NetId: 101\n' + cell + '  NetId:101 interfaces: {', None),
                (manager + '  default NetId: 101\n  default NetId: 10\n' + wifi + cell, None),
                (manager + '  default NetId: 101\n' + cell.replace('rmnet0', 'rmnet0, wlan0'), None),
                (manager + '  default NetId: 101\n' + cell.replace('rmnet0', 'tun0'), None),
                (manager + '  default NetId: 101\n' + wifi + dns + cell, None),
                (manager + '  default NetId: 0\n  NetId:0 interfaces: {rmnet0, }', None),
                ('  default NetId: 101\n' + cell, None),
                ('sh: hidumper: inaccessible or not found', None), ('', None)):
            with self.subTest(raw=raw):
                adapter, calls = adapter_for(netsys=raw)
                result = adapter.preflight('PHONE', include_metadata=True)
                self.assertEqual('ready', result['status'])
                metadata = result['target']['metadata']
                self.assertNotIn('192.0.2.53', repr(result))
                self.assertNotIn('DNS test-only', repr(result))
                self.assertEqual('usb', metadata['transport']['value'])
                if expected is None:
                    self.assertNotIn('network_state', metadata)
                else:
                    self.assertEqual(dict(zip(('state', 'display_label'), expected)), metadata['network_state'])
                self.assertEqual([(('synthetic-never-execute', '-t', 'PHONE', 'shell',
                                    'hidumper -s NetsysNative'), 2)],
                                 [call for call in calls if call[0][-1] == 'hidumper -s NetsysNative'])

    def test_netsys_failure_never_uses_partial_data_or_blocks_preparation(self):
        response = CommandResult(('fake',), 0, 'Netsys connect manager :\n  default NetId: 10\n  NetId:10 interfaces: {wlan0, }', '')
        for routes in (replace(response, timed_out=True), replace(response, output_complete=False),
                       replace(response, output_limited=True), replace(response, returncode=1),
                       replace(response, stderr='Permission denied'), OSError('synthetic startup failure')):
            with self.subTest(netsys=routes):
                adapter, calls = adapter_for(netsys=routes)
                result = adapter.preflight('PHONE', include_metadata=True)
                self.assertEqual('ready', result['status'])
                self.assertNotIn('network_state', result['target']['metadata'])
                self.assertEqual(10, len(calls))

    def test_non_usb_and_lightweight_preflight_skip_route_query(self):
        for transport, include_metadata in (('TCP', True), ('UART', True), ('Wi-Fi', True), ('USB', False)):
            with self.subTest(transport=transport, include_metadata=include_metadata):
                adapter, calls = adapter_for(transport=transport, netsys='Netsys connect manager :\n  default NetId: 10\n  NetId:10 interfaces: {wlan0, }')
                result = adapter.preflight('PHONE', include_metadata=include_metadata)
                self.assertEqual('ready', result['status'])
                self.assertNotIn('network_state', result['target']['metadata'])
                self.assertFalse(any(argv[-1] == 'hidumper -s NetsysNative' for argv, _ in calls))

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
                adapter, _ = adapter_for({**raw, CPU_QUERY: ''})
                info = adapter.preflight('PHONE', include_metadata=True)['target']['metadata']
                for name in HARDWARE_FIELDS:
                    self.assertIsNone(info[name]['value'])
                    self.assertTrue(info[name]['reason'])

    def test_failed_section_preserves_other_valid_values(self):
        responses = hardware()
        responses['cat /proc/meminfo'] = CommandResult(('fake',), 1, '', 'Permission denied')
        adapter, _ = adapter_for(responses)
        result = adapter.preflight('PHONE', include_metadata=True)
        info = result['target']['metadata']
        self.assertEqual('ready', result['status'])
        self.assertIsNone(info['ram_total_bytes']['value'])
        self.assertEqual('permission_denied', info['ram_total_bytes']['reason'])
        self.assertEqual('synthetic-chip', info['cpu_hardware']['value'])
        self.assertEqual('1260×2720', info['screen_resolution']['value'])

    def test_transport_failure_truncation_and_timeout_do_not_block_preflight(self):
        good = CommandResult(('fake',), 0, 'MemTotal: 12000000 kB', '')
        for response in (replace(good, timed_out=True), replace(good, output_complete=False),
                         replace(good, output_limited=True), replace(good, returncode=1),
                         replace(good, stderr='Permission denied'), replace(good, stdout='')):
            with self.subTest(response=response):
                adapter, calls = adapter_for(response)
                result = adapter.preflight('PHONE', include_metadata=True)
                self.assertEqual('ready', result['status'])
                for name in HARDWARE_FIELDS:
                    self.assertIsNone(result['target']['metadata'][name]['value'])
                self.assertEqual(10, len(calls))
        adapter, _ = adapter_for(exception=OSError('synthetic startup failure'))
        self.assertEqual('ready', adapter.preflight('PHONE', include_metadata=True)['status'])

    def test_deviceinfo_projects_only_safe_fields_and_independent_ram_failure(self):
        responses = hardware()
        responses.update({'SP_daemon -deviceinfo':
            'sn: PRIVATE-DEVICE\nname: PRIVATE-NAME\ndeviceTypeName: Synthetic SoC\nactiveMode: 1040 x 1800\n',
            'cat /proc/meminfo': CommandResult(('fake',), 1, '', 'Permission denied')})
        adapter, calls = adapter_for(responses)
        result = adapter.preflight('PHONE', include_metadata=True)
        metadata = result['target']['metadata']
        self.assertEqual('Synthetic SoC', metadata['cpu_hardware']['value'])
        self.assertEqual('SP_daemon -deviceinfo:deviceTypeName', metadata['cpu_hardware']['source'])
        self.assertEqual('1040×1800', metadata['screen_resolution']['value'])
        self.assertEqual('permission_denied', metadata['ram_total_bytes']['reason'])
        self.assertNotIn('PRIVATE-', repr(result))
        self.assertEqual(8, len(calls))
        self.assertNotIn('metadata.hardware', result['evidence'])

    def test_cancel_during_model_query_skips_hardware(self):
        stop = threading.Event()
        adapter, calls = adapter_for(stop=stop)
        result = adapter.preflight('PHONE', stop, include_metadata=True)
        self.assertEqual('cancelled', result['status'])
        self.assertIn(len(calls), (2, 3))
        self.assertTrue(all(argv[-1] in ('param get const.product.model', 'param get const.ohos.fullname')
                            for argv, _ in calls[1:]))
        for name in HARDWARE_FIELDS:
            self.assertIsNone(result['target']['metadata'][name]['value'])
            self.assertEqual('metadata_response_not_returned', result['target']['metadata'][name]['reason'])

    def test_static_metadata_cache_does_not_cache_network_snapshot(self):
        adapter, calls = adapter_for()
        opts = dict(include_metadata=True, metadata_cache=DeviceInfoCache(), connection_scope='one')
        first = adapter.preflight('PHONE', **opts)
        second = adapter.preflight('PHONE', **opts)
        self.assertEqual(12, len(calls))
        self.assertEqual(2, sum(argv[-1] == 'hidumper -s NetsysNative' for argv, _ in calls))
        self.assertEqual('hit', second['target']['metadata']['cache']['status'])
        for name in HARDWARE_FIELDS:
            self.assertEqual(first['target']['metadata'][name], second['target']['metadata'][name])


if __name__ == '__main__':
    unittest.main()
