import unittest

from tools.project_miniapp_queue_rates import SAMPLE_RATE, UPDATE_RATE, project_queue_rates


def make_receipt(*, missing_update=None, wrong_queue=None, duplicate_sample=None):
    rows = []
    for i in range(9):
        tick = i * 250_000_000
        seed = 100 + i

        def add(event, pid, timestamp, identifier, fields):
            rows.append({'event': event, 'pid': pid, 'native_tick': str(timestamp),
                         'identifier_hex': identifier, 'scope_hex': '01', 'time_mapping_seq': 1,
                         'source_seq': 2, 'native_row': len(rows) + 1,
                         'source_payload_sha256': 'a' * 64, 'fields': fields})

        add('ImageQueueInsert', 1, tick, '10', {'sampleGeneration': i, 'surfaceID': 7})
        identifier = '11' if i == wrong_queue else '10'
        fields = {'queueGeneration': i, 'updateSeed': seed, 'surfaceID': 7}
        add('ImageQueueSample', 2, tick + 100, identifier, fields)
        if i == duplicate_sample:
            add('ImageQueueSample', 2, tick + 101, identifier, fields)
        if i != missing_update:
            frame_id = (200 + i).to_bytes(4, 'little') + seed.to_bytes(4, 'little')
            add('FrameUpdate', 2, tick + 200, frame_id.hex(), {})
    return {'format': 'perfcollectios-activity-emitter-counts-v1', 'status': 'complete',
            'activity_stop_integrity': 'local_cancel_reply_and_queues_drained',
            'unsettled_sdk_call': False, 'omitted_candidate_rows': 0, 'stop_discarded_messages': 3,
            'vm': {'error_code': 0, 'carry_bytes': 0},
            'queue_identity_after': {'all_match': True, 'matches_by_pid': {'1': True, '2': True}},
            'process_snapshot': {'identity_verified': True, 'candidates': [
                {'pid': 1, 'name': 'WeChat', 'instance': {'uniqueID': 1}},
                {'pid': 2, 'name': 'backboardd', 'instance': {'uniqueID': 2}},
            ]},
            'queue_evidence': {'evidence_rows': rows, 'typed_row_counts': {},
                               'native_detail_rows_omitted': 0, 'time_mappings': [
                                   {'source_seq': 1, 'ns_numerator': 1, 'ns_denominator': 1},
                               ]}}


class MiniappQueueRateTests(unittest.TestCase):
    def test_incomplete_update_window_stays_null_and_tail_stays_unsealed(self):
        result = project_queue_rates(make_receipt(missing_update=6), 1, 2)
        windows = result['queues'][0]['windows']
        self.assertEqual([w['metrics'][SAMPLE_RATE]['value'] for w in windows], [4.0, 4.0])
        self.assertEqual([w['metrics'][UPDATE_RATE]['value'] for w in windows], [4.0, None])
        self.assertEqual(windows[1]['linked_update_rows'], 3)
        self.assertEqual(windows[1]['metrics'][UPDATE_RATE]['reason'], 'incomplete_unique_frameupdate_coverage')
        self.assertEqual(result['stop_discarded_messages'], 3)
        self.assertFalse(result['presentation_verified'])
        self.assertFalse(result['miniapp_attribution_verified'])

    def test_full_queue_identity_and_duplicate_generation_block_matches(self):
        for overrides in ({'wrong_queue': 2}, {'duplicate_sample': 2}):
            with self.subTest(overrides=overrides):
                result = project_queue_rates(make_receipt(**overrides), 1, 2)
                self.assertEqual(result['unique_host_sample_pairs'], 8)
                windows = [w for group in result['queues'] for w in group['windows']]
                self.assertEqual(len(windows), 1)
                self.assertEqual(windows[0]['begin_sample_tick'], '750000100')

    def test_instance_mismatch_refuses_projection(self):
        receipt = make_receipt()
        receipt['queue_identity_after']['matches_by_pid']['1'] = False
        with self.assertRaisesRegex(ValueError, 'instances'):
            project_queue_rates(receipt, 1, 2)
