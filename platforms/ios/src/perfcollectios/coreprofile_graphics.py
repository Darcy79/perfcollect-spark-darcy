"""System graphics event metrics on one owned CoreProfile/KDebug v2 stream."""
import asyncio
from collections import Counter
import struct

from .app_sync_diagnostic import BorrowedDvt
from .continuous_codec import decode
from .continuous_projection import Projector
from .continuous_storage import DERIVED
from .dtx_budget import CONTINUOUS_COREPROFILE_MESSAGE_BYTES
from .frame_jank import CandidateCadence, THIRD_PARTY
from .frame_trace_decode import (
    DecodeLimits, KdebugV2Decoder, RAW_VERSION2, RAW_VERSION3, TRACE_LOST_EVENTS,
    TraceDecodeError, extract_timebase,
)
from .frame_trace_messages import MessageLimits, STACKSHOT, control_kind, stackshot_kind
from .frame_trace_runtime import FrameFault
from .frame_trace_source import SDKRawTap

EVENT = 0x31800318
SOURCE = 'CoreProfile.KDebug.0x31800318'
SCOPE = 'system_graphics'
WINDOW_FORMAT = 'ios-coreprofile-system-graphics-window-v1'
STATUS_FORMAT = 'ios-coreprofile-source-status-v1'
KDEBUG_FILTERS = (0x25990000, 0x31B00000, 0x31800108)
SUBSCRIPTION_PROFILE = 'coreprofile-display-kdf2-v2'
UPDATE_MS = 500
MAX_POINTS_PER_MESSAGE = 8
NS = 1_000_000_000
IDLE_NS = 3 * NS
DEBUGID = struct.Struct('<I')
TICK = struct.Struct('<Q')
METRICS = (
    ('fps.coreprofile_system_graphics', 'fps', 'FPS', '#4fc3f7',
     'interval_count_per_device_second', 'weighted_mean'),
    ('jank.coreprofile_system_graphics', 'count', 'Jank', '#ff8a65',
     'jank_interval_count', 'sum'),
    ('jank.coreprofile_system_graphics_big', 'count', 'BigJank', '#ef5350',
     'big_jank_interval_count', 'sum'),
    ('stutter.coreprofile_system_graphics', 'ratio', 'Stutter', '#ffab40',
     'jank_interval_duration_ratio', 'weighted_mean'),
)


class CoreProfileSource:
    """Bound one SDK channel to the existing DVT owner; stop has no device fence."""

    def __init__(self, dvt, info=None):
        self.provider = BorrowedDvt(dvt)
        self.info = info
        self.tap = None
        self.timebase = None
        self.schema = None
        self.stop_witness = {'remote_tail': 'unknown', 'stop_expects_reply': False}
        self.stopping = False

    async def start(self):
        if self.info is None:
            from pymobiledevice3.services.dvt.instruments.device_info import DeviceInfo
            self.info = DeviceInfo(self.provider)
        await self.info.connect()
        values = await self.info.mach_time_info()
        if (not isinstance(values, (list, tuple)) or len(values) < 3
                or any(type(value) is not int for value in values[:3])
                or not 0 < values[0] < 2**64):
            raise ValueError('missing_native_mach_time_info')
        native_time = dict(zip(('mach_absolute_time', 'numer', 'denom'), values[:3]))
        self.timebase = extract_timebase(native_time)
        if self.timebase is None or any(value >= 2**32 for value in self.timebase):
            raise ValueError('invalid_native_mach_timebase')
        # The SDK constructor accepts only class/subclass selectors. Replace
        # its generated config before any RPC to retain the full kdf2 values.
        self.tap = SDKRawTap(self.provider, native_time,
                             filters={value & 0xffff0000 for value in KDEBUG_FILTERS},
                             sample_callstacks=False, fault=FrameFault())
        trigger = {'kdf2': set(KDEBUG_FILTERS), 'tk': 3, 'uuid': self.tap.tap.uuid.upper()}
        config = {'rp': 10, 'tc': [trigger], 'ur': UPDATE_MS}
        self.tap.tap._config = config
        self.schema = {
            'source': SOURCE, 'scope': SCOPE, 'subscription_profile': SUBSCRIPTION_PROFILE,
            'tap_config': {**config, 'tc': [{**trigger, 'kdf2': list(KDEBUG_FILTERS)}]},
            'kdf2_wire_type': 'NSSet', 'startup_rpc_replies': 'required',
            'timebase_source': 'DeviceInfo.machTimeInfo',
            'timebase_numer': self.timebase[0], 'timebase_denom': self.timebase[1],
            'sample_mach_absolute_time': str(native_time['mach_absolute_time']),
            'max_data_bytes': CONTINUOUS_COREPROFILE_MESSAGE_BYTES,
        }
        await self.tap.start(confirm_commands=True)

    async def read(self):
        block = await self.tap.read()
        if self.tap.fault.check() is not None:
            raise self.tap.fault.exception()
        if type(block) is not bytes or len(block) > CONTINUOUS_COREPROFILE_MESSAGE_BYTES:
            raise ValueError('coreprofile_data_bound')
        # Empty SDK notifications have no raw bytes and no frame semantics.
        return ('data', block) if block else ('plist', None)

    def pending(self):
        service = self.tap.service if self.tap is not None else None
        if service is None:
            return False
        messages = service.messages
        sentinel = getattr(messages, '_SHUTDOWN_SENTINEL', None)
        return any(item is not sentinel for item in messages._queue)

    async def stop_receiving(self):
        if self.tap is None or self.stopping:
            return
        self.stopping = True
        service = self.tap.service
        channel = getattr(service, '_channel', None)
        if channel is None and self.tap.tap._channel is not None:
            channel = getattr(self.tap.tap._channel, '_channel', None)
        try:
            # Preserve part of the enclosing stop budget for local cancellation.
            async with asyncio.timeout(.35):
                await self.tap.close()
            self.stop_witness['stop_returned'] = service is not None
        finally:
            if channel is not None:
                before = {
                    'channel_closed': channel._closed,
                    'channel_qsize': channel._queue.qsize(),
                    'active_handlers': sum(not task.done() for task in channel._pending_tasks),
                    'service_qsize': service.messages.qsize() if service is not None else 0,
                }
                self.stop_witness['before_cancel'] = before
                try:
                    if not channel._closed:
                        await channel._connection.cancel_channel(channel)
                        self.stop_witness['cancel_reply_observed'] = True
                finally:
                    self.stop_witness['local_channel_closed'] = channel._closed

    def cleanup(self):
        before = self.stop_witness.get('before_cancel', {})
        proven = (self.stop_witness.get('cancel_reply_observed') is True
                  and self.stop_witness.get('local_channel_closed') is True
                  and self.stop_witness.get('stop_returned') is True
                  and before.get('channel_closed') is False
                  and before.get('channel_qsize') == before.get('active_handlers') == 0
                  and not self.pending())
        error = self.tap.fault.exception() if self.tap is not None else None
        return {
            'integrity': {
                **self.stop_witness,
                'status': 'local_cancel_reply_and_queues_drained' if proven else 'unknown',
                'source_stop_reply_required': False,
            },
            'source_error': {'code': getattr(error, 'code', 'coreprofile_dispatch'),
                             'reason': str(error)[:256]} if error is not None else None,
        }


class GraphicsTraceDecoder(KdebugV2Decoder):
    """Reuse v2 framing and bounds; decode only the event ID and selected ticks."""

    def _decode_record(self, raw, offset):
        event = DEBUGID.unpack_from(raw, 48)[0] & ~3
        if event == EVENT:
            return TICK.unpack_from(raw)[0], self.decoded_events
        if event == TRACE_LOST_EVENTS:
            return None, self.decoded_events
        return None


class GraphicsWindows:
    """Continuity and roughly one-second windows in device interval time."""

    def __init__(self, timebase):
        self.numer, self.denom = timebase
        self.cadence = CandidateCadence(timebase, formula=THIRD_PARTY)
        self.counts = Counter()
        self.segment = 0
        self.last = None
        self.first = None
        self.intervals = 0
        self.elapsed = 0
        self.missing_reason = None

    def break_sequence(self, reason):
        self.counts[reason] += 1
        self.counts['discarded_intervals'] += self.intervals
        self.cadence.break_sequence()
        self.cadence.take_window()
        self.last = self.first = None
        self.intervals = self.elapsed = 0
        self.segment += 1
        self.missing_reason = reason

    def offer(self, tick, record, source_seq):
        endpoint = (tick, record, source_seq)
        if self.last is not None:
            delta = tick - self.last[0]
            if delta <= 0:
                self.break_sequence('duplicate_tick' if delta == 0 else 'regressed_tick')
                if delta == 0:
                    return None
            else:
                if self.first is None:
                    self.first = self.last
                self.intervals += 1
                self.elapsed += delta
        self.cadence.offer(tick)
        self.last = endpoint
        if self.elapsed * self.numer < NS * self.denom:
            return None
        first = self.first
        counters = self.cadence.take_window()
        result = {
            'clock_domain': 'kdebug_native_ticks', 'segment': self.segment,
            'begin_tick': str(first[0]), 'end_tick': str(tick),
            'first_record_seq': first[1], 'last_record_seq': record,
            'first_source_seq': first[2], 'last_source_seq': source_seq,
            'timebase_numer': self.numer, 'timebase_denom': self.denom,
            'event_count': self.intervals + 1, 'interval_count': self.intervals,
            'elapsed_ticks': str(self.elapsed),
            'classified_intervals': counters['classified_intervals'],
            'jank_count': counters['jank_like'], 'big_jank_count': counters['big_jank_like'],
            'jank_elapsed_ticks': str(counters['jank_like_elapsed_ticks']),
        }
        self.counts['windows'] += 1
        self.first = None
        self.intervals = self.elapsed = 0
        return result


def window_metrics(window, reason=None):
    values = (None,) * len(METRICS)
    weight = None
    warmup = None
    if window is not None:
        elapsed_ticks = int(window['elapsed_ticks'])
        weight = elapsed_ticks * window['timebase_numer'] / window['timebase_denom']
        if window['classified_intervals']:
            values = (window['interval_count'] * NS / weight, window['jank_count'],
                      window['big_jank_count'], int(window['jank_elapsed_ticks']) / elapsed_ticks)
        else:
            values = (window['interval_count'] * NS / weight, None, None, None)
            warmup = 'insufficient_jank_baseline'
    result = {}
    for (key, unit, label, color, statistic, summary), value in zip(METRICS, values):
        group = {'fps': 'FPS', 'count': '卡顿次数', 'ratio': '卡顿时长占比'}[unit]
        metric = {
            'value': value, 'unit': unit, 'scope': SCOPE, 'source': SOURCE,
            'native_window': window,
            'source_version': 'coreprofile-system-graphics-v1',
            'statistic': statistic, 'semantic_status': 'system_graphics_event_cadence',
            'availability': 'supported' if value is not None else 'temporarily_unavailable',
            'quality': {'status': 'observed' if value is not None else 'missing'},
            'reason': (reason or warmup) if value is None else None,
            'view': {'version': 1, 'label': label, 'group': group, 'color': color, 'summary': [summary]},
        }
        if value is not None and summary == 'weighted_mean':
            metric['aggregation'] = {'weight': weight}
        result[key] = metric
    return result


class CoreProfileProjector(Projector):
    """Keep CoreProfile points in the existing app_frames archive and ACK lane."""

    def __init__(self, source, binding, timebase, **kwargs):
        # No Activity VM is constructed for this source mode.
        super().__init__(source, binding, activity=False, **kwargs)
        self.windows = GraphicsWindows(timebase) if timebase is not None else None
        budget = source.archive.config['limits']['max_wire_bytes']
        self.decoder = GraphicsTraceDecoder(limits=DecodeLimits(
            total_bytes=budget, events=budget // 64 + 1,
            feed_bytes=CONTINUOUS_COREPROFILE_MESSAGE_BYTES,
        ))
        self.limits = MessageLimits(message_bytes=CONTINUOUS_COREPROFILE_MESSAGE_BYTES)
        self.last_event_host_ns = None
        self.saw_stream = False
        self.last_missing_reason = None
        self.counts = Counter()
        self.terminal_reason = None

    def _read_packet(self, data, entry, pending):
        if not data:
            return
        if data.startswith((b'bplist', STACKSHOT)):
            if self.decoder.partial_record_bytes:
                raise TraceDecodeError('ambiguous_control_boundary', 'Control inside a partial v2 record')
            details = (control_kind(data, self.limits) if data.startswith(b'bplist')
                       else stackshot_kind(data, self.limits))
            self.counts[details['kind']] += 1
            if 'embedded_stream' in details:
                self.counts['unsupported_parallel_embedded_stream'] += 1
                self.windows.break_sequence('unsupported_embedded_stream')
            return
        if data.startswith(RAW_VERSION3):
            raise TraceDecodeError('unsupported_kdebug_v3', 'Primary v3 stream is unsupported')
        if self.saw_stream and data.startswith(RAW_VERSION2) and self.decoder.decoded_events:
            raise TraceDecodeError('repeated_kdebug_header', 'Repeated primary v2 header')
        self.saw_stream = True
        rows = self.decoder.iter_feed(data)
        try:
            for item in rows:
                if item is None:
                    continue
                tick, record = item
                if tick is None:
                    self.windows.break_sequence('trace_loss_notification')
                    continue
                if tick == 0:
                    self.windows.break_sequence('invalid_native_tick')
                    continue
                self.counts['graphics_events'] += 1
                self.last_event_host_ns = entry['observed_host_perf_ns']
                window = self.windows.offer(tick, record, entry['source_seq'])
                if window is not None:
                    if len(pending) >= MAX_POINTS_PER_MESSAGE - int(self.windows.missing_reason is not None):
                        raise TraceDecodeError('coreprofile_window_batch_limit', 'Too many windows in one message')
                    if self.windows.missing_reason is not None:
                        pending.append((None, self.windows.missing_reason))
                        self.windows.missing_reason = None
                    pending.append((window, None))
        finally:
            rows.close()

    def _publish_window(self, entry, window, reason):
        if window is None and reason == self.last_missing_reason:
            return
        self.last_missing_reason = reason
        self.source.archive.budget.count('windows', self.source.archive.config['limits']['max_windows'])
        metrics = window_metrics(window, reason)
        ref = self.source.append_derived(DERIVED['app_frames'], {
            'format': WINDOW_FORMAT, 'native_window': window, 'metrics': metrics,
            'reason': reason, 'coverage': 'source_status' if window is None else 'observed_primary_stream_prefix',
        }, entry['source_seq'])
        self.publish(metrics, entry, native_window=window, derived_ref=ref)
        self.counts['missing_points' if window is None else 'emitted_windows'] += 1

    def process(self, entry):
        self.oldest_pending = entry['observed_host_perf_ns']
        if self.terminal_reason is None:
            status = None
            if entry['kind'] == 'plist':
                status = entry['_direct_decoded'] if '_direct_decoded' in entry else decode(entry['decoded_payload'])
            if type(status) is dict and status.get('format') == STATUS_FORMAT:
                reason = status['reason']
                if status['terminal']:
                    self.terminal_reason = reason
                if self.windows is not None and reason!='awaiting_complete_native_window':
                    self.windows.break_sequence(reason)
                    self.windows.missing_reason = None
                self._publish_window(entry, None, reason)
            elif self.windows is not None:
                self._process_packet(entry)
        self.source.commit_derived(entry)
        self.oldest_pending = None
        self.source.continuity = {'source': SOURCE, 'segment': self.windows.segment if self.windows else None,
                                  'decoded_events': self.decoder.decoded_events}

    def _process_packet(self, entry):
        pending = []
        try:
            if entry['kind'] == 'data':
                self._read_packet(entry['_payload'], entry, pending)
        except TraceDecodeError as exc:
            pending.clear()
            self.terminal_reason = exc.code
            self.source_unavailable = {'reason': exc.code}
            self.windows.break_sequence(exc.code)
        if self.windows.missing_reason is not None:
            pending.append((None, self.windows.missing_reason))
            self.windows.missing_reason = None
        if not pending and not self.counts['missing_points'] and not self.counts['emitted_windows']:
            pending.append((None, 'awaiting_complete_native_window'))
        for window, reason in pending:
            self._publish_window(entry, window, reason)

    def finish(self):
        if self.terminal_reason is None:
            if self.saw_stream:
                try:
                    self.decoder.finish()
                except TraceDecodeError as exc:
                    self.terminal_reason = exc.code
            else:
                self.terminal_reason = 'no_kdebug_stream'
        self.source.finish_derived()

    def receipt(self):
        reason = self.terminal_reason
        if reason is None and not self.counts['emitted_windows']:
            reason = 'no_complete_native_window'
        return {
            'status': ('partial' if self.counts['emitted_windows'] else 'unavailable') if reason else 'windows_emitted',
            'reason': reason, 'source': SOURCE, 'scope': SCOPE,
            'timebase_numer': self.windows.numer if self.windows else None,
            'timebase_denom': self.windows.denom if self.windows else None,
            'emitted_windows': self.counts['emitted_windows'], 'missing_points': self.counts['missing_points'],
            'message_counts': dict(self.counts), 'window_counts': dict(self.windows.counts) if self.windows else {},
            'unsealed_intervals': self.windows.intervals if self.windows else 0,
            'event_loss_coverage': 'unknown',
        }
