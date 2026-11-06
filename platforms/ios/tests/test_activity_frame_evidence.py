from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from perfcollectios import activity_frame_evidence as evidence


SOURCE = Path(__file__).resolve().parents[3].joinpath('docs-local/ios-activity-real-20261030/evidence')
OVERFLOW_SOURCE = Path(__file__).resolve().parents[3].joinpath('docs-local/ios-activity-overflow-retest-real-20261030-attempt2/evidence')
THROUGHPUT_ROOT = Path(__file__).resolve().parents[3].joinpath('docs-local/ios-activity-throughput-independent-20261030/'
                       'docs-local/ios-activity-throughput-20261030')
PACED_SOURCE = THROUGHPUT_ROOT / 'test-paced-1225958593000000/evidence'
STRICT_SOURCE = THROUGHPUT_ROOT / 'test-strict-1225972859000000/evidence'
LONG_SOURCE = Path(__file__).resolve().parents[3].joinpath('docs-local/ios-activity-durability-retest-real-20261030/evidence')
PROGRESS_SOURCE = Path(__file__).resolve().parents[3].joinpath('docs-local/ios-activity-progress-retest-real-20261030/evidence')
PROGRESS_SOURCE_SHA256 = {
    'manifest.json': '454807bd004f53355ad026e18616a1f5aaee95e1562649d665eec63188c29346',
    'payloads.bin': 'dcb9eb8095b71f68fa7a37bed37c8b4b9cd9cbe2ea07120eb11d8770b27eb38c',
    'payloads.jsonl': 'c966555e374ccf8ea4b7832b946a8c5a1d0d5b569603e460f46a2644d8701f11',
    'events.jsonl': 'cee95cbb99f61343eec38b10e7df5676ab0d6661453daa8e2f8fb2f096f21b3c',
}
LONG_SOURCE_SHA256 = {
    'manifest.json': '760909300bc0e847cd6c384a674207e3338cd9303f0c4c2a62c6d905c9c465e9',
    'payloads.bin': '66df194900bd15c3dd492b69919fcb100631fd181d291fecc8955cb4e82e9864',
    'payloads.jsonl': '598892a4164e61683540cdaf992c413641c35567da821322963c8117fb5d7310',
    'events.jsonl': '94a95e6c75c116d2eba9bd10717348e419fb9a6417ea310b2126809a6ebaeb1c',
}
SOURCE_SHA256 = {
    'manifest.json': '4e6fe0f7577e7bedd930b2f9004d88cb6b5054835cf31fa6f89a1baf0662e9a1',
    'payloads.bin': 'baafc8112b00e13dbef08771cfc4c6c1bde1dff42b2586b208151554a85adbed',
    'payloads.jsonl': '4579988634121d3ddd3b6dc75af9686148dd442ef4ce285ad3346b5231a7cd67',
    'events.jsonl': '01c642734cb074d070a02adf8e1bf7b11772cbb8599aba1b2f606eef315380fb',
}
FORMAT = 'ID is queue ID. surfaceID=%{public, name=surfaceID}#x flags=%{public, name=flags}#x'


@dataclass
class FakeRow:
    process: int
    thread: int
    time: bytes
    name: str
    event_type: str
    subsystem: str
    category: str
    message_type: str
    format_string: str
    message: list
    identifier: bytes
    scope: bytes


def row_for(**changes):
    values = {
        'process': 123, 'thread': 9, 'time': (100).to_bytes(8, 'little'),
        'name': 'ClientDrawable', 'event_type': 'Begin', 'subsystem': 'com.apple.coreanimation',
        'category': 'CAMetalLayer', 'message_type': 'signpost', 'format_string': FORMAT,
        'message': [(b'uint64-hex-lowercase', (157).to_bytes(8, 'little'))],
        'identifier': (417).to_bytes(4, 'little'), 'scope': b'Process\0',
    }
    values.update(changes)
    return FakeRow(**values)


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text(encoding='utf-8').splitlines()]


def write_source(root, payloads, notices=(), *, events=(), v2=False, emitted_rows=None, tails=None):
    root = Path(root)
    root.mkdir(exist_ok=True)
    tails = tails or {}
    raw = bytearray()
    index = []
    for payload in payloads:
        ref = {'file': 'payloads.bin', 'seq': len(index) + 1, 'offset': len(raw), 'length': len(payload),
               'sha256': hashlib.sha256(payload).hexdigest(), 'identity': 'original_DTX_DATA_payload'}
        index.append({'seq': len(index) + 1, 'kind': 'data', 'raw_ref': ref})
        raw.extend(payload)
    for notice in notices:
        index.append({'seq': len(index) + 1, 'kind': 'plist', 'decoded': notice,
                      'raw_ref': None, 'identity': 'decoded_only_no_DTX_raw_ref'})
    index_raw = ''.join(json.dumps(row) + '\n' for row in index).encode('utf-8')
    event_raw = b''.join(json.dumps(row, separators=(',', ':')).encode('utf-8') + b'\n' for row in events)
    (root / 'payloads.bin').write_bytes(raw + tails.get('data', b''))
    (root / 'payloads.jsonl').write_bytes(index_raw + tails.get('index', b''))
    (root / 'events.jsonl').write_bytes(event_raw + tails.get('events', b''))
    manifest = {'status': 'saved_prefix', 'time_mappings': []}
    if v2:
        emitted_rows = len(events) if emitted_rows is None else emitted_rows
        manifest.update(status='completed', capture_status='completed', derivation_status='completed',
                        real_device_validation='synthetic_only', raw_bytes=len(raw),
                        counts={'messages': len(index), 'data_payloads': len(payloads), 'rows': len(events),
                                'emitted_rows': emitted_rows},
                        durability={'schema': 'activity-durability-v2', 'confirmed_source_messages': len(index),
                                    'confirmed_index_bytes': len(index_raw), 'confirmed_DATA_bytes': len(raw),
                                    'confirmed_event_bytes': len(event_raw)})
    (root / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    return index


class FakeParser:
    def __init__(self, rows):
        self.rows = rows
        self.seen = []
        self.sdk = {'version': 'synthetic-offline', 'provider': None, 'device_commands': False}

    def feed(self, payload):
        self.seen.append(payload)
        if payload.startswith(b'forbidden'):
            raise AssertionError('unconfirmed DATA was parsed')
        for row in self.rows.get(payload, []):
            yield row, {'process': [row.process.to_bytes(4, 'little')], 'thread': [row.thread.to_bytes(4, 'little')]}


def run_synthetic(root, rows_by_payload, payloads=None, limits=None):
    payloads = list(rows_by_payload) if payloads is None else payloads
    write_source(root, payloads)
    parser = FakeParser(rows_by_payload)
    with mock.patch.object(evidence, '_SDKReplayParser', return_value=parser):
        report = evidence.analyze(root, 123, Path(root) / 'derived', limits=limits, compare_events=False)
    ledger = read_jsonl(Path(root) / 'derived' / 'target-graphics-ledger.jsonl')
    return report, ledger


class RealActivityFrameEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.output = Path(cls.temporary.name) / 'real'
        cls.report = evidence.analyze(SOURCE, 2865, cls.output)
        cls.ledger = read_jsonl(cls.output / 'target-graphics-ledger.jsonl')

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def test_real_replay_counts_hashes_and_attribution_boundaries(self):
        report = self.report
        self.assertEqual(report['status'], 'completed', report['error'])
        self.assertEqual(report['counts']['payloads'], 6)
        self.assertEqual(report['counts']['rows'], 1406)
        self.assertEqual(report['counts']['target_rows'], 453)
        self.assertEqual(report['counts']['target_graphics_rows'], 182)
        self.assertEqual(report['counts']['target_graphics_by_class'], {
            'CAMetalLayer.Stalls/DrawableLifetime': 74,
            'CAMetalLayer/ClientDrawable': 72,
            'CAImageQueue/ImageQueueInsert': 36,
        })
        self.assertEqual(report['counts']['target_record_kinds'], {
            'signpost_begin': 73, 'signpost_end': 73, 'signpost_event': 36,
        })
        self.assertEqual(report['raw_bytes_indexed'], 567658)
        self.assertEqual(report['original_summary_rows'], 1406)
        self.assertEqual(report['source_sha256_before'], SOURCE_SHA256)
        self.assertEqual(report['source_sha256_after'], SOURCE_SHA256)
        self.assertTrue(report['source_files_unchanged'])
        self.assertEqual(report['attribution']['target_process_instance'], 'unknown')
        self.assertEqual(report['attribution']['presented_or_discarded'], 'unknown')
        self.assertEqual(report['attribution']['app_fps'], 'not_proven')
        self.assertIsNone(report['provider'])
        self.assertFalse(report['device_commands'])
        self.assertFalse(report['network_calls'])

    def test_real_queue_candidates_and_signpost_identity_limits(self):
        self.assertEqual(len(self.ledger), 182)
        self.assertTrue(all(row['queue_id_candidate']['status'] == 'observed' for row in self.ledger))
        self.assertEqual({row['queue_id_candidate']['value'] for row in self.ledger}, {15, 157, 182})
        self.assertTrue(all(row['native_field_presence'] == {'process': 'observed', 'thread': 'observed'}
                            for row in self.ledger))
        self.assertEqual({row['signpost_identity']['identifier_little_endian_value'] for row in self.ledger}, {417})
        associations = self.report['associations']
        self.assertEqual(len(associations['pairs']), 73)
        self.assertEqual(associations['unmatched'], [])
        self.assertEqual(len(associations['queue_candidates']), 3)
        self.assertEqual(sum(len(group['rows']) for group in associations['queue_candidates']), 182)
        self.assertTrue(all(group['unique_drawable_or_imagequeue_identity'] == 'unknown'
                            for group in associations['queue_candidates']))
        self.assertEqual(len(associations['conflicts']), 152)
        self.assertTrue(all(item['kind'] == 'signpost_identifier_reuse_not_business_object_conflict'
                            for item in associations['conflicts']))
        by_order = {row['row_order']: row for row in self.ledger}
        self.assertEqual(by_order[42]['queue_id_candidate']['value'], 182)
        self.assertEqual(by_order[44]['queue_id_candidate']['value'], 182)
        self.assertEqual(by_order[44]['record_kind'], 'signpost_event')
        self.assertEqual(by_order[44]['presentation_status'], 'unknown')

    def test_real_time_mapping_remains_decoded_only(self):
        mapping = self.report['time_mappings'][0]
        self.assertEqual(mapping['identity'], 'decoded_only')
        self.assertEqual(mapping['decoded_ref']['identity'], 'decoded_only_no_DTX_raw_ref')
        self.assertEqual(mapping['values']['numerator'], 125)
        self.assertEqual(mapping['values']['denominator'], 3)
        self.assertTrue(all(row['clock_conversion'] == 'not_performed' for row in self.ledger))

    def test_real_payload_split_uses_one_continuous_parser_and_carry(self):
        index = read_jsonl(SOURCE / 'payloads.jsonl')
        entry = next(row for row in index if row['kind'] == 'data')
        ref = entry['raw_ref']
        with (SOURCE / 'payloads.bin').open('rb') as stream:
            stream.seek(ref['offset'])
            payload = stream.read(ref['length'])
        cut = len(payload) // 3
        parser = evidence._SDKReplayParser(evidence.Limits())
        rows = list(parser.feed(payload[:cut])) + list(parser.feed(payload[cut:]))
        original = [row for row in read_jsonl(SOURCE / 'events.jsonl') if row['message_seq'] == entry['seq']]
        self.assertEqual(len(rows), len(original))
        self.assertEqual([row.process for row, native in rows], [row['process'] for row in original])
        self.assertTrue(all(native for row, native in rows))


class NewPrefixRealEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        root = Path(cls.temporary.name)
        cls.old = evidence.analyze(OVERFLOW_SOURCE, 2873, root / 'old17')
        cls.paced = evidence.analyze(PACED_SOURCE, 2873, root / 'paced')
        cls.strict = evidence.analyze(STRICT_SOURCE, 2873, root / 'strict')

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def test_legacy_failed_capture_rebuilds_beyond_saved_event_prefix(self):
        report = self.old
        self.assertEqual(report['status'], 'completed', report['error'])
        self.assertEqual(report['capture_status'], 'failed')
        self.assertEqual(report['derivation_status'], 'not_recorded_legacy_v1')
        self.assertEqual(report['input_contract'], 'legacy-v1')
        self.assertEqual(report['counts']['payloads'], 17)
        self.assertEqual(report['counts']['rows'], 3812)
        self.assertEqual(report['counts']['target_rows'], 1188)
        self.assertEqual(report['counts']['target_graphics_rows'], 480)
        self.assertEqual(report['counts']['confirmed_summary_rows_compared'], 1582)
        self.assertEqual(report['counts']['offline_reconstructed_rows'], 2230)
        self.assertEqual(report['source_counts']['rows'], 1582)
        self.assertEqual(report['source_counts']['messages'], 42)
        self.assertEqual(report['source_capture']['received_messages'], 42)
        self.assertEqual(report['source_capture']['unconfirmed_received_messages'], 6)
        self.assertEqual(report['source_capture']['original_error']['code'], 'pending_budget_exceeded')
        self.assertTrue(report['source_files_unchanged'])
        self.assertEqual(report['attribution']['app_fps'], 'not_proven')

    def test_v2_completed_capture_matches_all_confirmed_events(self):
        report = self.paced
        self.assertEqual(report['status'], 'completed', report['error'])
        self.assertEqual(report['capture_status'], 'completed')
        self.assertEqual(report['derivation_status'], 'completed')
        self.assertEqual(report['input_contract'], 'activity-durability-v2')
        self.assertEqual(report['counts']['rows'], 3812)
        self.assertEqual(report['counts']['target_rows'], 1188)
        self.assertEqual(report['counts']['confirmed_summary_rows_compared'], 3812)
        self.assertEqual(report['counts']['offline_reconstructed_rows'], 0)
        self.assertEqual(report['durability']['confirmed_source_messages'], 36)
        self.assertEqual(report['durability']['confirmed_DATA_bytes'], 1560300)
        self.assertEqual(report['durability']['confirmed_event_bytes'], 8505891)
        self.assertTrue(all(info['unconfirmed_bytes'] == 0 for info in report['physical_prefixes'].values()))
        self.assertTrue(report['synthetic_device_evidence'])
        self.assertTrue(report['source_files_unchanged'])

    def test_v2_strict_derivation_failure_does_not_block_confirmed_raw_rebuild(self):
        report = self.strict
        self.assertEqual(report['status'], 'completed', report['error'])
        self.assertEqual(report['capture_status'], 'completed')
        self.assertEqual(report['derivation_status'], 'failed')
        self.assertEqual(report['source_counts']['rows'], 1582)
        self.assertEqual(report['source_counts']['emitted_rows'], 1582)
        self.assertEqual(report['counts']['rows'], 3812)
        self.assertEqual(report['counts']['target_rows'], 1188)
        self.assertEqual(report['counts']['confirmed_summary_rows_compared'], 1582)
        self.assertEqual(report['counts']['offline_reconstructed_rows'], 2230)
        self.assertEqual(report['counts']['target_graphics_by_class'], {
            'CAMetalLayer.Stalls/DrawableLifetime': 192,
            'CAMetalLayer/ClientDrawable': 192,
            'CAImageQueue/ImageQueueInsert': 96,
        })
        self.assertEqual(report['durability']['confirmed_event_bytes'], 3530587)
        self.assertEqual(report['physical_prefixes']['payloads.bin']['unconfirmed_bytes'], 0)
        self.assertTrue(report['synthetic_device_evidence'])
        self.assertTrue(report['source_files_unchanged'])

    def test_new_prefix_graphics_remain_signpost_intervals_not_presented_frames(self):
        for report in (self.old, self.paced, self.strict):
            with self.subTest(contract=report['input_contract'], derivation=report['derivation_status']):
                self.assertEqual(len(report['associations']['pairs']), 192)
                self.assertEqual(report['associations']['unmatched'], [])
                self.assertEqual(report['attribution']['presented_or_discarded'], 'unknown')
                self.assertEqual(report['attribution']['app_jank'], 'not_proven')


class LongPrefixRealEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.output = Path(cls.temporary.name) / 'long89'
        cls.report = evidence.analyze(LONG_SOURCE, 3031, cls.output)
        cls.ledger = read_jsonl(cls.output / 'target-graphics-ledger.jsonl')

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def test_89data_completes_beyond_confirmed_summary_without_overwriting_dual_status(self):
        report = self.report
        rows = report['counts']['rows']
        self.assertEqual(report['status'], 'completed', report['error'])
        self.assertEqual(report['capture_status'], 'failed')
        self.assertEqual(report['derivation_status'], 'failed')
        self.assertGreater(rows, 4096)
        self.assertEqual(report['counts']['scanned_rows'], rows)
        self.assertEqual(report['scan']['scanned_rows'], rows)
        self.assertTrue(report['scan']['all_confirmed_index_processed'])
        self.assertIsNone(report['stop_reason'])
        self.assertEqual(report['counts']['payloads'], 89)
        self.assertEqual(report['original_summary_rows'], 4096)
        self.assertEqual(report['counts']['confirmed_summary_rows_compared'], 4096)
        self.assertEqual(report['counts']['offline_reconstructed_rows'], rows - 4096)
        self.assertEqual(report['counts']['target_graphics_rows'], len(self.ledger))
        self.assertEqual(report['source_sha256_before'], LONG_SOURCE_SHA256)
        self.assertEqual(report['source_sha256_after'], LONG_SOURCE_SHA256)
        self.assertTrue(report['source_files_unchanged'])
        self.assertEqual(report['source_capture']['loss_or_drop'], 'unknown')
        self.assertFalse(report['source_capture']['complete_window'])
        self.assertEqual(report['attribution']['app_fps'], 'not_proven')

    def test_89data_symbol_inventory_and_all_retained_payload_refs_are_bounded_and_verified(self):
        inventory = self.report['target_coreanimation_symbols']
        self.assertEqual(inventory['retained_keys'], 5)
        self.assertEqual(inventory['overflow_rows_for_unretained_keys'], 0)
        self.assertEqual(inventory['lexical_candidate_rows_outside_target_ledger'], 0)
        self.assertEqual(inventory['candidate_field_observations'], [])
        self.assertTrue(all(len(item['samples']) <= 4 for item in inventory['symbols']))
        self.assertEqual({(item['category'], item['name'], item['event_phase']) for item in inventory['symbols']}, {
            ('CAMetalLayer.Stalls', 'DrawableLifetime', 'Begin'),
            ('CAMetalLayer.Stalls', 'DrawableLifetime', 'End'),
            ('CAMetalLayer', 'ClientDrawable', 'Begin'),
            ('CAMetalLayer', 'ClientDrawable', 'End'),
            ('CAImageQueue', 'ImageQueueInsert', 'Event'),
        })
        ledger_seqs = {row['payload_ref']['seq'] for row in self.ledger}
        refs = {row['seq']: row for row in self.report['payload_refs']}
        self.assertTrue(ledger_seqs <= set(refs))
        with (LONG_SOURCE / 'payloads.bin').open('rb') as stream:
            for seq in ledger_seqs:
                ref = refs[seq]
                stream.seek(ref['offset'])
                payload = stream.read(ref['length'])
                self.assertEqual(len(payload), ref['length'])
                self.assertEqual(hashlib.sha256(payload).hexdigest(), ref['sha256'])
        self.assertTrue(all(row['presentation_status'] == 'unknown' for row in self.ledger))
        self.assertTrue(all(row['queue_id_candidate']['scope'].endswith('not_unique_drawable_or_imagequeue_identity')
                            for row in self.ledger))


class ProgressReportBudgetRealTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.output = Path(cls.temporary.name) / 'progress102'
        cls.report = evidence.analyze(PROGRESS_SOURCE, 3040, cls.output)
        cls.ledger_path = cls.output / 'target-graphics-ledger.jsonl'
        cls.ledger = read_jsonl(cls.ledger_path)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def test_102data_complete_scan_and_ledger_fit_with_mandatory_report(self):
        report = self.report
        self.assertEqual(report['status'], 'completed', report['error'])
        self.assertEqual(report['capture_status'], 'completed')
        self.assertEqual(report['derivation_status'], 'failed')
        self.assertEqual(report['counts']['rows'], 23879)
        self.assertEqual(report['counts']['confirmed_summary_rows_compared'], 4096)
        self.assertEqual(report['counts']['offline_reconstructed_rows'], 19783)
        self.assertTrue(report['scan']['all_confirmed_index_processed'])
        self.assertTrue(report['source_capture']['complete_window'])
        self.assertEqual(report['ledger']['rows_written'], 2972)
        self.assertEqual(report['ledger']['truncated_rows'], 0)
        self.assertTrue(report['ledger']['all_scanned_target_graphics_rows_written'])
        self.assertTrue(report['ledger']['all_confirmed_input_target_graphics_rows_written'])
        self.assertEqual(report['ledger']['bytes'], self.ledger_path.stat().st_size)
        self.assertEqual(report['ledger']['sha256'], hashlib.sha256(self.ledger_path.read_bytes()).hexdigest())
        report_bytes = (self.output / 'report.json').stat().st_size
        total_bytes = report_bytes + self.ledger_path.stat().st_size
        self.assertLessEqual(report_bytes, report['output_budget']['report_reserve_bytes'])
        self.assertLessEqual(self.ledger_path.stat().st_size, report['output_budget']['ledger_byte_limit'])
        self.assertLessEqual(total_bytes, 8 * 1024**2)
        self.assertEqual(report['report_file_status'], 'written')
        self.assertEqual(report['report_detail_status'], 'bounded_details')
        self.assertEqual(json.loads((self.output / 'report.json').read_text()), report)
        self.assertEqual(report['source_sha256_before'], PROGRESS_SOURCE_SHA256)
        self.assertEqual(report['source_sha256_after'], PROGRESS_SOURCE_SHA256)

    def test_102data_omission_counts_refs_and_semantics_remain_explicit(self):
        report = self.report
        associations = report['associations']
        self.assertEqual(associations['counts'], {'pairs': 1189, 'unmatched': 0, 'conflicts': 2692})
        self.assertEqual(associations['omitted_samples'], {'pairs': 933, 'unmatched': 0, 'conflicts': 2436})
        self.assertEqual(len(associations['pairs']), 256)
        self.assertEqual(len(associations['conflicts']), 256)
        self.assertEqual(associations['queue_candidate_rows'], 2972)
        self.assertTrue(all(group['omitted_rows'] == group['row_count'] - len(group['rows'])
                            for group in associations['queue_candidates']))
        inventory = report['target_coreanimation_symbols']
        self.assertEqual(inventory['retained_keys'], 5)
        self.assertEqual(inventory['lexical_candidate_rows_outside_target_ledger'], 0)
        self.assertEqual(inventory['candidate_field_observations'], [])
        self.assertEqual(report['attribution']['presented_or_discarded'], 'unknown')
        self.assertEqual(report['attribution']['app_fps'], 'not_proven')
        ledger_seqs = {row['payload_ref']['seq'] for row in self.ledger}
        refs = {row['seq']: row for row in report['payload_refs']}
        self.assertTrue(ledger_seqs <= set(refs))
        with (PROGRESS_SOURCE / 'payloads.bin').open('rb') as stream:
            for seq in ledger_seqs:
                ref = refs[seq]
                stream.seek(ref['offset'])
                self.assertEqual(hashlib.sha256(stream.read(ref['length'])).hexdigest(), ref['sha256'])


class SyntheticActivityFrameEvidenceTests(unittest.TestCase):
    def test_begin_end_pair_and_queue_candidate_across_payloads(self):
        begin = row_for()
        end = row_for(event_type='End', time=(101).to_bytes(8, 'little'))
        with tempfile.TemporaryDirectory() as root:
            report, ledger = run_synthetic(root, {b'one': [begin], b'two': [end]})
            self.assertEqual(report['status'], 'completed', report['error'])
            self.assertEqual(len(ledger), 2)
            self.assertEqual(ledger[0]['queue_id_candidate']['value'], 157)
            self.assertEqual(ledger[0]['native_field_presence']['process'], 'observed')
            pair = report['associations']['pairs'][0]
            self.assertEqual((pair['begin_payload_seq'], pair['end_payload_seq']), (1, 2))
            self.assertEqual(pair['raw_duration_ticks'], 1)
            self.assertEqual(pair['presented'], 'unknown')
            self.assertEqual(report['associations']['queue_candidates'][0]['surfaceID'], 157)

    def test_signpost_identifier_reuse_is_not_a_drawable_object_conflict(self):
        other = row_for(event_type='Event', category='CAImageQueue', name='ImageQueueInsert')
        with tempfile.TemporaryDirectory() as root:
            report, ledger = run_synthetic(root, {b'one': [row_for(), other]})
            conflict = report['associations']['conflicts'][0]
            self.assertEqual(conflict['kind'], 'signpost_identifier_reuse_not_business_object_conflict')
            self.assertEqual(report['attribution']['drawable_or_imagequeue_object_identity'], 'unknown')
            self.assertEqual(len(report['associations']['queue_candidates'][0]['rows']), 2)

    def test_begin_while_active_and_unmatched_end_remain_explicit(self):
        with tempfile.TemporaryDirectory() as root:
            report, ledger = run_synthetic(root, {b'one': [row_for(), row_for(), row_for(event_type='End')]})
            kinds = {item['kind'] for item in report['associations']['conflicts']}
            self.assertIn('begin_while_active', kinds)
            self.assertIn('replaced_begin', {item['kind'] for item in report['associations']['unmatched']})
            self.assertEqual(len(report['associations']['pairs']), 1)
        with tempfile.TemporaryDirectory() as root:
            report, ledger = run_synthetic(root, {b'one': [row_for(event_type='End')]})
            self.assertEqual(report['associations']['unmatched'][0]['kind'], 'end_without_begin')

    def test_pid_reuse_and_process_instance_remain_unknown(self):
        first = row_for(process=123)
        second = row_for(process=123, event_type='End', thread=10)
        with tempfile.TemporaryDirectory() as root:
            report, ledger = run_synthetic(root, {b'one': [first], b'two': [second]})
            self.assertEqual({row['process'] for row in ledger}, {123})
            self.assertTrue(all(row['pid_reuse'] == 'unknown' for row in ledger))
            self.assertEqual(report['target']['process_instance'], 'unknown')
            self.assertEqual(report['target']['pid_reuse'], 'unknown')

    def test_truncated_payload_fails_without_changing_the_temporary_source(self):
        with tempfile.TemporaryDirectory() as root:
            write_source(root, [b'abc'])
            (Path(root) / 'payloads.bin').write_bytes(b'ab')
            before = evidence.source_hashes(root)
            with mock.patch.object(evidence, '_SDKReplayParser', return_value=FakeParser({})):
                report = evidence.analyze(root, 123, Path(root) / 'derived', compare_events=False)
            self.assertEqual(report['status'], 'failed')
            self.assertEqual(report['error']['code'], 'truncated_payload')
            self.assertEqual(evidence.source_hashes(root), before)

    def test_payload_sha_mismatch_fails_closed(self):
        with tempfile.TemporaryDirectory() as root:
            write_source(root, [b'abc'])
            (Path(root) / 'payloads.bin').write_bytes(b'abd')
            with mock.patch.object(evidence, '_SDKReplayParser', return_value=FakeParser({})):
                report = evidence.analyze(root, 123, Path(root) / 'derived', compare_events=False)
            self.assertEqual(report['status'], 'failed')
            self.assertEqual(report['error']['code'], 'payload_sha_mismatch')
            self.assertEqual(report['counts']['rows'], 0)

    def test_sequence_gap_and_offset_discontinuity_are_rejected(self):
        for mutation in ('seq', 'offset'):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as root:
                index = write_source(root, [b'a', b'b'])
                if mutation == 'seq':
                    index[1]['seq'] = 3
                else:
                    index[1]['raw_ref']['offset'] = 2
                (Path(root) / 'payloads.jsonl').write_text(
                    ''.join(json.dumps(row) + '\n' for row in index), encoding='utf-8')
                with self.assertRaises(evidence.EvidenceError) as caught:
                    evidence.read_index(root, evidence.Limits())
                self.assertEqual(caught.exception.code, 'noncontiguous_index')

    def test_unindexed_trailing_bytes_are_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            write_source(root, [b'abc'])
            with (Path(root) / 'payloads.bin').open('ab') as stream:
                stream.write(b'd')
            with mock.patch.object(evidence, '_SDKReplayParser', return_value=FakeParser({})):
                report = evidence.analyze(root, 123, Path(root) / 'derived', compare_events=False)
            self.assertEqual(report['error']['code'], 'unindexed_payload_bytes')

    def test_decoded_only_notice_cannot_claim_raw_identity(self):
        with tempfile.TemporaryDirectory() as root:
            index = write_source(root, [b'a'], notices=[{'notice': 'Time Mapping'}])
            rows, total = evidence.read_index(root, evidence.Limits())
            self.assertIsNone(rows[1]['raw_ref'])
            self.assertEqual(rows[1]['identity'], 'decoded_only_no_DTX_raw_ref')
            self.assertEqual(total, 1)
            index[1]['identity'] = 'original_DTX_DATA_payload'
            (Path(root) / 'payloads.jsonl').write_text(
                ''.join(json.dumps(row) + '\n' for row in index), encoding='utf-8')
            with self.assertRaises(evidence.EvidenceError) as caught:
                evidence.read_index(root, evidence.Limits())
            self.assertEqual(caught.exception.code, 'identity_conflict')

    def test_raw_and_native_value_budgets_fail_closed(self):
        with tempfile.TemporaryDirectory() as root:
            write_source(root, [b'abc'])
            with self.assertRaises(evidence.EvidenceError) as caught:
                evidence.read_index(root, evidence.Limits(raw_bytes=2))
            self.assertEqual(caught.exception.code, 'budget_exceeded')
        with self.assertRaises(evidence.EvidenceError) as caught:
            evidence._native('abc', evidence.Limits(string_bytes=2))
        self.assertEqual(caught.exception.stage, 'summarize')
        with self.assertRaises(evidence.EvidenceError):
            evidence._native([[0]], evidence.Limits(depth=1))

    def test_scan_crosses_4096_without_growing_summary_or_target_ledger(self):
        noise = row_for(process=999, subsystem='other', category='Other', name='Log')
        with tempfile.TemporaryDirectory() as root:
            report, ledger = run_synthetic(root, {b'noise': [noise] * 4100, b'target': [row_for()]})
            self.assertEqual(report['status'], 'completed', report['error'])
            self.assertEqual(report['counts']['scanned_rows'], 4101)
            self.assertEqual(report['original_summary_rows'], 0)
            self.assertEqual(len(ledger), 1)
            self.assertEqual(ledger[0]['row_order'], 4101)

    def test_scan_budget_returns_partial_with_exact_next_row_reference(self):
        noise = row_for(process=999, subsystem='other', category='Other', name='Log')
        with tempfile.TemporaryDirectory() as root:
            report, ledger = run_synthetic(root, {b'noise': [noise] * 3}, limits=evidence.Limits(scan_rows=2))
            self.assertEqual(report['status'], 'partial')
            self.assertEqual(report['stop_reason'], 'scan_row_budget')
            self.assertIsNone(report['error'])
            self.assertEqual(report['counts']['scanned_rows'], 2)
            self.assertFalse(report['scan']['all_confirmed_index_processed'])
            self.assertEqual(report['stop_position']['payload_seq'], 1)
            self.assertEqual(report['stop_position']['row_in_payload'], 3)
            self.assertEqual(report['stop_position']['scanned_rows'], 2)
            self.assertEqual(report['stop_position']['raw_ref']['sha256'], hashlib.sha256(b'noise').hexdigest())
            self.assertEqual(ledger, [])

    def test_target_ledger_budget_preserves_only_the_bounded_prefix(self):
        with tempfile.TemporaryDirectory() as root:
            report, ledger = run_synthetic(root, {b'one': [row_for()] * 3},
                                           limits=evidence.Limits(ledger_rows=2))
            self.assertEqual(report['status'], 'partial')
            self.assertEqual(report['stop_reason'], 'ledger_row_budget')
            self.assertIsNone(report['error'])
            self.assertEqual(report['stop_position']['row_order'], 3)
            self.assertEqual(report['stop_position']['row_in_payload'], 3)
            self.assertFalse(report['scan']['all_confirmed_index_processed'])
            self.assertEqual(report['counts']['target_graphics_rows'], 2)
            self.assertEqual(report['ledger']['truncated_rows'], 1)
            self.assertFalse(report['ledger']['all_scanned_target_graphics_rows_written'])
            self.assertEqual(len(ledger), 2)
            self.assertEqual(report['target_coreanimation_symbols']['target_pid_rows'], 3)
            self.assertTrue((Path(root) / 'derived' / 'report.json').exists())

    def test_ledger_byte_budget_stops_partial_and_summary_still_fits(self):
        limits = evidence.Limits(output_bytes=32768, report_reserve_bytes=24576)
        with tempfile.TemporaryDirectory() as root:
            report, ledger = run_synthetic(root, {b'one': [row_for()] * 6}, limits=limits)
            self.assertEqual(report['status'], 'partial', report['error'])
            self.assertEqual(report['stop_reason'], 'ledger_byte_budget')
            self.assertEqual(report['report_file_status'], 'written')
            self.assertLess(report['counts']['target_graphics_rows_observed'], 6)
            self.assertEqual(report['ledger']['truncated_rows'],
                             report['counts']['target_graphics_rows_observed'] - len(ledger))
            self.assertFalse(report['scan']['all_confirmed_index_processed'])
            total = sum((Path(root) / 'derived' / name).stat().st_size
                        for name in ('report.json', 'target-graphics-ledger.jsonl'))
            self.assertLessEqual(total, 32768)

    def test_full_report_budget_falls_back_to_mandatory_summary(self):
        candidates = [row_for(category='Other', name='Presented' + str(index), event_type='Event',
                              format_string='F' * 1000, message=[(b'string', b'V' * 1000)])
                      for index in range(4)]
        limits = evidence.Limits(output_bytes=32768, report_reserve_bytes=8192)
        with tempfile.TemporaryDirectory() as root:
            report, ledger = run_synthetic(root, {b'one': candidates}, limits=limits)
            self.assertEqual(report['status'], 'completed', report['error'])
            self.assertEqual(report['report_detail_status'], 'summary_only_report_byte_budget')
            self.assertEqual(report['report_file_status'], 'written')
            self.assertEqual(report['omitted_details']['candidate_field_observations_omitted'], 4)
            self.assertEqual(report['associations']['detail_status'], 'all_association_samples_omitted_by_report_budget')
            self.assertNotIn('candidate_field_observations', report['target_coreanimation_symbols'])
            self.assertEqual(report['target_coreanimation_symbols']['candidate_field_observation_count_before_summary'], 4)
            self.assertLessEqual((Path(root) / 'derived' / 'report.json').stat().st_size, 8192)
            self.assertEqual(ledger, [])

    def test_impossibly_small_summary_budget_returns_failure_instead_of_raising(self):
        limits = evidence.Limits(output_bytes=1024, report_reserve_bytes=256)
        with tempfile.TemporaryDirectory() as root:
            report, ledger = run_synthetic(root, {b'one': [row_for()]}, limits=limits)
            self.assertEqual(report['status'], 'failed')
            self.assertEqual(report['stop_reason'], 'ledger_byte_budget')
            self.assertEqual(report['summary_error']['stage'], 'output')
            self.assertEqual(report['report_file_status'], 'not_written_output_budget')
            self.assertFalse((Path(root) / 'derived' / 'report.json').exists())
            self.assertEqual(ledger, [])

    def test_report_io_failure_returns_failed_without_losing_source_states(self):
        with tempfile.TemporaryDirectory() as root:
            with mock.patch.object(evidence._LedgerWriter, 'report', side_effect=OSError('disk full')):
                report, ledger = run_synthetic(root, {b'one': [row_for()]})
            self.assertEqual(report['status'], 'failed')
            self.assertEqual(report['capture_status'], 'saved_prefix')
            self.assertEqual(report['derivation_status'], 'not_recorded_legacy_v1')
            self.assertTrue(report['scan']['all_confirmed_index_processed'])
            self.assertEqual(report['error']['code'], 'output_io_error')
            self.assertEqual(report['report_file_status'], 'write_failed')
            self.assertEqual(len(ledger), 1)

    def test_symbol_key_sample_candidate_and_field_output_caps(self):
        secret = 'PRIVATE-' + 'x' * 1500
        long_format = FORMAT + secret
        candidate = row_for(category='Other', name='Presented' + secret, event_type='Event',
                            format_string=long_format,
                            message=[(b'uint64-hex-lowercase', (157).to_bytes(8, 'little')),
                                     (b'string', secret.encode('utf-8'))])
        other = row_for(category='Other', name='Discard', event_type='Event')
        limits = evidence.Limits(symbol_keys=1, symbol_samples=1, candidate_observations=1)
        with tempfile.TemporaryDirectory() as root:
            report, ledger = run_synthetic(root, {b'one': [row_for(), row_for(), candidate, other]}, limits=limits)
            self.assertEqual(report['status'], 'completed', report['error'])
            inventory = report['target_coreanimation_symbols']
            self.assertEqual(inventory['retained_keys'], 1)
            self.assertEqual(inventory['overflow_rows_for_unretained_keys'], 2)
            self.assertEqual(len(inventory['symbols'][0]['samples']), 1)
            self.assertEqual(inventory['symbols'][0]['sample_overflow_rows'], 1)
            self.assertEqual(inventory['lexical_candidate_rows_outside_target_ledger'], 2)
            self.assertEqual(inventory['candidate_observation_overflow_rows'], 1)
            self.assertEqual(len(inventory['candidate_field_observations']), 1)
            observation = inventory['candidate_field_observations'][0]
            self.assertEqual(observation['presentation_status'], 'unknown')
            self.assertEqual(observation['format_string_observation']['status'], 'omitted_output_string_budget')
            self.assertEqual(observation['message_arguments'][1]['value_status'], 'omitted_output_string_budget')
            self.assertEqual(len(ledger), 2)
            self.assertNotIn(secret, (Path(root) / 'derived' / 'report.json').read_text())

    def test_output_budget_preserves_confirmed_derived_prefix(self):
        with tempfile.TemporaryDirectory() as root:
            writer = evidence._LedgerWriter(
                Path(root) / 'derived', evidence.Limits(output_bytes=1024, report_reserve_bytes=256))
            writer.write({'row': 1})
            with self.assertRaises(evidence.EvidenceError) as caught:
                writer.write({'large': 'x' * 1024})
            writer.close()
            self.assertEqual(caught.exception.code, 'budget_exceeded')
            self.assertEqual(read_jsonl(Path(root) / 'derived' / 'target-graphics-ledger.jsonl'), [{'row': 1}])


class DurabilitySyntheticTests(unittest.TestCase):
    def test_v2_unconfirmed_full_and_half_line_tails_are_not_read_or_parsed(self):
        begin = row_for()
        end = row_for(event_type='End', time=(101).to_bytes(8, 'little'))
        confirmed_event = evidence._row_signature(begin, 1)
        unconfirmed_event = evidence._json_bytes(evidence._row_signature(end, 2))
        tails = {'data': b'forbidden-unconfirmed', 'index': b'{"seq":99,"kind":"data"}\n',
                 'events': unconfirmed_event + b'{"half_line":'}
        with tempfile.TemporaryDirectory() as root:
            write_source(root, [b'one', b'two'], events=[confirmed_event], v2=True, tails=tails)
            parser = FakeParser({b'one': [begin], b'two': [end]})
            with mock.patch.object(evidence, '_SDKReplayParser', return_value=parser):
                report = evidence.analyze(root, 123, Path(root) / 'derived')
            self.assertEqual(report['status'], 'completed', report['error'])
            self.assertEqual(parser.seen, [b'one', b'two'])
            self.assertEqual(report['counts']['rows'], 2)
            self.assertEqual(report['counts']['confirmed_summary_rows_compared'], 1)
            self.assertEqual(report['counts']['offline_reconstructed_rows'], 1)
            self.assertEqual(report['physical_prefixes']['payloads.bin']['unconfirmed_bytes'], len(tails['data']))
            self.assertEqual(report['physical_prefixes']['payloads.jsonl']['unconfirmed_bytes'], len(tails['index']))
            self.assertEqual(report['physical_prefixes']['events.jsonl']['unconfirmed_bytes'], len(tails['events']))
            self.assertTrue(all(not info['unconfirmed_content_parsed'] for info in report['physical_prefixes'].values()))
            self.assertTrue(all(not info['unconfirmed_used_as_confirmed_evidence']
                                for info in report['physical_prefixes'].values()))
            ledger = read_jsonl(Path(root) / 'derived' / 'target-graphics-ledger.jsonl')
            self.assertEqual([row['derivation_origin'] for row in ledger],
                             ['confirmed_summary_prefix', 'offline_reconstructed'])
            self.assertTrue(all(row['emit_status'] == 'not_inferred_per_row' for row in ledger))

    def test_v2_missing_watermarks_fail_without_physical_end_fallback(self):
        fields = ('confirmed_source_messages', 'confirmed_index_bytes', 'confirmed_DATA_bytes',
                  'confirmed_event_bytes')
        for field in fields:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as root:
                write_source(root, [b'one'], events=[evidence._row_signature(row_for(), 1)], v2=True)
                manifest = json.loads((Path(root) / 'manifest.json').read_text())
                del manifest['durability'][field]
                (Path(root) / 'manifest.json').write_text(json.dumps(manifest))
                with self.assertRaises(evidence.EvidenceError) as caught:
                    evidence.analyze(root, 123, Path(root) / 'derived')
                self.assertEqual(caught.exception.code, 'invalid_durability')

    def test_v2_confirmed_prefix_cut_inside_index_or_event_line_fails(self):
        for name in ('confirmed_index_bytes', 'confirmed_event_bytes'):
            with self.subTest(field=name), tempfile.TemporaryDirectory() as root:
                write_source(root, [b'one'], events=[evidence._row_signature(row_for(), 1)], v2=True)
                manifest = json.loads((Path(root) / 'manifest.json').read_text())
                manifest['durability'][name] -= 1
                (Path(root) / 'manifest.json').write_text(json.dumps(manifest))
                with self.assertRaises(evidence.EvidenceError) as caught:
                    evidence.analyze(root, 123, Path(root) / 'derived')
                self.assertEqual(caught.exception.code, 'incomplete_confirmed_line')

    def test_v2_source_rows_and_emitted_count_conflicts_fail(self):
        for field in ('confirmed_source_messages', 'rows', 'emitted_rows'):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as root:
                write_source(root, [b'one'], events=[evidence._row_signature(row_for(), 1)], v2=True)
                manifest = json.loads((Path(root) / 'manifest.json').read_text())
                if field == 'confirmed_source_messages':
                    manifest['durability'][field] += 1
                else:
                    manifest['counts'][field] += 1
                (Path(root) / 'manifest.json').write_text(json.dumps(manifest))
                with self.assertRaises(evidence.EvidenceError) as caught:
                    evidence.analyze(root, 123, Path(root) / 'derived')
                self.assertEqual(caught.exception.code, 'count_conflict')

    def test_v2_index_and_data_watermark_bounds_are_checked(self):
        for field, delta in (('confirmed_index_bytes', 1), ('confirmed_DATA_bytes', 1),
                             ('confirmed_DATA_bytes', -1)):
            with self.subTest(field=field, delta=delta), tempfile.TemporaryDirectory() as root:
                write_source(root, [b'one'], events=[evidence._row_signature(row_for(), 1)], v2=True)
                manifest = json.loads((Path(root) / 'manifest.json').read_text())
                manifest['durability'][field] += delta
                (Path(root) / 'manifest.json').write_text(json.dumps(manifest))
                with self.assertRaises(evidence.EvidenceError) as caught:
                    evidence.analyze(root, 123, Path(root) / 'derived')
                self.assertEqual(caught.exception.code, 'durability_out_of_bounds')

    def test_confirmed_event_prefix_mismatch_and_overrun_fail(self):
        begin = row_for()
        wrong = evidence._row_signature(row_for(event_type='End'), 1)
        with tempfile.TemporaryDirectory() as root:
            write_source(root, [b'one'], events=[wrong], v2=True)
            with mock.patch.object(evidence, '_SDKReplayParser', return_value=FakeParser({b'one': [begin]})):
                report = evidence.analyze(root, 123, Path(root) / 'derived')
            self.assertEqual(report['status'], 'failed')
            self.assertEqual(report['error']['code'], 'replay_mismatch')
        with tempfile.TemporaryDirectory() as root:
            events = [evidence._row_signature(begin, 1),
                      evidence._row_signature(row_for(event_type='End'), 1)]
            write_source(root, [b'one'], events=events, v2=True)
            with mock.patch.object(evidence, '_SDKReplayParser', return_value=FakeParser({b'one': [begin]})):
                report = evidence.analyze(root, 123, Path(root) / 'derived')
            self.assertEqual(report['status'], 'failed')
            self.assertEqual(report['error']['code'], 'replay_mismatch')

    def test_parser_4619_is_legal_and_8193_fails_with_bounded_evidence(self):
        parser = evidence._SDKReplayParser(evidence.Limits())
        parser.tap.stack.append(b'x' * 4619)
        with self.assertRaises(evidence.EvidenceError) as caught:
            parser.tap.stack.append(b'x' * 8193)
        self.assertEqual(caught.exception.code, 'budget_exceeded')
        self.assertEqual(caught.exception.evidence, {'value_bytes': 8193, 'limit': 8192})

    def test_long_target_format_and_argument_are_hashed_not_exported_or_attributed(self):
        secret = 'PRIVATE-' + 'x' * 1500
        long_format = FORMAT + secret
        row = row_for(format_string=long_format,
                      message=[(b'uint64-hex-lowercase', (157).to_bytes(8, 'little')),
                               (b'string', secret.encode('utf-8'))])
        with tempfile.TemporaryDirectory() as root:
            report, ledger = run_synthetic(root, {b'one': [row]})
            self.assertEqual(report['status'], 'completed', report['error'])
            item = ledger[0]
            self.assertEqual(item['format_string_observation']['status'], 'omitted_output_string_budget')
            self.assertEqual(item['format_string_observation']['sha256'],
                             hashlib.sha256(long_format.encode('utf-8')).hexdigest())
            self.assertEqual(item['queue_id_candidate']['status'], 'unknown')
            self.assertEqual(item['queue_id_candidate']['basis'],
                             'format_omitted_output_budget_not_used_for_attribution')
            self.assertEqual(item['message_arguments'][1]['value_status'], 'omitted_output_string_budget')
            self.assertNotIn(secret, (Path(root) / 'derived' / 'target-graphics-ledger.jsonl').read_text())

    def test_native_missing_fields_are_distinct_from_sdk_zero_values(self):
        row = row_for(process=0, thread=0)
        ref = {'file': 'payloads.bin', 'seq': 1, 'offset': 0, 'length': 0,
               'sha256': hashlib.sha256(b'').hexdigest()}
        item = evidence._ledger_row(row, {}, 1, ref, 1, 1, None, evidence.Limits())
        self.assertEqual(item['process'], 0)
        self.assertEqual(item['thread'], 0)
        self.assertEqual(item['native_field_presence'], {'process': 'missing', 'thread': 'missing'})
        self.assertIsNone(item['native_process'])
        self.assertIsNone(item['native_thread'])


if __name__ == '__main__':
    unittest.main()
