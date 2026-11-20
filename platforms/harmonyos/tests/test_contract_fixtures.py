from pathlib import Path
import hashlib
import json
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from build_contract_fixtures import fixture_files, build_bundle


class ContractFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = fixture_files()
        cls.manifest = json.loads(cls.files['manifest.json'])

    def events(self, name):
        path = self.manifest['cases'][name]['path']
        return [json.loads(line) for line in self.files[path].splitlines()]

    def test_generation_is_reproducible_and_manifest_hashes_match(self):
        self.assertEqual(self.files, fixture_files())
        for name, case in self.manifest['cases'].items():
            self.assertEqual(case['sha256'], hashlib.sha256(self.files[case['path']]).hexdigest())
            events = self.events(name)
            self.assertEqual(case['event_count'], len(events))
            expected = list(range(len(events)))
            if name in ('exact_event_retransmission', 'same_event_seq_different_contents'):
                expected = list(range(len(events) - 1))
                expected.insert(-1, expected[-2])
            self.assertEqual(expected, [e['event_seq'] for e in events])
            self.assertTrue(all(e['execution'] == case['execution'] for e in events))

    def test_real_values_match_independent_existing_golden(self):
        from private_recordings import local_recording, assert_updated_smartperf_mapping
        local_recording('real_adapter_last2_expected.json')
        local_recording('real_sp_daemon_last2.txt')
        self.files = fixture_files(include_private=True)
        self.manifest = json.loads(self.files['manifest.json'])
        golden = json.loads((ROOT / 'tests/fixtures/real_adapter_last2_expected.json').read_text(encoding='utf-8'))
        self.assertEqual(golden['source_raw_sha256'], self.manifest['source']['sha256'])
        self.assertEqual((ROOT / 'tests/fixtures/real_sp_daemon_last2.txt').read_bytes(), self.files['real/source.txt'])
        batch = next(e['payload'] for e in self.events('last2') if e['event'] == 'sample_batch')
        self.assertEqual([1790211570447, 1790211571445], [s['source_timestamp']['value'] for s in batch['samples']])
        self.assertEqual([195, 195], self.manifest['real_expectations']['metric_counts'])
        for sample, expected in zip(batch['samples'], golden['samples']):
            assert_updated_smartperf_mapping(self,expected,sample)
            self.assertEqual(expected['raw_fields'], sample['native']['raw_fields'])
            self.assertNotIn('frame_intervals_ns', sample)
            self.assertEqual(sample['native']['frame_intervals_ns'],
                             sample['metrics']['frame_intervals_ns']['value'])
        self.assertEqual(7, len(self.events('last2')))
        self.assertIsNone(self.manifest['source']['original_transport_returncode'])
        self.assertIsNone(batch['host_received_monotonic_ns'])

    def test_legal_boundaries_and_invalid_receiver_injections_are_distinct(self):
        cases = self.manifest['cases']
        self.assertEqual((1, 10), (cases['ten_points']['batch_event_count'], cases['ten_points']['sample_occurrences']))
        self.assertEqual((2, 20), (cases['two_batches']['batch_event_count'], cases['two_batches']['sample_occurrences']))
        self.assertEqual((0, 'failed'), (cases['late_validation_failure']['batch_event_count'], cases['late_validation_failure']['terminal_status']))
        missing = next(e['payload'] for e in self.events('missing_metrics_unknown_semantics') if e['event'] == 'sample_batch')
        self.assertIsNone(missing['samples'][0]['metrics']['fps']['value'])
        self.assertEqual('unknown', missing['samples'][0]['metrics']['fps']['availability'])
        for name in ('same_batch_replay', 'same_id_different_contents', 'source_time_rollback'):
            self.assertEqual('invalid_receiver_fault_injection', cases[name]['validity'])
            self.assertTrue(all(e['fixture_fault_injection'] == name for e in self.events(name)))
        replay = cases['same_batch_replay']
        self.assertEqual((20, 10), (replay['sample_occurrences'], replay['unique_sample_ids']))

    def test_bundle_is_plain_json_and_existing_directory_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            output = build_bundle(Path(temp) / 'bundle')
            for name, data in self.files.items():
                self.assertEqual(data, (output / name).read_bytes())
                if name.endswith('.jsonl'):
                    self.assertTrue(all(isinstance(json.loads(line), dict) for line in data.splitlines()))
            with self.assertRaises(FileExistsError):
                build_bundle(output)
            self.assertEqual(self.files['manifest.json'], (output / 'manifest.json').read_bytes())
