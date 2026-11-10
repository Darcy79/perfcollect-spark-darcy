"""Device-free system graphics windows and pinned SDK integration."""
import asyncio
from itertools import accumulate
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from perfcollectios.continuous_capture import run_continuous_metrics_owned
from perfcollectios.continuous_contract import (
    COREPROFILE_FRAME_SOURCE, MANUAL_END_CONDITION, PROJECTION_REF_ENCODING, validate_request,
)
from perfcollectios.continuous_verify import verify_archive
from perfcollectios.coreprofile_graphics import (
    EVENT, GraphicsWindows, METRICS, SOURCE, SCOPE, window_metrics,
)
from perfcollectios.frame_trace_decode import TRACE_LOST_EVENTS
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


class CoreProfileDvt(MultiDvt):
    def __init__(self, scenario):
        super().__init__(count=4, interval=.16)
        self.scenario = scenario
        self.coreprofile_startup = []

    async def dispatch(self, channel_code, method, args, expects_reply=True):
        if method in ('machTimeInfo', '_channelCanceled:'):
            from pymobiledevice3.dtx.ns_types import NSMutableArray
            self.counter += 1
            identifier = self.counter
            self.requests.append((channel_code, method))
            self.dtx._pending_replies[identifier] = asyncio.get_running_loop().create_future()
            if method == '_channelCanceled:':
                self.rpc_reply(identifier)
            else:
                self.rpc_reply(identifier, NSMutableArray(
                    [100, 1, 0 if self.scenario == 'bad_timebase' else 1]))
            return identifier
        channel = self.dtx._channels.get(channel_code)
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
        self.wire(code, {'k': 0, 'cc': 1, 'tv': 2, 'tc': 3})
        if self.scenario == 'cap30':
            high = [16_666_666, 16_666_667, 16_666_667] * 20
            low = [33_333_333, 33_333_333, 33_333_334] * 30
            ticks = list(accumulate(high + low, initial=100))
        else:
            ticks = [100 + index * 20 * MS for index in range(51)]
        # Alternate thread IDs and qualifiers; the scope is the system.
        rows = [record(EVENT | (index % 2), tick, tid=7 + index % 2)
                for index, tick in enumerate(ticks)]
        raw = make_trace(rows)
        self.wire(code, raw[:4096 + 17], data=True)
        await asyncio.sleep(.04)
        if code not in self.dtx._channels:
            return
        if self.scenario == 'loss':
            extra = record(TRACE_LOST_EVENTS, ticks[-1] + MS)
            raw += extra
        self.wire(code, raw[4096 + 17:], data=True)
        if self.scenario == 'unsupported_after_window':
            await asyncio.sleep(.08)
            if code in self.dtx._channels:
                self.wire(code, b'\x00\x03\xaa\x55', data=True)


class OwnedCaptureTests(unittest.TestCase):
    def run_case(self, scenario, *, compact=True, app_id='com.tencent.xin', doc=False, duration=1, manual=False):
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
                if manual:
                    policy.update(duration_s=None, end_condition=MANUAL_END_CONDITION, progress_timeout_s=2,
                                  delivery_encoding=PROJECTION_REF_ENCODING)
                    stop = asyncio.Event()
                    def on_ready(event):
                        ready.append(event)
                        asyncio.get_running_loop().call_later(.8, stop.set)
                        return True
                    stop_options.update(stop_event=stop, on_ready=on_ready)
                for name in ('sysmon', 'graphics', 'network'):
                    policy['sources'][name]['interval_ms'] = 200
                config = {**configuration(root), **params, 'app_id': app_id,
                          'coreprofile_graphics_enabled': True, 'synthetic': not doc}
                try:
                    with patch('perfcollectios.continuous_projection.ContinuousDecoder',
                               side_effect=AssertionError('Activity decoder was opened')):
                        receipt = await run_continuous_metrics_owned(
                            dvt, SimpleNamespace(budget=budget), config,
                            emit=lambda point: points.append(point) or True, validate_target=binding, **stop_options,
                        )
                    self.assertEqual(receipt['delivery']['locally_confirmed_ACKs'], len(points))
                    self.assertIsNone(receipt['error'], receipt.get('error'))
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
                    configs = [dvt.configs[code] for code, name in dvt.allocated
                               if name.endswith('coreprofilesessiontap')]
                    if configs:
                        self.assertEqual(dvt.coreprofile_startup, [('setConfig:', True), ('start', True)])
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
                    return receipt, [p for p in points if p['source'] == 'app_frames'], configs
                finally:
                    await dvt.close()
        return asyncio.run(run())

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
