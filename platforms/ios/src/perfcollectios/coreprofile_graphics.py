"""System graphics event metrics on one owned CoreProfile/KDebug v2 stream."""
import asyncio
from collections import Counter, deque
import struct
import time

from .app_sync_diagnostic import BorrowedDvt
from .continuous_codec import decode
from .continuous_projection import Projector
from .continuous_storage import DERIVED
from .dtx_budget import CONTINUOUS_COREPROFILE_MESSAGE_BYTES
from .frame_jank import CandidateCadence, THIRD_PARTY
from .frame_trace_decode import (
    DecodeLimits, KdebugV2Decoder, RAW_VERSION2, RAW_VERSION3, RECORD_SIZE, TRACE_LOST_EVENTS,
    TraceDecodeError, extract_timebase,
)
from .frame_trace_messages import MessageLimits, STACKSHOT, control_kind, stackshot_kind
from .frame_trace_runtime import FrameFault
from .frame_trace_source import SDKRawTap
from .graphics_record_filter import GraphicsRecordFilter

EVENT = 0x31800318
SOURCE = 'CoreProfile.KDebug.0x31800318'
SCOPE = 'system_graphics'
WINDOW_FORMAT = 'ios-coreprofile-system-graphics-window-v1'
STATUS_FORMAT = 'ios-coreprofile-source-status-v1'
INGRESS_GAP = 'coreprofile_ingress_overflow'
GAP_MARKER = object()
INGRESS_MESSAGES = 48
INGRESS_BYTES = 24 * 1024**2
CONTROL_RESERVE = 4
RECENT_PRESSURE_EPISODES = 64
KDEBUG_FILTERS = (0x25990000, 0x31B00000, 0x31800108)
SUBSCRIPTION_PROFILE = 'coreprofile-display-kdf2-v2'
UPDATE_MS = 500
MAX_POINTS_PER_MESSAGE = 8
MAX_FRAME_INTERVALS = 4096
MAX_SAFE_NS = 2**53 - 1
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


class CoreProfileIngress:
    """Retain the ordered prefix. A dropped byte block makes its suffix undecodable."""

    def __init__(self):
        self.pending = {}
        self.pending_bytes = self.peak_pending_bytes = 0
        self.gap_trigger = None
        self.high_water = 0
        self.high_water_hits = 0
        self.episode_base = 0
        self.episodes = deque(maxlen=RECENT_PRESSURE_EPISODES)
        self.episode = None
        self.max_queue_age_ns = 0
        self.offered = 0
        self.dropped_messages = self.dropped_bytes = 0
        self.first_drop = self.last_drop = None
        self.marker_sent = False
        self.late_messages = self.late_bytes = 0
        self.active = False
        self.gap_sink = None

    def offer(self, message, depth, high_water, *, data):
        now = time.perf_counter_ns()
        size = len(message.payload_data) + len(message.aux_data)
        if data:
            self.offered += 1
        self.recovery_depth = high_water // 2
        oldest = next(iter(self.pending.values()), (now, 0))[0]
        over_limit = ('messages' if depth >= INGRESS_MESSAGES else
                      'bytes' if self.pending_bytes + size > INGRESS_BYTES else None)
        if data and (self.first_drop is not None or over_limit is not None):
            endpoint = {'ordinal': self.offered, 'dtx_identifier': message.identifier,
                        'host_perf_ns': now}
            if self.first_drop is None:
                self.first_drop = endpoint
                self.gap_trigger = over_limit
            self.last_drop = endpoint
            self.dropped_messages += 1
            self.dropped_bytes += len(message.payload_data)
            if self.episode is not None:
                self.episode['discarded_bytes'] += len(message.payload_data)
                self.episode['max_oldest_pending_ns'] = max(self.episode['max_oldest_pending_ns'], now - oldest)
            return False
        if not data and (depth >= INGRESS_MESSAGES + CONTROL_RESERVE or
                         self.pending_bytes + size > INGRESS_BYTES + CONTROL_RESERVE * CONTINUOUS_COREPROFILE_MESSAGE_BYTES):
            return None
        self.pending[id(message)] = (now, size)
        self.pending_bytes += size
        self.peak_pending_bytes = max(self.peak_pending_bytes, self.pending_bytes)
        self.high_water = max(self.high_water, depth + 1)
        if self.episode is None and self.first_drop is None and depth + 1 >= high_water:
            self.high_water_hits += 1
            self.episode = {'number': self.episode_base + self.high_water_hits,
                            'start_host_perf_ns': now, 'end_host_perf_ns': None,
                            'opening_pending_bytes': self.pending_bytes - size,
                            'enqueue_bytes': 0, 'consume_bytes': 0, 'discarded_bytes': 0,
                            'max_oldest_pending_ns': 0, 'peak_depth': 0, 'outcome': 'pending'}
        if self.episode is not None:
            self.episode['enqueue_bytes'] += size
            self.episode['peak_depth'] = max(self.episode['peak_depth'], depth + 1)
            self.episode['max_oldest_pending_ns'] = max(self.episode['max_oldest_pending_ns'], now - oldest)
        return True

    def dequeue(self, message):
        item = self.pending.pop(id(message), None)
        if item is not None:
            started, size = item
            self.pending_bytes -= size
            now = time.perf_counter_ns()
            age = now - started
            self.max_queue_age_ns = max(self.max_queue_age_ns, age)
            if self.episode is not None:
                self.episode['consume_bytes'] += size
                self.episode['max_oldest_pending_ns'] = max(self.episode['max_oldest_pending_ns'], age)
                if len(self.pending) <= self.recovery_depth:
                    self.episode.update(end_host_perf_ns=now,
                                        outcome='discarded' if self.first_drop is not None else 'recovered')
                    self.episodes.append(self.episode)
                    self.episode = None

    def discard_after_cancel(self, message):
        self.late_messages += 1
        self.late_bytes += len(message.payload_data)

    def snapshot(self):
        return {'offered_data_messages': self.offered, 'queue_high_water': self.high_water,
                'high_water_hits': self.high_water_hits, 'max_queue_age_ns': self.max_queue_age_ns,
                'dropped_data_messages': self.dropped_messages,
                'dropped_data_bytes': self.dropped_bytes, 'first_drop': self.first_drop,
                'last_drop': self.last_drop, 'gap_marker_enqueued': self.marker_sent,
                'gap_trigger': self.gap_trigger, 'peak_pending_bytes': self.peak_pending_bytes,
                'late_data_messages_after_cancel': self.late_messages, 'late_data_bytes_after_cancel': self.late_bytes,
                'high_water_episode_total_through_subscription': self.episode_base + self.high_water_hits,
                'high_water_recent': list(self.episodes),
                'high_water_pending': dict(self.episode) if self.episode is not None else None,
                'high_water_recent_limit': RECENT_PRESSURE_EPISODES,
                'data_limits': {'messages': INGRESS_MESSAGES, 'bytes': INGRESS_BYTES}}


class CoreProfileSource:
    """Bound one SDK channel to the existing DVT owner; stop has no device fence."""

    def __init__(self, dvt, info=None):
        self.dvt = dvt
        self.provider = BorrowedDvt(dvt)
        self.info = info
        self.tap = None
        self.timebase = None
        self.schema = None
        self.stop_witness = {'remote_tail': 'unknown', 'stop_expects_reply': False}
        self.stopping = False
        self.ingress = CoreProfileIngress()
        self.recovery = None
        self.retired_ingress = None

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
        await self.tap.start(confirm_commands=True, ingress=self.ingress, gap_marker=GAP_MARKER)

    async def read(self):
        block = await self.tap.read()
        if block is GAP_MARKER:
            return 'plist', {'format': STATUS_FORMAT, 'reason': INGRESS_GAP, 'terminal': True,
                             'ingress_gap': self.ingress.snapshot()}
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
            # Keep the consumer running until the bounded local prefix drains.
            if service is not None:
                async with asyncio.timeout(.35):
                    await service.stop()
                self.stop_witness['stop_returned'] = True
            if channel is not None:
                async with asyncio.timeout(2.5):
                    while (channel._queue.qsize() or self.ingress.active) and not channel._closed:
                        await asyncio.sleep(.005)
        finally:
            self.tap.fault.restore()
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
                        connection = channel._connection
                        retired = getattr(connection, '_perfcollect_retired_coreprofile', None)
                        if retired is None:
                            retired = connection._perfcollect_retired_coreprofile = {}
                        retired[channel.code] = self.ingress
                        await connection.cancel_channel(channel)
                        self.stop_witness['cancel_reply_observed'] = True
                finally:
                    self.stop_witness['local_channel_closed'] = channel._closed

    def _retire_service_suffix(self):
        messages = self.tap.service.messages
        if not 0 < messages.maxsize <= 2:
            raise ValueError('Unexpected CoreProfile SDK service queue capacity')
        sentinel = getattr(messages, '_SHUTDOWN_SENTINEL', None)
        dropped = {'messages': 0, 'bytes': 0}
        for _ in range(messages.maxsize):
            if messages.empty() or (sentinel is not None and messages._queue[0] is sentinel):
                break
            item = messages.get_nowait()
            dropped['messages'] += 1
            if isinstance(item, bytes):
                dropped['bytes'] += len(item)
        if self.pending():
            raise ValueError('CoreProfile retired service still has pending messages')
        return dropped

    async def reopen_after_gap(self, stopping):
        """Retire the suffix of the already recorded gap after confirmed cancel."""
        if self.recovery is not None or not self.ingress.marker_sent or self.ingress.first_drop is None:
            return False
        self.recovery = {'status': 'closing_old_tap', 'ingress': self.ingress.snapshot()}
        try:
            async with asyncio.timeout(2):
                await self.stop_receiving()
        except Exception as exc:
            self.recovery['old_stop_error_type'] = type(exc).__name__
        if not (self.stop_witness.get('cancel_reply_observed') is True and
                self.stop_witness.get('local_channel_closed') is True):
            self.recovery.update(status='old_cancel_unconfirmed', old_integrity=self.cleanup()['integrity'])
            return False
        try:
            self.recovery['retired_service_suffix'] = self._retire_service_suffix()
        except (AttributeError, ValueError, asyncio.QueueEmpty) as exc:
            self.recovery.update(status='old_service_drain_failed', error_type=type(exc).__name__)
            return False
        old = self.cleanup()
        self.recovery.update(ingress=old['ingress'], old_integrity=old['integrity'],
                             old_coverage='discarded_suffix_after_confirmed_cancel')

        if stopping():
            self.recovery['status'] = 'stopping'
            return False
        next_tap = CoreProfileSource(self.dvt, self.info)
        next_tap.ingress.episode_base = self.ingress.episode_base + self.ingress.high_water_hits
        connection = self.dvt.dtx
        channels_before = set(connection._channels)
        self.recovery['status'] = 'opening_new_tap'
        try:
            async with asyncio.timeout(2):
                await next_tap.start()
            if next_tap.timebase != self.timebase:
                raise ValueError('CoreProfile timebase changed during re-subscription')
        except (Exception, asyncio.CancelledError) as exc:
            self.recovery.update(status='new_tap_failed', error_type=type(exc).__name__)
            # The pinned SDK allocator registers the channel before awaiting the
            # open reply. CancelledError can leave that reservation behind.
            from .dtx_budget import COREPROFILE_IDENTIFIER
            for code, channel in list(connection._channels.items()):
                if code in channels_before or channel.identifier != COREPROFILE_IDENTIFIER:
                    continue
                try:
                    connection._perfcollect_retired_coreprofile[code] = next_tap.ingress
                    async with asyncio.timeout(.5):
                        await connection.cancel_channel(channel)
                except Exception as cleanup:
                    self.recovery['cleanup_error_type'] = type(cleanup).__name__
            if isinstance(exc, asyncio.CancelledError):
                raise
            return False
        self.retired_ingress = self.ingress
        self.tap, self.ingress = next_tap.tap, next_tap.ingress
        self.stop_witness = next_tap.stop_witness
        self.stopping = False
        self.recovery['status'] = 'resubscribed'
        return True

    def cleanup(self):
        if self.retired_ingress is not None:
            self.recovery['ingress'] = self.retired_ingress.snapshot()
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
            'ingress': self.ingress.snapshot(), 'recovery': self.recovery,
            'source_error': {'code': getattr(error, 'code', 'coreprofile_dispatch'),
                             'reason': str(error)[:256]} if error is not None else None,
        }


class GraphicsTraceDecoder(KdebugV2Decoder):
    """Reuse v2 framing and bounds; decode only the event ID and selected ticks."""

    def __init__(self, *, native_filter=None, **kwargs):
        super().__init__(**kwargs)
        self._native_filter = native_filter

    def iter_selected(self, data):
        return self._iter_feed(data, self._iter_selected_block)

    def _iter_selected_block(self, complete):
        indices = self._native_filter.select(self._buffer, complete) if self._native_filter is not None else None
        if indices is None:
            for event in self._iter_record_block(complete):
                if event is not None:
                    yield event
            return
        first = self._record_seq
        for index in indices:
            position = index * RECORD_SIZE
            self._record_seq = first + index
            raw = bytes(self._buffer[position:position + RECORD_SIZE])
            event = self._decode_record(raw, self._buffer_offset + position)
            self._record_seq += 1
            yield event
        self._record_seq = first + complete // RECORD_SIZE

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
        self.frame_intervals_ns = []
        self.missing_reason = None

    def break_sequence(self, reason):
        self.counts[reason] += 1
        self.counts['discarded_intervals'] += self.intervals
        self.cadence.break_sequence()
        self.cadence.take_window()
        self.last = self.first = None
        self.intervals = self.elapsed = 0
        self.frame_intervals_ns = []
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
                if self.frame_intervals_ns is not None:
                    nanos = max(1, (delta * self.numer + self.denom // 2) // self.denom)
                    if self.intervals <= MAX_FRAME_INTERVALS and nanos <= MAX_SAFE_NS:
                        self.frame_intervals_ns.append(nanos)
                    else:
                        self.frame_intervals_ns = None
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
        intervals = self.frame_intervals_ns
        self.frame_intervals_ns = []
        self.counts['windows'] += 1
        self.first = None
        self.intervals = self.elapsed = 0
        # Keep the vector outside the metric window, which is repeated on four metrics.
        return {**result, 'frame_intervals_ns': intervals}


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

    def __init__(self, source, binding, timebase, *, publication_allowed=None, **kwargs):
        # No Activity VM is constructed for this source mode.
        super().__init__(source, binding, activity=False, **kwargs)
        self.windows = GraphicsWindows(timebase) if timebase is not None else None
        budget = source.archive.config['limits']['max_wire_bytes']
        self.decode_limits = DecodeLimits(total_bytes=budget, events=budget // 64 + 1,
                                          feed_bytes=CONTINUOUS_COREPROFILE_MESSAGE_BYTES)
        self.record_filter = GraphicsRecordFilter(EVENT, TRACE_LOST_EVENTS)
        self.decoder = GraphicsTraceDecoder(limits=self.decode_limits, native_filter=self.record_filter)
        self.limits = MessageLimits(message_bytes=CONTINUOUS_COREPROFILE_MESSAGE_BYTES)
        self.last_event_host_ns = None
        self.saw_stream = False
        self.last_missing_reason = None
        self.publication_allowed = publication_allowed
        self.last_unpublished_reason = None
        self.counts = Counter()
        self.terminal_reason = None

    def resume_after_gap(self):
        if self.terminal_reason != INGRESS_GAP:
            raise ValueError('CoreProfile re-subscription requires an archived gap')
        self.decoder = GraphicsTraceDecoder(limits=self.decode_limits, native_filter=self.record_filter)
        self.saw_stream = False
        self.terminal_reason = self.source_unavailable = self.last_event_host_ns = None
        self.counts['resubscriptions'] += 1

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
        rows = self.decoder.iter_selected(data)
        try:
            for tick, record in rows:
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

    def _publish_window(self, entry, window, reason, *, ingress_gap=None):
        publish = self.publication_allowed is None or self.publication_allowed()
        previous_reason = self.last_missing_reason if publish else self.last_unpublished_reason
        if window is None and reason == previous_reason and ingress_gap is None:
            return
        if publish:
            self.last_missing_reason = reason
        else:
            self.last_unpublished_reason = reason
        self.source.archive.budget.count('windows', self.source.archive.config['limits']['max_windows'])
        payload = None
        if window is not None:
            window = dict(window)
            intervals = window.pop('frame_intervals_ns')
            payload = ({'frame_intervals_ns': intervals} if intervals is not None else
                       {'frame_intervals_unavailable_reason': 'interval_budget_exceeded'})
        metrics = window_metrics(window, reason)
        ref = self.source.append_derived(DERIVED['app_frames'], {
            'format': WINDOW_FORMAT, 'native_window': window, 'metrics': metrics,
            'reason': reason, 'coverage': 'source_status' if window is None else 'observed_primary_stream_prefix',
            **({'publication': 'withheld_before_sysmon_ack'} if not publish else {}),
            **(payload or {}),
            **({'ingress_gap': ingress_gap} if ingress_gap is not None else {}),
        }, entry['source_seq'])
        if publish:
            self.publish(metrics, entry, native_window=window, derived_ref=ref, payload=payload)
            self.counts['missing_points' if window is None else 'emitted_windows'] += 1
        else:
            self.counts['unpublished_before_sysmon_ack'] += 1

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
                gap = status.get('ingress_gap')
                if reason == INGRESS_GAP:
                    self.source_unavailable = {'reason': reason}
                self._publish_window(entry, None, reason, ingress_gap=gap)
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
            'record_filter': self.record_filter.receipt(),
        }
