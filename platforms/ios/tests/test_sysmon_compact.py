"""Native Sysmon equivalence on synthetic DATA and available local recordings."""
import base64
import json
import os
from pathlib import Path
import plistlib
import random
import tempfile
import unittest
from unittest.mock import patch

from perfcollectios.app_sync_diagnostic import _decode_packet
from perfcollectios.capture_overhead import SysmonOverhead
from bpylist2 import archiver
from perfcollectios.continuous_codec import encode
from perfcollectios.continuous_contract import (
    DEFAULT_RAW_RETENTION_BYTES, MANUAL_END_CONDITION, PROJECTION_REF_ENCODING, validate_request,
)
from perfcollectios.continuous_lean import LeanArchive
from perfcollectios.continuous_projection import Binding, Projector
from perfcollectios.sysmon_compact import CompactSysmon
from pymobiledevice3.dtx.ns_types import NSMutableArray

ROOT = Path(__file__).resolve().parents[1]
LOCAL_REPLAY = 'PERFCOLLECT_IOS_LOCAL_SYSMON_FIXTURE'
# Only these reviewed recordings are considered for automatic local replay.
PRIVATE_BATCH = ROOT / 'fixtures/sysmon-three-snapshot-large-20261106.json'
PRIVATE_STOP_TAIL = ROOT / 'fixtures/sysmon-stop-tail-20261106.json'
SELECTED_PID, SERVICE_PID = 42, 84
SERVICE_IDENTITY = {'uniqueID': 601, 'startAbsTime': 120}
PROCESS_ATTRIBUTES = ('pid', 'uniqueID', 'startAbsTime', 'cpuUsage', 'physFootprint', 'memResidentSize',
                      'cpuTotalUser', 'cpuTotalSystem', 'procAge', 'fixtureFlag', 'fixtureText', 'fixtureData')
NULL_PLACEHOLDER = '<synthetic Foundation NSNull>'
FIELDS = {'Processes', 'SystemCPUUsage', 'PerCPUUsage', 'CPUCount', 'EnabledCPUs', 'StartMachAbsTime', 'EndMachAbsTime'}


def reduced(packet, pids):
    def row(source):
        result = {key: value for key, value in source.items() if key in FIELDS}
        if 'Processes' in result:
            keep = set(pids) | {str(pid) for pid in pids}
            result['Processes'] = {key: value for key, value in result['Processes'].items() if key in keep}
        return result
    return type(packet)(row(v) for v in packet) if isinstance(packet, list) else row(packet)


def synthetic_rows(index):
    start = 1_000_000_000 * (index + 1)
    window = {'StartMachAbsTime': start, 'EndMachAbsTime': start + 1_000_000_000}

    def process(pid, identity, birth, load):
        return NSMutableArray([pid, identity, birth, load, 1024 + pid, 512 + pid,
                               125_000_000 * index, 5_000_000 * index, start,
                               index % 2 == 0, 'fixture 样本', b'\x00\xff'])

    processes = {pid: process(pid, pid * 13, 0, 0) for pid in range(100, 164)}
    target_key = str(SELECTED_PID) if index % 2 else SELECTED_PID
    processes[target_key] = process(SELECTED_PID, 2**63 + 18, 35,
                                    NULL_PLACEHOLDER if index == 0 else 12.5 + index)
    processes[SERVICE_PID] = process(SERVICE_PID, SERVICE_IDENTITY['uniqueID'],
                                     SERVICE_IDENTITY['startAbsTime'], 1.0)
    return [
        {**window, 'CPUCount': 6, 'EnabledCPUs': 6, 'SystemCPUUsage': {
            'CPU_TotalLoad': 13.25 + index, 'CPU_UserLoad': 10, 'CPU_SystemLoad': -1, 'CPU_NiceLoad': None},
         'PerCPUUsage': NSMutableArray([0.5, 1.25]), 'Type': 0},
        {**window, 'Processes': processes, 'Type': 1},
    ]


def synthetic_wires():
    initial = plistlib.loads(archiver.archive(synthetic_rows(0)))
    objects = initial['$objects']
    null_index = objects.index(NULL_PLACEHOLDER)
    objects[null_index] = {'$class': plistlib.UID(len(objects))}
    objects.append({'$classname': 'NSNull', '$classes': ['NSNull', 'NSObject']})
    for obj in objects:
        if type(obj) is dict and obj.get('$classname') == 'NSDictionary':
            obj.update({'$classname': 'NSMutableDictionary',
                        '$classes': ['NSMutableDictionary', 'NSDictionary', 'NSObject']})
    batch = NSMutableArray(row for i in range(1, 4) for row in synthetic_rows(i))
    return plistlib.dumps(initial, fmt=plistlib.FMT_BINARY), archiver.archive(batch)


def compact_request():
    request = json.loads((ROOT / 'fixtures/continuous_request.json').read_bytes())
    policy = request['continuous']
    policy.update(schema_version=2, raw_retention_bytes=DEFAULT_RAW_RETENTION_BYTES,
                  delivery_encoding=PROJECTION_REF_ENCODING, stop_policy='manual',
                  end_condition=MANUAL_END_CONDITION, progress_timeout_s=3, duration_s=None)
    policy['storage']['min_free_bytes'] = 1
    return validate_request(request)


def synthetic_binding(pid):
    return Binding({'device_id': 'fixture-device', 'app_id': 'com.synthetic.metrics',
                    'process_id': pid, 'target_generation': 0, 'process_instance': None})


def system_cpu_row(start, end, *, load=35, total=None):
    return {'StartMachAbsTime': start, 'EndMachAbsTime': end, 'CPUCount': 2,
            'SystemCPUUsage': {'CPU_TotalLoad': load*2 if total is None else total},
            'PerCPUUsage': [{'CPU_TotalLoad': load}, {'CPU_TotalLoad': load}]}


class NativeSysmonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wires = synthetic_wires()
        cls.original = [_decode_packet('data', wire) for wire in cls.wires]

    def test_synthetic_packets_preserve_selected_types_system_and_batch_order(self):
        pids = [SELECTED_PID, SERVICE_PID]
        decoder = CompactSysmon(pids)
        self.assertTrue(decoder.receipt()['enabled'], decoder.receipt())
        kept = [decoder.project(wire) for wire in self.wires]
        for rows, original in zip(kept, self.original):
            self.assertIsNotNone(rows, decoder.receipt())
            self.assertEqual(encode(rows), encode(reduced(original, pids)))
        self.assertIs(type(kept[1]), NSMutableArray)
        self.assertEqual(len(kept[1]), 6)
        selected = kept[0][1]['Processes'][SELECTED_PID]
        self.assertIs(type(selected), NSMutableArray)
        self.assertEqual(selected[1], 2**63 + 18)
        self.assertIsNone(selected[3])
        self.assertIs(selected[9], True)
        self.assertEqual(selected[10:], ['fixture 样本', b'\x00\xff'])
        self.assertEqual(set(kept[0][1]['Processes']), {SELECTED_PID, SERVICE_PID})
        self.assertEqual(decoder.receipt()['native_packets'], 2)
        self.assertEqual(decoder.receipt()['fallback_packets'], 0)

    def test_optional_local_original_data_matches_sdk(self):
        if LOCAL_REPLAY in os.environ:
            fixtures = [Path(os.environ[LOCAL_REPLAY])]
        else:
            fixtures = []
            for path in (PRIVATE_BATCH, PRIVATE_STOP_TAIL):
                try:
                    path.stat()
                except FileNotFoundError:
                    continue
                fixtures.append(path)
            if not fixtures:
                self.skipTest('No known local original Sysmon DATA fixture is present')

        for path in fixtures:
            with self.subTest(fixture=path.name):
                self.check_original_fixture(path)

    def check_original_fixture(self, path):
        try:
            fixture = json.loads(path.read_bytes())
        except OSError:
            self.fail('Unable to read local Sysmon fixture')
        except ValueError:
            self.fail('Invalid JSON in local Sysmon fixture')
        self.assertTrue(type(fixture) is dict, 'Local Sysmon fixture must be a JSON object')
        pid = fixture.get('pid', fixture.get('selected_pid'))
        self.assertTrue(type(pid) is int and pid > 0, 'Local fixture must identify the selected PID')
        keys = [key for key in ('initial_DATA_base64', 'batch_DATA_base64') if key in fixture]
        self.assertTrue(keys, 'Local fixture must contain original Sysmon DATA')

        decoder = CompactSysmon([pid])
        target_found = False
        for key in keys:
            with self.subTest(packet=key):
                try:
                    wire = base64.b64decode(fixture[key], validate=True)
                    original = _decode_packet('data', wire)
                except Exception:
                    raise self.failureException('Invalid encoded Sysmon DATA in local fixture') from None
                rows = original if isinstance(original, list) else [original]
                self.assertTrue(rows and all(isinstance(row, dict) for row in rows), 'Invalid Sysmon row shape')
                for row in rows:
                    processes = row.get('Processes', {})
                    self.assertTrue(isinstance(processes, dict), 'Invalid Sysmon process map')
                    target_found |= pid in processes or str(pid) in processes
                kept = decoder.project(wire)
                self.assertIsNotNone(kept, decoder.receipt())
                self.assertTrue(encode(kept) == encode(reduced(original, [pid])),
                                'Native Sysmon projection differs from SDK')
        self.assertTrue(target_found, 'Selected PID is absent from the original Sysmon DATA')

    def test_synthetic_projection_evidence_identity_windows_and_overhead_match(self):
        declared = [{'pid': SERVICE_PID, 'role': 'collector_service', 'label': 'offline fixture',
                     'instance': SERVICE_IDENTITY, 'identity_ref': {'kind': 'fixture'}}]
        results = []
        with tempfile.TemporaryDirectory() as directory:
            for native in (False, True):
                archive = LeanArchive(Path(directory) / ('native' if native else 'sdk'), compact_request())
                source = archive.sources['sysmon']
                binding = synthetic_binding(SELECTED_PID)
                projector = Projector(source, binding, process_attrs=PROCESS_ATTRIBUTES,
                                      overhead=SysmonOverhead(declared), native_sysmon=native, synthetic=True)
                try:
                    for i, wire in enumerate(self.wires, 1):
                        entry = source.append_native('data', wire, i*1_000_000_000)
                        self.assertEqual(entry['_retained_raw'], wire)
                        projector.process(entry)
                    source.finish_raw()
                    projector.finish()
                    results.append(({path.relative_to(archive.root): path.read_bytes()
                                     for path in archive.root.glob('segments/sysmon/*/*.jsonl')},
                                    binding.native_instance, source.observations, source.derived_seq))
                    self.assertEqual(source.observations, 4)
                    self.assertEqual(binding.native_instance, {'uniqueID': 2**63 + 18, 'startAbsTime': 35})
                    if native:
                        self.assertEqual(projector.sysmon_decoder.receipt()['native_packets'], 2)
                finally:
                    source.close_files()
                    archive.close()
        self.assertEqual(*results)

    def test_system_cpu_requires_complete_per_core_proof_and_an_overlapping_fresh_window(self):
        from perfcollectios.stream_cpu import system_cpu_metric

        window = {'start': 100, 'end': 200}
        system = {'CPUCount': 2, 'EnabledCPUs': 1, 'StartMachAbsTime': 90, 'EndMachAbsTime': 175,
                  'SystemCPUUsage': {'CPU_TotalLoad': 95, 'CPU_UserLoad': -1, 'CPU_SystemLoad': -1},
                  'PerCPUUsage': [{'CPU_TotalLoad': 65}, {'CPU_TotalLoad': 30}]}
        point = system_cpu_metric(system, window, None)
        self.assertEqual((point['value'], point['scope']), (47.5, 'device'))
        self.assertEqual((point['native_window']['start'], point['native_window']['end']), (90, 175))
        for candidate, last_end, first, reason in (
            (None, None, False, 'No system CPU window'),
            (system, None, True, 'warm-up'),
            (system, 175, False, 'repeats or overlaps'),
        ):
            metric = system_cpu_metric(candidate, window, last_end, first_window=first)
            self.assertIsNone(metric['value'])
            self.assertIn(reason, metric['reason'])
        for overrides, reason in (
            ({'PerCPUUsage': []}, 'complete advertised per-core breakdown'),
            ({'CPUCount': 3}, 'complete advertised per-core breakdown'),
            ({'PerCPUUsage': [{'CPU_TotalLoad': -1}, {'CPU_TotalLoad': 96}]}, 'outside its native range'),
            ({'SystemCPUUsage': {'CPU_TotalLoad': 80, 'CPU_UserLoad': 15}}, 'disagrees'),
            ({'StartMachAbsTime': 20, 'EndMachAbsTime': 40}, 'does not sufficiently overlap'),
            ({'StartMachAbsTime': 106, 'EndMachAbsTime': 107}, 'does not sufficiently overlap'),
        ):
            with self.subTest(overrides=overrides):
                metric = system_cpu_metric(system | overrides, window, None)
                self.assertIsNone(metric['value'])
                self.assertIn(reason, metric['reason'])

    def test_system_cpu_recent_windows_expire_on_data_and_reset_on_clock_or_target_change(self):
        from perfcollectios.stream_cpu import SystemCpuWindows

        windows = SystemCpuWindows()
        def stage(seq, rows, generation=0):
            windows.stage(rows, {'native_ref': {'seq': seq}}, (42, generation))
        def match(start, end):
            return windows.match({'start': start, 'end': end})

        stage(1, [system_cpu_row(100, 200)])
        self.assertIn('warm-up', match(100, 200)['reason'])
        stage(2, [system_cpu_row(300, 400)])
        stage(3, [{'Processes': {}}])
        self.assertIsNone(match(210, 300)['value'])
        stage(4, [{'Processes': {}}])
        self.assertIsNone(match(300, 400)['value'])
        stage(5, [system_cpu_row(410, 510), system_cpu_row(410, 510, load=40)])
        self.assertIn('Conflicting', match(410, 510)['reason'])
        stage(6, [system_cpu_row(510, 610)])
        self.assertIn('regressed', match(100, 200)['reason'])
        stage(7, [system_cpu_row(210, 310)])
        self.assertIn('warm-up', match(210, 310)['reason'])
        stage(8, [system_cpu_row(310, 410)])
        self.assertEqual(match(310, 410)['value'], 35)
        self.assertIn('repeats', match(310, 410)['reason'])
        stage(9, [system_cpu_row(410, 510)])
        stage(10, [{'Processes': {}}], generation=1)
        self.assertIsNone(match(410, 510)['value'])
        stage(11, [system_cpu_row(510, 610)], generation=1)
        self.assertIn('warm-up', match(510, 610)['reason'])
        stage(12, [system_cpu_row(610, 710)], generation=1)
        for seq in range(13, 17):
            stage(seq, [{'k': 0}], generation=1)
        stage(17, [{'Processes': {}}], generation=1)
        self.assertEqual(match(610, 710)['native_ref'], {'seq': 12})

    def test_late_system_cpu_checks_already_paired_previous_process_windows(self):
        from perfcollectios.stream_cpu import SystemCpuWindows

        windows = SystemCpuWindows()
        def stage(seq, *rows):
            windows.stage(rows, {'native_ref': {'seq': seq}}, (42, 0))
            return windows.resolve_waiting(seq)
        def process(start, end):
            return {'Processes': {}, 'StartMachAbsTime': start, 'EndMachAbsTime': end}
        def match(start, end):
            return windows.match({'start': start, 'end': end}, process_ref={'seq': end}, observed_ns=0)

        stage(1, system_cpu_row(0, 50), process(0, 50))
        self.assertIn('warm-up', match(0, 50)['reason'])
        stage(2, system_cpu_row(50, 150), process(100, 200), process(200, 300))
        self.assertEqual(match(100, 200)['value'], 35)
        self.assertIsNone(match(200, 300))
        settled=stage(3, system_cpu_row(150, 250))
        self.assertEqual([metric['value'] for metric in settled],[None])
        self.assertEqual(stage(4, system_cpu_row(200, 300)), [])  # Waiting expires after packet 3.
        stage(5, process(300, 400))
        self.assertIsNone(match(300, 400))
        settled=stage(6, system_cpu_row(305, 405, total=77))
        self.assertEqual([metric['value'] for metric in settled],[None])
        self.assertIn('disagrees',settled[0]['reason'])
        self.assertEqual(settled[0]['native_ref'],{'seq':6})
        stage(7, system_cpu_row(405, 505, load=44), process(405, 505))
        self.assertEqual(match(405, 505)['value'], 44)

    def test_oversized_system_cpu_warmup_keeps_provenance_without_poisoning_later_windows(self):
        from perfcollectios.stream_cpu import SystemCpuWindows

        windows = SystemCpuWindows()
        oversized = system_cpu_row(1, 2**63)
        def match(seq, start, end, *rows):
            windows.stage(rows, {'native_ref': {'seq': seq}}, (42, 0))
            return windows.match({'start': start, 'end': end})

        first = match(1, 100, 200, oversized)
        self.assertIsNone(first['value'])
        self.assertIn('warm-up', first['reason'])
        self.assertEqual(first['native_ref'], {'seq': 1})
        self.assertEqual(first['native_window']['end'], 2**63)
        duplicate = match(2, 200, 300, oversized)
        self.assertIsNone(duplicate['value'])
        self.assertNotIn('native_ref', duplicate)
        self.assertEqual(match(3, 300, 400, system_cpu_row(300, 400))['value'], 35)
        bad = match(4, 400, 500, system_cpu_row(400, 2**63, total=77))
        self.assertIsNone(bad['value'])
        self.assertEqual(match(5, 500, 600, system_cpu_row(500, 600, load=42))['value'], 42)

    def test_system_cpu_warmup_at_half_overlap_advances_watermark(self):
        from perfcollectios.stream_cpu import SystemCpuWindows

        windows = SystemCpuWindows()
        windows.stage([system_cpu_row(100, 300)], {'native_ref': {'seq': 1}}, (42, 0))
        self.assertIn('warm-up', windows.match({'start': 100, 'end': 200})['reason'])
        windows.stage([system_cpu_row(200, 300)], {'native_ref': {'seq': 2}}, (42, 0))
        self.assertIsNone(windows.match({'start': 200, 'end': 300})['value'])
        windows.stage([system_cpu_row(300, 400)], {'native_ref': {'seq': 3}}, (42, 0))
        self.assertEqual(windows.match({'start': 300, 'end': 400})['value'], 35)

    @unittest.skipUnless(PRIVATE_BATCH.is_file(), '需要本机真机快照夹具')
    def test_real_disk_thread_projection_and_sealed_replay_match_for_sdk_and_c(self):
        from perfcollectios.continuous_storage import DeliveryArchive
        from perfcollectios.continuous_verify import iter_delivery_points, verify_archive

        fixture = json.loads((ROOT / 'fixtures/sysmon-three-snapshot-large-20261106.json').read_bytes())
        wire = base64.b64decode(fixture['batch_DATA_base64'], validate=True)
        results = []
        for native in (False, True):
            with self.subTest(native=native), tempfile.TemporaryDirectory() as directory:
                archive = LeanArchive(Path(directory) / 'capture', compact_request())
                source = archive.sources['sysmon']
                projector = Projector(source, synthetic_binding(fixture['pid']), process_attrs=fixture['attributes'],
                                      native_sysmon=native)
                delivered = []
                delivery = DeliveryArchive(archive, lambda p: delivered.append(p) or True)
                try:
                    projector.process(source.append_native('data', wire, 1_000_000_000))
                    while delivery.deliver_next():
                        pass
                    source.finish_raw()
                    projector.finish()
                    delivery.seal()
                    archive.final_manifest({'run_id':archive.config['run_id'], 'status':'stopped',
                        'tail_integrity': {'status': 'confirmed_drained'},
                        'sources': {name:{'source_messages_archived':state.confirmed_seq,
                                          'source_observations':state.observations}
                                    for name,state in archive.sources.items()},
                        'delivery':{'confirmed_points':delivery.count,'locally_confirmed_ACKs':delivery.ACKs}})
                    verified = verify_archive(archive.root)
                    self.assertEqual(verified['ACKs'], 3)
                    self.assertEqual(delivered, [row['point'] for row in iter_delivery_points(archive.root)])
                    metrics = [point['sample']['metrics'] for point in delivered]
                    results.append(metrics)
                    self.assertEqual([m['process.thread_count']['value'] for m in metrics], [65, 65, 66])
                    for key in ('io.process_disk_read_bytes_per_second', 'io.process_disk_write_bytes_per_second'):
                        self.assertEqual([m[key]['value'] for m in metrics], [None, 0, 0])
                        self.assertAlmostEqual(metrics[1][key]['measurement_window']['value'], 1.00616225)
                        self.assertAlmostEqual(metrics[2][key]['measurement_window']['value'], 1.0145505)
                    first = metrics[0]['cpu.system_total_pct']
                    self.assertIsNone(first['value'])
                    self.assertIn('warm-up', first['reason'])
                    second = metrics[1]['cpu.system_total_pct']
                    self.assertAlmostEqual(second['value'], 194.9999693846936 / 6)
                    self.assertAlmostEqual(metrics[2]['cpu.system_total_pct']['value'], 253.80344156864666 / 6)
                    self.assertEqual((second['scope'], second['unit']), ('device', '%'))
                    self.assertNotEqual(second['native_window']['end'], delivered[1]['sample']['native_window']['end'])
                    if native:
                        self.assertEqual(projector.sysmon_decoder.receipt()['native_packets'], 1)
                finally:
                    source.close_files()
                    delivery.close_files()
                    archive.close()
        self.assertEqual(*results)

    def test_unsupported_class_or_corrupt_bounds_use_existing_fallback(self):
        from bpylist2 import archiver
        decoder = CompactSysmon([42])
        wire = archiver.archive({'Processes': {42: [42, 100]},
                                 'unused': {'opaque': 'retained only in raw bytes'}})
        legacy = _decode_packet('data', wire)
        archive = plistlib.loads(wire)
        entry = archive['$objects'][archive['$top']['root'].data]
        names = entry['NS.keys']
        unused = next(entry['NS.objects'][i] for i, ref in enumerate(names)
                      if archive['$objects'][ref.data] == 'unused')
        archive['$objects'][unused.data] = plistlib.UID(0)
        # UID stored as an object decodes to a raw UID and must fall back.
        altered = plistlib.dumps(archive, fmt=plistlib.FMT_BINARY)
        for data in (wire[:-1], wire[:7], wire[:-8] + b'\xff'*8, altered):
            self.assertIsNone(decoder.project(data), data[:8])
        self.assertEqual(decoder.project(wire), reduced(legacy, [42]))

        from datetime import datetime
        archive['$objects'][unused.data] = datetime(2026, 1, 1)
        dated = plistlib.dumps(archive, fmt=plistlib.FMT_BINARY)
        with tempfile.TemporaryDirectory() as directory:
            evidence = LeanArchive(Path(directory) / 'capture', compact_request())
            source = evidence.sources['sysmon']
            projector = Projector(source, synthetic_binding(42),
                                  process_attrs=['pid', 'physFootprint'], native_sysmon=True, synthetic=True)
            try:
                with patch('perfcollectios.app_sync_diagnostic._decode_packet', wraps=_decode_packet) as sdk:
                    projector.process(source.append_native('data', dated, 1))
                sdk.assert_called_once_with('data', dated)
                self.assertEqual(projector.sysmon_decoder.receipt()['fallback_packets'], 1)
                self.assertEqual(source.observations, 1)
            finally:
                source.close_files()
                evidence.close()

    def test_typed_pid_keys_keep_ambiguity_and_never_select_noncanonical_strings(self):
        from bpylist2 import archiver
        decoder = CompactSysmon([42])
        wire = archiver.archive({'Processes': {42: [42], '42': [4], '042': [9],
                                              7: [7], '41': [41]}})
        self.assertEqual(decoder.project(wire), {'Processes': {42: [42], '42': [4]}})

    def test_corrupt_reference_fuzz_cannot_escape_c_bounds(self):
        from bpylist2 import archiver
        decoder = CompactSysmon([42])
        self.assertTrue(decoder.receipt()['enabled'])
        sample = archiver.archive({'Processes': {42: [42, 50]}, 'CPUCount': 6})
        rng = random.Random(20261119)
        for _ in range(1000):
            data = bytearray(sample)
            for repeat in range(rng.randint(1, 5)):
                offset = rng.randrange(len(data))
                data[offset] = rng.randrange(256)
            decoder.project(bytes(data))

    def test_missing_or_unverified_dll_disables_native_without_loading_it(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / 'missing.dll'
            self.assertEqual(CompactSysmon([42], dll=missing).reason, 'native_artifact_unavailable')
            missing.write_bytes(b'wrong artifact')
            with patch('perfcollectios.sysmon_compact.ct.CDLL', side_effect=AssertionError('unverified DLL')):
                decoder = CompactSysmon([42], dll=missing)
            self.assertEqual(decoder.reason, 'native_artifact_hash_mismatch')
            self.assertIsNone(decoder.project(b'fixture'))
