import asyncio
import hashlib
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import probe_kdebug_display as probe
from tools._frame_attribution_probe import ActivityWitness, IdentityEvidence, audit_activity_clocks, audit_paired_capture, compare_object_keys
from test_frame_trace_decode import make_trace, record


def event(tick, *, tid=7, pid=42, loss=False):
    return {'eventid': 0x07020008 if loss else probe.EVENT, 'native_ticks': tick,
            'loss_notification': loss, 'pid': pid, 'tid': tid, 'function_qualifier': 0,
            'raw_cpuid': 0, 'record_seq': tick}


class KdebugDisplayProbeTests(unittest.TestCase):
    def test_exact_object_keys_distinguish_missing_mismatched_and_repeated_evidence(self):
        candidates = [{'raw_args': ['11', '501', '999', '0']}, {'raw_args': ['12', '501', '0', '0']}]
        insert = {'event': 'ImageQueueInsert', 'fields': {'sampleGeneration': 11, 'surfaceID': 501}}
        misleading = {'event': 'ImageQueueSample', 'fields': {'updateSeed': 12, 'surfaceID': 502}}
        result = compare_object_keys(candidates, [insert, insert, misleading])
        first = result['candidate_arg0_arg1_to_target_insert_generation_surface']
        self.assertEqual((first['exact_pairs'], first['unique_both'], first['ambiguous']), (1, 0, 1))
        self.assertEqual(result['candidate_arg0_arg1_to_system_sample_seed_surface']['disposition'],
                         'no_exact_overlap_in_observed_prefix')
        self.assertEqual(compare_object_keys(candidates, [])['target_insert_to_system_sample_generation_seed_surface']['disposition'],
                         'missing_input')
        self.assertEqual(result['verified_object_edges'], 0)

    def test_sample_generation_reuse_outside_overlap_blocks_unique_pair(self):
        candidate = {'raw_args': ['12', '501']}
        sample = {'event': 'ImageQueueSample', 'scope_hex': '21', 'identifier_hex': '0102',
                  'fields': {'updateSeed': 12, 'surfaceID': 501, 'queueGeneration': 10}}
        other = {**sample, 'identifier_hex': '0304', 'fields': {**sample['fields'], 'queueGeneration': 11}}
        comparison = compare_object_keys([candidate], [sample],
                                         observed_prefix=([candidate], [sample, other]))
        result = comparison['candidate_arg0_arg1_to_system_sample_seed_surface']
        self.assertEqual((result['overlap_unique_both'], result['unique_both'], result['ambiguous']), (1, 0, 1))
        self.assertEqual(result['disposition'], 'ambiguous_equality')

    def test_clock_ratio_and_tick_order_keep_epochs_and_generations_separate(self):
        sample = {'event': 'ImageQueueSample', 'pid': 70, 'scope_hex': '21', 'identifier_hex': '0102',
                  'time_mapping_seq': 1, 'native_tick': '20', 'fields': {'queueGeneration': 10}}
        rows = [sample, {**sample, 'native_tick': '18', 'fields': {'queueGeneration': 11}},
                {**sample, 'native_tick': '19'}, {**sample, 'native_tick': '2', 'time_mapping_seq': 2},
                {**sample, 'time_mapping_seq': 3}]
        mappings = [{'source_seq': 1, 'ns_numerator': 250, 'ns_denominator': 6},
                    {'source_seq': 2, 'ns_numerator': 1, 'ns_denominator': 1}]
        report = audit_activity_clocks(rows, mappings, [125, 3])
        self.assertEqual(report['activity_order_groups'], 3)
        self.assertEqual(report['activity_tick_regressions_by_event'], {'ImageQueueSample': 1})
        self.assertEqual(report['missing_mapping_rows_by_event'], {'ImageQueueSample': 1})
        self.assertEqual([item['same_ns_per_tick_as_kdebug'] for item in report['referenced_activity_mappings']],
                         [True, False])
        self.assertFalse(report['common_device_epoch_verified'])

    def test_loss_count_keeps_bounded_examples_without_claiming_coverage(self):
        cadence = probe.Candidates((1, 1), 42)
        for tick in range(probe.MAX_LOSS_EXAMPLES + 2):
            cadence.offer({**event(tick, loss=True), 'args': [tick, 2, 3, 4], 'raw': {'sha256': 'example'}})
        summary = cadence.project()
        self.assertEqual(summary['counts']['loss_notifications'], probe.MAX_LOSS_EXAMPLES + 2)
        self.assertEqual(len(summary['loss_notification_examples']), probe.MAX_LOSS_EXAMPLES)
        self.assertEqual(summary['loss_notification_examples'][0]['raw_args'], ['0', '2', '3', '4'])
        self.assertEqual(summary['loss_coverage'], 'unknown')

    def test_paired_zero_overlap_is_inconclusive_when_evidence_is_incomplete(self):
        key = 'candidate_arg0_arg1_to_system_sample_seed_surface'
        sample = {'event': 'ImageQueueSample', 'fields': {'updateSeed': 12, 'surfaceID': 501}}
        result = {
            'end_reason': 'duration_limit', 'tail_integrity': 'confirmed_drained',
            'kdebug_started_host_perf_ns': 20, 'kdebug_reads_ended_host_perf_ns': 80,
            'decoder': {'status': 'complete'},
            'target': {'instance_matches_after': True}, 'system': {'instance_matches_after': True},
            'candidate': {'loss_coverage': 'confirmed', 'events': [
                {'raw_args': ['12', '501'], 'host_received_perf_ns': 60},
                {'raw_args': ['13', '501'], 'host_received_perf_ns': 50},
            ]},
            'activity_witness': {
                'reason': 'duration_limit', 'first_read_host_perf_ns': 10, 'end_host_perf_ns': 55,
                'stop_integrity': 'local_cancel_reply_and_queues_drained', 'stop_discarded_messages': 0,
                'source_error_seen': False, 'detail_rows_omitted': 0,
                'decoder': {'vm': {'carry_bytes': 0, 'error_code': 0}},
                'observation_counts': {}, 'unknown_formats': [],
                'rows': [{**sample, 'host_observed_perf_ns': 50},
                         {**sample, 'fields': {'updateSeed': 13, 'surfaceID': 501}, 'host_observed_perf_ns': 15}],
            },
        }
        clean = audit_paired_capture(result)
        self.assertEqual(clean['coverage_blockers'], [])
        self.assertEqual((clean['candidate_rows_in_host_overlap'], clean['activity_rows_in_host_overlap']), (1, 1))
        self.assertEqual(clean[key]['disposition'], 'no_exact_overlap_in_observed_prefix')
        self.assertFalse(clean[key]['hypothesis_eliminated'])
        self.assertFalse(clean['clock_identity_verified'])

        cases = [
            ({'tail_integrity': 'unknown'}, {}, 'kdebug_tail_or_loss_unverified'),
            ({'kdebug_transport_fault': {'stage': 'dtx_guard'}}, {}, 'kdebug_transport_fault'),
            ({'unsettled_stages': ['tap_read']}, {}, 'probe_calls_unsettled'),
            ({'messages': {'unsupported_embedded_streams': 1}}, {}, 'kdebug_embedded_streams_unparsed'),
            ({'error': {'stage': 'decode', 'code': 'candidate_tick_limit'}}, {}, 'kdebug_read_incomplete'),
            ({}, {'reason': 'activity_reader_cancelled'}, 'activity_read_incomplete'),
            ({}, {'stop_discarded_messages': 1}, 'activity_tail_incomplete'),
            ({}, {'detail_rows_omitted': 1}, 'activity_decode_or_projection_incomplete'),
            ({}, {'unknown_formats': [{'event': 'ImageQueueSample'}]}, 'activity_decode_or_projection_incomplete'),
        ]
        for capture, activity, expected in cases:
            with self.subTest(expected=expected):
                audit = audit_paired_capture({**result, **capture,
                    'activity_witness': {**result['activity_witness'], **activity}})
                self.assertIn(expected, audit['coverage_blockers'])
                self.assertEqual(audit[key]['exact_pairs'], 0)
                self.assertEqual(audit[key]['disposition'], 'inconclusive_incomplete_coverage')
                self.assertFalse(audit[key]['hypothesis_eliminated'])

    def test_lifecycle_numeric_matches_do_not_relabel_candidate_namespace(self):
        witness = IdentityEvidence(42, 70)
        base = event(10, tid=12)
        witness.observe({**base, 'eventid': 0x07000004, 'args': [999, 70, 0, 0], 'raw_cpuid': 0})
        witness.observe({**base, 'eventid': 0x0700000C, 'args': [999, 0, 0, 0], 'raw_cpuid': 0})
        witness.observe({**base, 'eventid': 0x07000004, 'args': [50, 8, 0, 0], 'raw_cpuid': 0})
        result = witness.project([{'tid': '999', 'raw_cpuid': 20}])
        self.assertEqual([row['kind'] for row in result['lifecycle_rows']], ['newthread', 'thread_terminate'])
        self.assertIn('unverified_source_namespace', result['tid_match_scope'])
    def test_fixed_window_assigns_crossing_interval_to_later_tick_and_keeps_p95_units(self):
        cadence = probe.Candidates((1, 1), 42)
        tick = 0
        cadence.offer(event(tick))
        for ms in [10] * 10 + [30] * 10:
            tick += ms * 1_000_000
            cadence.offer(event(tick))
        self.assertEqual(cadence.windows, [])
        cadence.offer(event(1_000_000_000))
        first, = cadence.windows
        self.assertEqual((first['begin_tick'], first['end_tick_exclusive'], first['intervals']),
                         ('0', '1000000000', 20))
        self.assertEqual(first['candidate_p95_instantaneous_fps'], 100)
        self.assertEqual(first['candidate_frame_time_p95_ms'], 30)
        self.assertEqual(cadence.project()['trailing_intervals'], 1)
        cadence.offer(event(1_000_000_000))  # Equal tick must not add a second interval.
        cadence.offer(event(1_010_000_000))
        self.assertEqual(first['intervals'], 20)
        self.assertEqual(cadence.counts['equal_ticks'], 1)

    def test_big_jank_formulas_diverge_without_stitching_emitter_or_regressed_ticks(self):
        cadence = probe.Candidates((1, 1), 42)
        for ms in (0, 60, 120, 180, 320, 1000):
            cadence.offer(event(ms * 1_000_000))
        frozen, = cadence.windows
        self.assertEqual(frozen['jank_formulas'][probe.THIRD_PARTY]['big_jank_like'], 0)
        self.assertEqual(frozen['jank_formulas'][probe.PERFDOG_PUBLIC]['big_jank_like'], 1)
        cadence.offer(event(1_010_000_000, tid=8, pid=None))
        cadence.offer(event(1_005_000_000, tid=8, pid=None))
        cadence.offer(event(1_020_000_000, loss=True))
        self.assertEqual(cadence.project()['trailing_intervals'], 0)
        self.assertEqual(cadence.counts['emitter_changes'], 1)
        self.assertEqual(cadence.counts['tick_regressions'], 1)
        self.assertEqual(cadence.counts['loss_notifications'], 1)
        self.assertEqual(cadence.windows, [frozen])

    def test_existing_wire_decoder_and_qualifiers_do_not_grant_app_attribution(self):
        time_config = {'numer': 125, 'denom': 3}
        block = make_trace([record(probe.EVENT | 1, 100), record(probe.EVENT | 2, 120),
                            record(0x31800000, 130)])
        messages = probe.stream(time_config, live=True)
        cadence = probe.Candidates((125, 3), 42)
        probe.feed(messages, cadence, block, {'seq': 0, 'offset': 0, 'length': len(block),
                    'sha256': hashlib.sha256(block).hexdigest(), 'host_received_monotonic_ns': 1})
        result = {}
        probe.finish(messages, cadence, result)
        self.assertEqual(result['decoder']['decoded_events'], 3)
        self.assertEqual([row['qualifier'] for row in result['candidate']['events']], [1, 2])
        self.assertEqual(result['candidate']['counts']['threadmap_target'], 2)
        self.assertFalse(result['candidate']['app_metrics_eligible'])
        self.assertEqual(result['capabilities']['B_aggregate_windows']['can_compute'], 'count_rate_only')
        self.assertIsNone(result['capabilities']['C_unconfirmed_layout']['can_compute'])
        self.assertNotIn('host_received_perf_ns', result['candidate']['events'][0])


class KdebugCloseTests(unittest.IsolatedAsyncioTestCase):
    async def test_owned_channel_cancel_attempted_even_when_stop_send_fails(self):
        for stop_fails in (False, True):
            with self.subTest(stop_fails=stop_fails):
                actions = []

                async def sdk_close():
                    actions.append('stop')
                    if stop_fails:
                        raise OSError('stop send failed')

                async def cancel_channel(channel):
                    actions.append('cancel')
                    channel._closed = True

                channel = SimpleNamespace(_closed=False, _queue=SimpleNamespace(qsize=lambda: 1),
                                          _pending_tasks=set(),
                                          _connection=SimpleNamespace(cancel_channel=cancel_channel))
                tap = SimpleNamespace(close=sdk_close, service=SimpleNamespace(
                    _channel=channel, messages=SimpleNamespace(qsize=lambda: 2)))
                receipt = {}
                if stop_fails:
                    with self.assertRaises(OSError):
                        await probe.close_kdebug_tap(tap, receipt)
                    self.assertEqual(receipt['sdk_stop_error'], 'OSError')
                else:
                    await probe.close_kdebug_tap(tap, receipt)
                    self.assertTrue(receipt['sdk_stop_returned'])
                self.assertEqual(actions, ['stop', 'cancel'])
                self.assertTrue(receipt['cancel_returned'])
                self.assertTrue(receipt['local_channel_closed'])
                self.assertEqual(receipt['before_cancel']['service_queue_entries'], 2)
                self.assertEqual(receipt['remote_tail'], 'unknown')
                self.assertFalse(receipt['stop_expects_reply'])


class ActivityWitnessTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_read_is_not_reported_as_deadline(self):
        entered = asyncio.Event()

        async def read():
            entered.set()
            await asyncio.Future()

        witness = ActivityWitness.__new__(ActivityWitness)
        witness.receipt = {'reason': 'not_started'}
        witness.adapter = SimpleNamespace(read=read)
        task = asyncio.create_task(witness.collect(asyncio.get_running_loop().time() + 10, asyncio.Event()))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(witness.receipt['reason'], 'activity_reader_cancelled')
        self.assertIn('end_host_perf_ns', witness.receipt)
