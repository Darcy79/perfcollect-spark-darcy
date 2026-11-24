"""Device-free system graphics windows and pinned SDK integration."""
import asyncio
import hashlib
from itertools import accumulate
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from perfcollectios.continuous_capture import run_continuous_metrics_owned
from perfcollectios.activity_read_owner import ActivityReadOwner
from perfcollectios.continuous_contract import (
    COREPROFILE_FRAME_SOURCE, MANUAL_END_CONDITION, PROJECTION_REF_ENCODING, validate_request,
)
from perfcollectios.continuous_verify import iter_delivery_points, verify_archive
from perfcollectios.coreprofile_graphics import (
    EVENT, INGRESS_GAP, CoreProfileIngress, CoreProfileProjector, CoreProfileSource,
    GraphicsTraceDecoder, GraphicsWindows,
    MAX_FRAME_INTERVALS, METRICS, SOURCE, SCOPE, window_metrics,
)
from perfcollectios.frame_trace_decode import DecodeLimits, RECORD_SIZE, TRACE_LOST_EVENTS, TraceDecodeError
from perfcollectios.graphics_record_filter import GraphicsRecordFilter
from long_activity_fixture import binding, configuration
from test_activity_stop_tail import guarded_sdk
from test_continuous_sdk import MultiDvt
from test_continuous_storage import request
from test_frame_trace_decode import make_trace, record

NS = 1_000_000_000
MS = 1_000_000
KEYS = tuple(item[0] for item in METRICS)


def make_window(intervals, timebase=(1, 1), cadence=None):
    cadence = cadence or GraphicsWindows(timebase)
    tick = 100
    cadence.offer(tick, 0, 1)
    result = None
    for index, delta in enumerate(intervals, 1):
        tick += delta
        result = cadence.offer(tick, index, 1) or result
    return result


class NativeRecordFilterTests(unittest.TestCase):
    def setUp(self):
        self.native = GraphicsRecordFilter(EVENT, TRACE_LOST_EVENTS)
        self.assertTrue(self.native.receipt()['enabled'], self.native.receipt())

    def test_sparse_batches_keep_positions_types_and_legacy_iter_feed(self):
        class Offsets(GraphicsTraceDecoder):
            def _decode_record(self, raw, offset):
                event = super()._decode_record(raw, offset)
                return (*event, offset) if event is not None else None

        expected = [(0, 0), (123, 63), (None, 64), (456, 1023), (None, 1024), (789, 1600)]
        relevant = {seq: (TRACE_LOST_EVENTS | 3, 9) if tick is None else (EVENT | 2, tick)
                    for tick, seq in expected}
        trace = make_trace(record(*relevant.get(i, (0x31800310, 999))) for i in range(1800))
        chunks = (trace[:4094], trace[4094:6257], trace[6257:65553], trace[65553:])
        limits = DecodeLimits(work_bytes=8192)
        fast = Offsets(native_filter=self.native, limits=limits)
        slow = Offsets(limits=limits)
        native_values = [event for chunk in chunks for event in fast.iter_selected(chunk)]
        python_values = [event for chunk in chunks for event in slow.iter_feed(chunk) if event is not None]
        self.assertEqual(native_values, python_values)
        self.assertEqual(native_values, [(tick, seq, 4096 + seq*RECORD_SIZE) for tick, seq in expected])
        self.assertEqual(fast.finish(), slow.finish())
        self.assertGreater(self.native.receipt()['native_blocks'], 0)
        self.assertGreater(self.native.receipt()['python_blocks'], 0)

    def test_unmatched_records_still_consume_event_budget_and_partial_tail_stays_pending(self):
        unmatched = record(0x31800310, 9)
        raw = make_trace([unmatched]*124 + [record(EVENT, 123)] + [unmatched]*5)
        limits = DecodeLimits(events=128)
        for native in (None, self.native):
            decoder = GraphicsTraceDecoder(native_filter=native, limits=limits)
            rows = decoder.iter_selected(raw)
            self.assertEqual(next(rows), (123, 124))
            with self.assertRaises(TraceDecodeError) as error:
                next(rows)
            self.assertEqual((error.exception.code, error.exception.evidence),
                             ('budget_exceeded', {'events': 128, 'limit': 128}))
            self.assertEqual(decoder.decoded_events, 128)
            with self.assertRaisesRegex(TraceDecodeError, 'not fully consumed or previously failed'):
                decoder.finish()
        decoder = GraphicsTraceDecoder(native_filter=self.native)
        tail = record(EVENT, 456)
        self.assertEqual(list(decoder.iter_selected(raw + tail[:17])), [(123, 124)])
        self.assertEqual(decoder.partial_record_bytes, 17)
        self.assertEqual(list(decoder.iter_selected(tail[17:]+b'partial')), [(456, 130)])
        with self.assertRaises(TraceDecodeError) as error:
            decoder.finish()
        self.assertEqual(error.exception.evidence, {'raw_offset': 4096 + 131*64, 'trailing_bytes': 7})

    def test_early_iterator_close_and_unavailable_artifact(self):
        raw = make_trace([record(0x31800310, 9)]*80 + [record(EVENT, 123)]*80)
        decoder = GraphicsTraceDecoder(native_filter=self.native)
        scan = decoder.iter_selected(raw)
        self.assertEqual(next(scan), (123, 80))
        scan.close()
        self.assertEqual(decoder.decoded_events, 81)
        with self.assertRaisesRegex(TraceDecodeError, 'not fully consumed or previously failed'):
            decoder.finish()
        with tempfile.TemporaryDirectory() as directory:
            fallback = GraphicsRecordFilter(EVENT, TRACE_LOST_EVENTS, dll=Path(directory)/'absent.dll')
            decoder = GraphicsTraceDecoder(native_filter=fallback)
            self.assertEqual(list(decoder.iter_selected(raw)), [(123, i) for i in range(80, 160)])
            self.assertEqual(decoder.finish()['decoded_events'], 160)
            self.assertEqual(fallback.receipt()['native_records'], 0)
            self.assertEqual(fallback.receipt()['python_records'], 160)


class WindowTests(unittest.TestCase):
    def test_source_contract_requires_explicit_optional_mode(self):
        value = request()
        self.assertEqual(validate_request(value), value)
        continuous = value['continuous']
        app_frames = continuous['sources']['app_frames']
        app_frames['required'] = False
        with self.assertRaisesRegex(ValueError, 'app_frames'):
            validate_request(value)
        continuous['frame_source'] = COREPROFILE_FRAME_SOURCE
        self.assertEqual(validate_request(value), value)
        app_frames['required'] = True
        with self.assertRaisesRegex(ValueError, 'app_frames'):
            validate_request(value)

    def test_event_rate_exact_thresholds_and_jank_subset(self):
        # Device time is 125/3 ns per tick. Two qualifying intervals
        # contribute 100 ms + 150 ms to Stutter, once each.
        intervals_ms = ([10] * 3 + [100] + [10] * 3 + [150]
                        + [10] * 3 + [50] + [10] * 61)
        window = make_window([ms * 24_000 for ms in intervals_ms], (125, 3))
        values = window_metrics(window)
        self.assertEqual([values[key]['value'] for key in KEYS],
                         [len(intervals_ms), 2, 1, .25])
        self.assertEqual(window['event_count'], window['interval_count'] + 1)
        self.assertEqual(window['frame_intervals_ns'], [ms * MS for ms in intervals_ms])
        self.assertEqual(window['classified_intervals'], len(intervals_ms) - 3)
        self.assertEqual(values[KEYS[0]]['aggregation'], {'weight': NS})
        self.assertEqual(values[KEYS[-1]]['aggregation'], {'weight': NS})
        self.assertTrue(all(metric['native_window'] == window for metric in values.values()))
        self.assertEqual(set(values), set(KEYS))

    def test_thresholds_strict_and_continuity_across_windows(self):
        windows = GraphicsWindows((125, 3))
        self.assertIsNotNone(make_window([240_000] * 100, (125, 3), windows))
        tick = windows.last[0]
        second = None
        for index, delta in enumerate([2_000_000, 240_000, 240_000, 240_000,
                                       3_000_000, 240_000, 240_000, 240_000] + [240_000] * 100, 101):
            tick += delta
            second = windows.offer(tick, index, 2)
            if second:
                break
        self.assertEqual(second['jank_count'], 1)
        self.assertEqual(second['big_jank_count'], 0)
        self.assertEqual(second['classified_intervals'], second['interval_count'])

    def test_native_long_interval_is_jank_when_source_did_not_go_idle(self):
        window = make_window([10 * MS, 10 * MS, 10 * MS, 3 * NS])
        self.assertEqual((window['jank_count'], window['big_jank_count']), (1, 1))
        self.assertEqual(window['jank_elapsed_ticks'], str(3 * NS))

    def test_warmup_and_missing_never_manufacture_zero(self):
        values = window_metrics(make_window([500 * MS, 500 * MS]))
        self.assertEqual(values[KEYS[0]]['value'], 2)
        self.assertTrue(all(values[key]['value'] is None for key in KEYS[1:]))
        self.assertTrue(all(metric['value'] is None and 'aggregation' not in metric
                            for metric in window_metrics(None, 'missing').values()))

    def test_duplicates_regression_and_observed_idle_break_current_window(self):
        windows = GraphicsWindows((1, 1))
        for seq, tick in enumerate((100, 200, 200, 250, 249)):
            windows.offer(tick, seq, 1)
        windows.break_sequence('no_recent_graphics_events')
        windows.offer(249 + 3 * NS, 5, 2)
        result = windows.offer(249 + 4 * NS, 6, 2)
        self.assertEqual(windows.counts['duplicate_tick'], 1)
        self.assertEqual(windows.counts['regressed_tick'], 1)
        self.assertEqual(windows.counts['no_recent_graphics_events'], 1)
        self.assertEqual(result['segment'], 3)
        self.assertEqual(result['interval_count'], 1)
        self.assertEqual(result['classified_intervals'], 0)
        self.assertEqual(result['frame_intervals_ns'], [NS])

    def test_rounding_and_bounded_interval_vector(self):
        window = make_window([1, 2, 3, 2 * NS], (1, 2))
        self.assertEqual(window['frame_intervals_ns'], [1, 1, 2, NS])
        window = make_window([1] * MAX_FRAME_INTERVALS + [NS])
        self.assertEqual(window['interval_count'], MAX_FRAME_INTERVALS + 1)
        self.assertIsNone(window['frame_intervals_ns'])


class IngressTests(unittest.IsolatedAsyncioTestCase):
    def test_byte_gate_counts_every_dropped_notification(self):
        first = SimpleNamespace(identifier=10, payload_data=b'ab', aux_data=b'c')
        second = SimpleNamespace(identifier=11, payload_data=b'de', aux_data=b'')
        last = SimpleNamespace(identifier=12, payload_data=b'f', aux_data=b'')
        clock = iter((100, 105, 106, 107))
        with patch('perfcollectios.coreprofile_graphics.INGRESS_BYTES', 4), patch(
                'perfcollectios.coreprofile_graphics.time', SimpleNamespace(perf_counter_ns=lambda: next(clock))):
            ingress = CoreProfileIngress()
            self.assertTrue(ingress.offer(first, 0, 8, data=True))
            self.assertFalse(ingress.offer(second, 1, 8, data=True))
            ingress.dequeue(first)
            self.assertFalse(ingress.offer(last, 0, 8, data=True))
        summary = ingress.snapshot()
        self.assertEqual(summary['gap_trigger'], 'bytes')
        self.assertEqual(summary['dropped_data_messages'], 2)
        self.assertEqual(summary['dropped_data_bytes'], 3)
        self.assertEqual(summary['first_drop']['dtx_identifier'], 11)
        self.assertEqual(summary['last_drop']['dtx_identifier'], 12)
        self.assertEqual(ingress.pending_bytes, 0)

    def test_160044_aged_burst_retains_all_13_messages(self):
        block = bytes(112 << 10)
        messages = [SimpleNamespace(identifier=i, payload_data=block, aux_data=b'') for i in range(13)]
        clock = iter([*range(12), 1_650_000_000, *range(1_650_000_001, 1_650_000_014)])
        with patch('perfcollectios.coreprofile_graphics.time',
                   SimpleNamespace(perf_counter_ns=lambda: next(clock))):
            ingress = CoreProfileIngress()
            for depth, message in enumerate(messages):
                self.assertTrue(ingress.offer(message, depth, 8, data=True))
            for message in messages:
                ingress.dequeue(message)
        summary = ingress.snapshot()
        self.assertEqual(summary['queue_high_water'], 13)
        self.assertEqual(summary['peak_pending_bytes'], 13 * len(block))
        self.assertGreaterEqual(summary['max_queue_age_ns'], 1_650_000_000)
        self.assertEqual(summary['dropped_data_messages'], 0)
        self.assertEqual(summary['high_water_recent'][-1]['outcome'], 'recovered')

    async def test_local_close_without_cancel_reply_cannot_open_new_tap(self):
        ready = asyncio.get_running_loop().create_future()
        ready.set_result(None)
        source = CoreProfileSource(SimpleNamespace(dtx=SimpleNamespace(_closed=False, _handshake_done=ready)))
        source.ingress.marker_sent = True
        source.ingress.first_drop = {'ordinal': 1}

        async def local_close():
            source.stop_witness['local_channel_closed'] = True

        with patch.object(source, 'stop_receiving', local_close), patch(
                'perfcollectios.coreprofile_graphics.CoreProfileSource', side_effect=AssertionError('unexpected restart')):
            self.assertFalse(await source.reopen_after_gap(lambda: False))
        self.assertEqual(source.recovery['status'], 'old_cancel_unconfirmed')

    async def test_100_bursts_reach_high_water_and_drain_in_exact_order(self):
        from itertools import count
        from pymobiledevice3.dtx.message import DTXMessage, DTXMessageType

        with guarded_sdk() as (_, budget):
            budget.select_transport_profile('continuous_metrics_v1', coreprofile=True)
            dvt = CoreProfileDvt('silent')
            source = CoreProfileSource(dvt)
            decoder = GraphicsTraceDecoder()
            try:
                await source.start()
                channel = source.tap.service._channel

                def push(identifier, block):
                    channel._enqueue_message(DTXMessage(type=DTXMessageType.DATA, channel_code=channel.code,
                        identifier=identifier, conversation_index=0, payload_data=memoryview(block)))

                push(1, make_trace([]))
                _, header = await asyncio.wait_for(source.read(), 1)
                self.assertEqual(list(decoder.iter_feed(header)), [])
                clock = count()
                expected_age = max(source.ingress.max_queue_age_ns, 12)
                with patch('perfcollectios.coreprofile_graphics.time',
                           SimpleNamespace(perf_counter_ns=lambda: next(clock))):
                    for cycle in range(100):
                        expected = list(range(100 + cycle * 12, 112 + cycle * 12))
                        for tick in expected:
                            push(tick, record(EVENT, tick))
                        self.assertEqual(channel._queue.qsize(), 12)
                        # Give the SDK dispatcher a turn before reading; the
                        # two-slot SDK receive queue also exercises its FIFO wait.
                        await asyncio.sleep(0)
                        consumed = []
                        for _ in expected:
                            kind, block = await asyncio.wait_for(source.read(), 1)
                            self.assertEqual(kind, 'data')
                            consumed.extend(tick for tick, _ in decoder.iter_feed(block))
                        self.assertEqual(consumed, expected)
                        self.assertFalse(source.ingress.pending)
                        self.assertEqual(channel._queue.qsize(), 0)
                        self.assertEqual(source.ingress.max_queue_age_ns, expected_age)
                        self.assertEqual(source.ingress.dropped_messages, 0)
                self.assertEqual(source.ingress.high_water_hits, 100)
                episodes = source.ingress.snapshot()['high_water_recent']
                self.assertEqual([episode['number'] for episode in episodes], list(range(37, 101)))
                self.assertEqual(episodes[-1]['outcome'], 'recovered')
                self.assertEqual(episodes[-1]['enqueue_bytes'], 5 * 64)
                self.assertEqual(episodes[-1]['consume_bytes'], 8 * 64)
                self.assertEqual(episodes[-1]['max_oldest_pending_ns'], 12)
                self.assertFalse(budget.failed.is_set())
                await source.stop_receiving()
                dvt.wire(channel.code, record(EVENT, 2000), data=True)
                async with asyncio.timeout(1):
                    while not source.ingress.late_messages:
                        await asyncio.sleep(.005)
                self.assertEqual(source.ingress.late_messages, 1)
                self.assertEqual(source.ingress.late_bytes, 64)
                self.assertFalse(budget.failed.is_set())
            finally:
                await source.stop_receiving()
                await dvt.close()


class CoreProfileDvt(MultiDvt):
    def __init__(self, scenario):
        super().__init__(count=90 if scenario in ('recover', 'sustained') else 4, interval=.16)
        self.scenario = scenario
        self.coreprofile_startup = []
        self.seen_taps = 0
        self.residual_channel = None
        self.release_sysmon = asyncio.Event()
        self.manual_ready = asyncio.Event()
        self.first_sysmon_acked = asyncio.Event()

    async def memory_on(self, code):
        if self.scenario in ('early_wireless', 'early_cancel'):
            await self.release_sysmon.wait()
        await super().memory_on(code)

    async def dispatch(self, channel_code, method, args, expects_reply=True):
        if method in ('machTimeInfo', '_channelCanceled:'):
            from pymobiledevice3.dtx.ns_types import NSMutableArray
            self.counter += 1
            identifier = self.counter
            self.requests.append((channel_code, method))
            self.dtx._pending_replies[identifier] = asyncio.get_running_loop().create_future()
            if method == '_channelCanceled:':
                self.rpc_reply(identifier)
                if int(args[0]) == self.residual_channel:
                    self.wire(self.residual_channel, record(EVENT, 1), data=True)
            else:
                self.rpc_reply(identifier, NSMutableArray(
                    [100, 1, 0 if self.scenario == 'bad_timebase' else 1]))
            return identifier
        channel = self.dtx._channels.get(channel_code)
        if (self.scenario == 'recover' and method == 'stop' and channel is not None
                and channel.identifier.endswith('coreprofilesessiontap') and self.residual_channel is None):
            self.residual_channel = channel_code
            self.dtx._services[channel_code].messages.put_nowait(record(EVENT, 2))
        coreprofile_command = (channel is not None and channel.identifier.endswith('coreprofilesessiontap')
                               and method in ('setConfig:', 'start'))
        identifier = await super().dispatch(channel_code, method, args, expects_reply)
        if coreprofile_command:
            self.coreprofile_startup.append((method, expects_reply))
            if expects_reply:
                self.rpc_reply(identifier)
        return identifier

    async def frames_on(self, code):
        if self.scenario == 'silent':
            return
        self.seen_taps += 1
        tap_number = self.seen_taps
        self.wire(code, {'k': 0, 'cc': 1, 'tv': 2, 'tc': 3})
        if self.scenario == 'cap30':
            high = [16_666_666, 16_666_667, 16_666_667] * 20
            low = [33_333_333, 33_333_333, 33_333_334] * 30
            ticks = list(accumulate(high + low, initial=100))
        else:
            ticks = [tap_number * 100 + index * 20 * MS for index in range(51)]
        # Alternate thread IDs and qualifiers; the scope is the system.
        rows = [record(EVENT | (index % 2), tick, tid=7 + index % 2)
                for index, tick in enumerate(ticks)]
        if self.scenario == 'native_filter':
            rows[:0] = [record(0x31800310, 9)]*80
        raw = make_trace(rows)
        self.wire(code, raw[:4096 + 17], data=True)
        await asyncio.sleep(.04)
        if code not in self.dtx._channels:
            return
        if self.scenario == 'loss':
            extra = record(TRACE_LOST_EVENTS, ticks[-1] + MS)
            raw += extra
        self.wire(code, raw[4096 + 17:], data=True)
        if self.scenario == 'early_wireless':
            await self.manual_ready.wait()
            await self.first_sysmon_acked.wait()
            if code in self.dtx._channels:
                self.wire(code, b''.join(record(EVENT, ticks[-1] + index * 20 * MS)
                                         for index in range(1, 60)), data=True)
        if self.scenario == 'sustained' or (self.scenario == 'recover' and tap_number == 1):
            await asyncio.sleep(.20)
            for index in range(1, 180):
                if code not in self.dtx._channels:
                    break
                self.wire(code, record(EVENT, ticks[-1] + index * 100), data=True)
                if index % 12 == 0:
                    await asyncio.sleep(.006)
        if self.scenario == 'unsupported_after_window':
            await asyncio.sleep(.08)
            if code in self.dtx._channels:
                self.wire(code, b'\x00\x03\xaa\x55', data=True)


class OwnedCaptureTests(unittest.TestCase):
    def run_case(self, scenario, *, compact=True, app_id='com.tencent.xin', doc=False, duration=1, manual=False,
                 on_emit=None, transport_kind='usb'):
        async def run():
            with guarded_sdk() as (_, budget), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / 'capture'
                dvt = CoreProfileDvt(scenario)
                points = []
                params = request()
                policy = params['continuous']
                policy['duration_s'] = duration
                policy['storage']['segment_max_messages'] = 64
                policy['sources']['app_frames']['required'] = False
                policy['frame_source'] = COREPROFILE_FRAME_SOURCE
                if compact:
                    policy.update(schema_version=2, raw_retention_bytes=4 * 1024**2)
                stop_options = {}
                ready = []
                overload = scenario in ('recover', 'sustained')
                loop = asyncio.get_running_loop()
                safety_stop = None
                gap_stamp = None
                gap_count = 0
                health_after_gap = set()
                recovered_window = False
                if manual:
                    policy.update(duration_s=None, end_condition=MANUAL_END_CONDITION, progress_timeout_s=2,
                                  delivery_encoding=PROJECTION_REF_ENCODING)
                    stop = asyncio.Event()
                    def on_ready(event):
                        ready.append(event)
                        dvt.manual_ready.set()
                        nonlocal safety_stop
                        safety_stop = loop.call_later(12 if overload else .8, stop.set)
                        return True
                    stop_options.update(stop_event=stop, on_ready=on_ready)
                for name in ('sysmon', 'graphics', 'network'):
                    policy['sources'][name]['interval_ms'] = 200
                config = {**configuration(root), **params, 'app_id': app_id,
                          'coreprofile_graphics_enabled': True, 'synthetic': not doc}
                config['transport']['kind'] = transport_kind
                target_checks = []
                async def validate():
                    self.assertFalse(dvt.requests)
                    target_checks.append(True)
                    return await binding()

                def emit(point):
                    nonlocal gap_stamp, gap_count, recovered_window
                    if scenario == 'early_wireless' and point['source'] == 'app_frames':
                        self.assertTrue(dvt.release_sysmon.is_set())
                        self.assertTrue(any(row['source']=='sysmon' for row in points))
                    points.append(point)
                    if on_emit is not None:on_emit(point)
                    if overload and manual:
                        source, sample = point['source'], point['sample']
                        stamp = sample['source_timestamp']['value']
                        if source == 'app_frames' and sample['metrics'][KEYS[0]]['reason'] == INGRESS_GAP:
                            gap_count += 1
                            gap_stamp = stamp
                            health_after_gap.clear()
                        elif gap_stamp is not None and stamp > gap_stamp:
                            if source == 'app_frames':
                                recovered_window = recovered_window or sample['native_window'] is not None
                            else:
                                health_after_gap.add(source)
                        complete = gap_count == 2 if scenario == 'sustained' else recovered_window
                        if complete and health_after_gap == {'sysmon', 'graphics', 'network'}:
                            loop.call_soon_threadsafe(stop.set)
                    return True

                def slow_projection(projector, entry):
                    if overload and entry['kind']=='data' and len(entry['_payload']) < 100:
                        time.sleep(.018)
                    result = original_process(projector, entry)
                    if (scenario == 'early_wireless' and
                            projector.windows.counts['windows'] and
                            projector.counts['unpublished_before_sysmon_ack']):
                        loop.call_soon_threadsafe(dvt.release_sysmon.set)
                    return result

                original_process = CoreProfileProjector.process
                from perfcollectios.continuous_storage import DeliveryArchive
                original_deliver = DeliveryArchive.deliver_next
                def record_durable_sysmon(delivery):
                    delivered = original_deliver(delivery)
                    if scenario == 'early_wireless' and delivered and delivered['point']['source']=='sysmon':
                        loop.call_soon_threadsafe(dvt.first_sysmon_acked.set)
                    return delivered

                try:
                    with patch.object(DeliveryArchive, 'deliver_next', record_durable_sysmon), patch.object(
                            CoreProfileProjector, 'process', slow_projection), patch('perfcollectios.continuous_projection.ContinuousDecoder',
                               side_effect=AssertionError('Activity decoder was opened')):
                        receipt = await run_continuous_metrics_owned(
                            dvt, SimpleNamespace(budget=budget), config,
                            emit=emit, validate_target=validate if scenario == 'early_wireless' else binding,
                            **stop_options,
                        )
                    self.assertEqual(receipt['delivery']['locally_confirmed_ACKs'], len(points))
                    self.assertIsNone(receipt['error'], receipt.get('error'))
                    if scenario == 'early_wireless':
                        self.assertEqual(target_checks, [True])
                    self.assertIn('sysmon', {point['source'] for point in points})
                    self.assertNotIn('native_activity', receipt)
                    if manual:
                        self.assertEqual(len(ready), 1)
                        self.assertEqual(ready[0]['required_sources'], ['sysmon'])
                        self.assertEqual(receipt['stop_reason'], 'user_requested')
                    self.assertFalse(any(name.endswith('activitytracetap') for _, name in dvt.allocated))
                    complete = receipt['tail_integrity']['status'] == 'confirmed_drained'
                    if scenario == 'valid':
                        self.assertTrue(complete, {name: (state.get('read_handoff'), state.get('termination'))
                            for name, state in receipt['sources'].items()
                            if name in receipt['tail_integrity']['unknown_sources']})
                    verified = verify_archive(root, expect_complete=complete)
                    self.assertEqual(verified['ACKs'], len(points))
                    archived = list(iter_delivery_points(root))
                    self.assertEqual([row['point']['sample'] for row in archived],
                                     [point['sample'] for point in points])
                    for point in points:
                        sample = point['sample']
                        if point['source'] != 'app_frames' or sample['native_window'] is None:
                            if point['source']=='network' and app_id=='com.tencent.xin':
                                self.assertEqual(set(sample['payload']), {'network_attribution'})
                            else:
                                self.assertNotIn('payload', sample)
                            continue
                        ref = point['evidence_refs']['derived'][0]
                        path = root / 'segments' / 'app_frames' / f"{ref['segment_id']:06d}" / ref['file']
                        with path.open('rb') as stream:
                            stream.seek(ref['offset'])
                            raw = stream.read(ref['length'])
                        self.assertEqual(hashlib.sha256(raw).hexdigest(), ref['sha256'])
                        self.assertEqual(json.loads(raw)['frame_intervals_ns'],
                                         sample['payload']['frame_intervals_ns'])
                    configs = [dvt.configs[code] for code, name in dvt.allocated
                               if name.endswith('coreprofilesessiontap')]
                    if configs:
                        self.assertEqual(dvt.coreprofile_startup, [('setConfig:', True), ('start', True)] * len(configs))
                        status = next((root / 'segments/app_frames').glob('*/source-status.jsonl'))
                        schema = json.loads(status.read_bytes().splitlines()[0])['schema']
                        self.assertEqual(schema['subscription_profile'], 'coreprofile-display-kdf2-v2')
                        self.assertEqual(schema['startup_rpc_replies'], 'required')
                        archived = schema['tap_config']
                        archived['tc'][0]['kdf2'] = set(archived['tc'][0]['kdf2'])
                        self.assertEqual(archived, configs[0])
                    if scenario == 'cap30':
                        graphics_rates = [p['sample']['metrics']['fps']['value']
                                          for p in points if p['source'] == 'graphics']
                        self.assertTrue(any(value is not None and value >= 60 for value in graphics_rates))
                    if overload:
                        self.assertEqual(gap_count, 2 if scenario == 'sustained' else 1)
                        self.assertEqual(health_after_gap, {'sysmon','graphics','network'}, receipt['sources'])
                    return receipt, [p for p in points if p['source'] == 'app_frames'], configs
                finally:
                    if safety_stop is not None:safety_stop.cancel()
                    await dvt.close()
        return asyncio.run(run())

    def test_remote_pairing_starts_coreprofile_while_sysmon_target_is_pending(self):
        receipt, points, configs = self.run_case('early_wireless', manual=True, app_id='com.example.game',
                                                 transport_kind='remote_pairing')
        timing = receipt['startup_timing']
        ready = timing['source_ready_host_perf_ns']
        began = timing['source_start_began_host_perf_ns']
        ordered = [timing['initial_liveness_verified_host_perf_ns'], ready['sysmon'],
                   began['app_frames'], ready['app_frames'], timing['sysmon_target_seen_host_perf_ns'],
                   began['graphics'], ready['graphics'], began['network'], ready['network'],
                   timing['manual_ready_host_perf_ns']]
        self.assertEqual(ordered, sorted(ordered))
        self.assertGreater(timing['sysmon_target_seen_host_perf_ns'], ready['app_frames'])
        self.assertEqual(len(configs), 1)
        self.assertGreater(receipt['coreprofile_graphics']['message_counts'][
            'unpublished_before_sysmon_ack'], 0)
        self.assertTrue(any(point['sample']['native_window'] is not None for point in points))
        self.assertEqual(receipt['tail_integrity']['status'], 'confirmed_drained')

    def test_remote_pairing_early_coreprofile_failure_keeps_required_sources_ready(self):
        receipt, _, configs = self.run_case('bad_timebase', manual=True, app_id='com.example.game',
                                            transport_kind='remote_pairing')
        self.assertFalse(configs)
        self.assertEqual(receipt['coreprofile_graphics']['reason'], 'invalid_native_mach_timebase')
        self.assertIn('manual_ready_host_perf_ns', receipt['startup_timing'])
        self.assertGreater(receipt['sources']['sysmon']['source_observations'], 0)

    def test_remote_pairing_stop_and_parent_cancel_release_early_start_resources(self):
        async def run(parent_cancel):
            claimed = asyncio.Event()
            stop = asyncio.Event()
            ready = []
            points = []
            reservation = []
            cancelled = []

            class Dvt(CoreProfileDvt):
                async def dispatch(self, channel_code, method, args, expects_reply=True):
                    if (parent_cancel and method == '_requestChannelWithCode:identifier:'
                            and args[1].endswith('coreprofilesessiontap')):
                        reservation.append(int(args[0]))
                        claimed.set()
                        await asyncio.Future()
                    if method == '_channelCanceled:':
                        cancelled.append(int(args[0]))
                    return await super().dispatch(channel_code, method, args, expects_reply)

            async def start(source):
                await actual_start(source)
                if not parent_cancel:
                    claimed.set()

            actual_start = CoreProfileSource.start
            with guarded_sdk() as (_, budget), tempfile.TemporaryDirectory() as directory:
                dvt = Dvt('early_cancel')
                root = Path(directory) / 'capture'
                params = request()
                policy = params['continuous']
                policy.update(duration_s=None, end_condition=MANUAL_END_CONDITION, progress_timeout_s=4,
                              schema_version=2, raw_retention_bytes=4 * 1024**2,
                              delivery_encoding=PROJECTION_REF_ENCODING, frame_source=COREPROFILE_FRAME_SOURCE)
                policy['sources']['app_frames']['required'] = False
                config = {**configuration(root), **params, 'app_id': 'com.example.game',
                          'coreprofile_graphics_enabled': True}
                config['transport']['kind'] = 'remote_pairing'
                with patch.object(CoreProfileSource, 'start', start):
                    task = asyncio.create_task(run_continuous_metrics_owned(
                        dvt, SimpleNamespace(budget=budget), config, emit=lambda point: points.append(point) or True,
                        validate_target=binding, stop_event=stop, on_ready=lambda event: ready.append(event) or True))
                    try:
                        await asyncio.wait_for(claimed.wait(), 4)
                        if parent_cancel:
                            task.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await asyncio.wait_for(task, 8)
                            self.assertEqual(len(reservation), 1)
                            self.assertNotIn(reservation[0], dvt.dtx._channels)
                            self.assertIn(reservation[0], cancelled)
                        else:
                            stop.set()
                            receipt = await asyncio.wait_for(task, 8)
                            self.assertEqual(receipt['stop_reason'], 'user_requested')
                            self.assertIsNone(receipt['error'])
                            self.assertEqual(receipt['tail_integrity']['status'], 'confirmed_drained')
                        self.assertFalse(ready)
                        self.assertFalse(points)
                        self.assertFalse(any(channel.identifier.endswith('coreprofilesessiontap')
                                             for channel in dvt.dtx._channels.values()))
                    finally:
                        if not task.done():
                            task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        await dvt.close()
        for parent_cancel in (False, True):
            with self.subTest(parent_cancel=parent_cancel):
                asyncio.run(run(parent_cancel))

    def test_one_owned_channel_projects_and_acks_in_both_archive_versions(self):
        for compact, app_id in ((True, 'com.tencent.xin'), (False, 'com.example.game')):
            with self.subTest(compact=compact, app_id=app_id):
                receipt, points, configs = self.run_case('valid', compact=compact, app_id=app_id)
                self.assertEqual(len(configs), 1)
                config = configs[0]
                self.assertEqual(set(config), {'rp', 'tc', 'ur'})
                self.assertEqual((config['rp'], config['ur']), (10, 500))
                self.assertEqual(len(config['tc']), 1)
                trigger = config['tc'][0]
                self.assertEqual(set(trigger), {'kdf2', 'tk', 'uuid'})
                self.assertEqual(trigger['kdf2'], {630784000, 833617920, 830472456})
                self.assertEqual(trigger['tk'], 3)
                self.assertRegex(trigger['uuid'], r'^[0-9A-F]{8}-(?:[0-9A-F]{4}-){3}[0-9A-F]{12}$')
                self.assertEqual(receipt['coreprofile_graphics']['emitted_windows'], 1)
                self.assertEqual(receipt['coreprofile_graphics']['remote_tail'], 'unknown')
                self.assertEqual(len(points), 2)
                self.assertEqual(points[0]['sample']['metrics'][KEYS[0]]['reason'], 'awaiting_complete_native_window')
                sample = points[-1]['sample']
                self.assertEqual(sample['target']['app_id'], app_id)
                self.assertEqual(sample['payload']['frame_intervals_ns'], [20 * MS] * 50)
                self.assertEqual(sample['target']['process_id'], 3040)
                self.assertEqual([sample['metrics'][key]['value'] for key in KEYS], [50, 0, 0, 0])
                self.assertEqual([sample['metrics'][key]['view']['label'] for key in KEYS],
                                 ['FPS', 'Jank', 'BigJank', 'Stutter'])
                for metric in sample['metrics'].values():
                    self.assertEqual(metric['scope'], SCOPE)
                    self.assertEqual(metric['native_source'], SOURCE)
                    self.assertEqual(metric['native_window'], sample['native_window'])

    def test_sustained_30_event_stream_is_not_replaced_by_graphics_cadence(self):
        _, points, _ = self.run_case('cap30')
        values = [p['sample']['metrics'][KEYS[0]]['value'] for p in points]
        self.assertEqual(values, [None, 60, 30, 30, 30])

    def test_public_manual_stop_with_projection_reference_delivery(self):
        receipt, points, _ = self.run_case('valid', manual=True)
        self.assertEqual(receipt['coreprofile_graphics']['status'], 'windows_emitted')
        self.assertEqual(points[-1]['sample']['metrics'][KEYS[0]]['value'], 50)

    def delayed_archive(self, overlap):
        available, read, processed, emitted = [], [], [], []
        trace_lengths = set()
        wire_packet = CoreProfileDvt.wire
        read_packet = CoreProfileSource.read
        process_packet = CoreProfileProjector.process
        def wire(dvt, code, payload=None, **options):
            if options.get('data') and dvt.dtx._channels[code].identifier.endswith('coreprofilesessiontap'):
                trace_lengths.add(len(payload))
                available.append(time.perf_counter_ns())
            return wire_packet(dvt, code, payload, **options)
        async def capture_read(source):
            item = await read_packet(source)
            if item[0] == 'data' and len(item[1]) in trace_lengths:read.append(time.perf_counter_ns())
            return item
        def archive(projector, entry):
            if entry['kind'] != 'data' or len(entry['_payload']) not in trace_lengths:
                return process_packet(projector, entry)
            if not processed:time.sleep(.35)
            result = process_packet(projector, entry)
            processed.append((entry['observed_host_perf_ns'], time.perf_counter_ns()))
            return result
        def emit(point):
            if point['source']=='app_frames' and point['sample']['native_window'] is not None:
                emitted.append(time.perf_counter_ns())
        prefetch = ActivityReadOwner.start_read_ahead if overlap else lambda owner: None
        with patch.object(CoreProfileDvt, 'wire', wire), patch.object(CoreProfileSource,'read',capture_read), \
                patch.object(CoreProfileProjector,'process',archive), patch.object(ActivityReadOwner,'start_read_ahead',prefetch):
            receipt, points, _ = self.run_case('valid', on_emit=emit)
        self.assertEqual((len(available),len(read),len(processed),len(emitted)), (2,2,2,1))
        self.assertLess(available[1],processed[0][1])
        self.assertEqual(receipt['source_data_flow']['sources']['app_frames']['handoff_high_water'], 2 if overlap else 1)
        self.assertEqual(receipt['tail_integrity']['status'],'confirmed_drained')
        self.assertEqual(points[-1]['sample']['payload']['frame_intervals_ns'], [20 * MS] * 50)
        self.assertLessEqual(read[0], processed[0][0])
        self.assertLess(processed[0][0],read[1])
        self.assertLessEqual(read[1],processed[1][0])
        return available[1], read[1], processed[0][1], emitted[0]

    def test_one_read_overlaps_slow_archive_and_keeps_each_packets_timestamp(self):
        for overlap in (False,True):
            with self.subTest(overlap=overlap):
                available, read, first_archived, emitted = self.delayed_archive(overlap)
                self.assertEqual(read < first_archived, overlap)
                self.assertLessEqual(available, read)
                self.assertLess(first_archived, emitted)

    def test_manual_entry_calls_native_batch_and_preserves_logical_record_positions(self):
        receipt, points, _ = self.run_case('native_filter', manual=True)
        self.assertEqual(receipt['coreprofile_graphics']['status'], 'windows_emitted')
        scanner = receipt['coreprofile_graphics']['record_filter']
        self.assertEqual((scanner['native_blocks'], scanner['native_records']), (1, 131))
        self.assertEqual(receipt['delivery']['locally_confirmed_ACKs'], receipt['delivery']['confirmed_points'])
        window = points[-1]['sample']['native_window']
        self.assertEqual((window['first_record_seq'], window['last_record_seq']), (80, 130))
        self.assertEqual(points[-1]['sample']['metrics'][KEYS[0]]['value'], 50)

    def test_overload_recovers_on_a_fresh_stream_without_cross_gap_frames(self):
        receipt, points, configs = self.run_case('recover', manual=True)
        self.assertEqual(len(configs), 2)
        core = receipt['coreprofile_graphics']
        self.assertEqual(core['recovery']['status'], 'resubscribed')
        self.assertEqual(core['recovery']['retired_service_suffix'], {'messages': 1, 'bytes': 64})
        self.assertEqual(core['recovery']['ingress']['late_data_messages_after_cancel'], 1)
        self.assertTrue(core['recovery']['old_integrity']['cancel_reply_observed'])
        self.assertGreater(core['recovery']['ingress']['dropped_data_messages'], 0)
        self.assertGreater(core['recovery']['ingress']['queue_high_water'], 8)
        episode = core['recovery']['ingress']['high_water_recent'][-1]
        self.assertEqual(episode['outcome'], 'discarded')
        self.assertGreater(episode['discarded_bytes'], 0)
        self.assertGreaterEqual(core['ingress']['high_water_episode_total_through_subscription'], episode['number'])
        self.assertEqual(receipt['stop_reason'], 'user_requested')
        samples = [p['sample'] for p in points]
        windows = [s for s in samples if s['native_window'] is not None]
        self.assertEqual([s['payload']['frame_intervals_ns'] for s in windows], [[20 * MS] * 50] * 2)
        self.assertEqual([s['metrics'][KEYS[0]]['value'] for s in windows], [50, 50])
        self.assertGreater(windows[1]['native_window']['segment'], windows[0]['native_window']['segment'])
        gap = next(s for s in samples if s['metrics'][KEYS[0]]['reason'] == INGRESS_GAP)
        self.assertNotIn('payload', gap)
        self.assertTrue(all(metric['value'] is None for metric in gap['metrics'].values()))

    def test_sustained_overload_exhausts_graphics_retry_only(self):
        receipt, _, configs = self.run_case('sustained', manual=True)
        self.assertEqual(len(configs), 2)
        self.assertEqual(receipt['status'], 'degraded')
        self.assertEqual(receipt['stop_reason'], 'user_requested')
        self.assertEqual(receipt['coreprofile_graphics']['status'], 'partial')
        self.assertEqual(receipt['coreprofile_graphics']['reason'], INGRESS_GAP)
        self.assertGreater(receipt['coreprofile_graphics']['ingress']['dropped_data_messages'], 0)
        self.assertIsNone(receipt['wire_budget']['budget_error'])

    def test_missing_timebase_does_not_stop_resources(self):
        receipt, points, configs = self.run_case('bad_timebase')
        self.assertEqual(configs, [])
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]['sample']['metrics'][KEYS[0]]['reason'], 'invalid_native_mach_timebase')
        self.assertEqual(receipt['status'], 'degraded')
        self.assertEqual(receipt['coreprofile_graphics']['status'], 'unavailable')
        self.assertEqual(receipt['coreprofile_graphics']['reason'], 'invalid_native_mach_timebase')

    def test_unsupported_primary_format_reports_null_and_retains_prefix(self):
        receipt, points, _ = self.run_case('unsupported_after_window')
        self.assertEqual(receipt['status'], 'degraded')
        self.assertEqual(receipt['coreprofile_graphics']['status'], 'partial')
        self.assertEqual(receipt['coreprofile_graphics']['reason'], 'unsupported_kdebug_v3')
        self.assertEqual(len(points), 3)
        self.assertTrue(all(metric['value'] is None and metric['native_window'] is None
                            for metric in points[-1]['sample']['metrics'].values()))

    def test_no_packets_emit_waiting_then_idle_status(self):
        receipt, points, _ = self.run_case('silent', duration=4)
        self.assertEqual(receipt['coreprofile_graphics']['status'], 'unavailable')
        self.assertEqual([p['sample']['metrics'][KEYS[0]]['reason'] for p in points],
                         ['awaiting_complete_native_window', 'no_recent_graphics_events'])
        self.assertTrue(all(p['sample']['native_window'] is None for p in points))

    def test_explicit_loss_emits_missing_after_valid_window(self):
        receipt, points, _ = self.run_case('loss')
        self.assertEqual(len(points), 3)
        self.assertEqual(receipt['coreprofile_graphics']['missing_points'], 2)
        self.assertTrue(all(metric['reason'] == 'trace_loss_notification'
                            for metric in points[-1]['sample']['metrics'].values()))
