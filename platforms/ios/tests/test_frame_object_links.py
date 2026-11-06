from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock

from perfcollectios import frame_object_links as links


SOURCE = Path(__file__).resolve().parents[3].joinpath('docs-local/ios-activity-progress-retest-real-20261030/evidence')
SOURCE_SHA256 = {
    'manifest.json': '454807bd004f53355ad026e18616a1f5aaee95e1562649d665eec63188c29346',
    'payloads.bin': 'dcb9eb8095b71f68fa7a37bed37c8b4b9cd9cbe2ea07120eb11d8770b27eb38c',
    'payloads.jsonl': 'c966555e374ccf8ea4b7832b946a8c5a1d0d5b569603e460f46a2644d8701f11',
    'events.jsonl': 'cee95cbb99f61343eec38b10e7df5676ab0d6661453daa8e2f8fb2f096f21b3c',
}
INSERT_FORMAT = ('ID is queue ID. surfaceID=%{public, name=surfaceID}#x time=%{public, name=time}f '
                 'sampleGeneration=%{public, name=sampleGeneration}u flags=%{public, name=flags}#x')
SAMPLE_FORMAT = ('ID is queue ID. surfaceID=%{public, name=surfaceID}#x '
                 'serverSamplingTime=%{public, name=serverSamplingTime}f updateSeed=%{public, name=updateSeed}#x '
                 'queueGeneration=%{public, name=queueGeneration}u samples=[(%{public, name=sample0Surface}#x, '
                 '%{public, name=sample0State}c), (%{public, name=sample1Surface}#x, %{public, name=sample1State}c), '
                 '(%{public, name=sample2Surface}#x, %{public, name=sample2State}c), ...]')
METADATA_FORMAT = ('Signpost ID is Shared Image Queue ID\nName: \'%{public, name=name}@\'\n'
                   'Height (points): %{public, name=Height, units=pixels}llu\n'
                   'Width: (points): %{public, name=Width}llu\nPixel format: %{public, name=PixelFormat}#llx\n'
                   '%{public, signpost.description:begin_time}llu')
FRAME_FORMAT = ('base_mct=%{signpost.generator:base_mct}llu args1=%{public, name=args1}#llx '
                'args2=%{public, name=args2}#llx')


def integer(value, sdk_type='uint64-hex-lowercase'):
    return sdk_type.encode(), value.to_bytes(8, 'little')


def decimal(value):
    return b'fixed-decimal', struct.pack('<d', value)


def string(value):
    return b'string', value.encode('utf-8')


@dataclass
class FakeRow:
    process: int
    thread: int
    time: bytes
    name: str
    event_type: str
    subsystem: str
    category: str
    format_string: str
    message: list
    identifier: bytes
    scope: bytes


def insert(surface=65, generation=0, *, process=123, identifier=b'\x01\x00\x00\x00', order=0):
    return FakeRow(process, 9, (100 + order).to_bytes(8, 'little'), 'ImageQueueInsert', 'Event',
                   'com.apple.coreanimation', 'CAImageQueue', INSERT_FORMAT,
                   [integer(surface), decimal(0.1), integer(generation, 'uint64'), integer(2)],
                   identifier, b'Process\0')


def sample(*, process=70, queue=65, generation=0, seed=7, slots=((65, 117), (178, 100), (18, 100)),
           identifier=b'\x01\x00\x00\x00', scope=b'Process\0', order=1):
    values = [queue, 1.25, seed, generation]
    for surface, state in slots:
        values.extend((surface, state))
    message = [integer(values[0]), decimal(values[1]), integer(values[2]), integer(values[3], 'uint64')]
    for index in range(4, len(values), 2):
        message.extend((integer(values[index]), integer(values[index + 1], 'uint64')))
    return FakeRow(process, 10, (100 + order).to_bytes(8, 'little'), 'ImageQueueSample', 'Event',
                   'com.apple.coreanimation', 'CAImageQueue', SAMPLE_FORMAT, message, identifier, scope)


def metadata(identifier=b'\x01\x02\x03\x04\x05\x06\x07\x08\x09', process=123):
    return FakeRow(process, 9, (100).to_bytes(8, 'little'), 'CAMetalLayerMetadata', 'Begin',
                   'com.apple.FramePacing', 'FrameStats', METADATA_FORMAT,
                   [string('View'), integer(1080), integer(2348), integer(80)], identifier, b'Process\0')


def frame_update(process=70, identifier=b'\x01\x02\x03\x04\x05\x06\x07\x08'):
    return FakeRow(process, 10, (100).to_bytes(8, 'little'), 'FrameUpdate', 'Event',
                   'com.apple.coreanimation', 'IOMFBServer', FRAME_FORMAT,
                   [integer(100, 'uint64'), integer(2**40 + 3), integer(2**32 + 4)], identifier, b'Process\0')


def write_source(root, payloads):
    root = Path(root)
    raw = bytearray()
    index = []
    for payload in payloads:
        ref = {'file': 'payloads.bin', 'seq': len(index) + 1, 'offset': len(raw), 'length': len(payload),
               'sha256': hashlib.sha256(payload).hexdigest(), 'identity': 'original_DTX_DATA_payload'}
        index.append({'seq': len(index) + 1, 'kind': 'data', 'raw_ref': ref})
        raw.extend(payload)
    index_raw = ''.join(json.dumps(row) + '\n' for row in index).encode('utf-8')
    (root / 'payloads.bin').write_bytes(raw)
    (root / 'payloads.jsonl').write_bytes(index_raw)
    (root / 'events.jsonl').write_bytes(b'')
    manifest = {'status': 'completed', 'capture_status': 'completed', 'derivation_status': 'failed',
                'real_device_validation': 'synthetic_only', 'raw_bytes': len(raw), 'loss_or_drop': 'unknown',
                'counts': {'messages': len(index), 'data_payloads': len(payloads), 'rows': 0, 'emitted_rows': 0},
                'durability': {'schema': 'activity-durability-v2', 'confirmed_source_messages': len(index),
                               'confirmed_index_bytes': len(index_raw), 'confirmed_DATA_bytes': len(raw),
                               'confirmed_event_bytes': 0}}
    (root / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')


class FakeParser:
    def __init__(self, rows):
        self.rows = rows

    def feed(self, payload):
        for row in self.rows.get(payload, []):
            yield row, {'process': [row.process.to_bytes(4, 'little')], 'thread': [row.thread.to_bytes(4, 'little')]}


def run_synthetic(root, rows_by_payload, *, limits=None):
    source = Path(root) / 'source'
    source.mkdir()
    write_source(source, list(rows_by_payload))
    with mock.patch.object(links.reader, '_SDKReplayParser', return_value=FakeParser(rows_by_payload)):
        report = links.analyze(source, 123, Path(root) / 'derived', limits=limits)
    ledgers = {role: [json.loads(line) for line in (Path(root) / 'derived' / (role + '-ledger.jsonl'))
                      .read_text(encoding='utf-8').splitlines()] for role in ('client', 'system')}
    return report, ledgers


def read_ledger(path):
    return [json.loads(line) for line in Path(path).read_text(encoding='utf-8').splitlines()]


class RealFrameObjectLinkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.output = Path(cls.temporary.name) / 'real'
        cls.report = links.analyze(SOURCE, 3040, cls.output)
        cls.client = read_ledger(cls.output / 'client-ledger.jsonl')
        cls.system = read_ledger(cls.output / 'system-ledger.jsonl')

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def test_real_595_samples_three_surfaces_states_and_budget(self):
        report = self.report
        samples = [row for row in self.system if row['symbols']['name'] == 'ImageQueueSample']
        updates = [row for row in self.system if row['symbols']['name'] == 'FrameUpdate']
        inserts = [row for row in self.client if row['symbols']['name'] == 'ImageQueueInsert']
        self.assertEqual(report['status'], 'completed', report['error'])
        self.assertEqual(report['counts']['rows'], 23879)
        self.assertEqual(len(samples), 595)
        self.assertEqual(len(updates), 595)
        self.assertEqual(len(inserts), 594)
        self.assertEqual({row['process'] for row in samples}, {70})
        top = [field for row in samples for field in row['fields'] if field['field'] == 'surfaceID']
        self.assertEqual({field['value'] for field in top}, {18, 65, 178})
        self.assertEqual(report['state_counts'], {'117': 595, '100': 1190})
        self.assertEqual(report['counts']['candidate_links'], 6)
        self.assertEqual(report['association_level']['maximum_supported'], 1)
        self.assertEqual(report['verified_app_object_edges'], 0)
        self.assertEqual(report['app_fps'], 'not_proven')
        self.assertEqual(report['report_detail_status'], 'bounded_details')
        total = sum(path.stat().st_size for path in self.output.iterdir() if path.is_file())
        self.assertLessEqual(total, 8 * 1024**2)
        self.assertEqual(report['source_sha256_before'], SOURCE_SHA256)
        self.assertEqual(report['source_sha256_after'], SOURCE_SHA256)

    def test_real_dual_refs_identifier_widths_and_no_semantic_overclaim(self):
        report = self.report
        refs = {ref['seq']: ref for ref in report['payload_refs']}
        used = set()
        for link in report['candidate_links']:
            self.assertEqual(link['level'], 1)
            self.assertFalse(link['target_app_bound'])
            for pair in link['samples']:
                for side in ('client', 'system'):
                    sample_ref = pair[side]
                    self.assertIn('raw_time', sample_ref)
                    self.assertIn('field', sample_ref)
                    used.add(sample_ref['payload_seq'])
        with (SOURCE / 'payloads.bin').open('rb') as stream:
            for seq in used:
                ref = refs[seq]
                stream.seek(ref['offset'])
                self.assertEqual(hashlib.sha256(stream.read(ref['length'])).hexdigest(), ref['sha256'])
        metadata_rows = [row for row in self.client if row['symbols']['name'] == 'CAMetalLayerMetadata']
        self.assertTrue(metadata_rows)
        self.assertTrue(all(row['identifier']['length'] == 9 for row in metadata_rows))
        self.assertTrue(all(row['identifier']['little_endian_value'] is None for row in metadata_rows))
        self.assertTrue(all(row['identifier']['hex'] for row in metadata_rows))
        self.assertTrue(any(row['identifier']['length'] == 8 for row in self.system
                            if row['symbols']['name'] == 'FrameUpdate'))
        self.assertTrue(all(row['presentation_status'] == 'unknown' for row in self.client + self.system))
        self.assertEqual(report['generation_bridge']['status'], 'observed_but_no_versioned_defined_bridge')
        self.assertFalse(report['generation_bridge']['used_for_automatic_attribution'])


class SyntheticFrameObjectLinkTests(unittest.TestCase):
    def test_equal_values_across_process_scope_and_generation_stay_level_one(self):
        rows = [insert(65, 0), sample(process=70, generation=1, scope=b'Other\0'),
                sample(process=71, generation=2, scope=b'Other\0')]
        with tempfile.TemporaryDirectory() as root:
            report, ledgers = run_synthetic(root, {b'one': rows})
            self.assertEqual(report['counts']['candidate_links'], 4)
            self.assertTrue(all(link['level'] == 1 and not link['target_app_bound']
                                for link in report['candidate_links']))
            self.assertEqual({link['system_process'] for link in report['candidate_links']}, {70, 71})
            self.assertEqual(report['verified_app_object_edges'], 0)
            self.assertTrue(all(row['pid_reuse'] == 'unknown' for row in ledgers['client'] + ledgers['system']))

    def test_identifier_4_8_9_bytes_are_never_truncated(self):
        nine = b'\x01\x02\x03\x04\x05\x06\x07\x08\x09'
        with tempfile.TemporaryDirectory() as root:
            report, ledgers = run_synthetic(root, {b'one': [insert(identifier=b'\x04\x00\x00\x00'),
                                                             sample(identifier=b'\x04\x00\x00\x00'),
                                                             frame_update(), metadata(nine)]})
            client_ids = [row['identifier'] for row in ledgers['client']]
            system_ids = [row['identifier'] for row in ledgers['system']]
            self.assertEqual({item['length'] for item in client_ids + system_ids}, {4, 8, 9})
            nine_item = next(item for item in client_ids if item['length'] == 9)
            self.assertEqual(nine_item['hex'], nine.hex())
            self.assertIsNone(nine_item['little_endian_value'])
            declaration = next(item for item in report['identifier_observations'] if item['identifier_length'] == 9)
            self.assertEqual(declaration['declaration'], 'format_declares_shared_image_queue_id_encoding_unverified')
            self.assertEqual(report['verified_app_object_edges'], 0)

    def test_unknown_state_and_out_of_range_state_have_no_presentation_meaning(self):
        with tempfile.TemporaryDirectory() as root:
            report, ledgers = run_synthetic(root, {b'one': [insert(), sample(slots=((65, 255), (178, 100), (18, 100)))]})
            self.assertEqual(report['state_counts']['255'], 1)
            state = next(item for item in report['system_state_observations'] if item['raw_state_byte'] == 255)
            self.assertEqual(state['presentation_meaning'], 'unknown_no_applicable_versioned_definition')
            self.assertEqual(report['actual_presentation_verified'], False)
        arguments = [
            {'type': 'uint64-hex-lowercase', 'value': 65}, {'type': 'fixed-decimal', 'value': 1.0},
            {'type': 'uint64-hex-lowercase', 'value': 7}, {'type': 'uint64', 'value': 0},
            {'type': 'uint64-hex-lowercase', 'value': 65}, {'type': 'uint64', 'value': 256},
            {'type': 'uint64-hex-lowercase', 'value': 178}, {'type': 'uint64', 'value': 100},
            {'type': 'uint64-hex-lowercase', 'value': 18}, {'type': 'uint64', 'value': 100},
        ]
        fields, status = links.named_fields(SAMPLE_FORMAT, arguments)
        self.assertEqual(status, 'state_byte_type_or_bounds_mismatch')
        self.assertEqual(fields, [])

    def test_generation_gaps_and_order_do_not_create_lifecycle_or_object_proof(self):
        rows = [insert(65, 0, order=0), insert(65, 2, order=1), sample(queue=65, generation=9, order=2)]
        with tempfile.TemporaryDirectory() as root:
            report, ledgers = run_synthetic(root, {b'one': rows})
            self.assertEqual(report['counts']['client_sampleGeneration'], 2)
            self.assertEqual(report['counts']['system_queueGeneration'], 1)
            self.assertTrue(all(not link['queue_lifecycle_verified'] for link in report['candidate_links']))
            self.assertEqual(report['association_level']['level_3_queue_generation_lifecycle'], 'not_proven')
            self.assertEqual([row['row_order'] for row in ledgers['client'] + ledgers['system']], [1, 2, 3])

    def test_format_variants_require_exact_layout_and_64bit_values(self):
        arguments = [{'type': 'uint64', 'value': 100},
                     {'type': 'uint64-hex-lowercase', 'value': 2**40 + 3},
                     {'type': 'uint64-hex-lowercase', 'value': 2**32 + 4}]
        fields, status = links.named_fields(FRAME_FORMAT, arguments)
        self.assertEqual(status, 'observed_exact_named_fields_only')
        self.assertEqual([field['value'] for field in fields], [2**40 + 3, 2**32 + 4])
        bad, bad_status = links.named_fields(INSERT_FORMAT, [
            {'type': 'uint64-hex-lowercase', 'value': 65}, {'type': 'fixed-decimal', 'value': 0.1},
            {'type': 'uint64', 'value': 2**64}, {'type': 'uint64-hex-lowercase', 'value': 2}])
        self.assertEqual(bad_status, 'integer_type_or_32bit_bounds_mismatch')
        self.assertEqual(bad, [])
        swapped = insert()
        swapped.message[0], swapped.message[2] = swapped.message[2], swapped.message[0]
        with tempfile.TemporaryDirectory() as root:
            report, ledgers = run_synthetic(root, {b'one': [swapped]})
            self.assertEqual(ledgers['client'][0]['field_status'], 'observed_exact_named_fields_only')
            self.assertEqual(report['verified_app_object_edges'], 0)
        malformed = insert()
        malformed.format_string = 'surfaceID=%{public, name=surfaceID}Q'
        with tempfile.TemporaryDirectory() as root:
            report, ledgers = run_synthetic(root, {b'one': [malformed]})
            self.assertEqual(ledgers['client'][0]['field_status'], 'unsupported_or_ambiguous_argument_layout')
            self.assertEqual(ledgers['client'][0]['fields'], [])

    def test_joint_type_conversion_and_sdk_tag_reject_minimal_reproductions(self):
        fmt = 'surfaceID=%{public, name=surfaceID}#x'
        cases = [
            (fmt, {'type': 'fixed-decimal', 'value': 65.0}),
            ('surfaceID=%{public, name=surfaceID}f', {'type': 'uint64', 'value': 65}),
            (fmt, {'type': 'string', 'value': 65}),
            (fmt, {'value': 65}),
            (fmt, {'type': 'mystery', 'value': 65}),
            ('surfaceID=%{public, name=surfaceID}d', {'type': 'uint64', 'value': 65}),
        ]
        for format_string, argument in cases:
            with self.subTest(format_string=format_string, argument=argument):
                fields, status = links.named_fields(format_string, [argument])
                self.assertEqual(fields, [])
                self.assertNotEqual(status, 'observed_exact_named_fields_only')
        fields, status = links.named_fields(fmt, [{'type': 'uint64', 'value': 65},
                                                  {'type': 'uint64', 'value': 65}])
        self.assertEqual(status, 'unsupported_or_ambiguous_argument_layout')
        self.assertEqual(fields, [])

    def test_integer_objects_reject_bool_subclasses_and_coercion_traps(self):
        class IntSubclass(int):
            pass

        class FloatSubclass(float):
            pass

        class CoercionTrap:
            def __int__(self):
                return 65

            def __str__(self):
                return '65'

        fmt = 'surfaceID=%{public, name=surfaceID}#x'
        cases = [True, 65.0, '65', IntSubclass(65), FloatSubclass(65.0), CoercionTrap()]
        tags = ['uint64', 'fixed-decimal', 'string', 'uint64', 'fixed-decimal', 'uint64']
        for value, tag in zip(cases, tags):
            with self.subTest(type=type(value).__name__, tag=tag):
                fields, status = links.named_fields(fmt, [{'type': tag, 'value': value}])
                self.assertEqual(fields, [])
                self.assertNotEqual(status, 'observed_exact_named_fields_only')

    def test_integer_and_state_boundaries_do_not_truncate_or_wrap(self):
        surface_fmt = 'surfaceID=%{public, name=surfaceID}#x'
        for value in (0, 2**32 - 1):
            fields, status = links.named_fields(surface_fmt, [{'type': 'uint64', 'value': value}])
            self.assertEqual(status, 'observed_exact_named_fields_only')
            self.assertEqual(fields[0]['value'], value)
        for value in (-1, 2**32):
            fields, status = links.named_fields(surface_fmt, [{'type': 'uint64', 'value': value}])
            self.assertEqual((fields, status), ([], 'integer_type_or_32bit_bounds_mismatch'))
        wide_fmt = 'args1=%{public, name=args1}#llx'
        fields, status = links.named_fields(wide_fmt, [{'type': 'uint64-hex-lowercase', 'value': 2**64 - 1}])
        self.assertEqual(status, 'observed_exact_named_fields_only')
        self.assertEqual(fields[0]['value'], 2**64 - 1)
        fields, status = links.named_fields(wide_fmt, [{'type': 'uint64-hex-lowercase', 'value': 2**64}])
        self.assertEqual((fields, status), ([], 'integer_type_or_64bit_bounds_mismatch'))
        state_fmt = 'sample0State=%{public, name=sample0State}c'
        for value in (0, 255):
            fields, status = links.named_fields(state_fmt, [{'type': 'uint64', 'value': value}])
            self.assertEqual(status, 'observed_exact_named_fields_only')
            self.assertEqual(fields[0]['raw_state_byte'], value)
        for value in (-1, 256, True):
            fields, status = links.named_fields(state_fmt, [{'type': 'uint64', 'value': value}])
            self.assertEqual((fields, status), ([], 'state_byte_type_or_bounds_mismatch'))

    def test_real_float_integer_time_and_string_fields_remain_valid(self):
        class FloatSubclass(float):
            pass

        class StringSubclass(str):
            pass

        for fmt, name in [('time=%{public, name=time}f', 'time'),
                          ('preferredLatency=%{public, name=preferredLatency}g', 'preferredLatency')]:
            fields, status = links.named_fields(fmt, [{'type': 'fixed-decimal', 'value': 1.25}])
            self.assertEqual(status, 'observed_exact_named_fields_only')
            self.assertEqual(fields[0], {'field': name, 'value': 1.25, 'argument_index': 0,
                                         'conversion': 'f' if name == 'time' else 'g',
                                         'source': 'exact_observed_format_named_argument'})
        for value in (65, float('inf'), float('nan'), FloatSubclass(1.25)):
            fields, status = links.named_fields('time=%{public, name=time}f',
                                                [{'type': 'fixed-decimal', 'value': value}])
            self.assertEqual(fields, [])
            self.assertNotEqual(status, 'observed_exact_named_fields_only')
        fields, status = links.named_fields('timePresentCalled=%{public, name=timePresentCalled}llu',
                                            [{'type': 'uint64', 'value': 2**63}])
        self.assertEqual(status, 'observed_exact_named_fields_only')
        self.assertEqual(fields[0]['value'], 2**63)
        name_fmt = "Name='%{public, name=name}@'"
        fields, status = links.named_fields(name_fmt, [{'type': 'string', 'value': 'UnityView'}])
        self.assertEqual(status, 'observed_exact_named_fields_only')
        self.assertEqual(fields[0]['value'], 'UnityView')
        for value in (65, StringSubclass('UnityView')):
            fields, status = links.named_fields(name_fmt, [{'type': 'string', 'value': value}])
            self.assertEqual((fields, status), ([], 'named_string_type_or_sdk_type_mismatch'))

    def test_invalid_client_types_never_connect_to_valid_system_integer(self):
        bad_float = insert()
        bad_float.message[0] = decimal(65.0)
        bad_format = insert()
        bad_format.format_string = INSERT_FORMAT.replace('surfaceID}#x', 'surfaceID}f')
        for bad_client, expected_status in [(bad_float, 'integer_sdk_type_mismatch'),
                                            (bad_format, 'unsupported_field_conversion')]:
            with self.subTest(status=expected_status), tempfile.TemporaryDirectory() as root:
                report, ledgers = run_synthetic(root, {b'one': [bad_client, sample()]})
                self.assertEqual(report['counts']['candidate_links'], 0)
                self.assertEqual(ledgers['client'][0]['field_status'], expected_status)
                self.assertEqual(ledgers['client'][0]['fields'], [])
                self.assertTrue(report['object_observations'])
                self.assertTrue(all(item['role'] == 'system' for item in report['object_observations']))
                self.assertEqual(report['verified_app_object_edges'], 0)
        with tempfile.TemporaryDirectory() as root:
            report, ledgers = run_synthetic(root, {b'one': [insert(), sample()]})
            self.assertEqual(report['counts']['candidate_links'], 2)
            self.assertTrue(all(item['level'] == 1 for item in report['candidate_links']))
            self.assertEqual(report['verified_app_object_edges'], 0)

    def test_sample_limits_and_unmatched_values_are_counted(self):
        rows = [insert(65, 0, order=index) for index in range(20)]
        rows += [sample(queue=65, slots=((65, 117), (999, 100), (18, 100)), order=20 + index)
                 for index in range(20)]
        rows += [insert(777, 0, order=40)]
        with tempfile.TemporaryDirectory() as root:
            report, ledgers = run_synthetic(root, {b'one': rows})
            link = next(item for item in report['candidate_links']
                        if item['value'] == 65 and item['system_field'] == 'surfaceID')
            self.assertEqual(len(link['samples']), 16)
            self.assertEqual(link['client_observations'], 20)
            self.assertIn({'field': 'surfaceID', 'value': 777, 'observations': 1},
                          report['client_surface_values_without_system_match'])
            self.assertEqual(report['verified_app_object_edges'], 0)

    def test_object_and_candidate_budgets_preserve_overflow_counts(self):
        with tempfile.TemporaryDirectory() as root:
            report, ledgers = run_synthetic(root, {b'one': [insert(65), sample(queue=65)]},
                                            limits=links.Limits(object_keys=1))
            self.assertGreater(report['omitted']['object_observations'], 0)
            self.assertEqual(report['verified_app_object_edges'], 0)
        with tempfile.TemporaryDirectory() as root:
            report, ledgers = run_synthetic(root, {b'one': [insert(65), sample(queue=65)]},
                                            limits=links.Limits(candidate_links=1))
            self.assertEqual(len(report['candidate_links']), 1)
            self.assertGreater(report['omitted']['candidate_link_observations'], 0)

    def test_scan_and_output_budgets_are_partial_with_mandatory_summary(self):
        with tempfile.TemporaryDirectory() as root:
            report, ledgers = run_synthetic(root, {b'one': [insert(), sample(), frame_update()]},
                                            limits=links.Limits(scan_rows=2))
            self.assertEqual(report['status'], 'partial')
            self.assertEqual(report['stop_reason'], 'scan_row_budget')
            self.assertEqual(report['stop_position']['row_in_payload'], 3)
            self.assertTrue((Path(root) / 'derived' / 'report.json').exists())
        limits = links.Limits(output_bytes=32768, report_reserve_bytes=24576)
        with tempfile.TemporaryDirectory() as root:
            report, ledgers = run_synthetic(root, {b'one': [insert(order=index) for index in range(8)]}, limits=limits)
            self.assertEqual(report['status'], 'partial')
            self.assertEqual(report['stop_reason'], 'ledger_byte_budget')
            self.assertFalse(report['ledgers']['client']['all_confirmed_input_rows_written'])
            self.assertEqual(report['ledgers']['client']['truncated_rows'],
                             report['counts']['client_rows'] - len(ledgers['client']))
            total = sum(path.stat().st_size for path in (Path(root) / 'derived').iterdir() if path.is_file())
            self.assertLessEqual(total, 32768)

    def test_report_only_budget_falls_back_without_losing_counts(self):
        rows = [insert(65)] + [sample(queue=65)] * 16
        limits = links.Limits(output_bytes=65536, report_reserve_bytes=8192)
        with tempfile.TemporaryDirectory() as root:
            report, ledgers = run_synthetic(root, {b'one': rows}, limits=limits)
            self.assertEqual(report['status'], 'completed', report['error'])
            self.assertEqual(report['report_detail_status'], 'summary_only_report_byte_budget')
            self.assertEqual(report['omitted_details']['candidate_links'], report['counts']['candidate_links'])
            self.assertEqual(report['omitted_details']['state_counts'], {'117': 16, '100': 32})
            self.assertTrue((Path(root) / 'derived' / 'report.json').exists())

    def test_payload_sha_and_watermark_failures_write_failed_summary(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / 'source'
            source.mkdir()
            write_source(source, [b'one'])
            (source / 'payloads.bin').write_bytes(b'two')
            with mock.patch.object(links.reader, '_SDKReplayParser', return_value=FakeParser({})):
                report = links.analyze(source, 123, Path(root) / 'derived')
            self.assertEqual(report['status'], 'failed')
            self.assertEqual(report['error']['code'], 'payload_sha_mismatch')
            self.assertTrue((Path(root) / 'derived' / 'report.json').exists())
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / 'source'
            source.mkdir()
            write_source(source, [b'one'])
            manifest = json.loads((source / 'manifest.json').read_text())
            manifest['durability']['confirmed_DATA_bytes'] += 1
            (source / 'manifest.json').write_text(json.dumps(manifest))
            report = links.analyze(source, 123, Path(root) / 'derived')
            self.assertEqual(report['status'], 'failed')
            self.assertEqual(report['error']['code'], 'durability_out_of_bounds')
            self.assertTrue((Path(root) / 'derived' / 'report.json').exists())

    def test_output_io_failure_preserves_source_and_error_states(self):
        with tempfile.TemporaryDirectory() as root:
            with mock.patch.object(links._Writer, 'report', side_effect=OSError('disk full')):
                report, ledgers = run_synthetic(root, {b'one': [insert()]})
            self.assertEqual(report['status'], 'failed')
            self.assertEqual(report['capture_status'], 'completed')
            self.assertEqual(report['derivation_status'], 'failed')
            self.assertEqual(report['error']['code'], 'output_io_error')
            self.assertEqual(report['report_file_status'], 'write_failed')


if __name__ == '__main__':
    unittest.main()
